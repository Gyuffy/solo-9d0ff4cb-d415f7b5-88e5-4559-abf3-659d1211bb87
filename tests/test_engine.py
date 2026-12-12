import unittest

from app.engine import simulate, COMPLETE, SERVING, PENDING, END_TIME, END_GOAL


def assess(seq, second, team, player):
    return {"seq": seq, "type": "ASSESS", "game_second": second,
            "team": team, "player": player, "active": True}


def goal(seq, second, team):
    return {"seq": seq, "type": "GOAL", "game_second": second,
            "team": team, "player": None, "active": True}


class EngineTests(unittest.TestCase):
    def test_basic_minor_120_seconds(self):
        events = [assess(1, 0, "HOME", "A")]
        t0, _ = simulate(events, upto=0)
        self.assertEqual(t0[1].status, SERVING)
        self.assertEqual((t0[1].start_at, t0[1].serve_end), (0, 120))

        t119, _ = simulate(events, upto=119)
        self.assertEqual(t119[1].status, SERVING)

        t120, _ = simulate(events, upto=120)
        self.assertEqual(t120[1].status, COMPLETE)
        self.assertEqual(t120[1].end_reason, END_TIME)
        self.assertEqual(t120[1].serve_end, 120)

    def test_max_two_concurrent_and_fifo_promotion(self):
        events = [assess(1, 0, "HOME", "A"),
                  assess(2, 0, "HOME", "B"),
                  assess(3, 0, "HOME", "C")]
        t, _ = simulate(events, upto=0)
        self.assertEqual([t[i].status for i in (1, 2, 3)],
                         [SERVING, SERVING, PENDING])
        self.assertIsNone(t[3].start_at)

        t, _ = simulate(events, upto=120)
        self.assertEqual(t[1].end_reason, END_TIME)
        self.assertEqual(t[2].end_reason, END_TIME)
        self.assertEqual(t[3].status, SERVING)
        self.assertEqual((t[3].start_at, t[3].serve_end), (120, 240))

        t, _ = simulate(events, upto=240)
        self.assertEqual(t[3].status, COMPLETE)
        self.assertEqual(t[3].end_reason, END_TIME)

    def test_goal_terminates_earliest_serving_and_promotes_queue(self):
        events = [assess(1, 0, "HOME", "A"),
                  assess(2, 10, "HOME", "B"),
                  assess(3, 20, "HOME", "C"),
                  goal(4, 30, "AWAY")]
        t, effects = simulate(events, upto=30)
        # 失方队 2 人在计时，对方 0 人：最先受罚的 A 立即罚完。
        self.assertEqual(t[1].status, COMPLETE)
        self.assertEqual(t[1].end_reason, END_GOAL)
        self.assertEqual(t[1].serve_end, 30)
        # 队列递补：C 立即开始计时。
        self.assertEqual(t[3].status, SERVING)
        self.assertEqual(t[3].start_at, 30)
        self.assertEqual(t[3].serve_end, 150)
        # B 不受影响，继续到 130。
        self.assertEqual(t[2].serve_end, 130)
        self.assertEqual(effects[4].terminated_ticket_id, 1)

        t, _ = simulate(events, upto=130)
        self.assertEqual(t[2].end_reason, END_TIME)
        self.assertEqual(t[3].status, SERVING)
        t, _ = simulate(events, upto=150)
        self.assertEqual(t[3].end_reason, END_TIME)

    def test_goal_with_equal_counts_has_no_effect(self):
        events = [assess(1, 0, "HOME", "A"),
                  assess(2, 0, "AWAY", "X"),
                  goal(3, 30, "AWAY")]
        t, effects = simulate(events, upto=30)
        self.assertIsNone(effects[3].terminated_ticket_id)
        self.assertEqual(t[1].status, SERVING)
        self.assertEqual(t[1].serve_end, 120)

    def test_expiry_is_processed_before_goal_in_same_second(self):
        events = [assess(1, 0, "HOME", "A"),
                  goal(2, 120, "AWAY")]
        t, effects = simulate(events, upto=120)
        # 先到期（TIME），再处理进球时双方在计时人数均为 0。
        self.assertEqual(t[1].end_reason, END_TIME)
        self.assertIsNone(effects[2].terminated_ticket_id)

    def test_same_second_events_follow_registration_order(self):
        # 先登记罚单后登记进球：进球时 HOME 已有 1 人在计时 → 赦免。
        events = [assess(1, 100, "HOME", "A"), goal(2, 100, "AWAY")]
        t, effects = simulate(events, upto=100)
        self.assertEqual(effects[2].terminated_ticket_id, 1)
        self.assertEqual(t[1].end_reason, END_GOAL)

        # 反过来：进球时还没人在计时 → 不赦免，罚单继续。
        events = [goal(3, 100, "AWAY"), assess(4, 100, "HOME", "A")]
        t, effects = simulate(events, upto=100)
        self.assertIsNone(effects[3].terminated_ticket_id)
        self.assertEqual(t[1].status, SERVING)
        self.assertEqual(t[1].serve_end, 220)

    def test_inactive_goal_is_ignored_on_replay(self):
        events = [assess(1, 0, "HOME", "A"),
                  {**goal(2, 30, "AWAY"), "active": False}]
        t, effects = simulate(events, upto=30)
        self.assertEqual(t[1].status, SERVING)
        self.assertEqual(t[1].serve_end, 120)
        self.assertEqual(effects, {})


if __name__ == "__main__":
    unittest.main()
