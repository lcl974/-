"""求解引擎装配（S6）：候选时间窗 + 端到端总装。"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import unittest

from omniroute_algo import engine
from omniroute_algo.entities import Order, Route, Segment
from omniroute_algo.policy import resolve_policy

CST = timezone(timedelta(hours=8))


def order(*, available=datetime(2026, 12, 1, 9, 0, tzinfo=CST), smil=datetime(2026, 12, 20, 10, 0, tzinfo=CST),
          mode="R"):
    return Order(order_code="O1", available_time=available, real_mode=mode, src_city="郑州",
                 dest_wh="上海", smil_leaving_time=smil)


def route(rcd, *, mode="R", otd=2.0, cost=100, line="TPL1", src="圃田", dst="上海"):
    return Route(rcd=rcd, trans_mode=mode, segments=(
        Segment(seq=1, line_code=line, src_name=src, dest_name=dst, trans_mode=mode,
                otd_days=otd, cost=Decimal(str(cost))),
    ))


class BuildCandidatesTest(unittest.TestCase):
    def test_dispatch_after_1600_shifts_12h(self):
        late = order(available=datetime(2026, 12, 1, 17, 0, tzinfo=CST))
        c = engine.build_candidates(late, [route("R1")], resolve_policy())[0]
        self.assertEqual(c.window.dispatch, datetime(2026, 12, 2, 5, 0, tzinfo=CST))

    def test_hard_window_marks_on_time_false(self):
        o = order(smil=datetime(2026, 12, 2, 0, 0, tzinfo=CST))       # 2 天时效 → 晚于日末
        c = engine.build_candidates(o, [route("R1", otd=2.0)], resolve_policy())[0]
        self.assertTrue(c.window.hard)
        self.assertFalse(c.on_time)

    def test_soft_window_always_on_time(self):
        o = order(smil=datetime(2026, 12, 2, 0, 0, tzinfo=CST))
        policy = resolve_policy({"enforce_deadline": False})
        c = engine.build_candidates(o, [route("R1", otd=2.0)], policy)[0]
        self.assertFalse(c.window.hard)
        self.assertTrue(c.on_time)
        self.assertGreater(c.window.late_hours(c.arrival), 0)


class SolveTest(unittest.TestCase):
    def test_assigns_best_and_keeps_order(self):
        o1, o2 = order(), Order(order_code="O2")
        o2 = Order(order_code="O2", available_time=datetime(2026, 12, 1, 9, 0, tzinfo=CST),
                   src_city="郑州", dest_wh="上海", smil_leaving_time=datetime(2026, 12, 20, 10, 0, tzinfo=CST))
        plans = engine.solve([(o1, [route("A", cost=100), route("B", cost=200)]),
                              (o2, [route("A", cost=100)])], policy=resolve_policy())
        self.assertEqual([p.order_code for p in plans], ["O1", "O2"])
        self.assertEqual(plans[0].rcd, "A")
        self.assertEqual([a.rcd for a in plans[0].alternatives], ["B"])

    def test_empty_routes_unassigned(self):
        plans = engine.solve([(order(), [])], policy=resolve_policy())
        self.assertFalse(plans[0].assigned)
        self.assertEqual(plans[0].reason_code, "NO_ROUTE")

    def test_deadline_fallback_used(self):
        late = order(available=datetime(2026, 12, 18, 9, 0, tzinfo=CST),
                     smil=datetime(2026, 12, 18, 12, 0, tzinfo=CST))
        plans = engine.solve([(late, [route("W1", mode="W", otd=5.0),
                                      route("R1", mode="R", otd=5.0)])], policy=resolve_policy())
        self.assertTrue(plans[0].assigned)
        self.assertTrue(plans[0].is_fallback)
        self.assertEqual(plans[0].rcd, "R1")
        self.assertEqual(plans[0].reason_code, "DEADLINE_INFEASIBLE")


if __name__ == "__main__":
    unittest.main()
