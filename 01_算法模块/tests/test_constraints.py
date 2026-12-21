"""约束抽象与校验（S2）：一份定义、校验与求解共用。"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import unittest

from omniroute_algo import constraints, reasons
from omniroute_algo.entities import Order, Route, Segment
from omniroute_algo.policy import resolve_policy
from omniroute_algo.timewindow import resolve_window

CST = timezone(timedelta(hours=8))
D0 = datetime(2026, 12, 1, 9, 0, tzinfo=CST)


def make_order(available=D0, smil=datetime(2026, 12, 5, 10, 0, tzinfo=CST), voyage=""):
    return Order(order_code="X", available_time=available, src_city="郑州",
                 dest_wh="上海", smil_leaving_time=smil, vesselvoyage=voyage)


ROUTE = Route(rcd="R1", trans_mode="W", segments=(
    Segment(seq=1, src_name="郑州圃田站", dest_name="墟沟北站", trans_mode="W",
            otd_days=2, cost=Decimal("100")),
    Segment(seq=2, src_name="墟沟北站", dest_name="上海", trans_mode="R",
            otd_days=1, cost=Decimal("50")),
))


def cand(order=None, route=ROUTE, hard=True):
    order = order or make_order()
    return constraints.candidate(order, route, resolve_window(order, hard=hard))


class ConstraintTest(unittest.TestCase):
    def test_allowed_modes(self):
        self.assertIsNone(constraints.AllowedModes(("R", "W", "S")).check(cand()))
        hit = constraints.AllowedModes(("R",)).check(cand())
        self.assertEqual(hit.code, reasons.MODE_EXCLUDED)

    def test_max_cost(self):
        self.assertIsNone(constraints.MaxCost(Decimal("200")).check(cand()))
        hit = constraints.MaxCost(Decimal("100")).check(cand())
        self.assertEqual(hit.code, reasons.OVER_COST)

    def test_hard_deadline(self):
        # 发运 12-04 09:00 + 3 天 = 12-07 > 12-05 23:59
        late_order = make_order(available=datetime(2026, 12, 4, 9, 0, tzinfo=CST))
        hit = constraints.HardDeadline().check(cand(late_order))
        self.assertEqual(hit.code, reasons.DEADLINE_MISS)

    def test_soft_window_has_no_hard_deadline_constraint(self):
        cons = constraints.constraints_from_policy(resolve_policy({"enforce_deadline": False}))
        self.assertFalse(any(isinstance(c, constraints.HardDeadline) for c in cons))

    def test_route_block_overlap(self):
        # 运输期 [12-01 09:00, 12-04 09:00]
        inside = constraints.RouteBlock("R1", datetime(2026, 12, 2, 0, 0, tzinfo=CST),
                                        datetime(2026, 12, 3, 0, 0, tzinfo=CST))
        self.assertEqual(inside.check(cand()).code, reasons.LINE_BLOCKED)
        outside = constraints.RouteBlock("R1", datetime(2026, 12, 10, 0, 0, tzinfo=CST))
        self.assertIsNone(outside.check(cand()))
        other_route = constraints.RouteBlock("R9", datetime(2026, 12, 2, 0, 0, tzinfo=CST))
        self.assertIsNone(other_route.check(cand()))

    def test_leg_block_overlap(self):
        # 第 2 段占用 [12-03 09:00, 12-04 09:00]
        key = ROUTE.segments[1].leg_key
        inside = constraints.LegBlock(key, datetime(2026, 12, 3, 12, 0, tzinfo=CST),
                                      datetime(2026, 12, 3, 18, 0, tzinfo=CST))
        self.assertEqual(inside.check(cand()).code, reasons.LINE_BLOCKED)
        outside = constraints.LegBlock(key, datetime(2026, 12, 2, 0, 0, tzinfo=CST),
                                       datetime(2026, 12, 2, 6, 0, tzinfo=CST))
        self.assertIsNone(outside.check(cand()))

    def test_validate_collects_all_and_first_short_circuits(self):
        cons = [constraints.AllowedModes(("R",)),
                constraints.MaxCost(Decimal("10")),
                constraints.HardDeadline()]
        self.assertEqual(len(constraints.validate(cand(), cons)), 2)
        self.assertEqual(constraints.first_violation(cand(), cons).code,
                         reasons.MODE_EXCLUDED)

    def test_constraints_from_policy_blocks(self):
        blocks = [
            {"scope": "ROUTE", "rcd": "R1", "from": "2026-12-02T00:00:00+08:00", "to": None},
            {"scope": "LEG", "leg_key": "R|墟沟北站|上海",
             "from": "2026-12-02T00:00:00+08:00", "to": "2026-12-03T00:00:00+08:00"},
        ]
        cons = constraints.constraints_from_policy(resolve_policy(), blocks)
        kinds = [c.kind for c in cons]
        self.assertIn("route_block", kinds)
        self.assertIn("leg_block", kinds)
        self.assertIn("deadline", kinds)


if __name__ == "__main__":
    unittest.main()
