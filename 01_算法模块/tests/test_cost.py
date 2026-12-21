"""软时间窗惩罚与成本拆分（P-b / P-c）—— 纯函数单测，不连库。

- 默认 100 元/小时（LINEAR，晚到）；
- CAP / STEP / 公式白名单；
- 规则匹配按「具体度 → 优先级 → ID」；
- 决策标注把真实成本与惩罚成本分列。
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import unittest

from omniroute_algo import cost
from omniroute_algo.models import PenaltyRule

CST = timezone(timedelta(hours=8))
T0 = datetime(2026, 12, 1, 8, 0, tzinfo=CST)


def late(hours: float) -> str:
    return (T0 + timedelta(hours=hours)).isoformat()


class PenaltyCostTest(unittest.TestCase):
    def test_default_rate_is_100_per_hour(self):
        hit = cost.evaluate(late(5), T0.isoformat(), cost.DEFAULT_LATE_RULE)
        self.assertIsNotNone(hit)
        self.assertEqual(hit.hours, 5.0)
        self.assertEqual(hit.amount, Decimal("500.00"))

    def test_no_penalty_when_on_time(self):
        self.assertIsNone(cost.evaluate(T0.isoformat(), T0.isoformat(), cost.DEFAULT_LATE_RULE))
        self.assertIsNone(cost.evaluate(T0.isoformat(), late(5), cost.DEFAULT_LATE_RULE))

    def test_cap(self):
        rule = PenaltyRule(rate=Decimal("100"), cap=Decimal("250"))
        self.assertEqual(cost.penalty_amount(5, rule), Decimal("250.00"))

    def test_step(self):
        rule = PenaltyRule(penalty_type="STEP", steps=(
            (0, 24, Decimal("50")), (24, None, Decimal("200"))))
        self.assertEqual(cost.penalty_amount(10, rule), Decimal("50.00"))
        self.assertEqual(cost.penalty_amount(30, rule), Decimal("200.00"))

    def test_formula_whitelist_falls_back_to_linear(self):
        rule = PenaltyRule(penalty_type="FORMULA", formula_code="NOT_REGISTERED",
                           rate=Decimal("100"))
        self.assertEqual(cost.penalty_amount(2, rule), Decimal("200.00"))

    def test_match_rule_specificity_wins(self):
        rules = [
            PenaltyRule(rule_id=1, priority=9),                       # 通配、高优先级
            PenaltyRule(rule_id=2, rcd="RCD-1", category="SMPV"),     # 更具体
        ]
        self.assertEqual(cost.match_rule(rules, rcd="RCD-1", category="SMPV").rule_id, 2)
        self.assertEqual(cost.match_rule([], rcd="X").rate, Decimal("100"))

    def test_match_rule_plan_layer_overrides_global(self):
        """计划级规则覆盖全局：即便全局更具体，计划层命中就优先。"""
        rules = [
            PenaltyRule(rule_id=1, category="SMPV", rcd="RCD-1",
                        rate=Decimal("100"), layer="global"),
            PenaltyRule(rule_id=2, rate=Decimal("200"), layer="plan"),
        ]
        hit = cost.match_rule(rules, rcd="RCD-1", category="SMPV")
        self.assertEqual(hit.rule_id, 2)
        self.assertEqual(hit.rate, Decimal("200"))

    def test_match_rule_default_layer_loses_to_any_rule(self):
        """策略默认值（layer=default）只在没有任何库表规则命中时生效。"""
        rules = [
            PenaltyRule(rule_id=1, rate=Decimal("100"), layer="global"),
            PenaltyRule(rule_id=2, rate=Decimal("150"), layer="default"),
        ]
        self.assertEqual(cost.match_rule(rules, rcd="RCD-1").rule_id, 1)
        self.assertEqual(cost.match_rule(
            [PenaltyRule(rule_id=2, rate=Decimal("150"), layer="default")], rcd="RCD-1").rate,
            Decimal("150"))

    def test_annotate_splits_real_and_penalty(self):
        decisions = [{
            "status": "ASSIGNED", "route_cost": "1000.00", "selected_rcd": "RCD-1",
            "route_trans_mode": "W", "smil_leaving_time": T0.isoformat(),
            "planned_dest_in_time": late(5),
            "order_src_wh_name": "SMPV郑州", "order_dest_wh_name": "SMPV上海",
        }]
        cost.annotate_decisions(decisions, rules=[], category_of=lambda d: "SMPV")
        self.assertEqual(decisions[0]["real_cost"], "1000.00")
        self.assertEqual(decisions[0]["penalty_cost"], "500.00")
        self.assertEqual(decisions[0]["penalty_hours"], 5.0)

    def test_annotate_unassigned_has_no_penalty(self):
        decisions = [{"status": "UNASSIGNED", "route_cost": None,
                      "planned_dest_in_time": late(5),
                      "smil_leaving_time": T0.isoformat()}]
        cost.annotate_decisions(decisions, rules=[])
        self.assertEqual(decisions[0]["real_cost"], "0.00")
        self.assertEqual(decisions[0]["penalty_cost"], "0.00")
        self.assertNotIn("penalty_hours", decisions[0])


if __name__ == "__main__":
    unittest.main()
