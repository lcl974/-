# -*- coding: utf-8 -*-
"""v1.4 提速单测：精简选项（lean）/ 槽位模板快路径（fast_path）与慢路径逐单等价。"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import unittest

from omniroute_algo.entities import Order, Route, Segment


from omniroute_algo.scheduler import SchedulePolicy, solve_schedule


def _solve(order_routes, policy=None, limits=None, **kw):
    """历史机制测试：固定逐单口径（chunk_size=1），不受主入口默认聚合近似影响。"""
    kw.setdefault("chunk_size", 1)
    return solve_schedule(order_routes, policy, limits, **kw)


CST = timezone(timedelta(hours=8))


def order(code, *, avail=datetime(2026, 12, 1, 9, 0, tzinfo=CST),
          smil=datetime(2026, 12, 20, 10, 0, tzinfo=CST), city="郑州", dcity="上海"):
    return Order(order_code=code, available_time=avail, real_mode="R", src_city=city,
                 dest_city=dcity, src_wh=city + "仓", dest_wh=dcity + "港",
                 smil_leaving_time=smil)


def route(rcd, mode="R", otd=2.0, cost=100, src="郑州仓", dst="上海港", city="郑州", dcity="上海"):
    return Route(rcd=rcd, trans_mode=mode, src_city=city, dest=dst, segments=(
        Segment(seq=1, line_code="TPL-" + rcd, src_name=src, src_city=city,
                dest_name=dst, dest_city=dcity, trans_mode=mode,
                otd_days=otd, cost=Decimal(str(cost))),
    ))


def sig(res):
    return [(it.order_code, it.status, it.route.rcd if it.route else None,
             str(it.dispatch), str(it.arrival), it.shifted_days, round(it.late_hours, 6),
             str(it.freight), str(it.holding_cost), str(it.congestion_cost),
             round(it.overflow_capacity, 4), round(it.overflow_storage, 4),
             it.holding_days, tuple(it.reasons)) for it in res.items]


def single(**kw):
    base = dict(priority_mode="input", priority_trials=(), improve_passes=0)
    base.update(kw)
    return SchedulePolicy(**base)


class LeanAndFastPathEquivalenceTest(unittest.TestCase):
    def _pairs(self, n=12):
        out = []
        for i in range(n):
            o = order(f"O{i:02d}", smil=datetime(2026, 12, 14, 10, 0, tzinfo=CST))
            routes = [route("R1", "R", 2.0, 100), route("W1", "W", 3.0, 80),
                      route("R2", "R", 3.5, 90)]
            out.append((o, routes))
        return out

    def _assert_same(self, pairs, limits, **base_kw):
        slow = _solve(pairs, single(lean_options=False, fast_path=False, **base_kw), limits)
        lean = _solve(pairs, single(lean_options=True, fast_path=False, **base_kw), limits)
        fast = _solve(pairs, single(lean_options=True, fast_path=True, **base_kw), limits)
        self.assertEqual(sig(slow), sig(lean), "精简选项改变了逐单结果")
        self.assertEqual(sig(slow), sig(fast), "槽位模板快路径改变了逐单结果")
        for other in (lean, fast):
            self.assertEqual(slow.objective_key(), other.objective_key())
            self.assertEqual(slow.stats["slot_over"], other.stats["slot_over"])
            # 缺口/兜底清单的「池集合」须一致（hits 计数口径：快路径只在解析时登记，不逐次累加）
            self.assertEqual({(g["kind"], g["key"]) for g in slow.data_gaps},
                             {(g["kind"], g["key"]) for g in other.data_gaps})
            self.assertEqual(slow.fallbacks, other.fallbacks)
        return slow, fast

    def test_tight_capacity_with_congestion_and_overflow(self):
        """池子很紧（大量日被超占/加价）→ 主方案脏、走展开分支，仍与全量枚举逐单一致。"""
        limits = {"point:郑州仓": 4, "storage:郑州仓": 20, "storage:上海港": 25,
                  "city-road:郑州": 6}
        self._assert_same(self._pairs(), limits)

    def test_city_fallback_and_gap(self):
        """仓级缺数据 → 城市兜底（city-point/city-storage）；两级皆缺 → 缺口清单也须一致。"""
        limits = {"city-point:郑州": 5, "city-storage:郑州": 20, "city-storage:上海": 30}
        slow, _ = self._assert_same(self._pairs(6), limits)
        self.assertTrue(slow.fallbacks)
        self.assertTrue(any(f["key"] == "point:郑州仓" and f["fallback"] == "city-point:郑州"
                            for f in slow.fallbacks))
        self.assertTrue(any(g["key"] == "city-road:郑州" for g in slow.data_gaps))

    def test_improve_passes_and_rigid_reserve(self):
        """带 1-opt 改进 + 刚性预留（v1.3 机制）+ 快路径，仍逐单一致。"""
        pairs = self._pairs()
        # 加一单只有 1 条路线的刚性单
        rigid = order("RIGID", avail=datetime(2026, 12, 13, 9, 0, tzinfo=CST))
        pairs.append((rigid, [route("R1", "R", 1.0, 100)]))
        limits = {"point:郑州仓": 5, "storage:郑州仓": 20, "storage:上海港": 25}
        self._assert_same(pairs, limits, improve_passes=1)

    def test_candidate_trim_and_widen(self):
        """候选裁到 1 条（触发裁剪记录与放宽召回）+ 快路径。"""
        limits = {"point:郑州仓": 5, "storage:郑州仓": 20, "storage:上海港": 25}
        pairs = self._pairs(8)
        slow, fast = self._assert_same(pairs, limits, candidate_limit=1, widen_on_late=True)
        self.assertGreater(slow.stats["candidate_trim"]["orders_trimmed"], 0)
        self.assertEqual(slow.stats["candidate_trim"], fast.stats["candidate_trim"])
        self.assertEqual(len(slow.trims), len(fast.trims))

    def test_tightness_and_code_priority_with_fast_path(self):
        """tightness 排序的运力需求估算走模板快路径，排序结果/逐单结果须一致。"""
        pairs = self._pairs(10)
        limits = {"point:郑州仓": 5, "storage:郑州仓": 18, "storage:上海港": 22}
        for mode in ("tightness", "code", "deadline", "slack"):
            slow = _solve(pairs, SchedulePolicy(priority_mode=mode, priority_trials=(),
                                                        improve_passes=0, lean_options=False,
                                                        fast_path=False), limits)
            fast = _solve(pairs, SchedulePolicy(priority_mode=mode, priority_trials=(),
                                                        improve_passes=0, lean_options=True,
                                                        fast_path=True), limits)
            self.assertEqual(sig(slow), sig(fast), f"排序 {mode} 下快路径结果不一致")

    def test_fast_path_flags_in_stats(self):
        res = _solve(self._pairs(3), single(), {"point:郑州仓": 5})
        self.assertEqual(res.stats["solver"], "v1.5")
        self.assertTrue(res.stats["lean_options"])
        self.assertTrue(res.stats["fast_path"])
        self.assertFalse(res.stats["parallel_trials"])


if __name__ == "__main__":
    unittest.main()
