"""求解前异常数据闸（capacity_gate.py）单测——第 3 块 2026-12-04，任务书 §E 六用例全覆。

口径（主人 2026-12-04 22:39–22:46 定稿，勿擅改）：
OUTBOUND=发运 / INBOUND=收车 / STORAGE=库容 三类不许串用；芦潮港两行=两档累加；
城市上限只管公路；站台城市空只提示不隔离；数值输入不参与校验；不许隐性兜底。
"""
import os
import sys
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from solverbox.capacity_gate import (classify_point_rows, classify_line_rows,   # noqa: E402
                                     gate_report, node_capacity_rows,
                                     station_capacity_rows, line_capacity_rows,
                                     apply_capacity_block)
from solverbox.solvers import (_station_daily_capacity, _city_cap_of,             # noqa: E402
                               _station_arrival_daily_capacity, _line_caps_of,
                               _line_cap_at)             # noqa: E402


def prow(id_, name, ntype, cat, unit="", value=None, per_unit=None, cap=None, city=""):
    return {"ID": id_, "NODE_NAME": name, "NODE_TYPE": ntype, "CAPACITY_CATEGORY": cat,
            "CAPACITY_UNIT": unit, "CAPACITY_VALUE": value, "CAPACITY_PER_UNIT": per_unit,
            "CAPACITY": cap, "CITY_NAME": city, "IS_DISABLED": 0}


class PointGateTest(unittest.TestCase):
    def test_luchao_two_tiers_accumulate(self):
        """用例 1：芦潮港两档（1 班/290 + 1.5 班/435）→ 两行进发运桶，内核累加 725 台/天。"""
        rows = [prow(1, "芦潮港站", "STATION", "OUTBOUND_CAPACITY", "W", 1, 290, 290),
                prow(2, "芦潮港站", "STATION", "OUTBOUND_CAPACITY", "W", 1.5, 290, 435)]
        out = classify_point_rows(rows)
        self.assertEqual(len(out["station_out"]), 2)
        self.assertEqual(len(out["quarantined"]), 0)
        ds_rows = station_capacity_rows(out["station_out"], [])
        cap = _station_daily_capacity(SimpleNamespace(station_capacity=ds_rows))
        self.assertAlmostEqual(cap["芦潮港站"], 725.0)

    def test_storage_never_enters_dispatch(self):
        """用例 2：WAREHOUSE×STORAGE 进库容桶，不进发运/收车闸行。"""
        out = classify_point_rows([prow(1, "郑州基地VDC", "WAREHOUSE", "STORAGE_CAPACITY", "R", None, None, 7937)])
        self.assertEqual(len(out["storage"]), 1)
        self.assertEqual(out["station_out"], [])
        self.assertEqual(out["city_road"], [])
        rows = station_capacity_rows(out["station_out"], out["station_in"])
        self.assertEqual(rows, [])
        self.assertEqual(node_capacity_rows(out["city_road"]), [])

    def test_inbound_never_substitutes_outbound(self):
        """用例 3：INBOUND 进收车桶（side=arrival），绝不顶替发运闸。"""
        out = classify_point_rows([prow(1, "安亭站", "STATION", "INBOUND_CAPACITY", "W", 2, 290, 580)])
        self.assertEqual(len(out["station_in"]), 1)
        self.assertEqual(out["station_out"], [])
        rows = station_capacity_rows([], out["station_in"])
        self.assertEqual(rows[0]["side"], "arrival")
        # 内核出发侧日能力表不含收车行（arrival 不进 departure 桶）
        cap = _station_daily_capacity(SimpleNamespace(station_capacity=rows))
        self.assertEqual(cap, {})

    def test_station_city_missing_only_counted(self):
        """用例 5：站台 CITY_NAME 空 → 不隔离，只计数「未参与城市校验」。"""
        out = classify_point_rows([prow(1, "圃田站", "STATION", "OUTBOUND_CAPACITY", "W", 4, 290, 1160)])
        self.assertEqual(len(out["station_out"]), 1)
        self.assertEqual(len(out["quarantined"]), 0)
        self.assertEqual(out["station_city_missing"], 1)

    def test_quarantine_rules(self):
        """规则 1/2/3：类型缺失/非法、OUT-IN 能力空或 ≤0、类型与节点不匹配 → 全隔离。
        注意口径 1.2：数值按类型解释——班×每班台数优先于冗余 CAPACITY 列，
        所以 VALUE/PER_UNIT 在而 CAPACITY=0 的行不算零能力（那是对账差异不是零闸）。"""
        rows = [
            prow(1, "某站", "STATION", "", "W", 1, 290, 290),                    # 类型缺失
            prow(2, "某站", "STATION", "WHATEVER", "W", 1, 290, 290),            # 类型非法
            prow(3, "某站", "STATION", "OUTBOUND_CAPACITY", "W", None, None, 0),    # 直填 0
            prow(4, "某站", "STATION", "OUTBOUND_CAPACITY", "W", None, None, None), # 直填空
            prow(5, "某库", "WAREHOUSE", "OUTBOUND_CAPACITY", "R", None, None, 500),  # 不匹配
            prow(6, "某城", "CITY", "INBOUND_CAPACITY", "W", 2, 290, 580),       # 不匹配
        ]
        out = classify_point_rows(rows)
        self.assertEqual(len(out["quarantined"]), 6)
        kinds = {"缺失或非法": 0, "空或 ≤0": 0, "不匹配": 0}
        for q in out["quarantined"]:
            for key in kinds:
                if key in q["reason"]:
                    kinds[key] += 1
                    break
        self.assertEqual(list(kinds.values()), [2, 2, 2])   # 三类原因各 2 行，话术带行上下文
        self.assertEqual(out["station_out"], [])   # 好行为零，但坏行全留了痕迹
        # 反例：班×每班台数在而冗余 CAPACITY=0 → 按类型解释有 290 台，不隔离（口径 1.6 不做一致性判定）
        keep = classify_point_rows([prow(7, "某站", "STATION", "OUTBOUND_CAPACITY", "W", 1, 290, 0)])
        self.assertEqual(len(keep["quarantined"]), 0)
        self.assertEqual(keep["station_out"][0]["units"], 290.0)

    def test_storage_zero_capacity_kept_display_only(self):
        """库容 0 不隔离（规则 2 只管 OUTBOUND/INBOUND），进库容桶只展示。"""
        out = classify_point_rows([prow(1, "经南十四库", "WAREHOUSE", "STORAGE_CAPACITY", "R", None, None, 0)])
        self.assertEqual(len(out["quarantined"]), 0)
        self.assertEqual(len(out["storage"]), 1)

    def test_city_road_gate_road_only(self):
        """用例 6（数据侧）：城市行 UNIT=R → trans_mode='R'，只拦公路；铁路查闸无值。"""
        out = classify_point_rows([prow(1, "郑州市", "CITY", "OUTBOUND_CAPACITY", "R", None, None, 600, "郑州市")])
        rows = node_capacity_rows(out["city_road"])
        self.assertEqual(rows, [{"src_city": "郑州市", "trans_mode": "R",
                                 "date": "", "dest_wh": "", "capacity_units": 600.0}])
        caps = {("郑州市", "R", "", ""): 600.0}
        self.assertEqual(_city_cap_of(caps, "郑州市", "R"), 600.0)
        self.assertIsNone(_city_cap_of(caps, "郑州市", "W"))   # 铁路不受城市 400/600 限制
        self.assertIsNone(_city_cap_of(caps, "郑州市", "S"))

    def test_disabled_rows_skipped_with_count(self):
        out = classify_point_rows([prow(1, "停用站", "STATION", "OUTBOUND_CAPACITY", "W", 1, 290, 290)])
        out["disabled_skipped"] = 0  # 占位：无停用行
        rows = [dict(prow(2, "停用站", "STATION", "OUTBOUND_CAPACITY", "W", 1, 290, 290), IS_DISABLED=1)]
        out2 = classify_point_rows(rows)
        self.assertEqual(out2["disabled_skipped"], 1)
        self.assertEqual(out2["station_out"], [])


class LineGateTest(unittest.TestCase):
    def test_blank_code_rows_quarantined(self):
        """用例 4：编码三列全空 → 整行隔离且输出原因（实测 4 行全中）。"""
        rows = [{"ID": i, "RC_CODE": None, "RCD_CODE": None, "TPL_CODE": None,
                 "TRANS_MODE": None, "CAPACITY_VALUE": v, "CAPACITY_PER_UNIT": 290,
                 "CAPACITY": v * 290, "START_DATE": None, "REMARK": None, "IS_DISABLED": 0}
                for i, v in enumerate((1.5, 1.5, 1, 1), start=1)]
        out = classify_line_rows(rows)
        self.assertEqual(out["located"], [])
        self.assertEqual(len(out["quarantined"]), 4)
        self.assertIn("无法定位线路", out["quarantined"][0]["reason"])

    def test_located_rows_and_accumulation(self):
        """定位成功的行按 键 分组；同键多行档位可区分（REMARK 不同）→ 累加。"""
        base = {"RC_CODE": "", "RCD_CODE": "RCD1", "TPL_CODE": "", "TRANS_MODE": "W",
                "START_DATE": None, "IS_DISABLED": 0}
        rows = [dict(base, ID=1, CAPACITY_VALUE=1, CAPACITY_PER_UNIT=290, CAPACITY=290, REMARK="S1"),
                dict(base, ID=2, CAPACITY_VALUE=1.5, CAPACITY_PER_UNIT=290, CAPACITY=435, REMARK="S2")]
        out = classify_line_rows(rows)
        self.assertEqual(len(out["located"]), 2)
        self.assertEqual(out["keys"][("", "RCD1", "", "W", "")], 725.0)
        self.assertEqual(out["quarantined"], [])

    def test_indistinguishable_tiers_quarantined(self):
        """同键多行无法区分档位（REMARK 空、每班台数相同）→ 整键隔离，不猜。"""
        base = {"RC_CODE": "", "RCD_CODE": "RCD1", "TPL_CODE": "", "TRANS_MODE": "W",
                "START_DATE": None, "CAPACITY_PER_UNIT": 290, "REMARK": None, "IS_DISABLED": 0}
        rows = [dict(base, ID=1, CAPACITY_VALUE=1.5, CAPACITY=435),
                dict(base, ID=2, CAPACITY_VALUE=1.5, CAPACITY=435)]
        out = classify_line_rows(rows)
        self.assertEqual(out["located"], [])
        self.assertEqual(len(out["quarantined"]), 1)
        self.assertIn("无法区分班次/档位", out["quarantined"][0]["reason"])

    def test_per_unit_tier_fallback(self):
        """无 REMARK 时按每班台数分档（290=专列/100–289=大列/<100=散列）→ 可区分即累加。"""
        base = {"RC_CODE": "", "RCD_CODE": "", "TPL_CODE": "TPL1", "TRANS_MODE": "W",
                "START_DATE": None, "REMARK": None, "IS_DISABLED": 0}
        rows = [dict(base, ID=1, CAPACITY_VALUE=1, CAPACITY_PER_UNIT=290, CAPACITY=290),
                dict(base, ID=2, CAPACITY_VALUE=1, CAPACITY_PER_UNIT=180, CAPACITY=180)]
        out = classify_line_rows(rows)
        self.assertEqual(len(out["located"]), 2)
        self.assertEqual(out["keys"][("", "", "TPL1", "W", "")], 470.0)


class GateReportTest(unittest.TestCase):
    def test_report_honest_not_effective(self):
        """2026-12-05 主人要求点/线表全部参与计算后：收车/线路原语上线→计生效；
        storage 仍无原语→如实进 not_effective；站台城市空计数。"""
        point = classify_point_rows([
            prow(1, "郑州市", "CITY", "OUTBOUND_CAPACITY", "R", None, None, 600, "郑州市"),
            prow(2, "圃田站", "STATION", "OUTBOUND_CAPACITY", "W", 4, 290, 1160),
            prow(3, "安亭站", "STATION", "INBOUND_CAPACITY", "W", 2, 290, 580),
            prow(4, "坏行", "WAREHOUSE", "OUTBOUND_CAPACITY", "R", None, None, 500),
            prow(5, "郑州基地VDC", "WAREHOUSE", "STORAGE_CAPACITY", "R", None, None, 7937),
        ])
        line = classify_line_rows([{"ID": 9, "RC_CODE": None, "RCD_CODE": None, "TPL_CODE": None,
                                    "TRANS_MODE": None, "CAPACITY_VALUE": 1,
                                    "CAPACITY_PER_UNIT": 290, "CAPACITY": 290,
                                    "START_DATE": None, "REMARK": None, "IS_DISABLED": 0},
                                   {"ID": 10, "RC_CODE": "", "RCD_CODE": "RCD9", "TPL_CODE": "",
                                    "TRANS_MODE": "W", "CAPACITY_VALUE": 1,
                                    "CAPACITY_PER_UNIT": 290, "CAPACITY": 290,
                                    "START_DATE": None, "REMARK": None, "IS_DISABLED": 0}])
        rep = gate_report(point, line)
        self.assertEqual(rep["effective"]["city_road"], 1)
        self.assertEqual(rep["effective"]["station_out"], 1)
        self.assertEqual(rep["effective"]["station_in"], 1)   # 安亭站收车闸（到达侧原语已上线）
        self.assertEqual(rep["station_in_capacity"], {"安亭站": 580.0})
        self.assertEqual(rep["effective"]["line"], 1)          # RCD9 行线路闸（原语已上线）
        kinds = {n["kind"] for n in rep["not_effective"]}
        self.assertNotIn("station_in", kinds)
        self.assertNotIn("line", kinds)
        self.assertIn("storage", kinds)                        # 库容仍无原语，如实
        self.assertEqual(rep["station_city_missing"], 1)      # 圃田站城市空
        self.assertEqual(len(rep["quarantined"]), 2)          # 点表 1 + 线表 1（编码全空）
        self.assertEqual(rep["line_located"], 1)              # RCD9 定位成功

    def test_empty_source_declared(self):
        """点/线表全空 → 报告明说「无任何容量闸生效」，不编数据。"""
        rep = gate_report(classify_point_rows([]), classify_line_rows([]))
        self.assertEqual(rep["buckets"]["city_road"], 0)
        self.assertTrue(any(n["kind"] == "source" for n in rep["not_effective"]))

    def test_apply_capacity_block_raw_passthrough(self):
        """原始行进块 → 分类装配成 node/station 行 + gate 报告（runner 同一入口）。"""
        block = {"raw_point_rows": [prow(1, "郑州市", "CITY", "OUTBOUND_CAPACITY", "R", None, None, 600, "郑州市")],
                 "raw_line_rows": []}
        out = apply_capacity_block(block)
        self.assertEqual(out["node_capacity"][0]["trans_mode"], "R")
        self.assertEqual(out["gate"]["effective"]["city_road"], 1)

    def test_apply_capacity_block_no_source_declared(self):
        """无源数据 → 空行 + 诚实说明（不静默当无限）。"""
        out = apply_capacity_block({})
        self.assertEqual(out["node_capacity"], [])
        self.assertTrue(any(n["kind"] == "source" for n in out["gate"]["not_effective"]))


if __name__ == "__main__":
    unittest.main()

class ArrivalAndLinePrimitivesTest(unittest.TestCase):
    """收车闸/线路闸原语（2026-12-05 主人要求点/线表全部参与计算）。"""

    def test_arrival_capacity_rows(self):
        """arrival 行直填优先；departure 行不混入；空值行跳过。"""
        ds = SimpleNamespace(station_capacity=[
            {"side": "arrival", "station_name": "安亭站", "capacity_trains": 2, "capacity_units": 580},
            {"side": "arrival", "station_name": "空行", "capacity_trains": None, "capacity_units": None},
            {"side": "departure", "station_name": "安亭站", "capacity_trains": 9, "capacity_units": 999}])
        cap = _station_arrival_daily_capacity(ds)
        self.assertEqual(cap, {"安亭站": 580.0})

    def test_line_caps_split_seg_and_route(self):
        """tpl 非空→段级键；tpl 空但 rcd 有→路由级键；rc-only 行两边都不收（不猜）。"""
        ds = SimpleNamespace(line_capacity=[
            {"rc": "", "rcd": "RCD9", "tpl": "T1", "mode": "W", "date": "", "units": 100},
            {"rc": "", "rcd": "RCD9", "tpl": "", "mode": "W", "date": "2026-12-05", "units": 50},
            {"rc": "RC1", "rcd": "", "tpl": "", "mode": "", "date": "", "units": 99}])
        seg, route = _line_caps_of(ds)
        self.assertEqual(seg, {("T1", ""): 100.0})
        self.assertEqual(route, {("RCD9", "2026-12-05"): 50.0})

    def test_line_cap_at_daily_fallback(self):
        """(key, 具体日) 优先，缺省回落 (key, '')=每日通用上限；无键=None 不拦。"""
        caps = {("T1", ""): 100.0}
        self.assertEqual(_line_cap_at(caps, "T1", "2026-12-05"), 100.0)
        self.assertIsNone(_line_cap_at(caps, "T2", "2026-12-05"))

    def test_apply_block_outputs_line_rows(self):
        """原始线表行进块 → line_capacity 定位行随块输出（adapters/runner 同一入口）。"""
        block = {"raw_point_rows": [],
                 "raw_line_rows": [{"ID": 10, "RC_CODE": "", "RCD_CODE": "RCD9", "TPL_CODE": "T9",
                                    "TRANS_MODE": "W", "CAPACITY_VALUE": 1,
                                    "CAPACITY_PER_UNIT": 290, "CAPACITY": 290,
                                    "START_DATE": None, "REMARK": None, "IS_DISABLED": 0}]}
        out = apply_capacity_block(block)
        self.assertEqual(out["line_capacity"], [{"rc": "", "rcd": "RCD9", "tpl": "T9",
                                                 "mode": "W", "date": "", "units": 290.0}])
        self.assertEqual(out["gate"]["effective"]["line"], 1)
