import os
import tempfile
import unittest

from app.service import PenaltyService, ApiError
from app.storage import Store
from app.engine import COMPLETE, SERVING, PENDING


def make_service():
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    store = Store(tmp.name)
    return PenaltyService(store), tmp.name


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.svc, self.path = make_service()

    def tearDown(self):
        self.svc.store.close()
        os.unlink(self.path)

    def test_lifecycle_and_release_only_after_completion(self):
        tk = self.svc.assess("HOME", "A9")
        self.assertEqual(tk["status"], SERVING)
        self.assertEqual(tk["timing_start_at"], 0)
        self.assertEqual(tk["serve_end_at"], 120)
        self.assertIsNone(tk["released_at"])

        with self.assertRaises(ApiError) as ctx:
            self.svc.release(tk["id"])
        self.assertEqual(ctx.exception.code, "NOT_COMPLETE")

        self.svc.tick(120)
        with self.assertRaises(ApiError) as ctx:
            self.svc.tick(0)
        self.assertEqual(ctx.exception.code, "INVALID_TICK")

        view = self.svc.release(tk["id"])
        self.assertEqual(view["status"], COMPLETE)
        self.assertEqual(view["released_at"], 120)

        with self.assertRaises(ApiError) as ctx:
            self.svc.release(tk["id"])
        self.assertEqual(ctx.exception.code, "ALREADY_RELEASED")

        stored = self.svc.get_ticket(tk["id"])
        self.assertEqual(stored["released_at"], 120)

    def test_clock_cannot_go_back(self):
        self.svc.tick(50)
        with self.assertRaises(ApiError) as ctx:
            self.svc.assess("HOME", "A1", game_second=10)
        self.assertEqual(ctx.exception.code, "BACKDATED_EVENT")

    def test_goal_undo_clean_path_updates_penalties(self):
        t1 = self.svc.assess("HOME", "A1")
        self.svc.tick(30)
        g = self.svc.record_goal("AWAY")
        self.assertEqual(g["terminated_ticket_id"], t1["id"])
        self.assertEqual(self.svc.get_ticket(t1["id"])["end_reason"], "GOAL")
        self.assertEqual(self.svc.get_ticket(t1["id"])["serve_end_at"], 30)

        # 尚未放行：撤销成功，罚单恢复计时，罚完时刻回到 120。
        out = self.svc.undo_goal(g["id"])
        self.assertTrue(out["accepted"])
        view = self.svc.get_ticket(t1["id"])
        self.assertEqual(view["status"], SERVING)
        self.assertEqual(view["serve_end_at"], 120)
        self.assertIsNone(view["end_reason"])

        with self.assertRaises(ApiError) as ctx:
            self.svc.undo_goal(g["id"])
        self.assertEqual(ctx.exception.code, "GOAL_ALREADY_UNDONE")

    def test_goal_undo_blocked_lists_all_conflicting_tickets(self):
        t1 = self.svc.assess("HOME", "A1")
        t2 = self.svc.assess("HOME", "A2")
        t3 = self.svc.assess("HOME", "A3")  # 队列中
        self.svc.tick(30)
        g = self.svc.record_goal("AWAY")  # 赦免 A1，A3 递补开始
        self.assertEqual(g["terminated_ticket_id"], t1["id"])

        # 放行 A1（此时已罚完）。
        self.svc.release(t1["id"])
        # 推进到 A2、A3 到期并放行。
        self.svc.tick(100)  # 130
        self.assertEqual(self.svc.get_ticket(t2["id"])["status"], COMPLETE)
        self.svc.release(t2["id"])
        self.svc.tick(20)   # 150
        self.assertEqual(self.svc.get_ticket(t3["id"])["status"], COMPLETE)
        self.svc.release(t3["id"])

        # 撤销进球：重放后 A1 罚完变 120（放行在 30 → 冲突），
        # A3 递补时刻变为 120、罚完 240（放行在 150 → 冲突）；
        # A2 罚完仍是 130（放行 130 → 不冲突）。
        with self.assertRaises(ApiError) as ctx:
            self.svc.undo_goal(g["id"])
        err = ctx.exception
        self.assertEqual(err.code, "UNDO_BLOCKED_BY_RELEASE")
        conflict_ids = sorted(c["ticket_id"] for c in err.details["conflicts"])
        self.assertEqual(conflict_ids, [t1["id"], t3["id"]])
        for c in err.details["conflicts"]:
            self.assertLess(c["released_at"], c["recomputed_serve_end_at"])

        # 原记录保留：进球仍有效，罚单状态/放行时刻不变。
        self.assertEqual(self.svc.get_ticket(t1["id"])["serve_end_at"], 30)
        self.assertEqual(self.svc.get_ticket(t1["id"])["released_at"], 30)
        self.assertTrue(
            any(x["id"] == g["id"] and x["active"] for x in self.svc.state()["goals"])
        )

    def test_batch_release_processed_in_request_order(self):
        ids = []
        for name in ("A1", "A2", "A3"):
            ids.append(self.svc.assess("HOME", name)["id"])
        self.svc.tick(240)  # 三张全部罚完

        # 混入不存在的 id 和重复项，验证逐笔办理、互不影响。
        out = self.svc.release_batch([
            {"ticket_id": ids[0]},
            {"ticket_id": 999},
            {"ticket_id": ids[1]},
            {"ticket_id": ids[0]},
            {"ticket_id": ids[2]},
        ])
        results = out["results"]
        self.assertTrue(results[0]["ok"])
        self.assertFalse(results[1]["ok"])
        self.assertEqual(results[1]["error"]["code"], "TICKET_NOT_FOUND")
        self.assertTrue(results[2]["ok"])
        self.assertFalse(results[3]["ok"])
        self.assertEqual(results[3]["error"]["code"], "ALREADY_RELEASED")
        self.assertTrue(results[4]["ok"])
        self.assertEqual([self.svc.get_ticket(i)["released_at"] for i in ids],
                         [240, 240, 240])

    def test_batch_undo_processed_in_request_order(self):
        t1 = self.svc.assess("HOME", "A1")
        self.svc.tick(20)
        g1 = self.svc.record_goal("AWAY")   # 赦免 t1
        self.svc.release(t1["id"])          # 20 秒放行
        t2 = self.svc.assess("AWAY", "B1")
        self.svc.tick(10)
        g2 = self.svc.record_goal("HOME")   # 赦免 t2
        # g1 撤销必然冲突（t1 已在 20 放行，新罚完 120）。
        out = self.svc.undo_goal_batch([g1["id"], g2["id"], g2["id"]])
        results = out["results"]
        self.assertFalse(results[0]["ok"])
        self.assertEqual(results[0]["error"]["code"], "UNDO_BLOCKED_BY_RELEASE")
        self.assertTrue(results[1]["ok"])  # g2 未涉及已放行罚单，撤销成功
        self.assertFalse(results[2]["ok"])
        self.assertEqual(results[2]["error"]["code"], "GOAL_ALREADY_UNDONE")

        # g1 原记录保留。
        self.assertTrue(
            any(x["id"] == g1["id"] and x["active"] for x in self.svc.state()["goals"])
        )
        self.assertFalse(
            any(x["id"] == g2["id"] and x["active"] for x in self.svc.state()["goals"])
        )

    def test_state_survives_restart(self):
        t1 = self.svc.assess("HOME", "A1")
        self.svc.tick(30)
        g = self.svc.record_goal("AWAY")
        self.svc.release(t1["id"])
        self.svc.store.commit()
        clock_before = self.svc.clock

        self.svc.store.close()
        store2 = Store(self.path)
        svc2 = PenaltyService(store2)
        try:
            self.assertEqual(svc2.clock, clock_before)
            view = svc2.get_ticket(t1["id"])
            self.assertEqual(view["serve_end_at"], 30)
            self.assertEqual(view["end_reason"], "GOAL")
            self.assertEqual(view["released_at"], 30)
            self.assertEqual(
                svc2.state()["goals"][0]["terminated_ticket_id"], t1["id"]
            )
            # 重启后继续推进比赛钟。
            svc2.tick(10)
            self.assertEqual(svc2.clock, 40)
        finally:
            store2.close()

    def test_future_event_replayed_when_clock_reaches_it(self):
        t1 = self.svc.assess("HOME", "A1", game_second=100)
        self.assertEqual(self.svc.get_ticket(t1["id"])["status"], PENDING)
        self.svc.tick(99)
        self.assertEqual(self.svc.get_ticket(t1["id"])["status"], PENDING)
        self.svc.tick(1)  # 到达 100
        view = self.svc.get_ticket(t1["id"])
        self.assertEqual(view["status"], SERVING)
        self.assertEqual(view["timing_start_at"], 100)
        self.assertEqual(view["serve_end_at"], 220)

    def test_same_second_registration_order_respected(self):
        self.svc.tick(100)
        t1 = self.svc.assess("HOME", "A1")  # seq 更小
        g = self.svc.record_goal("AWAY")    # 同秒，seq 更大
        self.assertEqual(g["terminated_ticket_id"], t1["id"])
        self.assertEqual(self.svc.get_ticket(t1["id"])["end_reason"], "GOAL")

    def test_undo_log_records_rejected_and_accepted_requests(self):
        t1 = self.svc.assess("HOME", "A1")
        self.svc.tick(30)
        g = self.svc.record_goal("AWAY")
        self.svc.release(t1["id"])
        with self.assertRaises(ApiError):
            self.svc.undo_goal(g["id"])
        # 撤销被拒后放行原记录保留，再撤销仍是同样的拒绝，审计两条。
        with self.assertRaises(ApiError):
            self.svc.undo_goal(g["id"])
        log = self.svc.list_undo_log()
        self.assertEqual([e["accepted"] for e in log], [False, False])
        self.assertEqual([e["conflict_ids"] for e in log],
                         [[t1["id"]], [t1["id"]]])
        self.assertEqual([e["goal_seq"] for e in log], [g["id"], g["id"]])


if __name__ == "__main__":
    unittest.main()
