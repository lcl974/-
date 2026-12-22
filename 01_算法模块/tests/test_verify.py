# -*- coding: utf-8 -*-
"""验算模块单测：三运单铁路头尾相连 / 出发+运输≤离港 / 成本与资源复算 / 覆盖性。"""
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
import csv
import tempfile
import unittest

from omniroute_algo.entities import Order, Route, Segment
from omniroute_algo.scheduler import (SchedulePolicy, solve_schedule,
                                      STATUS_ON_TIME, STATUS_LATE, STATUS_UNASSIGNED,
                                      REASON_LATE)
from omniroute_algo.verify import (verify_schedule, waybills, items_from_csv,
                                   segment_times, CHECK_LABELS)

AVAIL = datetime(2026, 12, 1, 9, 0)
SMIL = datetime(2026, 12, 10, 18, 0)


def order(code="O1", *, avail=AVAIL, smil=SMIL, mode="W"):
    return Order(order_code=code, available_time=avail, real_mode=mode,
                 src_city="南京", dest_city="上海", src_wh="南京仓", dest_wh="上海港",
                 smil_leaving_time=smil)


def rail3_route(rcd="R3", *, seg2_src="南京站"):
    """三张运单的铁路方案：短驳公路(0.5天) → 铁路干线(2天) → 配送公路(0.5天)。"""
    return Route(rcd=rcd, src_city="南京", dest="上海港", trans_mode="W", segments=(
        Segment(seq=1, line_code="T1", src_name="南京仓", src_city="南京",
                dest_name="南京站", dest_city="南京", trans_mode="R", otd_days=0.5,
                cost=Decimal("200")),
        Segment(seq=2, line_code="T2", src_name=seg2_src, src_city="南京",
                dest_name="上海站", dest_city="上海", trans_mode="W", otd_days=2.0,
                cost=Decimal("800")),
        Segment(seq=3, line_code="T3", src_name="上海站", src_city="上海",
                dest_name="上海港", dest_city="上海", trans_mode="R", otd_days=0.5,
                cost=Decimal("150")),
    ))


def road_route(rcd="R0", *, otd=1.0, cost=600):
    return Route(rcd=rcd, src_city="南京", dest="上海港", trans_mode="R", segments=(
        Segment(seq=1, line_code="RP1", src_name="南京仓", src_city="南京",
                dest_name="上海港", dest_city="上海", trans_mode="R", otd_days=otd,
                cost=Decimal(str(cost))),))


def rail1_route(rcd="W1", *, otd=2.0, cost=900):
    return Route(rcd=rcd, src_city="南京", dest="上海港", trans_mode="W", segments=(
        Segment(seq=1, line_code="WP1", src_name="南京仓", src_city="南京",
                dest_name="上海港", dest_city="上海", trans_mode="W", otd_days=otd,
                cost=Decimal(str(cost))),))


def limits_for(wh="南京仓", dst="上海港", n=50):
    return {f"point:{wh}": n, "point:南京站": n, "point:上海站": n, f"point:{dst}": n,
            "city-road:南京": n, "city-road:上海": n,
            f"storage:{wh}": n, f"storage:{dst}": n}


def solve_one(order_obj, routes, limits=None, **kw):
    pol = SchedulePolicy(priority_mode="input", priority_trials=(), improve_passes=0, **kw)
    return solve_schedule([(order_obj, routes)], pol, limits if limits is not None else limits_for())


def codes(report, level="errors"):
    return {v.code for v in getattr(report, level)}


class ThreeLegRailChainTest(unittest.TestCase):
    def test_three_leg_rail_chain_passes(self):
        o = order()
        r = rail3_route()
        res = solve_one(o, [r])
        it = res.items[0]
        self.assertEqual(it.status, STATUS_ON_TIME)
        rep = verify_schedule(res, [(o, [r])], limits=limits_for(), expect_rail_legs=3)
        self.assertTrue(rep.ok, rep.to_text())
        self.assertEqual(rep.summary["waybills"], 3)
        self.assertEqual(rep.summary["rail_leg_count_hist"], {"3": 1})
        rows = waybills(res.items)
        self.assertEqual(len(rows), 3)
        self.assertEqual([x["link"] for x in rows], ["START", "OK", "OK"])
        # 头尾相连：下一张运单出发 == 上一张到达；首张出发=分理发运；末张到达=结果到达
        self.assertEqual(rows[1]["depart"], rows[0]["arrive"])
        self.assertEqual(rows[2]["depart"], rows[1]["arrive"])
        self.assertEqual(rows[0]["depart"], it.dispatch.isoformat())
        self.assertEqual(rows[2]["arrive"], it.arrival.isoformat())
        # 出发 + 各段运输时间 = 到达，且到达 ≤ 离港
        self.assertLessEqual(datetime.fromisoformat(rows[2]["arrive"]), o.smil_leaving_time)
        self.assertTrue(all(x["before_deadline"] for x in rows))
        # 各运单费用之和 = 运费
        total = sum(Decimal(x["cost"]) for x in rows)
        self.assertEqual(total, it.freight)

    def test_chain_node_mismatch_flagged(self):
        o = order()
        r = rail3_route(seg2_src="苏州站")   # 第 1 段止于南京站，第 2 段却从苏州站发
        res = solve_one(o, [r])
        rep = verify_schedule(res, [(o, [r])], limits=limits_for())
        self.assertFalse(rep.ok)
        self.assertIn("CHAIN_NODE_MISMATCH", codes(rep))

    def test_segment_seq_bad_flagged(self):
        o = order()
        r = rail3_route()
        bad = Route(rcd=r.rcd, src_city="南京", dest="上海港", trans_mode="W",
                    segments=(replace(r.segments[0], seq=1), replace(r.segments[1], seq=3),
                              replace(r.segments[2], seq=4)))
        res = solve_one(o, [bad])
        rep = verify_schedule(res, [(o, [bad])], limits=limits_for())
        self.assertIn("SEG_SEQ_BAD", codes(rep))

    def test_expect_three_legs_flags_single_leg_rail_route(self):
        o = order()
        r = rail1_route()
        res = solve_one(o, [r])
        rep_off = verify_schedule(res, [(o, [r])], limits=limits_for())
        self.assertTrue(rep_off.ok, rep_off.to_text())
        rep_on = verify_schedule(res, [(o, [r])], limits=limits_for(), expect_rail_legs=3)
        self.assertTrue(rep_on.ok)   # 段数不符只告警（是线路主数据问题，不是排程自相矛盾）
        self.assertIn("RAIL_LEG_COUNT", codes(rep_on, "warnings"))

    def test_rail_route_without_rail_segment_flagged(self):
        o = order()
        r = Route(rcd="WX", src_city="南京", dest="上海港", trans_mode="W", segments=(
            Segment(seq=1, line_code="X1", src_name="南京仓", src_city="南京",
                    dest_name="上海港", dest_city="上海", trans_mode="R", otd_days=1.0,
                    cost=Decimal("500")),))
        res = solve_one(o, [r])
        rep = verify_schedule(res, [(o, [r])], limits=limits_for())
        self.assertIn("RAIL_ROUTE_NO_RAIL_SEG", codes(rep))

    def test_three_leg_shape_warning_when_middle_not_rail(self):
        o = order()
        r = rail3_route()
        broken = Route(rcd=r.rcd, src_city="南京", dest="上海港", trans_mode="W", segments=(
            replace(r.segments[0], trans_mode="W"),
            replace(r.segments[1], trans_mode="R"),
            replace(r.segments[2], trans_mode="R")))
        res = solve_one(o, [broken])
        rep = verify_schedule(res, [(o, [broken])], limits=limits_for(), expect_rail_legs=3)
        self.assertIn("RAIL_LEG_SHAPE", codes(rep, "warnings"))


class TimeDeadlineTest(unittest.TestCase):
    def test_dispatch_plus_transit_after_sailing_is_error(self):
        # 唯一迟到单：软罚仍分理，但必须标 LATE；把它改回 ON_TIME → 验算必须报错
        o = order(smil=datetime(2026, 12, 1, 10, 0))   # 离港早于最早到达
        r = road_route(otd=1.0)
        res = solve_one(o, [r])
        it = res.items[0]
        self.assertEqual(it.status, STATUS_LATE)
        rep = verify_schedule(res, [(o, [r])], limits=limits_for())
        self.assertTrue(rep.ok, rep.to_text())         # 诚实标迟到是合法的
        self.assertEqual(rep.summary["late"], 1)
        self.assertGreater(rep.summary["late_hours_total"], 0.0)
        # 撕掉迟到标记 → STATUS_MISMATCH
        tampered = replace(res, items=[replace(it, status=STATUS_ON_TIME, late_hours=0.0,
                                               late_penalty=Decimal("0"),
                                               total_cost=it.freight + it.holding_cost
                                               + it.congestion_cost + it.overflow_penalty)])
        rep2 = verify_schedule(tampered, [(o, [r])], limits=limits_for())
        self.assertIn("STATUS_MISMATCH", codes(rep2))

    def test_arrival_after_deadline_with_on_time_status(self):
        o = order(smil=datetime(2026, 12, 4, 9, 0))
        r = road_route(otd=1.0)
        res = solve_one(o, [r])
        it = res.items[0]
        # 把到达时间改成离港后 5 小时，其它字段不动 → 到达链对不上 + 状态不符
        late_arr = o.smil_leaving_time + timedelta(hours=5)
        tampered = replace(res, items=[replace(it, arrival=late_arr)])
        rep = verify_schedule(tampered, [(o, [r])], limits=limits_for())
        self.assertIn("ARRIVAL_CHAIN_MISMATCH", codes(rep))
        self.assertIn("STATUS_MISMATCH", codes(rep))

    def test_dispatch_before_window_and_not_aligned(self):
        o = order()
        r = road_route(otd=1.0)
        res = solve_one(o, [r])
        it = res.items[0]
        early = datetime(2026, 11, 30, 21, 0)   # 早于最早可发运（12-01 09:00）
        tampered = replace(res, items=[replace(it, dispatch=early,
                                               arrival=early + timedelta(days=1.0))])
        rep = verify_schedule(tampered, [(o, [r])], limits=limits_for())
        self.assertIn("DISPATCH_BEFORE_WINDOW", codes(rep))
        # 在窗口之后但不是整天顺延（+13 小时）→ 不对齐
        odd = it.dispatch + timedelta(hours=13)
        tampered2 = replace(res, items=[replace(it, dispatch=odd,
                                                arrival=odd + timedelta(days=1.0))])
        rep2 = verify_schedule(tampered2, [(o, [r])], limits=limits_for())
        self.assertIn("DISPATCH_NOT_DAY_ALIGNED", codes(rep2))

    def test_shifted_days_mismatch(self):
        o = order()
        r = road_route(otd=1.0)
        res = solve_one(o, [r])
        it = res.items[0]
        rep = verify_schedule(replace(res, items=[replace(it, shifted_days=it.shifted_days + 3)]),
                              [(o, [r])], limits=limits_for())
        self.assertIn("SHIFTED_DAYS_MISMATCH", codes(rep))

    def test_deadline_drift(self):
        o = order()
        r = road_route(otd=1.0)
        res = solve_one(o, [r])
        it = res.items[0]
        rep = verify_schedule(replace(res, items=[replace(it, deadline=it.deadline
                                                           + timedelta(hours=1))]),
                              [(o, [r])], limits=limits_for())
        self.assertIn("DEADLINE_DRIFT", codes(rep))

    def test_leg_times_overlap_and_gap(self):
        o = order()
        r = rail3_route()
        res = solve_one(o, [r])
        it = res.items[0]
        d = it.dispatch
        # 正常：与重算一致
        good = [(d, d + timedelta(days=0.5)), (d + timedelta(days=0.5), d + timedelta(days=2.5)),
                (d + timedelta(days=2.5), it.arrival)]
        rep = verify_schedule(res, [(o, [r])], limits=limits_for(), leg_times={o.order_code: good})
        self.assertTrue(rep.ok, rep.to_text())
        # 时间倒挂：第 2 段比第 1 段到达早 1 小时出发 → ERROR
        e1 = d + timedelta(days=0.5)
        over = [(d, e1), (e1 - timedelta(hours=1), d + timedelta(days=2.5)),
                (d + timedelta(days=2.5), it.arrival)]
        rep2 = verify_schedule(res, [(o, [r])], limits=limits_for(),
                               leg_times={o.order_code: over})
        self.assertIn("CHAIN_TIME_OVERLAP", codes(rep2))
        # 衔接留空：第 2 段提前 12 小时到，第 3 段仍按原时刻发 → 空等 12 小时（WARN，不算错）
        e2 = d + timedelta(days=2.0)
        gap = [(d, e1), (e1, e2), (d + timedelta(days=2.5), it.arrival)]
        rep3 = verify_schedule(res, [(o, [r])], limits=limits_for(),
                               leg_times={o.order_code: gap})
        self.assertTrue(rep3.ok, rep3.to_text())
        self.assertIn("CHAIN_TIME_GAP", codes(rep3, "warnings"))

    def test_or_double_booked_extra_duplicate_and_missing(self):
        o1, o2 = order("A"), order("B")
        r = road_route()
        res = solve_schedule([(o1, [r]), (o2, [r])],
                             SchedulePolicy(priority_mode="input", priority_trials=(),
                                            improve_passes=0), limits_for())
        items = res.items
        rep = verify_schedule([items[0], items[0]], [(o1, [r]), (o2, [r])],
                              limits=limits_for(), check_resources=False)
        self.assertIn("COVERAGE_MISSING", codes(rep))
        self.assertIn("COVERAGE_DUPLICATE", codes(rep))
        rep2 = verify_schedule(items + [replace(items[0], order_code="ZZZ")],
                               [(o1, [r]), (o2, [r])], limits=limits_for(),
                               check_resources=False)
        self.assertIn("EXTRA_ITEM", codes(rep2))


class CostAndStatsTest(unittest.TestCase):
    def test_cost_fields_recomputed(self):
        o = order()
        r = rail3_route()
        res = solve_one(o, [r])
        it = res.items[0]
        self.assertEqual(it.freight, Decimal("1150"))
        rep = verify_schedule(res, [(o, [r])], limits=limits_for())
        self.assertTrue(rep.ok, rep.to_text())

        bad_freight = replace(res, items=[replace(it, freight=it.freight + Decimal("1"))])
        self.assertIn("FREIGHT_MISMATCH", codes(verify_schedule(bad_freight, [(o, [r])],
                                                                limits=limits_for())))
        bad_hold = replace(res, items=[replace(it, holding_days=it.holding_days + 1)])
        self.assertIn("HOLDING_DAYS_MISMATCH", codes(verify_schedule(bad_hold, [(o, [r])],
                                                                     limits=limits_for())))
        bad_hold_cost = replace(res, items=[replace(it, holding_cost=it.holding_cost + Decimal("5"))])
        self.assertIn("HOLDING_COST_MISMATCH", codes(verify_schedule(bad_hold_cost, [(o, [r])],
                                                                      limits=limits_for())))
        bad_total = replace(res, items=[replace(it, total_cost=it.total_cost + Decimal("0.02"))])
        self.assertIn("TOTAL_COST_MISMATCH", codes(verify_schedule(bad_total, [(o, [r])],
                                                                   limits=limits_for())))
        # 超容原因码缺失
        bad_reason = replace(res, items=[replace(it, overflow_capacity=1.0,
                                                 reasons=())])
        self.assertIn("REASON_MISMATCH", codes(verify_schedule(bad_reason, [(o, [r])],
                                                              limits=limits_for(),
                                                              check_resources=False)))

    def test_stats_mismatch_detected(self):
        o = order()
        r = road_route()
        res = solve_one(o, [r])
        tampered = dict(res.stats)
        tampered["on_time"] = 0
        tampered["late"] = 1
        rep = verify_schedule(replace(res, stats=tampered), [(o, [r])], limits=limits_for())
        self.assertIn("STATS_MISMATCH", codes(rep))

    def test_resource_overflow_warns_and_matches_stats(self):
        # 两单同一天同一个仓 1 台/日（都只有这一天能发 → 刚性撞车）→ 池日真实超容 1 台·日
        o1 = order("A", avail=datetime(2026, 12, 9, 9, 0), smil=datetime(2026, 12, 10, 13, 0))
        o2 = order("B", avail=datetime(2026, 12, 9, 9, 0), smil=datetime(2026, 12, 10, 13, 0))
        r = road_route(otd=1.0)
        limits = dict(limits_for())
        limits["point:南京仓"] = 1
        res = solve_schedule([(o1, [r]), (o2, [r])],
                             SchedulePolicy(priority_mode="input", priority_trials=(),
                                            improve_passes=0), limits)
        self.assertEqual(res.stats["slot_over"]["capacity"], 1.0)
        rep = verify_schedule(res, [(o1, [r]), (o2, [r])], limits=limits)
        self.assertTrue(rep.ok, rep.to_text())                 # 超容是软约束 → WARN，不是 ERROR
        self.assertIn("SLOT_OVER_CAPACITY", codes(rep, "warnings"))
        self.assertEqual(rep.summary["resource"]["over_capacity_units"], 1.0)
        self.assertEqual(rep.summary["resource"]["over_storage_units"], 0.0)
        # 汇总谎报 0 超容 → 对账 ERROR
        bad = dict(res.stats)
        bad["slot_over"] = {"capacity": 0.0, "storage": 0.0}
        rep2 = verify_schedule(replace(res, stats=bad), [(o1, [r]), (o2, [r])], limits=limits)
        self.assertIn("STATS_MISMATCH", codes(rep2))

    def test_unassigned_rules(self):
        o = order()
        res = solve_schedule([(o, [])],
                             SchedulePolicy(priority_mode="input", priority_trials=(),
                                            improve_passes=0), limits_for())
        it = res.items[0]
        self.assertEqual(it.status, STATUS_UNASSIGNED)
        rep = verify_schedule(res, [(o, [])], limits=limits_for())
        self.assertTrue(rep.ok, rep.to_text())
        rep2 = verify_schedule([replace(it, reasons=())], [(o, [])], limits=limits_for(),
                               check_resources=False)
        self.assertIn("UNASSIGNED_NO_REASON", codes(rep2))

    def test_usage_trace_checked(self):
        o = order()
        r = rail3_route()
        res = solve_one(o, [r])
        rep = verify_schedule(res, [(o, [r])], limits=limits_for())
        self.assertEqual(rep.summary["usage_trace_checked_orders"], 1)
        self.assertTrue(rep.ok, rep.to_text())

    def test_all_error_codes_have_chinese_label(self):
        for code in ("CHAIN_NODE_MISMATCH", "ARRIVAL_CHAIN_MISMATCH", "STATUS_MISMATCH",
                     "SLOT_OVER_STORAGE", "RAIL_LEG_SHAPE"):
            self.assertIn(code, CHECK_LABELS)
            self.assertNotEqual(CHECK_LABELS[code], code)


class CsvRoundTripTest(unittest.TestCase):
    def test_items_from_csv_verify(self):
        o = order()
        r = rail3_route()
        res = solve_one(o, [r])
        cols = ["order_code", "status", "rcd", "trans_mode", "dispatch", "arrival", "deadline",
                "shifted_days", "late_hours", "holding_days", "freight", "holding_cost",
                "congestion_cost", "late_penalty", "overflow_capacity", "overflow_storage",
                "overflow_penalty", "rail_waste_cost", "total_cost", "reasons", "detail"]
        it = res.items[0]
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "items.csv"
            with open(p, "w", encoding="utf-8-sig", newline="") as f:
                w = csv.DictWriter(f, fieldnames=cols)
                w.writeheader()
                w.writerow({
                    "order_code": it.order_code, "status": it.status, "rcd": it.route.rcd,
                    "trans_mode": it.route.trans_mode, "dispatch": it.dispatch.isoformat(),
                    "arrival": it.arrival.isoformat(), "deadline": it.deadline.isoformat(),
                    "shifted_days": it.shifted_days, "late_hours": round(it.late_hours, 2),
                    "holding_days": it.holding_days, "freight": str(it.freight),
                    "holding_cost": str(it.holding_cost),
                    "congestion_cost": str(it.congestion_cost),
                    "late_penalty": str(it.late_penalty),
                    "overflow_capacity": round(it.overflow_capacity, 2),
                    "overflow_storage": round(it.overflow_storage, 2),
                    "overflow_penalty": str(it.overflow_penalty),
                    "rail_waste_cost": str(it.rail_waste_cost),
                    "total_cost": str(it.total_cost), "reasons": "|".join(it.reasons),
                    "detail": it.detail,
                })
            items = items_from_csv(p)
        rep = verify_schedule(items, [(o, [r])], limits=limits_for(), expect_rail_legs=3)
        self.assertTrue(rep.ok, rep.to_text())
        rows = waybills(items, routes_by_code={o.order_code: {r.rcd: r}})
        self.assertEqual(len(rows), 3)
        self.assertEqual([x["link"] for x in rows], ["START", "OK", "OK"])


class AutoVerifyInSolveTest(unittest.TestCase):
    """验算已并入算法主入口：solve_schedule 默认求解完自动验算并挂报告。"""

    def test_solve_auto_verifies_and_attaches_report(self):
        o = order()
        r = rail3_route()
        res = solve_one(o, [r])
        self.assertIsNotNone(res.verify_report)
        self.assertTrue(res.verify_ok)
        self.assertTrue(res.verify_report.ok, res.verify_report.to_text())
        self.assertEqual(res.verify_report.summary["waybills"], 3)
        self.assertEqual(res.stats["verify"]["ok"], True)
        self.assertEqual(res.stats["verify"]["error_count"], 0)
        d = res.as_dict()
        self.assertIn("verify", d)
        self.assertTrue(d["verify"]["ok"])
        self.assertEqual(d["verify"]["summary"]["rail_leg_count_hist"], {"3": 1})

    def test_solve_expect_rail_legs_forwarded(self):
        o = order()
        r = rail3_route()
        pol = SchedulePolicy(priority_mode="input", priority_trials=(), improve_passes=0)
        res3 = solve_schedule([(o, [r])], pol, limits_for(), verify_expect_rail_legs=3)
        self.assertTrue(res3.verify_ok)
        self.assertEqual(res3.verify_report.warnings, [])
        res2 = solve_schedule([(o, [r])], pol, limits_for(), verify_expect_rail_legs=2)
        self.assertIn("RAIL_LEG_COUNT", codes(res2.verify_report, "warnings"))

    def test_solve_verify_false_skips(self):
        o = order()
        r = rail3_route()
        pol = SchedulePolicy(priority_mode="input", priority_trials=(), improve_passes=0)
        res = solve_schedule([(o, [r])], pol, limits_for(), verify=False)
        self.assertIsNone(res.verify_report)
        self.assertIsNone(res.verify_ok)
        self.assertNotIn("verify", res.as_dict())
        self.assertNotIn("verify", res.stats)

    def test_solve_auto_verify_flags_over_capacity_as_warn(self):
        # 两单只有同一天能发（刚性撞车）→ 仓 1 台/日，池日超运力 1 台·日
        o1 = order("A", avail=datetime(2026, 12, 9, 9, 0), smil=datetime(2026, 12, 10, 13, 0))
        o2 = order("B", avail=datetime(2026, 12, 9, 9, 0), smil=datetime(2026, 12, 10, 13, 0))
        r = road_route(otd=1.0)
        lim = dict(limits_for())
        lim["point:南京仓"] = 1
        pol = SchedulePolicy(priority_mode="input", priority_trials=(), improve_passes=0)
        res = solve_schedule([(o1, [r]), (o2, [r])], pol, lim)
        self.assertTrue(res.verify_ok)                     # 超容是软约束 → 只有 WARN
        self.assertEqual(res.stats["verify"]["warn_count"], 1)
        self.assertIn("SLOT_OVER_CAPACITY", codes(res.verify_report, "warnings"))
        self.assertEqual(res.verify_report.summary["resource"]["over_capacity_units"], 1.0)


if __name__ == "__main__":
    unittest.main()
