# -*- coding: utf-8 -*-
"""v1.3 排程器单测：已过船期原因 / 刚性先排 + 预留席位 / Pareto 候选 + 裁剪记录 / 放宽召回。"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import unittest

from omniroute_algo.entities import Order, Route, Segment


from omniroute_algo.scheduler import (SchedulePolicy, retain_routes, solve_schedule,
                                      STATUS_ON_TIME, STATUS_LATE, REASON_LATE,
                                      REASON_CAP_OVER, _priority_order, _prepare,
                                      _urgency_tier, ResourceBook)
from omniroute_algo.timewindow import resolve_window
from omniroute_algo import reasons


def _solve(order_routes, policy=None, limits=None, **kw):
    """历史机制测试：固定逐单口径（chunk_size=1），不受主入口默认聚合近似影响。"""
    kw.setdefault("chunk_size", 1)
    return solve_schedule(order_routes, policy, limits, **kw)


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


def single(mode="input", passes=0, **kw):
    """单起点、只贪心的策略（隔离被测机制）。"""
    return SchedulePolicy(priority_mode=mode, priority_trials=(), improve_passes=passes, **kw)


class SailingPassedTest(unittest.TestCase):
    def test_inverted_window_is_sailing_passed(self):
        # 可发运 12-05 20:00（16 点后顺延到 12-06 08:00）已晚于本班离港 12-05 08:00 → 已过船期
        o = order(avail=datetime(2026, 12, 5, 20, 0, tzinfo=CST),
                  smil=datetime(2026, 12, 5, 8, 0, tzinfo=CST))
        res = _solve([(o, [route("R1", otd=1.0)])], single())
        it = res.items[0]
        self.assertEqual(it.status, STATUS_LATE)
        self.assertIn(reasons.SAILING_PASSED, it.reasons)
        self.assertNotIn(REASON_LATE, it.reasons)
        self.assertIn("已过船期", it.detail)
        self.assertEqual(res.stats["reasons"].get(reasons.SAILING_PASSED), 1)

    def test_short_window_late_is_still_deadline_reason(self):
        # 可发运早于离港，但最快也赶不上 → 分理时间不足（不是已过船期）
        o = order(avail=datetime(2026, 12, 1, 9, 0, tzinfo=CST),
                  smil=datetime(2026, 12, 2, 8, 0, tzinfo=CST))
        res = _solve([(o, [route("R1", otd=2.0)])], single())
        it = res.items[0]
        self.assertEqual(it.status, STATUS_LATE)
        self.assertIn(REASON_LATE, it.reasons)
        self.assertNotIn(reasons.SAILING_PASSED, it.reasons)


class RigidAndReserveTest(unittest.TestCase):
    def _pair(self):
        # FLEX：两条按时路线、18 天窗口 → 非刚性；RIGID：只有 1 条路线且只有 12-19 当天能按时 → 刚性
        flex = order("FLEX", avail=datetime(2026, 12, 1, 9, 0, tzinfo=CST),
                     smil=datetime(2026, 12, 20, 10, 0, tzinfo=CST))
        rigid = order("RIGID", avail=datetime(2026, 12, 19, 9, 0, tzinfo=CST),
                      smil=datetime(2026, 12, 20, 10, 0, tzinfo=CST))
        flex_routes = [route("R1", mode="R", otd=1.0, cost=100),
                       route("R2", mode="W", otd=2.0, cost=200)]
        rigid_routes = [route("R1", mode="R", otd=1.0, cost=100)]
        return flex, rigid, flex_routes, rigid_routes

    def test_rigid_goes_first_in_tightness_order(self):
        flex, rigid, flex_routes, rigid_routes = self._pair()
        limits = {"point:郑州仓": 1}
        res = _solve([(flex, flex_routes), (rigid, rigid_routes)],
                             single("tightness"), limits)
        by = {it.order_code: it for it in res.items}
        self.assertEqual(by["RIGID"].shifted_days, 0)      # 刚性单拿到唯一按时发运日 12-19
        self.assertEqual(by["RIGID"].overflow_capacity, 0)
        self.assertEqual(by["FLEX"].shifted_days, 17)      # 弹性单让到前一天 12-18
        self.assertTrue(all(it.overflow_capacity == 0 for it in res.items))

    def test_reserve_blocks_flexible_order_even_when_input_first(self):
        flex, rigid, flex_routes, rigid_routes = self._pair()
        limits = {"point:郑州仓": 1}
        # input 顺序：FLEX 先评估；预留席位把 12-19 的 1 台额度先留给 RIGID
        res = _solve([(flex, flex_routes), (rigid, rigid_routes)],
                             single("input", reserve_rigid=True), limits)
        by = {it.order_code: it for it in res.items}
        self.assertEqual(by["RIGID"].shifted_days, 0)
        self.assertEqual(by["RIGID"].overflow_capacity, 0)
        self.assertEqual(by["FLEX"].shifted_days, 17)

    def test_without_reserve_flexible_takes_slot_and_rigid_overflows(self):
        flex, rigid, flex_routes, rigid_routes = self._pair()
        limits = {"point:郑州仓": 1}
        res = _solve([(flex, flex_routes), (rigid, rigid_routes)],
                             single("input", reserve_rigid=False), limits)
        by = {it.order_code: it for it in res.items}
        self.assertEqual(by["FLEX"].shifted_days, 18)      # FLEX 占走 12-19
        self.assertGreater(by["RIGID"].overflow_capacity, 0)
        self.assertIn(REASON_CAP_OVER, by["RIGID"].reasons)


class ParetoAndTrimTest(unittest.TestCase):
    RS = [
        ("A", "R", 10, 5), ("B", "R", 99, 1), ("C", "W", 50, 3), ("D", "W", 40, 4),
        ("E", "S", 80, 6), ("F", "R", 60, 2), ("G", "S", 70, 5),
    ]

    def _routes(self):
        return [route(rcd, mode=m, cost=c, otd=o) for rcd, m, c, o in self.RS]

    def test_pareto_front_kept_and_dropped_recorded(self):
        rep = {}
        kept = retain_routes(self._routes(), limit=6, report=rep)
        rcds = [r.rcd for r in kept]
        self.assertEqual(len(kept), 6)
        # 保底：最便宜 A / 最快 B / 每方式最便宜（W→D, S→E）；Pareto 前沿补 C(50,3)、F(60,2)
        for x in ("A", "B", "D", "G", "C", "F"):
            self.assertIn(x, rcds)
        dropped = {d["rcd"]: d["reason"] for d in rep["dropped"]}
        self.assertEqual(set(dropped), {"E"})
        self.assertEqual(dropped["E"], "dominated")
        self.assertEqual(set(rep["kept"]), set(rcds))

    def test_trim_records_in_result(self):
        o = order("T1")
        res = _solve([(o, self._routes())], single(candidate_limit=6))
        self.assertEqual(res.stats["candidate_trim"]["orders_trimmed"], 1)
        self.assertEqual(res.stats["candidate_trim"]["dropped_routes"], 1)
        self.assertEqual(res.stats["candidate_trim"]["by_reason"], {"dominated": 1})
        self.assertEqual(res.trims[0]["order_code"], "T1")
        self.assertEqual(res.trims[0]["dropped"][0]["rcd"], "E")


class WidenOnLateTest(unittest.TestCase):
    def _case(self):
        o = order("W1", avail=datetime(2026, 12, 1, 9, 0, tzinfo=CST),
                  smil=datetime(2026, 12, 5, 9, 0, tzinfo=CST))
        slow = route("SLOW", mode="R", otd=30.0, cost=10)     # 最便宜但迟到 26 天
        fast = route("FAST", mode="W", otd=1.0, cost=100)     # 被裁掉，但能按时
        return o, [slow, fast]

    def test_trimmed_order_stays_late_when_widen_off(self):
        o, rs = self._case()
        res = _solve([(o, rs)], single(candidate_limit=1, widen_on_late=False))
        it = res.items[0]
        self.assertEqual(it.status, STATUS_LATE)
        self.assertEqual(it.route.rcd, "SLOW")

    def test_widen_on_late_recovers_trimmed_route(self):
        o, rs = self._case()
        # limit=1 只留最便宜 SLOW（迟到）；放宽召回用全量路线重试 → 找回 FAST
        res = _solve([(o, rs)], single(candidate_limit=1, widen_on_late=True))
        it = res.items[0]
        self.assertEqual(it.status, STATUS_ON_TIME)
        self.assertEqual(it.route.rcd, "FAST")
        self.assertEqual(res.stats["widen_fixed"], 1)


if __name__ == "__main__":
    unittest.main()


class UrgencyOrderTest(unittest.TestCase):
    """紧急度四档（公路/铁路两把尺）：公路急 → 铁路急公路宽 → 不能铁路公路宽 → 都宽 → 都赶不上。"""

    def _prepared(self, pairs, pol):
        book = ResourceBook.from_limits({})
        out = []
        for o, routes in pairs:
            w = resolve_window(o, hard=False, mode=pol.deadline_mode,
                               cutoff_hour=pol.late_cutoff_hour, shift_hours=pol.late_shift_hours)
            out.append(_prepare(o, retain_routes(routes, pol.candidate_limit), w, pol))
        return out, book

    def test_tiers_and_order(self):
        smil = datetime(2026, 12, 20, 10, 0, tzinfo=CST)
        early = datetime(2026, 12, 10, 9, 0, tzinfo=CST)

        def mk(code, avail, otd_r, otd_w):
            return order(code, avail=avail, smil=smil), [
                route("R-" + code, mode="R", otd=otd_r),
                route("W-" + code, mode="W", otd=otd_w),
            ]

        pairs = [
            mk("T4_LOOSE", early, 1.0, 1.0),                      # 公路 9 天、铁路 9 天 → 都宽
            mk("T2_RAIL_TIGHT", early, 1.0, 6.0),                 # 公路 9 天、铁路 4 天 → 铁路急
            mk("T5_HOPELESS", datetime(2026, 12, 25, 9, 0, tzinfo=CST), 1.0, 1.0),  # 倒挂
            mk("T1_ROAD_TIGHT", datetime(2026, 12, 18, 9, 0, tzinfo=CST), 1.0, 1.5),  # 公路 1 天
            mk("T3_NO_RAIL", early, 1.0, 12.0),                   # 铁路赶不上
        ]
        pol = SchedulePolicy(priority_mode="urgency", priority_trials=(), improve_passes=0)
        prepared, book = self._prepared(pairs, pol)
        tiers = {prepared[i]["order"].order_code: _urgency_tier(prepared[i], pol.urgency_threshold_days)
                 for i in range(len(prepared))}
        self.assertEqual(tiers, {"T1_ROAD_TIGHT": 1, "T2_RAIL_TIGHT": 2, "T3_NO_RAIL": 3,
                                 "T4_LOOSE": 4, "T5_HOPELESS": 5})
        idx = _priority_order(prepared, pol, book, "urgency")
        got = [prepared[i]["order"].order_code for i in idx]
        # 同档内按船离港早 → 再按单号；这里五档各 1 单，顺序应严格按 1→5
        self.assertEqual(got, ["T1_ROAD_TIGHT", "T2_RAIL_TIGHT", "T3_NO_RAIL",
                               "T4_LOOSE", "T5_HOPELESS"])
