# -*- coding: utf-8 -*-
"""v1.2 排程器单测：1-opt 改进阶段 / 全局一致接受 / 多起点择优 / 拥挤比例加价 / 结算自洽。"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import unittest

from omniroute_algo.entities import Order, Route, Segment


from omniroute_algo.scheduler import (SchedulePolicy, solve_schedule,
                                      STATUS_ON_TIME, REASON_CAP_OVER)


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


def route(rcd="R1", *, mode="R", otd=1.0, cost=100, src="郑州仓", dst="上海港"):
    return Route(rcd=rcd, trans_mode=mode, src_city="郑州", dest="上海港", segments=(
        Segment(seq=1, line_code="TPL-" + rcd, src_name=src, src_city="郑州",
                dest_name=dst, dest_city="上海", trans_mode=mode,
                otd_days=otd, cost=Decimal(str(cost))),
    ))


class ImprovePassTest(unittest.TestCase):
    def test_improve_moves_flexible_order_to_free_scarce_slot(self):
        # 两单抢同一天「郑州仓」1 台/日：FLEX 可提前一天走，RIGID 只能当天走。
        # 输入顺序 FLEX 先 → 贪心 FLEX 占 JIT 当天，RIGID 只能超容；
        # 1-opt 把 FLEX 往前挪一天（d_over=-1）→ 两单都不超容。
        flex = order("FLEX", avail=datetime(2026, 12, 1, 9, 0, tzinfo=CST),
                     smil=datetime(2026, 12, 5, 9, 0, tzinfo=CST))
        rigid = order("RIGID", avail=datetime(2026, 12, 4, 9, 0, tzinfo=CST),
                      smil=datetime(2026, 12, 5, 9, 0, tzinfo=CST))
        limits = {"point:郑州仓": 1}
        pairs = [(flex, [route("R1", otd=1.0)]), (rigid, [route("R1", otd=1.0)])]

        g0 = _solve(pairs, SchedulePolicy(priority_mode="input", improve_passes=0, priority_trials=()), limits)
        self.assertGreater(g0.stats["slot_over"]["capacity"], 0.0)
        # 结算口径：同一超容槽位上的单按占用分摊超量（2 单各 0.5 台·日）→ 2 单都被标记
        self.assertEqual(g0.stats["with_overflow_capacity"], 2)

        g1 = _solve(pairs, SchedulePolicy(priority_mode="input", improve_passes=1, priority_trials=()), limits)
        self.assertEqual(g1.stats["slot_over"]["capacity"], 0.0)
        self.assertEqual(g1.stats["with_overflow_capacity"], 0)
        by = {it.order_code: it for it in g1.items}
        self.assertEqual(by["FLEX"].dispatch.date().isoformat(), "2026-12-03")
        self.assertEqual(by["RIGID"].dispatch.date().isoformat(), "2026-12-04")

    def test_improve_does_not_worsen_late_or_overflow(self):
        # 刚性：只留一条能按时路线 + 极紧池；改进阶段不得把按时单变成迟到单
        o = order(smil=datetime(2026, 12, 10, 9, 0, tzinfo=CST))
        res0 = _solve([(o, [route("R1", otd=1.0)])],
                              SchedulePolicy(improve_passes=0), {"point:郑州仓": 1})
        res2 = _solve([(o, [route("R1", otd=1.0)])],
                              SchedulePolicy(improve_passes=2), {"point:郑州仓": 1})
        self.assertEqual(res2.stats["late"], res0.stats["late"])
        self.assertLessEqual(res2.stats["slot_over"]["capacity"],
                             res0.stats["slot_over"]["capacity"])
        self.assertEqual(res2.items[0].status, STATUS_ON_TIME)

    def test_settled_item_totals_equal_slot_over(self):
        o1 = order("A", smil=datetime(2026, 12, 5, 9, 0, tzinfo=CST))
        o2 = order("B", smil=datetime(2026, 12, 5, 9, 0, tzinfo=CST))
        res = _solve([(o1, [route("R1")]), (o2, [route("R1")])],
                             SchedulePolicy(improve_passes=1), {"point:郑州仓": 1})
        so = res.stats["slot_over"]
        cap_sum = sum(it.overflow_capacity for it in res.items)
        sto_sum = sum(it.overflow_storage for it in res.items)
        self.assertAlmostEqual(cap_sum, so["capacity"], places=6)
        self.assertAlmostEqual(sto_sum, so["storage"], places=6)


class MultiStartTest(unittest.TestCase):
    def test_trials_pick_best_objective(self):
        # 2 天窗口、每天 1 台；3 单里 1 单只有当天能走（RIGID），2 单弹性。
        # 多起点（tightness+slack）结果目标不劣于任一单口径
        day = datetime(2026, 12, 5, 9, 0, tzinfo=CST)
        o1 = order("F1", avail=datetime(2026, 12, 1, 9, 0, tzinfo=CST), smil=day)
        o2 = order("F2", avail=datetime(2026, 12, 1, 9, 0, tzinfo=CST), smil=day)
        o3 = order("RIGID", avail=datetime(2026, 12, 4, 9, 0, tzinfo=CST), smil=day)
        pairs = [(o1, [route("R1")]), (o2, [route("R1")]), (o3, [route("R1")])]
        limits = {"point:郑州仓": 1}
        single = _solve(pairs, SchedulePolicy(improve_passes=0, priority_mode="input", priority_trials=()), limits)
        multi = _solve(pairs, SchedulePolicy(improve_passes=0,
                                                     priority_trials=("input", "tightness")), limits)
        self.assertLessEqual(multi.objective_key()[:4], single.objective_key()[:4])
        self.assertEqual(len(multi.stats["trials"]), 2)
        modes = {t["mode"] for t in multi.stats["trials"]}
        self.assertEqual(modes, {"input", "tightness"})


class CongestionPricingTest(unittest.TestCase):
    def test_flat_congestion_kicks_in_after_half(self):
        # 池 2 台/日、2 单都只能当天发（无别的日子可躲）：结算后每单看到「除自己外
        # 1/2=50%」→ 都按 1 档加价 50；池放到 4 台/日 → 每单看到 1/4=25% → 不加价
        o1 = order("A", avail=datetime(2026, 12, 4, 9, 0, tzinfo=CST),
                   smil=datetime(2026, 12, 5, 9, 0, tzinfo=CST))
        o2 = order("B", avail=datetime(2026, 12, 4, 9, 0, tzinfo=CST),
                   smil=datetime(2026, 12, 5, 9, 0, tzinfo=CST))
        res = _solve([(o1, [route("R1")]), (o2, [route("R1")])],
                             SchedulePolicy(improve_passes=0, priority_mode="input", priority_trials=()),
                             {"point:郑州仓": 2})
        by = {it.order_code: it for it in res.items}
        self.assertEqual(by["A"].congestion_cost, Decimal("50"))
        self.assertEqual(by["B"].congestion_cost, Decimal("50"))
        # 池放到 4 台/日：每单看到 1/4=25% < 50% → 不加价
        res2 = _solve([(o1, [route("R1")]), (o2, [route("R1")])],
                              SchedulePolicy(improve_passes=0, priority_mode="input", priority_trials=()),
                              {"point:郑州仓": 4})
        self.assertEqual(sum((it.congestion_cost for it in res2.items), Decimal("0")),
                         Decimal("0"))

    def test_rate_congestion_proportional_to_freight(self):
        o1 = order("A", avail=datetime(2026, 12, 4, 9, 0, tzinfo=CST),
                   smil=datetime(2026, 12, 5, 9, 0, tzinfo=CST))
        o2 = order("B", avail=datetime(2026, 12, 4, 9, 0, tzinfo=CST),
                   smil=datetime(2026, 12, 5, 9, 0, tzinfo=CST))
        pol = SchedulePolicy(improve_passes=0, priority_mode="input",
                             congestion_surcharge=Decimal("0"),
                             congestion_rate=Decimal("0.05"))
        res = _solve([(o1, [route("R1", cost=200)]), (o2, [route("R1", cost=200)])],
                             pol, {"point:郑州仓": 2})
        by = {it.order_code: it for it in res.items}
        self.assertEqual(by["A"].congestion_cost, Decimal("10.00"))   # 200×5%×1 档
        self.assertEqual(by["B"].congestion_cost, Decimal("10.00"))


if __name__ == "__main__":
    unittest.main()
