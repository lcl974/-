"""公路兜底与备选（S5）。

- 无解（方式不匹配 / 运力不足 / 时效赶不上）→ 最快公路兜底 + 风险告警，原因如实记录；
- 原因分流：`CAPACITY_INFEASIBLE` vs `DEADLINE_INFEASIBLE`；
- 每单最多 2 个**可行**备选（成本 + 预计到达），不动态算资源占用。
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import unittest

from omniroute_algo import capacity, fallback, reasons
from omniroute_algo.constraints import candidate
from omniroute_algo.entities import Order, Route, Segment
from omniroute_algo.policy import resolve_policy
from omniroute_algo.timewindow import resolve_window

CST = timezone(timedelta(hours=8))
D0 = datetime(2026, 12, 1, 9, 0, tzinfo=CST)
FAR = datetime(2026, 12, 20, 10, 0, tzinfo=CST)


def order(code="O1", *, available=D0, smil=FAR, mode="R"):
    return Order(order_code=code, available_time=available, src_city="郑州", dest_wh="上海",
                 smil_leaving_time=smil, real_mode=mode)


def seg(line_code="", *, src="圃田", dst="上海", mode="W", otd=1.0, cost=100, city=""):
    return Segment(seq=1, line_code=line_code, src_name=src, dest_name=dst, src_city=city,
                   trans_mode=mode, otd_days=otd, cost=Decimal(str(cost)))


def route(rcd, segments):
    return Route(rcd=rcd, trans_mode=segments[0].trans_mode, segments=tuple(segments))


def cand(o, r):
    return candidate(o, r, resolve_window(o))


W_ROUTE = lambda rcd, cost, otd: route(rcd, [seg("TPL1", mode="W", cost=cost, otd=otd)])
R_ROUTE = lambda rcd, cost, otd: route(rcd, [seg(mode="R", cost=cost, otd=otd, city="郑州")])


class PickersTest(unittest.TestCase):
    def test_road_fallback_picks_fastest_road(self):
        o = order()
        group = [cand(o, W_ROUTE("W1", 50, 5)), cand(o, R_ROUTE("R2", 300, 1)),
                 cand(o, R_ROUTE("R1", 200, 3))]
        self.assertEqual(fallback.road_fallback(group).route.rcd, "R2")

    def test_road_fallback_none_without_road(self):
        group = [cand(order(), W_ROUTE("W1", 50, 5))]
        self.assertIsNone(fallback.road_fallback(group))

    def test_alternatives_excludes_chosen_and_caps_two(self):
        o = order()
        group = [cand(o, W_ROUTE("A", 100, 1)), cand(o, W_ROUTE("B", 200, 2)),
                 cand(o, W_ROUTE("C", 300, 3)), cand(o, W_ROUTE("D", 400, 4))]
        policy = resolve_policy()
        from omniroute_algo.objective import CostFunction, Objective
        alts = fallback.alternatives_for(group, group[0], objective=Objective(mode="min_real_cost"),
                                        cost_fn=CostFunction.from_policy(policy), limit=2)
        self.assertEqual([a.rcd for a in alts], ["B", "C"])
        self.assertEqual(alts[0].real_cost, Decimal("200"))
        self.assertIsNotNone(alts[0].eta)


class PlanFallbackTest(unittest.TestCase):
    def test_mode_override_fallback(self):
        policy = resolve_policy({"allowed_modes": ["W"]})       # 只要铁路，但只有公路候选
        groups = [[cand(order(mode="W"), R_ROUTE("R1", 100, 1))]]
        plans = fallback.plan(groups, policy=policy)
        plan = plans[0]
        self.assertTrue(plan.is_fallback)
        self.assertEqual(plan.rcd, "R1")
        self.assertEqual(plan.reason_code, reasons.MODE_EXCLUDED)
        self.assertIn(fallback.RISK_MODE_OVERRIDE, {w.code for w in plan.warnings})

    def test_capacity_avoids_blocked_and_picks_alternative(self):
        caps = {capacity.line_key("W1", "TPL1"): capacity.ResourceCapacity(
            key=capacity.line_key("W1", "TPL1"), limit=0)}
        ledger = capacity.CapacityLedger(capacities=caps)
        groups = [[cand(order(), W_ROUTE("W1", 100, 1)), cand(order(), R_ROUTE("R1", 300, 2))]]
        policy = resolve_policy()
        plans = fallback.plan(groups, policy=policy, ledger=ledger)
        plan = plans[0]
        # W1 可行但运力为 0，R1 可行且能装 → 正常选 R1（不是兜底）
        self.assertFalse(plan.is_fallback)
        self.assertEqual(plan.rcd, "R1")

    def test_capacity_infeasible_when_all_feasible_blocked(self):
        caps = {capacity.line_key("W1", "TPL1"): capacity.ResourceCapacity(
            key=capacity.line_key("W1", "TPL1"), limit=0)}
        ledger = capacity.CapacityLedger(capacities=caps)
        # W1 硬约束可行但运力 0；R1 时效赶不上（不可行），但兜底无视时效改走公路。
        groups = [[cand(order(), W_ROUTE("W1", 100, 1)), cand(order(), R_ROUTE("R1", 300, 100))]]
        plans = fallback.plan(groups, policy=resolve_policy(), ledger=ledger)
        plan = plans[0]
        self.assertEqual(plan.reason_code, reasons.CAPACITY_INFEASIBLE)
        self.assertIn(fallback.RISK_CAPACITY, {w.code for w in plan.warnings})
        self.assertTrue(plan.assigned)                          # 必须运走
        self.assertEqual(plan.rcd, "R1")

    def test_deadline_infeasible_reason(self):
        late = order(available=datetime(2026, 12, 18, 9, 0, tzinfo=CST),
                     smil=datetime(2026, 12, 18, 12, 0, tzinfo=CST))
        groups = [[cand(late, W_ROUTE("W1", 100, 5)), cand(late, R_ROUTE("R1", 300, 5))]]
        plans = fallback.plan(groups, policy=resolve_policy())
        plan = plans[0]
        self.assertEqual(plan.reason_code, reasons.DEADLINE_INFEASIBLE)
        self.assertIn(fallback.RISK_DEADLINE, {w.code for w in plan.warnings})
        self.assertTrue(plan.assigned)

    def test_no_road_candidate_left_unassigned(self):
        groups = [[cand(order(), W_ROUTE("W1", 100, 1))]]
        policy = resolve_policy({"allowed_modes": ["W"], "max_cost_per_order": 10})
        plans = fallback.plan(groups, policy=policy)
        plan = plans[0]
        self.assertIsNone(plan.candidate)
        self.assertFalse(plan.assigned)
        self.assertIn(fallback.RISK_FALLBACK, {w.code for w in plan.warnings})

    def test_assigned_order_gets_alternatives(self):
        o = order()
        groups = [[cand(o, W_ROUTE("A", 100, 1)), cand(o, W_ROUTE("B", 200, 2))]]
        plans = fallback.plan(groups, policy=resolve_policy())
        plan = plans[0]
        self.assertFalse(plan.is_fallback)
        self.assertEqual(plan.rcd, "A")
        self.assertEqual([a.rcd for a in plan.alternatives], ["B"])

    def test_fallback_commits_ledger_for_overflow_report(self):
        caps = {capacity.line_key("W1", "TPL1"): capacity.ResourceCapacity(
            key=capacity.line_key("W1", "TPL1"), limit=0)}
        ledger = capacity.CapacityLedger(capacities=caps)
        groups = [[cand(order(), W_ROUTE("W1", 100, 1)), cand(order(), R_ROUTE("R1", 300, 100))]]
        fallback.plan(groups, policy=resolve_policy(), ledger=ledger)
        # 兜底公路占用了 city-road 日桶
        self.assertTrue(any(key.startswith("city-road:") for key, _ in ledger.used))


if __name__ == "__main__":
    unittest.main()
