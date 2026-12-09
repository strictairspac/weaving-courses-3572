"""交班成效报告与排课建议。

按已收回执精确比较两个发布代次（旧版/新版）的完成率，给出升降结论与排课建议。
待确认约定不进入完成率分母；只有当待确认约定的结果真的可能翻转当前结论时，
报告才要求暂缓定版并给出翻转预案，避免立刻选错整班的课；若即使全部确认也不
改变占优方，则直接给出版本选择，不让全班白等。
"""
from app import completion
from app.errors import BusinessError
from app.jsoncodec import integer
from app.rates import Rate, exact_difference
from app.releases import get_release

COMPLETED = completion.COMPLETED
PENDING = completion.PENDING

# 排课动作
SELECT = "select"                  # 立即选用占优版本
HOLD = "hold"                      # 有待确认约定可能翻转，先等确认
SELECT_EITHER = "select_either"    # 精确持平或证据不足，两版等效


def _completion_stats(db, generation):
    receipts = db.execute(
        "SELECT COUNT(*) FROM impressions WHERE generation=?", (generation,)).fetchone()[0]
    completed = db.execute(
        "SELECT COUNT(*) FROM responses JOIN impressions ON impressions.id=responses.impression "
        "WHERE impressions.generation=? AND responses.event=?",
        (generation, COMPLETED)).fetchone()[0]
    return Rate.of(completed, receipts), completion.pact_counts(db, generation)


def _verdict(comparison):
    return {1: "higher", -1: "lower", 0: "flat", None: "unknown"}[comparison]


def _project(rate, pacts):
    # 待确认约定对应的曝光已计入分母，确认完成只增加分子、不增加回执数。
    return Rate.of(rate.completed + pacts[PENDING], rate.receipts)


def _decide(comparison, pending_total, projected):
    """结合翻转预案给出排课动作。chosen 为占优版本标签（new/old）。"""
    if comparison is None:
        return SELECT_EITHER, "insufficient", None
    if comparison == 0:
        if pending_total > 0:
            return HOLD, "pending_may_break_tie", None
        return SELECT_EITHER, "tied", None
    winner = "new" if comparison == 1 else "old"
    if pending_total == 0:
        return SELECT, "decisive", winner
    # 有待确认约定：仅当全部确认后占优方可能改变（翻转或被追平）才暂缓。
    if projected == comparison:
        return SELECT, "pending_cannot_flip", winner
    return HOLD, "pending_may_flip", None


def handover(db, old_generation, new_generation):
    old_generation = integer(old_generation, "old_generation", 1)
    new_generation = integer(new_generation, "new_generation", 1)
    if old_generation == new_generation:
        raise BusinessError("Compare two distinct releases")
    old_release, new_release = get_release(db, old_generation), get_release(db, new_generation)
    old_rate, old_pacts = _completion_stats(db, old_generation)
    new_rate, new_pacts = _completion_stats(db, new_generation)
    comparison = new_rate.compare(old_rate)
    pending_total = old_pacts[PENDING] + new_pacts[PENDING]
    projected_new = _project(new_rate, new_pacts)
    projected_old = _project(old_rate, old_pacts)
    projected = projected_new.compare(projected_old)
    action, reason, winner = _decide(comparison, pending_total, projected)
    chosen_generation = None
    if winner is not None:
        chosen_generation = new_generation if winner == "new" else old_generation
    report = {
        "old_generation": old_generation,
        "new_generation": new_generation,
        "old": {**old_rate.as_dict(), "pacts": old_pacts},
        "new": {**new_rate.as_dict(), "pacts": new_pacts},
        "verdict": _verdict(comparison),
        "exact_difference": exact_difference(new_rate, old_rate),
        "pending_total": pending_total,
        "scheduling": {"action": action, "reason": reason,
                       "chosen_version": winner, "chosen_generation": chosen_generation},
        "releases": {"old_reason": old_release["reason"], "new_reason": new_release["reason"]},
    }
    if pending_total > 0 and comparison is not None:
        report["flip_preview"] = {
            "if_all_pending_completed": _verdict(projected),
            "projected": {"old": projected_old.as_dict(), "new": projected_new.as_dict()},
        }
    return report
