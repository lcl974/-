"""求解层的路线匹配必须**严格到起运仓**（2026-12-14 收束后补的护栏）。

背景：订单 ↔ 路线的匹配键定案为 **「起运仓 + 目的地」**，且三处必须同键 ——
页面 `omni.RouteIndex.lane`、核查 `audit.lane_of` / `build_lane_index`、
求解 `solverbox.solvers._route_eligible`。三处均只认**严格仓级**：
`起运仓 ∧ 目的仓` 都非空才算有层级，否则一律无候选（v3 起 `wh_city` / `city_dest` /
`city` 三级回落已整个删除，见 REQ-20261215-001 A1）。本轮为「放宽」而做过的城市层回落已全部回退。

为什么必须钉死：一旦有人把求解侧退回城市层，**同城别仓的线路会被当成该订单的候选**——
而它更便宜时会直接顶替正确线路，计划员看到的是「排上了，但不是这个仓发的」，
硬约束核查（H1 候选合法性）也不报（因为核查侧还是仓级，只是拿不到这条 pon）。
计划 8084 实测：仓级无起点线路的 5,324 单必须如实报 NO_ROUTE，不许偷偷借同城别仓的线。

这里用「同城别仓、且更便宜」的诱饵路线做判别：只要求解侧退回城市层，它就会赢。
"""
import os
import sys
import unittest
from datetime import datetime

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from solverbox.solvers import (                                               # noqa: E402
    _order_lane, _route_eligible, _route_lane,
    solve_a1_greedy, solve_a3_milp, solve_a5_cpsat,
)
from solverbox.types import Dataset, Order, RoutePlan, TplSegment              # noqa: E402

D0 = datetime(2026, 11, 8, 0, 0)
SMIL = datetime(2026, 12, 20, 10, 0)

WH_MINE = "郑州名威二库"        # 订单的起运仓
WH_OTHER = "郑州名威一库"       # **同一个城市**的另一个仓 —— 只有城市层才认它
CITY = "郑州市"
DEST = "上海站"


def seg(tpl, src, dst, mode, otd, cost):
    return TplSegment(tpl=tpl, src_wh=src, src_city=CITY, dest_wh=dst,
                      dest_city="上海市", trans_mode=mode, otd_days=otd, cost=cost,
                      kilo=100.0, src_row=1)


def order(code, *, src_wh=WH_MINE):
    return Order(order_code=code, available_time=D0, src_province="河南",
                 src_city=CITY, src_wh=src_wh, dest_province="上海",
                 dest_city="上海市", dest_wh=DEST, real_mode="R", vesselvoyage="V1",
                 smil_leaving_time=SMIL, departure_base=CITY, arrival_base="上海市",
                 cost=0.0, src_out_time=None, dest_in_time=None)


def route(rcd, *, src_wh, cost):
    """单段公路线：起点就是 `src_wh`（所以 `RoutePlan.src_wh` == 段起点）。"""
    return RoutePlan(rcd=rcd, rc="RC", src_city=CITY, dest=DEST, trans_mode="R",
                     declared_split="整",
                     segments=[seg(f"{rcd}_A", src_wh, DEST, "R", 2.0, cost)])


def dataset(orders, routes):
    ds = Dataset(data_version="t", file_name="t", orders=orders, routes=routes,
                 quarantined=set(), issues=[], station_capacity=[], node_capacity=[])
    ds.capacity_defaults = {}
    return ds


class LaneKeyTest(unittest.TestCase):
    """匹配键的定义本身。"""

    def test_route_lane_is_src_wh_plus_dest(self):
        rp = route("R1", src_wh=WH_MINE, cost=1.0)
        self.assertEqual(_route_lane(rp), (WH_MINE, DEST))
        self.assertEqual(rp.src_wh, WH_MINE, "RoutePlan.src_wh 必须等于首段起点")

    def test_order_lane_is_src_wh_plus_dest_wh(self):
        self.assertEqual(_order_lane(order("O1")), (WH_MINE, DEST))

    def test_eligible_only_on_same_src_wh(self):
        o = order("O1")
        self.assertTrue(_route_eligible(route("R1", src_wh=WH_MINE, cost=1.0), o))
        # 同城别仓 —— 城市层会认，仓级不认
        self.assertFalse(_route_eligible(route("R2", src_wh=WH_OTHER, cost=1.0), o))

    def test_empty_src_wh_matches_nothing(self):
        o = order("O1", src_wh="")     # 8084 实测有 1,827 单是这种
        self.assertEqual(_order_lane(o), ("", DEST))
        self.assertFalse(_route_eligible(route("R1", src_wh=WH_MINE, cost=1.0), o))


class SameCityOtherWarehouseIsNotACandidateTest(unittest.TestCase):
    """三档都必须只认仓级 —— 同城别仓的（更便宜的）线路不许顶上来。"""

    def test_all_tiers_pick_the_same_warehouse_even_when_dearer(self):
        # 诱饵更便宜（1.0 vs 100.0）：退回城市层就会选它。
        ds = dataset([order("O1")], {"MINE": route("MINE", src_wh=WH_MINE, cost=100.0),
                                     "OTHER": route("OTHER", src_wh=WH_OTHER, cost=1.0)})
        for fn in (solve_a1_greedy, solve_a3_milp, solve_a5_cpsat):
            with self.subTest(algorithm=fn.__name__):
                res = fn(ds, run_id="t")
                self.assertEqual([d.rcd for d in res.assigned], ["MINE"],
                                 "同城别仓的线路被当成候选 = 求解层退回城市层")
                self.assertEqual(res.unassigned, [])

    def test_all_tiers_report_no_route_when_only_other_warehouse_exists(self):
        ds = dataset([order("O1")], {"OTHER": route("OTHER", src_wh=WH_OTHER, cost=1.0)})
        for fn in (solve_a1_greedy, solve_a3_milp, solve_a5_cpsat):
            with self.subTest(algorithm=fn.__name__):
                res = fn(ds, run_id="t")
                self.assertEqual(res.assigned, [],
                                 "仓级无起点线路 ⇒ 必须如实空排，不许借同城别仓的线")
                self.assertEqual(len(res.unassigned), 1)
                u = res.unassigned[0]
                self.assertEqual(u.reason_code, "NO_ROUTE")
                self.assertEqual(u.candidate_route_count, 0,
                                 "候选数必须为 0 —— 别按城市算了")

    def test_no_route_message_names_the_warehouse_not_the_city(self):
        """拒因文案要说**起运仓**：说城市会让计划员照着城市去找线路，找错方向。"""
        ds = dataset([order("O1")], {"OTHER": route("OTHER", src_wh=WH_OTHER, cost=1.0)})
        res = solve_a1_greedy(ds, run_id="t")
        desc = res.unassigned[0].reason_desc
        self.assertIn(WH_MINE, desc, f"文案应含起运仓名：{desc!r}")
        self.assertNotIn(f"（{CITY}", desc, f"文案不该退成城市级口径：{desc!r}")


class EmptySrcWhCannotBeRescuedByCityTest(unittest.TestCase):
    """起运仓为空 = 没有匹配键 ⇒ 无候选（不许拿城市蒙一个仓出来）。"""

    def test_blank_src_wh_is_no_route_even_with_same_city_routes(self):
        ds = dataset([order("O1", src_wh="")], {"OTHER": route("OTHER", src_wh=WH_OTHER, cost=1.0)})
        for fn in (solve_a1_greedy, solve_a3_milp, solve_a5_cpsat):
            with self.subTest(algorithm=fn.__name__):
                res = fn(ds, run_id="t")
                self.assertEqual(res.assigned, [])
                self.assertEqual(res.unassigned[0].reason_code, "NO_ROUTE")
                self.assertEqual(res.unassigned[0].candidate_route_count, 0)


if __name__ == "__main__":
    unittest.main()
