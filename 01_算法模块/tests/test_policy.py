"""策略三层覆盖（S1）：全局 → 计划 → 请求，后者覆盖前者。"""
from decimal import Decimal
import unittest

from omniroute_algo.entities import MODES
from omniroute_algo.policy import SolvePolicy, resolve_policy


class PolicyTest(unittest.TestCase):
    def test_defaults(self):
        p = SolvePolicy()
        self.assertEqual(p.allowed_modes, MODES)
        self.assertTrue(p.enforce_deadline)
        self.assertIsNone(p.max_cost_per_order)
        self.assertEqual(p.late_rule.rate, Decimal("100"))

    def test_three_layer_override_order(self):
        global_layer = {"allowed_modes": ["R", "W"], "enforce_deadline": True,
                        "late_rate": 80}
        plan_layer = {"enforce_deadline": False}                 # 计划层关掉硬船期
        request_layer = {"late_rate": 150, "deadline_mode": "carrier_cutoff"}
        p = resolve_policy(global_layer, plan_layer, request_layer)
        self.assertEqual(p.allowed_modes, ("R", "W"))
        self.assertFalse(p.enforce_deadline)
        self.assertFalse(p.window_hard)
        self.assertEqual(p.late_rule.rate, Decimal("150"))       # 请求层覆盖全局
        self.assertEqual(p.time_rules.deadline_mode, "carrier_cutoff")

    def test_none_layers_skipped(self):
        p = resolve_policy(None, {"enforce_deadline": False}, None)
        self.assertFalse(p.enforce_deadline)

    def test_max_cost_explicit_none_clears(self):
        p = resolve_policy({"max_cost_per_order": 500}, {"max_cost_per_order": None})
        self.assertIsNone(p.max_cost_per_order)

    def test_late_rule_fields(self):
        p = resolve_policy({"late_type": "flat", "late_rate": 200, "late_cap": 1000})
        self.assertEqual(p.late_rule.penalty_type, "FLAT")
        self.assertEqual(p.late_rule.rate, Decimal("200"))
        self.assertEqual(p.late_rule.cap, Decimal("1000"))

    def test_invalid_mode_raises(self):
        with self.assertRaises(ValueError):
            resolve_policy({"allowed_modes": ["R", "X"]})

    def test_invalid_deadline_mode_raises(self):
        with self.assertRaises(ValueError):
            resolve_policy({"deadline_mode": "nope"})

    def test_objective_defaults(self):
        p = SolvePolicy()
        self.assertEqual(p.objective_mode, "min_total_cost")
        self.assertEqual(p.weights.real_cost, 1.0)
        self.assertEqual(p.objective_priority, ("penalty_cost", "real_cost", "otd_days"))

    def test_objective_three_layer_override(self):
        p = resolve_policy(
            {"objective": "min_real_cost", "weights": {"real_cost": 2}},
            {"objective": "min_weighted", "weights": {"otd": 3}},
            {"objective_priority": ["-otd_days", "total_cost"]},
        )
        self.assertEqual(p.objective_mode, "min_weighted")        # 计划层覆盖全局
        self.assertEqual(p.weights.real_cost, 2.0)
        self.assertEqual(p.weights.otd, 3.0)
        self.assertEqual(p.objective_priority, ("-otd_days", "total_cost"))

    def test_invalid_objective_raises(self):
        with self.assertRaises(ValueError):
            resolve_policy({"objective": "nope"})

    def test_invalid_priority_term_raises(self):
        with self.assertRaises(ValueError):
            resolve_policy({"objective_priority": ["nope"]})


if __name__ == "__main__":
    unittest.main()
