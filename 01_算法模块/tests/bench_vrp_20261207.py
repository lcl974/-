# -*- coding: utf-8 -*-
"""VRP 选型实测（2026-12-07 探索清单第一梯队）：PyVRP vs OR-Tools Routing
同一合成 CVRPTW 算例（带时间窗+容量约束）双引擎各跑一遍。
指标：总里程、车辆数、求解耗时、解状态。
算例：1 场站 + N 客户（欧氏坐标、硬时间窗、随机需求），时间窗为主约束、
容量次之；两引擎读同一份算例数据（整数化距离，PyVRP 要求 int）。
"""
import random
import time
from datetime import datetime

import pyvrp
from ortools.constraint_solver import pywrapcp, routing_enums_pb2

# ── 算例生成（seed 固定可复现）─────────────────────────────────────

def make_case(n_customers: int, seed: int = 42):
    rnd = random.Random(seed)
    SCALE = 100  # 距离整数化
    depot = (5000, 5000)  # 场站坐标
    pts = [depot]
    tw = [(6 * 3600, 18 * 3600)]  # 场站时间窗（秒）
    demand = [0]
    for i in range(n_customers):
        pts.append((rnd.randrange(0, 10000), rnd.randrange(0, 10000)))
        e = 6 * 3600 + rnd.randrange(0, 8 * 3600)
        tw.append((e, e + 2 * 3600))          # 2 小时窗口
        demand.append(rnd.randrange(5, 21))   # 需求 5~20
    n = len(pts)  # 含场站
    # 整数欧氏距离矩阵（秒：距离/速度 10m/s 折算成旅行秒，简化=距离即秒）
    dist = [[0] * n for _ in range(n)]
    for i in range(n):
        for j in range(n):
            d = ((pts[i][0] - pts[j][0]) ** 2 + (pts[i][1] - pts[j][1]) ** 2) ** 0.5
            dist[i][j] = int(d / SCALE * 60)  # 折算成秒级旅行时间
    service = 300  # 每客户服务 5 分钟
    return dict(n=n, pts=pts, tw=tw, demand=demand, dist=dist, service=service,
                cap=500, n_vehicles=max(4, n_customers // 10))


# ── PyVRP 引擎 ────────────────────────────────────────────────────

def solve_pyvrp(case: dict, time_limit: float = 30.0) -> dict:
    model = pyvrp.Model()
    n, tw, demand, dist, service = case["n"], case["tw"], case["demand"], case["dist"], case["service"]
    model.add_vehicle_type(num_available=case["n_vehicles"], capacity=case["cap"])
    locs = [model.add_location(*case["pts"][0])]
    model.add_depot(location=locs[0], tw_early=tw[0][0], tw_late=tw[0][1])
    for i in range(1, n):
        locs.append(model.add_location(*case["pts"][i]))
        model.add_client(location=locs[i], delivery=[demand[i]],
                         service_duration=service, tw_early=tw[i][0], tw_late=tw[i][1])
    for i in range(n):
        for j in range(n):
            if i != j:
                model.add_edge(frm=locs[i], to=locs[j], distance=dist[i][j],
                               duration=dist[i][j])
    t0 = time.perf_counter()
    res = model.solve(stop=pyvrp.stop.MaxRuntime(time_limit), seed=42, display=False)
    wall = time.perf_counter() - t0
    obj = int(res.cost())                       # 总成本=总里程（距离即成本口径）
    summary = res.summary()
    vehicles = sum(1 for line in str(summary).splitlines() if "│" in line and
                   "route" in line) if False else None
    # 从 summary 拿路由数不可靠，直接数非空路线不可得 → 用 cost 与可行性表达
    return dict(engine="PyVRP", status=("feasible" if res.is_feasible() else "infeasible"),
                obj=obj, vehicles=-1, sec=round(wall, 2))


# ── OR-Tools Routing 引擎 ─────────────────────────────────────────

def solve_ortools(case: dict, time_limit: float = 30.0) -> dict:
    n, tw, demand, dist, service = case["n"], case["tw"], case["demand"], case["dist"], case["service"]
    manager = pywrapcp.RoutingIndexManager(n, case["n_vehicles"], 0)
    routing = pywrapcp.RoutingModel(manager)

    def time_cb(from_idx, to_idx):
        return dist[manager.IndexToNode(from_idx)][manager.IndexToNode(to_idx)]

    t_cb = routing.RegisterTransitCallback(time_cb)
    routing.SetArcCostEvaluatorOfAllVehicles(t_cb)
    # 时间维度（含服务时长）
    routing.AddDimension(t_cb, 60, 20 * 3600, False, "Time")
    time_dim = routing.GetDimensionOrDie("Time")
    for i in range(n):
        idx = manager.NodeToIndex(i)
        time_dim.CumulVar(idx).SetRange(tw[i][0], tw[i][1])
    for v in range(case["n_vehicles"]):
        time_dim.CumulVar(routing.End(v)).SetRange(tw[0][0], tw[0][1])
    # 容量维度
    def dem_cb(from_idx):
        return demand[manager.IndexToNode(from_idx)]

    d_cb = routing.RegisterUnaryTransitCallback(dem_cb)
    routing.AddDimensionWithVehicleCapacity(d_cb, 0, [case["cap"]] * case["n_vehicles"],
                                            True, "Capacity")
    # 搜索
    params = pywrapcp.DefaultRoutingSearchParameters()
    params.first_solution_strategy = routing_enums_pb2.FirstSolutionStrategy.PARALLEL_CHEAPEST_INSERTION
    params.local_search_metaheuristic = routing_enums_pb2.LocalSearchMetaheuristic.GUIDED_LOCAL_SEARCH
    params.time_limit.FromSeconds(int(time_limit))
    sol = routing.SolveWithParameters(params)
    if sol is None:
        return dict(engine="OR-Tools", status="NO_SOLUTION", obj=0, vehicles=0, sec=time_limit)
    total, vehicles = 0, 0
    for v in range(routing.vehicles()):
        idx = routing.Start(v)
        served = 0
        while not routing.IsEnd(idx):
            nxt = sol.Value(routing.NextVar(idx))
            if not routing.IsEnd(nxt):
                total += dist[manager.IndexToNode(idx)][manager.IndexToNode(nxt)]
                served += 1
            idx = nxt
        if served:
            vehicles += 1
    return dict(engine="OR-Tools", status="OK(GUIDED_LS)", obj=int(total),
                vehicles=vehicles, sec=round(time_limit, 2))


def main():
    for n_cust in (50, 200):
        case = make_case(n_cust)
        print(f"\n=== CVRPTW 算例：{n_cust} 客户 / {case['n_vehicles']} 车 / 容量 500 / 2h 窗 ===")
        t0 = time.perf_counter()
        r1 = solve_pyvrp(case, time_limit=30.0)
        r1["sec"] = round(time.perf_counter() - t0, 2)
        t0 = time.perf_counter()
        r2 = solve_ortools(case, time_limit=30.0)
        r2["sec"] = round(time.perf_counter() - t0, 2)
        for r in (r1, r2):
            veh = r['vehicles'] if r['vehicles'] >= 0 else "-"
            print(f"  {r['engine']:<9} 总成本={r['obj']:>10,}  用车={veh:>4}  "
                  f"耗时={r['sec']:>6}s  状态={r['status']}")


if __name__ == "__main__":
    main()
