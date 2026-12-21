"""内核三档的两条硬不变量（2026-12-14 挖出缺陷后补的回归）。

**一、铁路优先的「两段字典序」必须真解两次。**
A3（MILP）写的是 `setObjective(orig_obj)` + `prob.solve(solver)`；A5（CP-SAT）漏了第二次
`Solve(m)` —— CP-SAT 的 `Minimize` **只覆盖目标、不触发求解**，于是 optimal 档返回的是第一段
「铁路最多」的解，**成本目标从未生效**。计划 8084 实测：A5 排 7,713 单 vs A3 排 11,551 单
（铁路都是 5,795，差别全在公路单上）。这里用「调用计数」把它钉死（比断言安排数稳：
第一段的解在平局时有多个最优解，哪个被返回取决于求解器内部顺序）。

**二、额度重查必须带同一个 `default=` 兜底。**
`_capacity_terms` 出键时对「点表没配行」的城市/站台用缺省额度兜底，建约束时若不带着
同一个 default 重查：A5 拿到 `None` ⇒ `int(None)` **崩**；A3 更阴 —— `rhs=None` 被
**PuLP 当成 0** ⇒ 约束变成 `sum(台数) ≤ 0`，整池卡死排不上（不报错、不算违规，
只是莫名少排；8084 实测少 1,007 单）。所以这里钉「缺行节点也按缺省额度拦住」。
"""
import os
import sys
import unittest
from datetime import datetime

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from ortools.sat.python import cp_model                                       # noqa: E402

from solverbox.solvers import solve_a3_milp, solve_a5_cpsat                   # noqa: E402
from solverbox.types import Dataset, Order, RoutePlan, TplSegment             # noqa: E402

D0 = datetime(2026, 11, 8, 0, 0)
SMIL = datetime(2026, 12, 20, 10, 0)


def seg(tpl, src, dst, mode, otd, src_city, cost):
    return TplSegment(tpl=tpl, src_wh=src, src_city=src_city, dest_wh=dst,
                      dest_city=dst, trans_mode=mode, otd_days=otd, cost=cost,
                      kilo=100.0, src_row=1)


def order(code, *, src="郑州名威二库", dst="上海站"):
    return Order(order_code=code, available_time=D0, src_province="河南",
                 src_city="郑州市", src_wh=src, dest_province="上海",
                 dest_city="上海市", dest_wh=dst, real_mode="R", vesselvoyage="V1",
                 smil_leaving_time=SMIL, departure_base="郑州市", arrival_base="上海市",
                 cost=0.0, src_out_time=None, dest_in_time=None)


def rail_route(rcd, leg_cost, *, src="郑州名威二库", mid="郑州圃田站", dst="上海站"):
    """一条公铁联运：首段公路（吃郑州公路池）+ 铁路干线段（吃圃田站台池）。"""
    return RoutePlan(rcd=rcd, rc="RC1", src_city="郑州市", dest=dst, trans_mode="W",
                     declared_split="拆",
                     segments=[seg(f"{rcd}_A", src, mid, "R", 1.0, "郑州市", 60.0),
                               seg(f"{rcd}_B", mid, dst, "W", 1.0, "郑州市", leg_cost)])


def road_route(rcd, cost, *, src="郑州名威二库", dst="上海站"):
    return RoutePlan(rcd=rcd, rc="RC2", src_city="郑州市", dest=dst, trans_mode="R",
                     declared_split="整",
                     segments=[seg(f"{rcd}_A", src, dst, "R", 2.0, "郑州市", cost)])


def dataset(orders, routes, *, station_capacity=None, defaults=None):
    ds = Dataset(data_version="t", file_name="t", orders=orders, routes=routes,
                 quarantined=set(), issues=[], station_capacity=station_capacity or [],
                 node_capacity=[])
    ds.capacity_defaults = dict(defaults or {})
    return ds


class RailPriorityTwoPhaseTest(unittest.TestCase):
    """两段字典序：第一段 max 铁路台数，第二段锁 R* 后 min 成本。两段都要真解。"""

    def _ds(self):
        return dataset([order("O1")],
                       {"CHEAP": rail_route("CHEAP", 100.0),
                        "PRICEY": rail_route("PRICEY", 900.0)})

    def test_optimal_solves_twice_when_priority_on(self):
        calls = []
        original = cp_model.CpSolver.Solve

        def counting(self, model, *args, **kwargs):
            calls.append(1)
            return original(self, model, *args, **kwargs)

        cp_model.CpSolver.Solve = counting
        try:
            solve_a5_cpsat(self._ds(), run_id="t", capacity=True,
                           rail_priority={"enabled": True, "min_share": None})
        finally:
            cp_model.CpSolver.Solve = original
        self.assertEqual(len(calls), 2,
                         "铁路优先必须先解「max 铁路」再解「min 成本」；只解一次 = 成本目标没生效")

    def test_optimal_solves_once_without_priority(self):
        calls = []
        original = cp_model.CpSolver.Solve

        def counting(self, model, *args, **kwargs):
            calls.append(1)
            return original(self, model, *args, **kwargs)

        cp_model.CpSolver.Solve = counting
        try:
            solve_a5_cpsat(self._ds(), run_id="t", capacity=True)
        finally:
            cp_model.CpSolver.Solve = original
        self.assertEqual(len(calls), 1, "开关关闭走单次求解，与现行行为一行不差")

    def test_priority_keeps_cost_objective(self):
        """铁路台数打平（两条都是 W、各 1 台）时，第二段必须按成本选便宜的。"""
        ds = self._ds()
        for fn in (solve_a3_milp, solve_a5_cpsat):
            with self.subTest(algorithm=fn.__name__):
                res = fn(ds, run_id="t", capacity=True,
                         rail_priority={"enabled": True, "min_share": None})
                self.assertEqual([d.rcd for d in res.assigned], ["CHEAP"])

    def test_priority_does_not_cost_assignments(self):
        """铁路优先只该在「同为最优」的解里挑铁路多的，不该以少排单为代价。

        3 单 / 铁路闸 2 台 / 公路闸 10 台：开优先后安排数不得低于关优先时。
        """
        orders = [order(f"O{i}") for i in (1, 2, 3)]
        routes = {"RAIL": rail_route("RAIL", 100.0), "ROAD": road_route("ROAD", 200.0)}
        station = [{"side": "departure", "station_name": "圃田站", "capacity_units": 2.0}]
        ds = dataset(orders, routes, station_capacity=station)
        caps = {("郑州市", "R", "", ""): 10.0}
        for fn in (solve_a3_milp, solve_a5_cpsat):
            with self.subTest(algorithm=fn.__name__):
                off = fn(ds, run_id="t", capacity=True, city_caps=dict(caps))
                on = fn(ds, run_id="t", capacity=True, city_caps=dict(caps),
                        rail_priority={"enabled": True, "min_share": None})
                self.assertEqual(len(on.assigned), len(off.assigned))
                self.assertEqual(len(on.assigned), 3)     # 公路闸 10 台 ⇒ 三单都排得上


class CapacityDefaultFallbackTest(unittest.TestCase):
    """点表没配行的城市/站台，额度取**缺省值**（与硬约束检查同值）——不许当 0、不许崩。"""

    def _ds(self):
        # 注意：city_caps 里有别的城市 ⇒ 非空（走查表分支），但郑州市**没有行**。
        return dataset([order("O1"), order("O2")], {"ROAD": road_route("ROAD", 100.0)},
                       defaults={"city_road": 1.0})
    CITIES = {("别的市", "R", "", ""): 5.0}

    def test_a3_uses_default_not_zero(self):
        res = solve_a3_milp(self._ds(), run_id="t", capacity=True, city_caps=dict(self.CITIES))
        # 缺省 1 台/日 ⇒ 只排 1 单。修复前 rhs=None 被 PuLP 当 0 ⇒ 一台也排不上。
        self.assertEqual(len(res.assigned), 1)

    def test_a5_uses_default_not_crash(self):
        res = solve_a5_cpsat(self._ds(), run_id="t", capacity=True, city_caps=dict(self.CITIES))
        self.assertEqual(len(res.assigned), 1)   # 修复前这里 int(None) 直接 TypeError


class CpsatDeterminismTest(unittest.TestCase):
    """CP-SAT 必须钉死「单 worker + 固定种子」——否则 optimal 档重跑结果会变。

    or-tools 的既定行为：`num_search_workers > 1` 时不保证可复现。实测 plan 8084
    （24,547 单）在 3 worker 下连跑三个独立进程，已安排数与总成本都是 11,551 /
    8,718,456.27，但**排上集合每次不同**（三份指纹互不相同）——主人重跑同一档会看到
    排单变了，既没法对比也没法审计。

    这里只钉「配置」而不钉「跑出来的解」：跨进程的等价性测试代价太大，而配置一旦被
    改回去（有人为了速度把 worker 调大），这条就会红。
    """

    def test_default_is_single_worker_with_fixed_seed(self):
        """挂钩 `Solve`，截获内核真实构造的那个 CpSolver，断言它的参数。

        不是自己另建一个 CpSolver 来断言（那样是同义反复：断言的对象是自己配的）。
        """
        from solverbox.solvers import _cpsat_workers
        self.assertEqual(_cpsat_workers(), 1, "缺省必须是 1 —— 多 worker 不可复现")

        captured = []
        original = cp_model.CpSolver.Solve

        def spy(self, model, *args, **kwargs):
            captured.append(self)                 # 记下内核用的那个实例
            return original(self, model, *args, **kwargs)

        cp_model.CpSolver.Solve = spy
        try:
            solve_a5_cpsat(dataset([order("O1")], {"ROAD": road_route("ROAD", 50.0)}),
                           run_id="t", capacity=True)
        finally:
            cp_model.CpSolver.Solve = original

        self.assertEqual(len(captured), 1, "开关关闭时内核只该解一次")
        self.assertEqual(captured[0].parameters.num_search_workers, 1)
        self.assertEqual(captured[0].parameters.random_seed, 1)

    def test_env_override_allows_multi_worker(self):
        from solverbox.solvers import _cpsat_workers
        old = os.environ.get("SOLVERBOX_CPSAT_WORKERS")
        os.environ["SOLVERBOX_CPSAT_WORKERS"] = "3"
        try:
            self.assertEqual(_cpsat_workers(), 3)
        finally:                                   # 不留痕，别污染别的用例
            if old is None:
                os.environ.pop("SOLVERBOX_CPSAT_WORKERS", None)
            else:
                os.environ["SOLVERBOX_CPSAT_WORKERS"] = old
        self.assertEqual(_cpsat_workers(), 1)

    def test_invalid_env_falls_back_to_one(self):
        from solverbox.solvers import _cpsat_workers
        old = os.environ.get("SOLVERBOX_CPSAT_WORKERS")
        os.environ["SOLVERBOX_CPSAT_WORKERS"] = "0"    # 0/负数/非数字都不认
        try:
            self.assertEqual(_cpsat_workers(), 1)
        finally:
            if old is None:
                os.environ.pop("SOLVERBOX_CPSAT_WORKERS", None)
            else:
                os.environ["SOLVERBOX_CPSAT_WORKERS"] = old

    def test_solver_is_reproducible_within_instance(self):
        """同参数连跑两次，排上集合必须逐条相同（比配置更靠前的一道网）。"""
        ds = dataset([order("O1"), order("O2")],
                     {"CHEAP": rail_route("CHEAP", 100.0),
                      "PRICEY": rail_route("PRICEY", 900.0),
                      "ROAD": road_route("ROAD", 50.0)})
        runs = []
        for _ in range(2):
            res = solve_a5_cpsat(ds, run_id="t", capacity=True)
            runs.append(sorted((d.order_code, d.rcd) for d in res.assigned))
        self.assertEqual(runs[0], runs[1])


if __name__ == "__main__":
    unittest.main()
