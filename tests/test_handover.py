from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from time import perf_counter

from app.access import Actor
from app.domain.contracts import POLICY
from app.errors import BusinessError, Conflict, Forbidden, Missing
from app.jsoncodec import dump
from app.rates import Rate
from tests.support import CatalogCase, PUBLISHER, VIEWER, nonempty_example

OTHER = {**POLICY, "fresh_days": 14}


class RateTests(CatalogCase):
    def test_display_rounds_equal_but_exact_compare_distinguishes(self):
        # 1999/2000 与 2000/2001 的展示小数相同（旧逻辑据此误报持平），精确比较新版更高。
        old, new = Rate.of(1999, 2000), Rate.of(2000, 2001)
        self.assertEqual(old.display, new.display)
        self.assertEqual(new.compare(old), 1)
        self.assertEqual(old.compare(new), -1)

    def test_equal_fractions_are_flat_and_empty_is_unknown(self):
        self.assertEqual(Rate.of(2, 4).compare(Rate.of(3, 6)), 0)
        self.assertIsNone(Rate.of(0, 0).compare(Rate.of(1, 2)))
        with self.assertRaises(ValueError):
            Rate.of(3, 2)


class HandoverTests(CatalogCase):
    def setUp(self):
        super().setUp()
        self.g1 = self.seed()
        staged = self.edit("stage", {"policy": OTHER}, "stage-other")
        self.g2 = self.edit("publish",
                            {"revision": staged["revision"], "expected_generation": self.g1},
                            "publish-other")["generation"]
        self.assertGreater(self.g2, self.g1)
        _, self.item = nonempty_example()

    def seed_feedback(self, generation, receipts, completed, actor=VIEWER.name):
        with self.catalog.store.transaction(write=True) as db:
            for index in range(receipts):
                impression = f"imp-g{generation}-{index:05d}"
                db.execute("INSERT INTO impressions(id,actor,generation,ids) VALUES(?,?,?,?)",
                           (impression, actor, generation, dump([self.item])))
                if index < completed:
                    db.execute(
                        "INSERT INTO responses(impression,item,event) VALUES(?,?,?)",
                        (impression, self.item, "completed"))
            return impression if receipts else None

    def test_exact_verdict_picks_higher_version_despite_equal_display(self):
        self.seed_feedback(self.g1, 2000, 1999)
        self.seed_feedback(self.g2, 2001, 2000)
        report = self.catalog.handover(VIEWER, self.g1, self.g2)
        self.assertEqual(report["old"]["rate"], report["new"]["rate"])  # 展示值相同
        self.assertEqual(report["verdict"], "higher")                  # 精确结论为新版更高
        self.assertEqual(report["scheduling"]["action"], "select")
        self.assertEqual(report["scheduling"]["reason"], "decisive")
        self.assertEqual(report["scheduling"]["chosen_generation"], self.g2)

    def test_flat_rates_recommend_select_either(self):
        self.seed_feedback(self.g1, 4, 2)
        self.seed_feedback(self.g2, 6, 3)
        report = self.catalog.handover(VIEWER, self.g1, self.g2)
        self.assertEqual(report["verdict"], "flat")
        self.assertEqual(report["scheduling"]["action"], "select_either")

    def test_pending_holds_when_confirmation_can_flip_the_class_choice(self):
        self.seed_feedback(self.g1, 2000, 1999)
        last = self.seed_feedback(self.g2, 2001, 1999)  # 第 2001 人待确认，当前新版略低
        report = self.catalog.handover(VIEWER, self.g1, self.g2)
        self.assertEqual(report["verdict"], "lower")
        pending = self.catalog.register_pending(
            VIEWER, {"impression_id": last, "item_id": self.item})
        self.assertEqual(pending["state"], "pending")
        report = self.catalog.handover(VIEWER, self.g1, self.g2)
        self.assertEqual(report["pending_total"], 1)
        self.assertEqual(report["scheduling"]["action"], "hold")
        self.assertEqual(report["flip_preview"]["if_all_pending_completed"], "higher")

    def test_deciding_late_completion_returns_and_flips_to_select_new(self):
        self.seed_feedback(self.g1, 2000, 1999)
        last = self.seed_feedback(self.g2, 2001, 1999)
        pending = self.catalog.register_pending(
            VIEWER, {"impression_id": last, "item_id": self.item})
        decided = self.catalog.decide_pending(
            VIEWER, {"request_key": pending["request_key"], "decision": "completed"})
        self.assertTrue(decided["recorded"])
        # 回话后再查能看到变化：完成归回推荐时的新版 g2，结论翻转为选新版。
        report = self.catalog.handover(VIEWER, self.g1, self.g2)
        self.assertEqual(report["new"]["completed"], 2000)
        self.assertEqual(report["new"]["pacts"]["completed"], 1)
        self.assertEqual((report["verdict"], report["scheduling"]["action"]),
                         ("higher", "select"))
        self.assertEqual(report["scheduling"]["chosen_generation"], self.g2)

    def test_pending_that_cannot_change_winner_still_selects(self):
        self.seed_feedback(self.g1, 2000, 1000)
        last = self.seed_feedback(self.g2, 2000, 1799)  # 仅一人待确认，差距悬殊
        self.catalog.register_pending(VIEWER, {"impression_id": last, "item_id": self.item})
        report = self.catalog.handover(VIEWER, self.g1, self.g2)
        self.assertEqual(report["scheduling"]["action"], "select")
        self.assertEqual(report["scheduling"]["reason"], "pending_cannot_flip")
        self.assertEqual(report["scheduling"]["chosen_generation"], self.g2)

    def test_decide_retry_applies_once_and_replay_records_nothing(self):
        last = self.seed_feedback(self.g2, 4, 3)
        pending = self.catalog.register_pending(
            VIEWER, {"impression_id": last, "item_id": self.item})
        first = self.catalog.decide_pending(
            VIEWER, {"request_key": pending["request_key"], "decision": "completed"})
        second = self.catalog.decide_pending(
            VIEWER, {"request_key": pending["request_key"], "decision": "completed"})
        self.assertTrue(first["recorded"])
        self.assertTrue(second["replay"])
        self.assertFalse(second["recorded"])
        with self.catalog.store.transaction() as db:
            count = db.execute(
                "SELECT COUNT(*) FROM responses WHERE event='completed' AND impression=?",
                (last,)).fetchone()[0]
        self.assertEqual(count, 1)
        events = [e for e in self.catalog.events(PUBLISHER)
                  if e["action"] == "completion_completed"]
        self.assertEqual(len(events), 1)  # 重试不重复记审计

    def test_late_completion_keeps_attribution_to_recommended_release(self):
        last = self.seed_feedback(self.g2, 5, 4)
        pending = self.catalog.register_pending(
            VIEWER, {"impression_id": last, "item_id": self.item})
        staged = self.edit("stage", {"policy": {**OTHER, "fresh_days": 7}}, "stage-g3")
        g3 = self.edit("publish", {"revision": staged["revision"],
                                   "expected_generation": self.g2}, "publish-g3")["generation"]
        decided = self.catalog.decide_pending(
            VIEWER, {"request_key": pending["request_key"], "decision": "completed"})
        self.assertEqual(decided["generation"], self.g2)  # 归回推荐时版本，而非最新 g3
        report = self.catalog.handover(VIEWER, self.g1, self.g2)
        self.assertEqual(report["new"]["completed"], 5)
        self.assertEqual(self.catalog.handover(VIEWER, self.g2, g3)["new"]["receipts"], 0)

    def test_register_validates_actor_exposure_and_key_identity(self):
        last = self.seed_feedback(self.g2, 3, 3)
        with self.assertRaises(Missing):
            self.catalog.register_pending(VIEWER, {"impression_id": "nope", "item_id": self.item})
        other = Actor("intruder", "viewer")
        with self.assertRaises(Forbidden):
            self.catalog.register_pending(other, {"impression_id": last, "item_id": self.item})
        with self.assertRaises(BusinessError):
            self.catalog.register_pending(
                VIEWER, {"impression_id": last, "item_id": "absent-item"})
        self.catalog.register_pending(
            VIEWER, {"impression_id": last, "item_id": self.item, "request_key": "fixed"})
        with self.assertRaises(Conflict):
            self.catalog.register_pending(
                VIEWER, {"impression_id": last, "item_id": "W-INTRO", "request_key": "fixed"})

    def test_decide_unknown_pact_and_bad_decision_are_structural(self):
        with self.assertRaises(Missing):
            self.catalog.decide_pending(VIEWER, {"request_key": "missing", "decision": "completed"})
        last = self.seed_feedback(self.g2, 2, 1)
        pending = self.catalog.register_pending(
            VIEWER, {"impression_id": last, "item_id": self.item})
        with self.assertRaises(BusinessError):
            self.catalog.decide_pending(
                VIEWER, {"request_key": pending["request_key"], "decision": "maybe"})

    def test_default_handover_uses_active_release_and_its_parent(self):
        report = self.catalog.handover(VIEWER, None)
        self.assertEqual((report["old_generation"], report["new_generation"]),
                         (self.g1, self.g2))

    def test_eight_concurrent_handover_queries_finish_under_250ms(self):
        self.seed_feedback(self.g1, 1601, 1600)
        self.seed_feedback(self.g2, 1602, 1601)
        workers = 8
        gate = Barrier(workers)

        def query(_):
            gate.wait(timeout=5)
            start = perf_counter()
            report = self.catalog.handover(VIEWER, self.g1, self.g2)
            return perf_counter() - start, report["verdict"]

        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(query, range(workers)))
        self.assertLess(max(elapsed for elapsed, _ in results), 0.25)
        self.assertEqual({verdict for _, verdict in results}, {"higher"})
