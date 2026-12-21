# -*- coding: utf-8 -*-
"""v1.1 排程器（scheduler）单测：软罚分理 / 城市兜底 / 库容 / 停车费 / 紧张度优先。"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import unittest

from omniroute_algo.entities import Order, Route, Segment
from omniroute_algo.scheduler import (SchedulePolicy, ResourceBook, retain_routes,
                                      solve_schedule, STATUS_ON_TIME, STATUS_LATE,
                                      STATUS_UNASSIGNED, REASON_LATE, REASON_CAP_OVER,
                                      REASON_STO_OVER)
from omniroute_algo import reasons

CST = timezone(timedelta(hours=8))


def order(code="O1", *, avail=datetime(2026, 12, 1, 9, 0, tzinfo=CST),
          smil=datetime(2026, 12, 20, 10, 0, tzinfo=CST), mode="R",
          src_city="郑州", dest_city="上海", src_wh="郑州仓", dest_wh="上海港"):
    return Order(order_code=code, available_time=avail, real_mode=mode, src_city=src_city,
                 dest_city=dest_city, src_wh=src_wh, dest_wh=dest_wh,
                 smil_leaving_time=smil)


def route(rcd, *, mode="R", otd=2.0, cost=100, src="郑州仓", dst="上海港"):
    return Route(rcd=rcd, trans_mode=mode, src_city="郑州", dest="上海港", segments=(
        Segment(seq=1, line_code="TPL-" + rcd, src_name=src, src_city="郑州",
                dest_name=dst, dest_city="上海", trans_mode=mode,
                otd_days=otd, cost=Decimal(str(cost))),
    ))


class SoftDeadlineTest(unittest.TestCase):
    def test_cannot_arrive_on_time_is_late_not_dropped(self):
        o = order(smil=datetime(2026, 12, 2, 8, 0, tzinfo=CST))   # 12-01 09 发 +2 天 → 晚
        res = solve_schedule([(o, [route("R1")])], SchedulePolicy())
        it = res.items[0]
        self.assertEqual(it.status, STATUS_LATE)
        self.assertIn(REASON_LATE, it.reasons)
        self.assertGreater(it.late_hours, 0)
        self.assertEqual(res.stats["unassigned"], 0)

    def test_on_time_beats_cheaper_late_route(self):
        o = order(smil=datetime(2026, 12, 10, 9, 0, tzinfo=CST))
        fast = route("FAST", otd=1.0, cost=900)     # 按时
        slow = route("SLOW", otd=20.0, cost=100)    # 便宜但迟到
        res = solve_schedule([(o, [fast, slow])], SchedulePolicy())
        it = res.items[0]
        self.assertEqual(it.status, STATUS_ON_TIME)
        self.assertEqual(it.route.rcd, "FAST")

    def test_cheaper_on_time_route_wins(self):
        o = order(smil=datetime(2026, 12, 15, 9, 0, tzinfo=CST))
        res = solve_schedule([(o, [route("A", cost=300), route("B", cost=100)])], SchedulePolicy())
        self.assertEqual(res.items[0].route.rcd, "B")

    def test_no_route_means_unassigned_with_reason(self):
        res = solve_schedule([(order(), [])], SchedulePolicy())
        self.assertEqual(res.items[0].status, STATUS_UNASSIGNED)
        self.assertIn(reasons.NO_ROUTE, res.items[0].reasons)

    def test_mode_excluded_is_unassigned(self):
        o = order()
        res = solve_schedule([(o, [route("W1", mode="W")])],
                             SchedulePolicy(allowed_modes=("R",)))
        self.assertEqual(res.items[0].status, STATUS_UNASSIGNED)
        self.assertIn(reasons.MODE_EXCLUDED, res.items[0].reasons)


class CapacityAndCityFallbackTest(unittest.TestCase):
    def test_overflow_flagged_when_no_capacity_left(self):
        o = order(smil=datetime(2026, 12, 3, 9, 0, tzinfo=CST))
        limits = {"point:郑州仓": 0}           # 仓级运力 0 → 必超
        res = solve_schedule([(o, [route("R1")])], SchedulePolicy(), limits)
        it = res.items[0]
        self.assertGreater(it.overflow_capacity, 0)
        self.assertIn(REASON_CAP_OVER, it.reasons)

    def test_city_pool_used_when_warehouse_missing(self):
        o = order(smil=datetime(2026, 12, 3, 9, 0, tzinfo=CST))
        limits = {"city-point:郑州": 10}        # 只有城市级，没有仓级
        res = solve_schedule([(o, [route("R1")])], SchedulePolicy(), limits)
        it = res.items[0]
        self.assertEqual(it.overflow_capacity, 0)
        self.assertTrue(any(f["fallback"] == "city-point:郑州" for f in res.fallbacks))
        self.assertFalse(any(g["key"] == "point:郑州仓" and g["kind"] == "capacity"
                             for g in res.data_gaps))

    def test_missing_capacity_listed_in_gap_report(self):
        o = order(smil=datetime(2026, 12, 3, 9, 0, tzinfo=CST))
        res = solve_schedule([(o, [route("R1")])], SchedulePolicy(), {})
        keys = {(g["kind"], g["key"]) for g in res.data_gaps}
        self.assertIn(("capacity", "point:郑州仓"), keys)   # 郑州仓两级都缺
        self.assertTrue(any(g["level"] == "warehouse" for g in res.data_gaps))

    def test_second_order_shifts_day_to_avoid_overflow(self):
        o1 = order("O1", smil=datetime(2026, 12, 20, 9, 0, tzinfo=CST))
        o2 = order("O2", smil=datetime(2026, 12, 20, 9, 0, tzinfo=CST))
        limits = {"point:郑州仓": 1}            # 每天 1 台
        res = solve_schedule([(o1, [route("R1")]), (o2, [route("R1")])],
                             SchedulePolicy(priority_mode="input"), limits)
        # 两单都往装船窗推（JIT）→ 一个占最后一天、一个被挤到前一天，都不超容
        shifts = sorted(it.shifted_days for it in res.items)
        self.assertEqual(len(set(shifts)), 2)
        self.assertTrue(all(it.overflow_capacity == 0 for it in res.items))

    def test_storage_overflow_flagged(self):
        o = order(smil=datetime(2026, 12, 10, 9, 0, tzinfo=CST))
        # 起点仓「待发在库」+ 目的仓「到港待装」库容都配 0 → 无论怎么挪日都必超库容
        limits = {"storage:郑州仓": 0, "storage:上海港": 0}
        res = solve_schedule([(o, [route("R1", otd=2.0)])], SchedulePolicy(), limits)
        it = res.items[0]
        self.assertGreater(it.overflow_storage, 0)
        self.assertIn(REASON_STO_OVER, it.reasons)

    def test_storage_city_fallback(self):
        o = order(smil=datetime(2026, 12, 10, 9, 0, tzinfo=CST))
        res = solve_schedule([(o, [route("R1", otd=2.0)])], SchedulePolicy(),
                             {"city-storage:上海": 100})
        self.assertTrue(any(f["fallback"] == "city-storage:上海" for f in res.fallbacks))


class HoldingAndJitTest(unittest.TestCase):
    def test_holding_cost_pushes_dispatch_towards_sailing(self):
        o = order(avail=datetime(2026, 12, 1, 9, 0, tzinfo=CST),
                  smil=datetime(2026, 12, 20, 10, 0, tzinfo=CST))
        res = solve_schedule([(o, [route("R1", otd=2.0)])], SchedulePolicy())
        it = res.items[0]
        # 最晚可发运 = 开船日 - 2 天 → 到达日 = 开船日 → 待装 0 天
        self.assertEqual(it.shifted_days, 17)
        self.assertEqual(it.holding_days, 0)
        self.assertEqual(it.holding_cost, Decimal("0"))

    def test_holding_cost_is_small_vs_overflow(self):
        pol = SchedulePolicy()
        self.assertLess(pol.holding_per_day * 30, pol.capacity_overflow_penalty)


class TightnessOrderTest(unittest.TestCase):
    def test_rigid_order_gets_scarce_slot_before_flexible(self):
        day = datetime(2026, 12, 20, 9, 0, tzinfo=CST)
        # 弹性单：两条路线可选（R2 只它能用）；刚性单：只有 R1
        o_flex = order("FLEX", smil=day)
        o_rigid = order("RIGID", smil=day)
        r1 = route("R1", cost=100)
        r2 = route("R2", cost=100)
        # R1 用池 point:郑州仓（限 1 台/日）；R2 用另一个仓的点位（不紧张）
        r2 = Route(rcd="R2", trans_mode="R",
                   segments=(Segment(seq=1, line_code="TPL-R2", src_name="郑州东仓",
                                     src_city="郑州", dest_name="上海港", dest_city="上海",
                                     trans_mode="R", otd_days=2.0,
                                     cost=Decimal("100")),))
        limits = {"point:郑州仓": 1}
        # 输入顺序：弹性单在前；若按输入顺序，FLEX 会把 R1 当天唯一的位占掉
        res = solve_schedule([(o_flex, [r1, r2]), (o_rigid, [r1])],
                             SchedulePolicy(priority_mode="tightness"), limits)
        by = {it.order_code: it for it in res.items}
        self.assertEqual(by["RIGID"].route.rcd, "R1")      # 刚性单保住唯一路线
        self.assertEqual(by["FLEX"].route.rcd, "R2")       # 弹性单主动让道走另一路线

    def test_input_priority_mode_respects_input_order(self):
        day = datetime(2026, 12, 20, 9, 0, tzinfo=CST)
        o1, o2 = order("A", smil=day), order("B", smil=day)
        limits = {"point:郑州仓": 1}
        res = solve_schedule([(o1, [route("R1")]), (o2, [route("R1")])],
                             SchedulePolicy(priority_mode="input"), limits)
        by = {it.order_code: it for it in res.items}
        self.assertEqual(by["A"].shifted_days, 17)   # 先处理的拿到最近船期那天
        self.assertEqual(by["B"].shifted_days, 16)   # 后处理的让到前一天


class RetainRoutesTest(unittest.TestCase):
    def test_keeps_cheapest_fastest_and_each_mode(self):
        rs = [route("R-cheap", cost=10, otd=5), route("R-fast", cost=99, otd=1),
              route("W-1", mode="W", cost=50, otd=3), route("W-2", mode="W", cost=40, otd=4),
              route("S-1", mode="S", cost=80, otd=6), route("R-mid", cost=60, otd=2)]
        kept = retain_routes(rs, limit=6)
        rcds = [r.rcd for r in kept]
        self.assertIn("R-cheap", rcds)
        self.assertIn("R-fast", rcds)
        self.assertIn("W-2", rcds)      # 铁路最便宜
        self.assertIn("S-1", rcds)      # 水路唯一
        small = retain_routes(rs, limit=3)
        self.assertLessEqual(len(small), 3)

    def test_no_limit_returns_all(self):
        rs = [route("A"), route("B")]
        self.assertEqual(len(retain_routes(rs, limit=0)), 2)


if __name__ == "__main__":
    unittest.main()
