"""警告单罚金标注（2026-12-17 主人问「惩罚标在哪、罚多少钱」）。

两个契约：
1. 超运力强制排（capacity_overflow=True）按「超运力 元/台」逐单计罚，并入该单
   penalty_cost，另存 overflow_penalty_cost 分解留痕；罚率空/0 = 不罚（默认）。
2. 决策行不带 quantity 时按 **1 台**计——项目口径「每条订单按 1 台商品车计」，
   旧版缺省当 0，罚金恒为零（配了罚率也罚不到钱）。

纯函数、不连库。需要 backend 源码在路径上。
"""
import os
import sys
import unittest
from decimal import Decimal

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for path in (os.path.join(ROOT, "team", "backend", "src"), os.path.join(ROOT, "src")):
    if path not in sys.path:
        sys.path.insert(0, path)

try:
    from omniroute.penalty import annotate_overflow_penalty, annotate_fallback_penalty
    _HAS_BACKEND = True
except ImportError:                                       # pragma: no cover
    _HAS_BACKEND = False


def _forced(code="F1", **kw):
    d = {"order_code": code, "status": "ASSIGNED", "is_forced": True,
         "capacity_overflow": True, "penalty_cost": "0.00"}
    d.update(kw)
    return d


@unittest.skipUnless(_HAS_BACKEND, "需要 backend 源码在路径上（PYTHONPATH 含 team/backend/src）")
class OverflowPenaltyTest(unittest.TestCase):
    def test_rate_zero_no_penalty(self):
        ds = [_forced()]
        annotate_overflow_penalty(ds, None)
        annotate_overflow_penalty(ds, Decimal(0))
        self.assertEqual(ds[0].get("overflow_penalty_cost"), None,
                         "罚率空/0 = 不罚（12-16 主人定默认），不留分解键")

    def test_penalty_units_default_one(self):
        """决策行不带 quantity 时按 1 台——旧版当 0，罚率 50 也罚出 ¥0。"""
        ds = [_forced(), _forced("F2", quantity=3)]
        annotate_overflow_penalty(ds, Decimal("50"))
        self.assertEqual(ds[0]["overflow_penalty_cost"], "50.00",
                         "缺 quantity 按项目口径 1 台计罚")
        self.assertEqual(ds[0]["penalty_cost"], "50.00")
        self.assertEqual(ds[1]["overflow_penalty_cost"], "150.00",
                         "带了 quantity 的按台数计罚")
        self.assertEqual(ds[1]["penalty_cost"], "150.00")

    def test_merges_into_existing_penalty(self):
        ds = [_forced(penalty_cost="12.50")]
        annotate_overflow_penalty(ds, Decimal("50"))
        self.assertEqual(ds[0]["penalty_cost"], "62.50", "并入已有罚（如晚到罚），不覆盖")


@unittest.skipUnless(_HAS_BACKEND, "需要 backend 源码在路径上（PYTHONPATH 含 team/backend/src）")
class FallbackPenaltyTest(unittest.TestCase):
    def test_units_default_one(self):
        ds = [{"order_code": "B1", "status": "ASSIGNED", "is_fallback": True,
               "penalty_cost": "0.00"}]
        annotate_fallback_penalty(ds, Decimal("30"))
        self.assertEqual(ds[0]["fallback_penalty_cost"], "30.00", "兜底罚同样缺台数按 1 台")

    def test_skips_non_fallback(self):
        ds = [{"order_code": "N1", "status": "ASSIGNED", "penalty_cost": "0.00"}]
        annotate_fallback_penalty(ds, Decimal("30"))
        self.assertNotIn("fallback_penalty_cost", ds[0])


if __name__ == "__main__":
    unittest.main()
