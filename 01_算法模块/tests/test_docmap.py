"""docmap 组装层单测（2026-12-17 共享库三表结构升级：JSON 列拉平 + 分段表）。

契约：rebuild_* 产出的 dict 与旧 payload/snapshot JSON **同形状**——
下游（引擎 body、需求分组、页面快照）一行不改。纯函数、不连库。
"""
import os
import sys
import unittest
from datetime import datetime
from decimal import Decimal

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for path in (os.path.join(ROOT, "team", "backend", "src"), os.path.join(ROOT, "src")):
    if path not in sys.path:
        sys.path.insert(0, path)

try:
    from omniroute import docmap
    _HAS_BACKEND = True
except ImportError:                                       # pragma: no cover
    _HAS_BACKEND = False


@unittest.skipUnless(_HAS_BACKEND, "需要 backend 源码在路径上")
class RebuildDocTest(unittest.TestCase):
    def test_time_iso_and_decimal_float(self):
        doc = docmap.rebuild_doc({
            "order_code": "M1", "available_time": datetime(2026, 6, 30, 20, 10, 35),
            "cost": Decimal("606.84"), "smil_leaving_time": None})
        self.assertEqual(doc["available_time"], "2026-06-30T20:10:35", "时间转 ISO 串（旧 JSON 口径）")
        self.assertEqual(doc["cost"], 606.84, "Decimal → float")
        self.assertNotIn("smil_leaving_time", doc, "None 不造键（如实缺失，消费端 .get 容错）")

    def test_order_field_map_uses_legacy_keys(self):
        """列→键映射必须是旧 JSON 命名：order_src_wh_name / vesselvoyage / requestentrytime。"""
        keys = [key for _col, key in docmap.ORDER_FIELD_MAP]
        for legacy in ("order_src_wh_name", "order_dest_wh_name", "vesselvoyage",
                       "requestentrytime", "requestporttime", "order_real_mode"):
            self.assertIn(legacy, keys, f"旧 JSON 键 {legacy} 缺失——下游会读空")


@unittest.skipUnless(_HAS_BACKEND, "需要 backend 源码在路径上")
class RebuildRouteTest(unittest.TestCase):
    ROUTE_ROW = {
        "rcd": "R1", "rc": "RC1", "src_city": "郑州市", "dest_city": "连云港市",
        "trans_mode": "W", "cost": Decimal("1165.88"), "otd": 3, "kilo": 500.5,
        "source": "JY_ROUTE_INFO", "split_number": 2, "route_type": "direct",
        "cost_source": "NATIVE", "_price_matched": 2, "_price_total": 2,
        "_price_info": 2, "_price_inherited": 0, "_price_coarsest": "tpl",
        "_price_whole": None, "_lvl_tpl": 2, "_lvl_wh": None,
    }
    SEG_ROWS = [
        {"rcd": "R1", "segment_seq": 2, "line_code": "R1:TPL2", "tpl_code": "TPL2",
         "src_name": "B站", "dest_name": "C码头", "src_city": "徐州市", "dest_city": "连云港市",
         "trans_mode": "R", "cost": Decimal("42.08"), "otd": 1, "kilo": 20.1,
         "native": 1, "cost_dynamic": None, "otd_dynamic": None,
         "price_level": "tpl", "price_basis": "B站→C码头"},
        {"rcd": "R1", "segment_seq": 1, "line_code": "R1:TPL1", "tpl_code": "TPL1",
         "src_name": "A库", "dest_name": "B站", "src_city": "郑州市", "dest_city": "徐州市",
         "trans_mode": "W", "cost": Decimal("100.00"), "otd": 2, "kilo": 480.4,
         "native": 0, "cost_dynamic": None, "otd_dynamic": None,
         "price_level": None, "price_basis": None},
    ]

    def test_shape_matches_legacy_payload(self):
        doc = docmap.rebuild_route(dict(self.ROUTE_ROW), [dict(r) for r in self.SEG_ROWS])
        self.assertEqual(doc["cost"], "1165.88", "路由 cost 是 money 字符串（旧 JSON 口径）")
        self.assertEqual(doc["otd"], 3.0)
        self.assertEqual([s["segment_seq"] for s in doc["segments"]], [1, 2], "分段按序号排")
        seg1 = doc["segments"][0]
        self.assertEqual(seg1["cost"], "100.00")
        self.assertIs(seg1["native"], False)
        self.assertNotIn("rcd", seg1, "联键 rcd 不进段 dict（旧 payload 段里没有它）")
        self.assertEqual(doc["price"]["total_segments"], 2)
        self.assertEqual(doc["price"]["levels"], {"tpl": 2}, "_lvl_* 列还原 levels 计数")
        self.assertNotIn("whole_route", doc["price"], "整条一口价缺省不造键")

    def test_segments_sorted_and_defaults(self):
        doc = docmap.rebuild_route({"rcd": "R2"}, [])
        self.assertEqual(doc["segments"], [])
        self.assertEqual(doc["otd"], 0.0, "缺列回 0（消费端按数值用）")
        self.assertEqual(doc["price"]["coarsest"], None)


if __name__ == "__main__":
    unittest.main()
