"""第二路：编组调车派单台裁决与历史令只读。"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(__file__))))

from railmarshal import DispatchConsole, Verdict  # noqa: E402


class DispatchConsoleTests(unittest.TestCase):
    def setUp(self):
        self.desk = DispatchConsole()
        self.desk.set_zone_capacity("Z1", 2)
        self.desk.set_zone_capacity("Z2", 1)

    def test_normal_dispatch_consumes_crew(self):
        order = self.desk.issue("T1", 42, "G3", "Z1", version=1)
        self.assertEqual(order.verdict, Verdict.DISPATCHED)
        self.assertEqual(order.cars, 42)
        self.assertEqual(self.desk.crew_remaining("Z1"), 1)

    def test_brake_fault_flips_to_hold_then_recovers(self):
        # 同一趟车：先安稳准予编发
        o1 = self.desk.issue("T9", 30, "G1", "Z1", version=1)
        self.assertEqual(o1.verdict, Verdict.DISPATCHED)

        # 上游新电报：风压制动异常（版本号推进），裁决立即翻盘扣车
        self.desk.update_brake("T9", brake_ok=False, version=2)
        o2 = self.desk.issue("T9", 30, "G1", "Z1", version=2)
        self.assertEqual(o2.verdict, Verdict.HOLD_REPAIR)
        # 扣车不占班组名额
        self.assertEqual(self.desk.crew_remaining("Z1"), 1)

        # 上游复查恢复正常（新版本），重新准予编发
        self.desk.update_brake("T9", brake_ok=True, version=3)
        o3 = self.desk.issue("T9", 30, "G1", "Z1", version=3)
        self.assertEqual(o3.verdict, Verdict.DISPATCHED)

    def test_stale_version_never_flips_back(self):
        self.desk.update_brake("T9", False, version=5)  # 当前异常
        # 乱序到达的旧版本安稳报文：被忽略，不能把扣车翻盘
        verdict = self.desk.update_brake("T9", True, version=3)
        self.assertEqual(verdict, Verdict.STALE_IGNORED)
        ok, ver = self.desk.brake_status("T9")
        self.assertFalse(ok)
        self.assertEqual(ver, 5)
        order = self.desk.issue("T9", 12, "G1", "Z1", version=5)
        self.assertEqual(order.verdict, Verdict.HOLD_REPAIR)

        # 派单时携带的版本号陈旧，也不会用旧车况放行
        order2 = self.desk.issue("T9", 12, "G1", "Z1", version=1)
        self.assertEqual(order2.verdict, Verdict.STALE_IGNORED)

    def test_track_lock_blocks_only_that_track(self):
        self.desk.lock_track("G5")
        blocked = self.desk.issue("T2", 18, "G5", "Z1")
        self.assertEqual(blocked.verdict, Verdict.BLOCKED_TRACK)
        # 邻近畅通股道、同区班组仍充裕的车列照常编发
        moving = self.desk.issue("T3", 22, "G6", "Z1")
        self.assertEqual(moving.verdict, Verdict.DISPATCHED)
        # 解锁后立即恢复
        self.desk.unlock_track("G5")
        again = self.desk.issue("T2", 18, "G5", "Z1")
        self.assertEqual(again.verdict, Verdict.DISPATCHED)

    def test_crew_exhaustion_waits_neighbor_zone_unaffected(self):
        self.desk.issue("T1", 10, "G1", "Z2")  # Z2 容量 1，占满
        waiting = self.desk.issue("T2", 11, "G2", "Z2")
        self.assertEqual(waiting.verdict, Verdict.NO_CREW)
        # 待命不占名额，邻区 Z1 名额充裕不受影响
        self.assertEqual(self.desk.crew_remaining("Z2"), 0)
        neighbor = self.desk.issue("T3", 13, "G3", "Z1")
        self.assertEqual(neighbor.verdict, Verdict.DISPATCHED)

    def test_brake_outranks_track_and_crew(self):
        self.desk.lock_track("G7")
        self.desk.update_brake("T8", False, version=1)
        order = self.desk.issue("T8", 25, "G7", "Z2")
        self.assertEqual(order.verdict, Verdict.HOLD_REPAIR)

    def test_historical_orders_are_frozen_and_read_only(self):
        o1 = self.desk.issue("T5", 33, "G1", "Z1")
        o2 = self.desk.issue("T6", 44, "G1", "Z1")
        self.assertEqual((o1.order_id, o2.order_id), (1, 2))

        # 后续股道封锁、车况变化、班组耗尽
        self.desk.lock_track("G1")
        self.desk.update_brake("T5", False, version=2)

        fetched = self.desk.get_order(1)
        self.assertEqual(fetched, o1)
        self.assertEqual(fetched.cars, 33)
        self.assertEqual(fetched.verdict, Verdict.DISPATCHED)
        self.assertTrue(fetched.brake_ok)
        # frozen 实例不可变
        with self.assertRaises(Exception):
            fetched.cars = 999  # type: ignore[misc]
        self.assertIsNone(self.desk.get_order(999))
        self.assertEqual(self.desk.order_count, 2)
        self.assertEqual(len(self.desk.list_orders()), 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
