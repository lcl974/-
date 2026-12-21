"""契约层规则翻译单测——「对齐 V2」批 2026-12-05。

覆盖三块：
· translate_constraints 数组形状（V2 rules 同形）：四类规则各一 + 方式名双写法 + dict 旧形状兼容
· _rule_from_dict 校验拒绝：坏类型 / 占比越界 / 方向错 / 小时越界 / 必开必关双空（400 口径，不静默）
· resolve_rail_options：整列 bool / 铁路优先百分数→0~1 小数 / enabled=false→None / 非法形状拒绝
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from solverbox.service.contracts import ContractError, resolve_rail_options, translate_constraints  # noqa: E402


class RulesArrayTest(unittest.TestCase):
    def test_v2_rules_array_four_types(self):
        """V2 测算页 rules 数组 → 内核四原语，逐条形状一致。"""
        out = translate_constraints([
            {"type": "mode_share", "mode": "rail", "op": ">=", "value": 0.3},
            {"type": "coverage_otd", "window_hours": 48, "op": ">=", "value": 0.95},
            {"type": "forbid_modes", "modes": ["road"]},
            {"type": "must_open_close", "must_open": ["芦潮港站"], "must_close": []},
        ])
        self.assertEqual(out, [
            {"type": "mode_share", "mode": "W", "op": ">=", "value": 0.3},
            {"type": "coverage_otd", "window_hours": 48.0, "op": ">=", "value": 0.95},
            {"type": "forbid_modes", "modes": ["R"]},
            {"type": "must_open_close", "must_open": ["芦潮港站"], "must_close": []},
        ])

    def test_mode_word_and_letter(self):
        """方式名 road/rail/water 与 R/W/S 两套写法都收。"""
        out = translate_constraints([
            {"type": "mode_share", "mode": "water", "op": "<=", "value": 0.5},
            {"type": "mode_share", "mode": "S", "op": "<=", "value": 0.5},
            {"type": "forbid_modes", "modes": ["W"]},
        ])
        self.assertEqual(out[0]["mode"], "S")
        self.assertEqual(out[1]["mode"], "S")
        self.assertEqual(out[2]["modes"], ["W"])

    def test_legacy_dict_shape_still_works(self):
        """旧 dict 三键形状（mode_share_min 等）保持兼容，不破坏既有调用方。
        旧形状口径：方式名 road/rail/water，占比直接是 0~1 小数。"""
        out = translate_constraints({"mode_share_min": {"rail": 0.3},
                                     "forbidden_modes": ["road"]})
        kinds = sorted(c["type"] for c in out)
        self.assertEqual(kinds, ["forbid_modes", "mode_share"])
        ms = next(c for c in out if c["type"] == "mode_share")
        self.assertEqual(ms["value"], 0.3)
        self.assertEqual(ms["mode"], "W")

    def test_empty_and_none(self):
        self.assertEqual(translate_constraints(None), [])
        self.assertEqual(translate_constraints([]), [])


class RulesValidationTest(unittest.TestCase):
    def test_unknown_type_rejected(self):
        with self.assertRaises(ContractError):
            translate_constraints([{"type": "max_profit_only", "value": 1}])

    def test_share_out_of_range_rejected(self):
        for bad in (-0.1, 1.5, "0.3"):
            with self.assertRaises(ContractError):
                translate_constraints([{"type": "mode_share", "mode": "rail", "op": ">=", "value": bad}])

    def test_bad_op_rejected(self):
        with self.assertRaises(ContractError):
            translate_constraints([{"type": "mode_share", "mode": "rail", "op": "==", "value": 0.3}])

    def test_hours_out_of_range_rejected(self):
        with self.assertRaises(ContractError):
            translate_constraints([{"type": "coverage_otd", "window_hours": 0, "op": ">=", "value": 0.9}])
        with self.assertRaises(ContractError):
            translate_constraints([{"type": "coverage_otd", "window_hours": 800, "op": ">=", "value": 0.9}])

    def test_must_open_close_both_empty_rejected(self):
        with self.assertRaises(ContractError):
            translate_constraints([{"type": "must_open_close", "must_open": [], "must_close": []}])

    def test_unknown_mode_rejected(self):
        with self.assertRaises(ContractError):
            translate_constraints([{"type": "mode_share", "mode": "air", "op": ">=", "value": 0.3}])


class RailOptionsTest(unittest.TestCase):
    def test_whole_train_bool(self):
        whole, rp, units = resolve_rail_options({"rail_whole_train": True})
        self.assertTrue(whole)
        self.assertIsNone(rp)
        self.assertIsNone(units)          # 不填=内核默认 290

    def test_priority_percent_to_fraction(self):
        """min_share 30（百分数）→ 内核 0.3（小数）；enabled 才生效。"""
        whole, rp, _ = resolve_rail_options({"rail_priority": {"enabled": True, "min_share": 30}})
        self.assertEqual(rp, {"min_share": 0.3})

    def test_priority_no_floor(self):
        """enabled=true、min_share=null → 软优先无下限（min_share=0）。"""
        _, rp, _ = resolve_rail_options({"rail_priority": {"enabled": True, "min_share": None}})
        self.assertEqual(rp, {"min_share": 0})

    def test_priority_disabled_is_none(self):
        whole, rp, _ = resolve_rail_options({"rail_priority": {"enabled": False, "min_share": 50}})
        self.assertIsNone(rp)

    def test_train_units_pass_through(self):
        """整列开启 + 每列台数 100 → units=100（主人 12-05 要求可填数值）。"""
        whole, _, units = resolve_rail_options({"rail_whole_train": True, "rail_train_units": 100})
        self.assertTrue(whole)
        self.assertEqual(units, 100)

    def test_train_units_requires_whole_train(self):
        """没开整列却填每列台数 → 400，不静默忽略。"""
        with self.assertRaises(ContractError):
            resolve_rail_options({"rail_train_units": 100})

    def test_train_units_out_of_range(self):
        with self.assertRaises(ContractError):
            resolve_rail_options({"rail_whole_train": True, "rail_train_units": 0})
        with self.assertRaises(ContractError):
            resolve_rail_options({"rail_whole_train": True, "rail_train_units": 5000})

    def test_no_options(self):
        whole, rp, units = resolve_rail_options(None)
        self.assertFalse(whole)
        self.assertIsNone(rp)
        self.assertIsNone(units)

    def test_bad_share_rejected(self):
        with self.assertRaises(ContractError):
            resolve_rail_options({"rail_priority": {"enabled": True, "min_share": 150}})
        with self.assertRaises(ContractError):
            resolve_rail_options({"rail_priority": "on"})


if __name__ == "__main__":
    unittest.main()
