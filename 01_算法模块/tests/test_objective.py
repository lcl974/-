"""目标函数与成本函数（S3）。

要点：
- 硬船期在约束层淘汰，本模块只管**可行候选之间**排序；
- 软窗超期按惩罚进目标，因此默认 `min_total_cost` 会避开"便宜但严重晚到"；
- `min_real_cost` 忽略惩罚；`min_otd` 只看时效；`min_weighted` 加权；`lexicographic` 逐项；
- 缺价（`cost_missing`）候选永远排最后；同分按 `rcd` 保证确定性。
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import unittest

from omniroute_algo import constraints, objective
from omniroute_algo.entities import Order, Route, Segment
from omniroute_algo.models import Weights
from omniroute_algo.policy import resolve_policy
from omniroute_algo.timewindow import resolve_window

CST = timezone(timedelta(hours=8))
AVAILABLE = datetime(2026, 12, 4, 9, 0, tzinfo=CST)          # 16:00 前，不顺延
DEADLINE = datetime(2026, 12, 5, 10, 0, tzinfo=CST)          # 截止 12-05 23:59:59


def route(rcd: str, cost, otd: float, *, missing: bool = False, mode: str = "W") -> Route:
    return Route(rcd=rcd, trans_mode=mode, cost_missing=missing, segments=(
        Segment(seq=1, src_name="起", dest_name="终", trans_mode=mode,
                otd_days=otd, cost=Decimal(str(cost))),))


def make_order() -> Order:
    return Order(order_code="X", available_time=AVAILABLE, src_city="郑州",
                 dest_wh="上海", smil_leaving_time=DEADLINE)


def soft_candidates():
    order = make_order()
    window = resolve_window(order, hard=False)
    routes = (
        route("CHEAP", 100, 5),      # 便宜但严重晚到（约 81 小时）
        route("FAST", 300, 1),       # 贵但按时
        route("MISS", 0, 1, missing=True),
    )
    return [constraints.candidate(order, r, window) for r in routes]


SOFT_FN = objective.CostFunction.from_policy(resolve_policy({"enforce_deadline": False}))


class ScoreTest(unittest.TestCase):
    def test_penalty_only_when_late(self):
        order = make_order()
        window = resolve_window(order, hard=False)
        on_time = SOFT_FN.evaluate(constraints.candidate(order, route("ON", 300, 1), window))
        late = SOFT_FN.evaluate(constraints.candidate(order, route("LATE", 100, 9), window))
        self.assertEqual(on_time.penalty_cost, Decimal("0"))
        self.assertGreater(late.penalty_cost, Decimal("0"))
        self.assertEqual(on_time.total_cost, Decimal("300"))
        self.assertTrue(late.total_cost > late.real_cost)

    def test_term_lookup(self):
        order = make_order()
        window = resolve_window(order, hard=False)
        score = SOFT_FN.evaluate(constraints.candidate(order, route("LATE", 100, 9), window))
        self.assertEqual(score.term("total_cost"), float(score.total_cost))
        self.assertEqual(score.term("late_hours"), score.late_hours)
        with self.assertRaises(ValueError):
            score.term("no_such_term")


class ObjectiveModeTest(unittest.TestCase):
    def test_min_real_cost_ignores_penalty(self):
        ranked = objective.rank(soft_candidates(),
                                objective.Objective(mode="min_real_cost"), SOFT_FN)
        self.assertEqual(ranked[0].route.rcd, "CHEAP")

    def test_min_total_cost_avoids_late_penalty(self):
        ranked = objective.rank(soft_candidates(),
                                objective.Objective(mode="min_total_cost"), SOFT_FN)
        self.assertEqual(ranked[0].route.rcd, "FAST")

    def test_min_otd_prefers_fastest(self):
        ranked = objective.rank(soft_candidates(),
                                objective.Objective(mode="min_otd"), SOFT_FN)
        self.assertEqual(ranked[0].route.rcd, "FAST")

    def test_min_weighted_otd_only(self):
        obj = objective.Objective(mode="min_weighted",
                                  weights=Weights(real_cost=0, penalty=0, otd=1))
        ranked = objective.rank(soft_candidates(), obj, SOFT_FN)
        self.assertEqual(ranked[0].route.rcd, "FAST")

    def test_lexicographic_priority_order(self):
        cheap_first = objective.Objective(mode="lexicographic", priority=("real_cost",))
        fast_first = objective.Objective(mode="lexicographic", priority=("otd_days",))
        expensive_first = objective.Objective(mode="lexicographic", priority=("-real_cost",))
        self.assertEqual(objective.best(soft_candidates(), cheap_first, SOFT_FN).route.rcd, "CHEAP")
        self.assertEqual(objective.best(soft_candidates(), fast_first, SOFT_FN).route.rcd, "FAST")
        # 前缀 `-` 表示该项越大越优
        self.assertEqual(objective.best(soft_candidates(), expensive_first, SOFT_FN).route.rcd, "FAST")

    def test_missing_cost_ranks_last_in_every_mode(self):
        for mode in ("min_real_cost", "min_total_cost", "min_otd", "min_weighted"):
            ranked = objective.rank(soft_candidates(), objective.Objective(mode=mode), SOFT_FN)
            self.assertEqual(ranked[-1].route.rcd, "MISS", mode)

    def test_tie_break_is_deterministic_by_rcd(self):
        order = make_order()
        window = resolve_window(order, hard=False)
        a = constraints.candidate(order, route("R2", 100, 2), window)
        b = constraints.candidate(order, route("R1", 100, 2), window)
        ranked = objective.rank([a, b], objective.Objective(mode="min_real_cost"), SOFT_FN)
        self.assertEqual([c.route.rcd for c in ranked], ["R1", "R2"])

    def test_best_returns_none_when_empty(self):
        self.assertIsNone(objective.best([], objective.Objective(), SOFT_FN))

    def test_invalid_mode_raises(self):
        with self.assertRaises(ValueError):
            objective.Objective(mode="nope")

    def test_invalid_priority_term_raises(self):
        with self.assertRaises(ValueError):
            objective.Objective(mode="lexicographic", priority=("no_such_term",))

    def test_from_policy(self):
        policy = resolve_policy({"enforce_deadline": False, "objective": "min_otd"})
        obj = objective.Objective.from_policy(policy)
        self.assertEqual(obj.mode, "min_otd")
        self.assertEqual(objective.CostFunction.from_policy(policy).late_rule,
                         policy.late_rule)


if __name__ == "__main__":
    unittest.main()
