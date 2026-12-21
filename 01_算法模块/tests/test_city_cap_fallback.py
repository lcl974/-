"""城市运力回退链守护测试（2026-12-04 顺延打通 mode-less 城市行时加）。

背景：OMNI 点表 CITY 行 UNIT 为空、CAPACITY 直填台/天（不分方式的城市日出运总量）。
remote_solver 换成 trans_mode='' 的行后，内核 _city_cap_of 必须有 (city,) 兜底级才接得住。
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from solverbox.solvers import _city_cap_of                      # noqa: E402
from solverbox.service.runner import _caps_from_node_rows       # noqa: E402


class CityCapFallbackTest(unittest.TestCase):
    def test_mode_specific_wins_over_city_total(self):
        caps = {("郑州市", "R", "", ""): 600.0, ("郑州市", "", "", ""): 400.0}
        self.assertEqual(_city_cap_of(caps, "郑州市", "R"), 600.0)

    def test_city_total_catches_when_no_mode_row(self):
        caps = {("郑州市", "", "", ""): 400.0}
        self.assertEqual(_city_cap_of(caps, "郑州市", "R"), 400.0)
        self.assertEqual(_city_cap_of(caps, "郑州市", "W"), 400.0)

    def test_old_two_tuple_still_works(self):
        caps = {("郑州市", "R"): 300.0}
        self.assertEqual(_city_cap_of(caps, "郑州市", "R"), 300.0)

    def test_unconfigured_is_none(self):
        self.assertIsNone(_city_cap_of({("南京市", "R", "", ""): 400.0}, "郑州市", "R"))
        self.assertIsNone(_city_cap_of(None, "郑州市", "R"))

    def test_caps_from_node_rows_modeless(self):
        rows = [
            {"src_city": "郑州市", "trans_mode": "", "date": "", "dest_wh": "", "capacity_units": 600},
            {"src_city": "南京市", "trans_mode": "R", "capacity_units": 400},
            {"src_city": "", "trans_mode": "R", "capacity_units": 99},      # 缺城市 → 跳过
            {"src_city": "滁州市", "trans_mode": "R", "capacity_units": 0},  # 额度 0 → 跳过
        ]
        caps = _caps_from_node_rows(rows)
        self.assertEqual(caps[("郑州市", "", "", "")], 600.0)
        self.assertEqual(caps[("南京市", "R", "", "")], 400.0)
        self.assertEqual(len(caps), 2)


if __name__ == "__main__":
    unittest.main()
