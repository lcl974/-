"""产能池必须按「消耗该资源的那一段」取键（2026-12-14 修 H6 城市公路闸漏拦）。

契约来源：`omniroute_algo.capacity.requirements()` 与 `omniroute.audit._demand()` 一直按段记账
（R 段记 `city-road:出发城市`、非 R 段记 `point:出发节点/到达节点`）。solverbox 原来按
**路由整体** `trans_mode` 与 `rp.dest` 取键，于是：

- 公铁联运（路由口径 W）的首段公路拖车吃不到城市公路额度；
- 运到站后还接着公路派送的路由，到达站台按 `rp.dest`（最终收货仓）去查，查不到额度。

实测后果（计划 8084 标准档）：郑州 2026-11-08 公路出发 2,630 台 / 额度 600，
其中纯公路路由恰好 600、联运首段 2,030 全裸；前场站到达 1,100 / 580。
"""
import os
import sys
import unittest
from datetime import datetime, timedelta

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from solverbox.solvers import (_capacity_terms, _seg_pools, solve_a2_mincost,   # noqa: E402
                               solve_a3_milp, solve_a5_cpsat)
from solverbox.types import Dataset, Order, RoutePlan, TplSegment               # noqa: E402

D0 = datetime(2026, 11, 8, 0, 0)


def seg(tpl, src, dst, mode, otd, src_city="", cost=100.0):
    return TplSegment(tpl=tpl, src_wh=src, src_city=src_city or src, dest_wh=dst,
                      dest_city=dst, trans_mode=mode, otd_days=otd, cost=cost,
                      kilo=300.0, src_row=1)


class SegPoolsTest(unittest.TestCase):
    def test_day_offsets_chain_by_otd(self):
        rp = RoutePlan(rcd="R1", rc="RC1", src_city="郑州市", dest="上海",
                       trans_mode="W", declared_split="整",
                       segments=[seg("T1", "郑州名威二库", "郑州圃田站", "R", 1.0, "郑州市"),
                                 seg("T2", "郑州圃田站", "前场站", "W", 2.0, "郑州市"),
                                 seg("T3", "前场站", "上海仓", "R", 1.0, "厦门市")])
        rows = _seg_pools(rp, D0)
        self.assertEqual([(s.tpl, out.day, inn.day) for s, out, inn in rows],
                         [("T1", 8, 9), ("T2", 9, 11), ("T3", 11, 12)])


class CapacityTermsTest(unittest.TestCase):
    city_caps = {("郑州市", "R", "", ""): 600.0, ("厦门市", "R", "", ""): 300.0}

    def test_pure_road_keeps_one_city_term_at_dispatch(self):
        """纯公路路由与改造前完全一致：只有一条 (出发城市, R, 发运日)。"""
        rp = RoutePlan(rcd="R1", rc="RC1", src_city="郑州市", dest="上海", trans_mode="R",
                       declared_split="整",
                       segments=[seg("T1", "郑州名威二库", "上海仓", "R", 2.0, "郑州市")])
        terms = _capacity_terms(rp, D0, "上海", self.city_caps, {}, {})
        self.assertEqual(terms, [("city", ("郑州市", "R", "2026-11-08"), 600.0)])

    def test_multimodal_drayage_shares_origin_city_pool(self):
        """联运首段公路必须吃出发城市的公路额度（改造前这里查的是 W，恒为 None）。"""
        rp = RoutePlan(rcd="R2", rc="RC1", src_city="郑州市", dest="上海", trans_mode="W",
                       declared_split="整",
                       segments=[seg("T1", "郑州名威二库", "郑州圃田站", "R", 1.0, "郑州市"),
                                 seg("T2", "郑州圃田站", "前场站", "W", 2.0, "郑州市")])
        terms = _capacity_terms(rp, D0, "上海", self.city_caps, {}, {})
        self.assertIn(("city", ("郑州市", "R", "2026-11-08"), 600.0), terms)

    def test_final_mile_road_counts_against_arrival_city(self):
        """末段公路出的是到达城市的马路，也算该城市公路额度。"""
        rp = RoutePlan(rcd="R3", rc="RC1", src_city="郑州市", dest="上海", trans_mode="W",
                       declared_split="整",
                       segments=[seg("T1", "郑州名威二库", "郑州圃田站", "R", 1.0, "郑州市"),
                                 seg("T2", "郑州圃田站", "前场站", "W", 2.0, "郑州市"),
                                 seg("T3", "前场站", "上海仓", "R", 1.0, "厦门市")])
        terms = _capacity_terms(rp, D0, "上海", self.city_caps, {}, {})
        self.assertIn(("city", ("厦门市", "R", "2026-11-11"), 300.0), terms)

    def test_arrival_station_keyed_by_segment_not_route_dest(self):
        """到达站台要按**铁路段的到达站**记账，不能用 rp.dest（末端收货仓查不到额度）。"""
        rp = RoutePlan(rcd="R3", rc="RC1", src_city="郑州市", dest="上海仓", trans_mode="W",
                       declared_split="整",
                       segments=[seg("T1", "郑州名威二库", "郑州圃田站", "R", 1.0, "郑州市"),
                                 seg("T2", "郑州圃田站", "前场站", "W", 2.0, "郑州市"),
                                 seg("T3", "前场站", "上海仓", "R", 1.0, "厦门市")])
        terms = _capacity_terms(rp, D0, "上海仓", None,
                                {"郑州圃田站": 1160.0}, {"前场站": 580.0})
        kinds = {(k, key) for k, key, _ in terms}
        # 铁路段在首段公路（8 日出发、9 日到站）之后出发 ⇒ 发运站台记 9 日；到达记 11 日
        self.assertIn(("station_out", ("郑州圃田站", "2026-11-09")), kinds)
        self.assertIn(("station_in", ("前场站", "2026-11-11")), kinds)
        self.assertNotIn(("station_in", ("上海仓", "2026-11-12")), kinds)

    def test_unconfigured_pool_yields_no_term(self):
        rp = RoutePlan(rcd="R1", rc="RC1", src_city="郑州市", dest="上海", trans_mode="R",
                       declared_split="整",
                       segments=[seg("T1", "郑州名威二库", "上海仓", "R", 2.0, "郑州市")])
        self.assertEqual(_capacity_terms(rp, D0, "上海", None, {}, {}), [])


class SharedCityPoolSolveTest(unittest.TestCase):
    """同城同日、一条纯公路 + 一条公铁联运，城市公路额度=1 → 三档都只能安排 1 台。

    改造前三档只拦纯公路那条（联运的 key 是 W，查不到 R 额度），会安排 2 台。
    """

    def _ds(self):
        road = RoutePlan(rcd="ROAD", rc="RC1", src_city="郑州市", dest="上海",
                         trans_mode="R", declared_split="整",
                         segments=[seg("T1", "郑州名威二库", "上海仓", "R", 2.0, "郑州市", 100.0)])
        multi = RoutePlan(rcd="MULTI", rc="RC2", src_city="郑州市", dest="上海",
                          trans_mode="W", declared_split="整",
                          segments=[seg("T1", "郑州名威二库", "郑州圃田站", "R", 1.0, "郑州市", 60.0),
                                    seg("T2", "郑州圃田站", "前场站", "W", 2.0, "郑州市", 150.0),
                                    seg("T3", "前场站", "上海仓", "R", 1.0, "厦门市", 60.0)])
        orders = [Order(order_code=f"O{i}", available_time=D0, src_province="河南",
                        src_city="郑州市", src_wh="郑州名威二库", dest_province="上海",
                        dest_city="上海", dest_wh="上海", real_mode="R",
                        vesselvoyage="V1",
                        smil_leaving_time=datetime(2026, 12, 20, 10, 0),
                        departure_base="郑州市", arrival_base="上海", cost=1.0,
                        src_out_time=None, dest_in_time=None) for i in (1, 2)]
        return Dataset(data_version="t", file_name="t", orders=orders,
                       routes={"ROAD": road, "MULTI": multi}, quarantined=set(), issues=[],
                       station_capacity=[], node_capacity=[])

    def _assert_one(self, fn):
        ds = self._ds()
        res = fn(ds, run_id="t", capacity=True, city_caps={("郑州市", "R", "", ""): 1.0})
        self.assertEqual(len(res.assigned), 1, f"{res.algorithm} 未共享城市公路池")
        usage = {(u["city"], u["mode"]): u["units"] for u in res.city_day_usage}
        self.assertEqual(usage.get(("郑州市", "R")), 1)

    def test_a2_mincost(self):
        self._assert_one(solve_a2_mincost)

    def test_a3_milp(self):
        self._assert_one(solve_a3_milp)

    def test_a5_cpsat(self):
        self._assert_one(solve_a5_cpsat)


if __name__ == "__main__":
    unittest.main()
