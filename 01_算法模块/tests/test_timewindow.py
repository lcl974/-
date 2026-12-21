"""时间窗唯一出口（S1）：发运 16:00 规则、截止口径、硬/软窗。"""
from datetime import datetime, timedelta, timezone
import unittest

from omniroute_algo.entities import Order
from omniroute_algo.timewindow import (carrier_cutoff_days, effective_dispatch,
                                       resolve_deadline, resolve_window)

CST = timezone(timedelta(hours=8))


def order(hour=9, minute=0, smil=datetime(2026, 12, 5, 10, 0, tzinfo=CST), voyage=""):
    return Order(order_code="X", available_time=datetime(2026, 12, 1, hour, minute, tzinfo=CST),
                 smil_leaving_time=smil, vesselvoyage=voyage)


class TimeWindowTest(unittest.TestCase):
    def test_dispatch_before_cutoff_unchanged(self):
        self.assertEqual(effective_dispatch(order(hour=9)).hour, 9)

    def test_dispatch_exactly_1600_unchanged(self):
        self.assertEqual(effective_dispatch(order(hour=16, minute=0)).day, 1)
        self.assertEqual(effective_dispatch(order(hour=16, minute=0)).hour, 16)

    def test_dispatch_after_1600_shifts_12h(self):
        shifted = effective_dispatch(order(hour=17))
        self.assertEqual((shifted.day, shifted.hour), (2, 5))   # 次日凌晨

    def test_deadline_sailing_eod(self):
        deadline = resolve_deadline(order(), "sailing_eod")
        self.assertEqual((deadline.day, deadline.hour, deadline.minute, deadline.second),
                         (5, 23, 59, 59))

    def test_deadline_none_mode(self):
        self.assertIsNone(resolve_deadline(order(), "none"))

    def test_carrier_cutoff_container_vs_roro(self):
        self.assertEqual(carrier_cutoff_days("OOCL-ABC"), 7)
        self.assertEqual(carrier_cutoff_days("滚装-123"), 2)
        container = resolve_deadline(order(voyage="MSC-1"), "carrier_cutoff")
        self.assertEqual((container.month, container.day), (11, 28))   # 12-05 减 7 天

    def test_hard_window_feasible(self):
        window = resolve_window(order())
        self.assertTrue(window.hard)
        self.assertTrue(window.feasible(window.arrival(2)))
        self.assertFalse(window.feasible(window.arrival(10)))

    def test_soft_window_always_feasible(self):
        window = resolve_window(order(), hard=False)
        self.assertFalse(window.hard)
        self.assertTrue(window.feasible(window.arrival(10)))
        self.assertGreater(window.late_hours(window.arrival(10)), 0)


if __name__ == "__main__":
    unittest.main()
