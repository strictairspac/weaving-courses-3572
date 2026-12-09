"""待确认完成约定与晚到回执。

学员在推荐曝光后可能需要一段时间（例如两分钟）才能确认是否练完。约定在注册时
绑定推荐发生的 generation 与 impression；即使确认晚到，完成回执仍写入该
impression/generation，归回推荐当时的版本。注册与确认都按幂等键去重，
重试只生效一次。
"""
from hashlib import sha256

from app import journal
from app.errors import BusinessError, Conflict, Forbidden, Missing
from app.jsoncodec import digest, load, text

PENDING = "pending"
COMPLETED = "completed"
REJECTED = "rejected"
DECISIONS = (COMPLETED, REJECTED)


def _pact_key(actor, impression, item, explicit=None):
    if explicit is not None:
        return text(explicit, "request_key", 96)
    return "pact-" + sha256(f"{actor}\x00{impression}\x00{item}".encode()).hexdigest()[:32]


def _load_impression(db, actor, impression, item):
    row = db.execute("SELECT * FROM impressions WHERE id=?", (impression,)).fetchone()
    if row is None:
        raise Missing("Impression does not exist")
    if row["actor"] != actor:
        raise Forbidden("Impression belongs to a different actor")
    if item not in load(row["ids"]):
        raise BusinessError("Item was absent from the recorded response")
    return row


def register_pending(db, actor, payload):
    impression = text(payload.get("impression_id"), "impression", 32)
    item = text(payload.get("item_id"), "item", 80)
    key = _pact_key(actor, impression, item, payload.get("request_key"))
    identity = digest([impression, item])
    saved = db.execute("SELECT * FROM completion_pacts WHERE key=?", (key,)).fetchone()
    if saved is not None:
        if saved["fingerprint"] != identity:
            raise Conflict("Idempotency key belongs to different content")
        return {"request_key": key, "state": saved["state"], "generation": saved["generation"],
                "replay": True}
    row = _load_impression(db, actor, impression, item)
    db.execute(
        "INSERT INTO completion_pacts(key,actor,impression,generation,item,fingerprint,state) "
        "VALUES (?,?,?,?,?,?,?)",
        (key, actor, impression, row["generation"], item, identity, PENDING))
    journal.append(db, actor, "completion_pending", row["generation"],
                   {"request_key": key, "item": item})
    return {"request_key": key, "state": PENDING, "generation": row["generation"], "replay": False}


def decide_pact(db, actor, payload):
    key = text(payload.get("request_key"), "request_key", 96)
    decision = text(payload.get("decision"), "decision", 30)
    if decision not in DECISIONS:
        raise BusinessError("decision must be completed or rejected")
    pact = db.execute("SELECT * FROM completion_pacts WHERE key=?", (key,)).fetchone()
    if pact is None:
        raise Missing("Completion pact does not exist")
    if pact["actor"] != actor:
        raise Forbidden("Completion pact belongs to a different actor")
    if pact["state"] != PENDING:
        # 重试只生效一次：已定案的约定回放原结果，不再写回执、不再记审计。
        return {"request_key": key, "state": pact["state"], "generation": pact["generation"],
                "replay": True, "recorded": False}
    recorded = False
    if decision == COMPLETED:
        # 回执挂在注册时的 impression/generation 上，晚到确认也归回推荐当时的版本。
        recorded = db.execute(
            "INSERT OR IGNORE INTO responses(impression,item,event) "
            "SELECT id,?,? FROM impressions WHERE id=?",
            (pact["item"], COMPLETED, pact["impression"])).rowcount == 1
    db.execute("UPDATE completion_pacts SET state=?, decided=? WHERE key=?",
               (decision, decision, key))
    journal.append(db, actor, f"completion_{decision}", pact["generation"],
                   {"request_key": key, "item": pact["item"], "recorded": recorded})
    return {"request_key": key, "state": decision, "generation": pact["generation"],
            "replay": False, "recorded": recorded}


def pact_counts(db, generation):
    rows = db.execute(
        "SELECT state,COUNT(*) FROM completion_pacts WHERE generation=? GROUP BY state",
        (generation,)).fetchall()
    counts = {PENDING: 0, COMPLETED: 0, REJECTED: 0}
    counts.update({row[0]: row[1] for row in rows})
    return counts
