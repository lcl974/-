r"""VRP 求解内核（6.1，2026-11-29）：从 backend/jiuyu/vrp.py 原样抽出，纯函数无依赖。

- 不依赖 FastAPI、不碰库、不读固定路径——输入 dataset dict（depot/nodes/coord），
  输出路线方案 dict（routes/summary/comparison），与老版逐字段同构。
- 算法与参数与老版完全一致（可复现）：OR-Tools CVRP，PATH_CHEAPEST_ARC +
  GUIDED_LOCAL_SEARCH，haversine ×100 取整为弧成本；参数默认值 = S3 校准口径。
- 单车型·件数容量模型；多车型/时间窗在 v2 侧扩展（第 6 批 6.2/6.3）。
- tp05 基线：7 条线 12,945.62 元（Guru Baseline 10 条 13,820.95）。

backend/jiuyu/vrp.py 是薄壳：loader + APIRouter + 本模块 re-export
（solve/haversine_km/DEFAULT_PARAMS/DEFAULT_VEHICLES/dataset_coord/
UnsupportedDatasetError/GURU_BASELINE_TP05/S3_BASELINE_TP05 八个名字供外部 import）。
"""
from __future__ import annotations

import math
import time

EARTH_R = 6371.0

# S3 校准默认参数（docs/S3线路测算复现_20261107.md：Rate 表活动成本破解口径）
DEFAULT_PARAMS = {
    "vehicle_capacity": 400,   # VEH_1 容量 400 件（TransportationAssets）
    "cost_start": 300.0,       # EquipmentStart 起点 300 元/条（Rate 3 DC→客户直发）
    "cost_per_km": 1.2,        # 里程 1.2 元/km
    "cost_load": 17.0,         # 装货 17 元/次（每条线 depot 装一次）
    "cost_unload": 17.0,       # 卸货 17 元/站
    "time_limit_sec": 60,      # GUIDED_LOCAL_SEARCH 60s（S3 同款）
}
DEFAULT_VEHICLES = 10        # 起始车辆数（与 Guru Baseline 同款；空路线剪掉）

# Guru 基线（expected/guru_VRPOptimizationSummary.xlsx Baseline 行）
# 与我方 S3 复现基线（docs/S3线路测算复现_20261107.md）
GURU_BASELINE_TP05 = {"routes": 10, "cost": 13820.95, "distance_km": 999.13, "stops": 586}
S3_BASELINE_TP05 = {"routes": 7, "cost": 12945.62, "distance_km": 1062, "stops": None}


class UnsupportedDatasetError(Exception):
    """数据集格式与当前引擎模型不匹配（如多车型/时间窗）——明确报不支持，不瞎算。"""


def haversine_km(lon1, lat1, lon2, lat2) -> float:
    """两经纬度点球面距离 km（与 tdhy_vrp_replica.py / strategic.py 同款口径）。"""
    lon1, lat1, lon2, lat2 = map(math.radians, (float(lon1), float(lat1), float(lon2), float(lat2)))
    a = (math.sin((lat2 - lat1) / 2) ** 2
         + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2)
    return 2 * EARTH_R * math.asin(math.sqrt(a))


def dataset_coord(dataset: dict, name: str) -> tuple[float, float]:
    """站点坐标（loader 已把 coord 嵌入 dataset，缺失即数据集问题）。"""
    coord = dataset.get("coord") or {}
    if name in coord:
        return coord[name]
    raise UnsupportedDatasetError(f"站点 {name} 无坐标")


def solve(dataset: dict, vehicle_capacity: float = DEFAULT_PARAMS["vehicle_capacity"],
          cost_start: float = DEFAULT_PARAMS["cost_start"],
          cost_per_km: float = DEFAULT_PARAMS["cost_per_km"],
          cost_load: float = DEFAULT_PARAMS["cost_load"],
          cost_unload: float = DEFAULT_PARAMS["cost_unload"],
          time_limit_sec: int = DEFAULT_PARAMS["time_limit_sec"]) -> dict:
    """CVRP 求解：成本 = 起点费×线数 + 里程费×km + 装货费×线数 + 卸货费×站数。

    输出 routes 为 VRO_Routes 同构字段（路线号/停靠数/件数/距离 km/成本），
    comparison 为与 Guru Baseline / S3 复现基线的对比（仅 tp05 有 Guru 数字）。
    """
    from ortools.constraint_solver import pywrapcp, routing_enums_pb2

    nodes = [dataset["depot"]] + [n["name"] for n in dataset["nodes"]]
    qty = [0] + [int(n["qty"]) for n in dataset["nodes"]]
    n = len(nodes)
    total_qty = sum(qty)
    # 车辆数：至少能装下全部件数；默认 10 条起步（与 Guru Baseline 同款，空路线剪掉）
    n_vehicles = max(DEFAULT_VEHICLES, math.ceil(total_qty / max(1, vehicle_capacity)) + 2)

    # haversine 距离矩阵（×100 取整为弧成本，S3 同款）
    dm = [[0.0] * n for _ in range(n)]
    for i in range(n):
        xi, yi = dataset_coord(dataset, nodes[i])
        for j in range(i + 1, n):
            d = haversine_km(xi, yi, *dataset_coord(dataset, nodes[j]))
            dm[i][j] = dm[j][i] = d

    mgr = pywrapcp.RoutingIndexManager(n, n_vehicles, 0)
    routing = pywrapcp.RoutingModel(mgr)

    def dist_cb(from_idx, to_idx):
        return int(dm[mgr.IndexToNode(from_idx)][mgr.IndexToNode(to_idx)] * 100)

    transit = routing.RegisterTransitCallback(dist_cb)
    routing.SetArcCostEvaluatorOfAllVehicles(transit)

    def demand_cb(from_idx):
        return qty[mgr.IndexToNode(from_idx)]

    demand_idx = routing.RegisterUnaryTransitCallback(demand_cb)
    routing.AddDimensionWithVehicleCapacity(demand_idx, 0,
                                            [int(vehicle_capacity)] * n_vehicles,
                                            True, "capacity")   # 约束名纯 ASCII

    search = pywrapcp.DefaultRoutingSearchParameters()
    search.first_solution_strategy = routing_enums_pb2.FirstSolutionStrategy.PATH_CHEAPEST_ARC
    search.local_search_metaheuristic = routing_enums_pb2.LocalSearchMetaheuristic.GUIDED_LOCAL_SEARCH
    search.time_limit.FromSeconds(int(time_limit_sec))

    t0 = time.time()
    sol = routing.SolveWithParameters(search)
    solve_sec = time.time() - t0
    if sol is None:
        raise RuntimeError("OR-Tools 求解失败（容量过小或车辆数不足，sol=None）")

    routes, unrouted = [], 0
    route_no = 0
    for v in range(routing.vehicles()):
        idx = routing.Start(v)
        route = []
        while not routing.IsEnd(idx):
            route.append(mgr.IndexToNode(idx))
            idx = sol.Value(routing.NextVar(idx))
        route.append(mgr.IndexToNode(idx))
        if len(route) <= 2:            # 空路线（ depot→depot）剪掉
            continue
        route_no += 1
        stops = len(route) - 2
        r_qty = sum(qty[a] for a in route)
        dist = sum(dm[a][b] for a, b in zip(route, route[1:]))
        cost = cost_start + cost_per_km * dist + cost_load + cost_unload * stops
        routes.append({
            "route_no": route_no,
            "asset": "VEH_1",
            "stops": stops,
            "qty": r_qty,
            "distance_km": round(float(dist), 2),
            "cost": round(float(cost), 2),
            "first_stop": nodes[route[1]],
            "last_stop": nodes[route[-2]],
            "sequence": [nodes[i] for i in route],   # 8.2 线路图：逐站序列（含首尾 depot）
        })
        unrouted += stops
    served = sum(r["qty"] for r in routes)
    total_dist = round(float(sum(r["distance_km"] for r in routes)), 2)
    total_cost = round(float(sum(r["cost"] for r in routes)), 2)

    # Guru 基线对比（tp05 专属：Guru 数字来自 expected/ xlsx，S3 基线来自 docs 报告）
    comparison = None
    if dataset["id"] == "tp05":
        comparison = {
            "guru_baseline": dict(GURU_BASELINE_TP05,
                                  label="Guru Baseline（HubOptimization）"),
            "s3_baseline": dict(S3_BASELINE_TP05, label="我方 S3 复现基线"),
            "our": {"routes": len(routes), "cost": total_cost,
                    "distance_km": total_dist, "stops": unrouted},
            "our_vs_guru_cost_pct": round((total_cost - GURU_BASELINE_TP05["cost"])
                                          / GURU_BASELINE_TP05["cost"] * 100, 2),
        }

    return {
        "dataset": dataset["id"],
        "depot": dataset["depot"],
        "params": {"vehicle_capacity": vehicle_capacity, "cost_start": cost_start,
                   "cost_per_km": cost_per_km, "cost_load": cost_load,
                   "cost_unload": cost_unload, "time_limit_sec": int(time_limit_sec),
                   "vehicles_started": n_vehicles},
        "routes": routes,
        "summary": {"route_count": len(routes), "total_distance_km": total_dist,
                    "total_cost": total_cost, "stops": unrouted,
                    "qty_total": served, "qty_expected": total_qty,
                    "unrouted": total_qty - served,
                    "solve_time_sec": round(float(solve_sec), 1)},
        "comparison": comparison,
    }


# ── 6.2/6.3（2026-11-29）：多车型 + 时间窗 + 班次（tp08 milk-run 同款模型） ──
# 与老 solve 并存不动（tp05 单车型链路零风险）。节点时间单位=分钟，容量单位=体积
# m³（×1000 整数化进 OR-Tools）。

DEFAULT_TIME_HORIZON = 32 * 60      # 时间维上界（分钟）——班次窗口全在天内，留余量
DEFAULT_POOL_PER_TYPE = 15          # 每车型默认车辆池（空路线剪掉；Guru tp08 实际投入 7 台）


def _reason_of(node: dict, caps: list[float], speed_kmh: float,
               service_min: float, shift_minutes) -> str:
    """单节点不可行归因（分档如实，不瞎猜）：容量不足 / 时间窗冲突 / 班次放不下 / 数据问题。"""
    dem = float(node.get("demand") or 0)
    if not node.get("has_coord", True):
        return "数据问题（缺经纬度）"
    if node.get("has_window", True) is False:
        return "数据问题（缺取货时间窗）"
    if dem > max(caps):
        return f"容量不足（需 {dem:.2f} m³，最大车型 {max(caps):.0f} m³）"
    if node.get("has_window") and node.get("ready") is not None \
            and node.get("deadline") is not None and node["ready"] > node["deadline"]:
        return "时间窗冲突（最早取货晚于最晚取货）"
    # 单点可达性：depot 0 时刻出发最早到达 > 最晚取货 → 窗口永远赶不上（等待只能延后，不能提前）
    if node.get("has_window") and node.get("ready") is not None \
            and node.get("deadline") is not None:
        trip = node.get("_earliest_arrival_min")
        if trip is not None and trip > node["deadline"]:
            return ("时间窗冲突（最早可达 "
                    f"{trip:.0f} 分钟 > 最晚取货 {node['deadline']:.0f} 分钟）")
        dm = node.get("_round_trip_min")
        if shift_minutes and dm is not None and dm + service_min > shift_minutes:
            return "班次放不下（单点往返+装货超过班次时长）"
    return "时间窗冲突（窗口内无法按班次送达取货）"


def solve_multi(dataset: dict, vehicle_types: list[dict], *,
                cost_per_km: float = 1.0, include_fixed_cost: bool = False,
                speed_kmh: float = 30.0, service_minutes: float = 20.0,
                shift_minutes=None, time_limit_sec: int = 60,
                vehicle_pool: dict | None = None,
                time_horizon: int = DEFAULT_TIME_HORIZON) -> dict:
    """多车型 CVRP+取货时间窗（tp08 同款）。

    dataset: {"id", "depot",
              "nodes": [{"name", "demand"(体积 m³), "ready"(分,可选), "deadline"(分,可选),
                         "service_min"(分,可选 默认 service_minutes), "shipments"(可选 单号列表)}],
              "coord": {站点名: (lon, lat)}}
    vehicle_types: [{"name", "cap_m3", "fixed_cost", "count"(可选，硬上限)}]
    vehicle_pool:  {"车型名": 车辆数}——求解池大小（默认每车型 DEFAULT_POOL_PER_TYPE，
                   车型的 count>0 时取 min(pool, count) 并把 count 当硬上限）。
    include_fixed_cost: False=Guru tp08 口径（总成本=纯里程，实测固定成本列全 0）；
                        True=计入车型固定费（tp05 老链路口径）。
    shift_minutes: 班次工时硬上限（None=数据无班次字段，不施加——如实出现在 params）。

    输出与老 solve 同构 + 车型/装载率/时间列；unrouted_nodes 逐单分档原因（6.3）。
    """
    from ortools.constraint_solver import pywrapcp, routing_enums_pb2

    nodes = [dataset["depot"]] + [n["name"] for n in dataset["nodes"]]
    info = [None] + list(dataset["nodes"])            # 索引 i 的节点信息（0=depot）
    n = len(nodes)
    coord = dataset.get("coord") or {}
    caps = [float(vt["cap_m3"]) for vt in vehicle_types]

    # 每车型车辆池（count>0=硬上限口径；池不够装是求解后如实归因，不静默绕开）
    pool = {}
    for vt in vehicle_types:
        cnt_pool = int((vehicle_pool or {}).get(vt["name"], DEFAULT_POOL_PER_TYPE))
        cnt_hard = int(vt.get("count") or 0)
        pool[vt["name"]] = min(cnt_pool, cnt_hard) if cnt_hard > 0 else cnt_pool
    fleet = []          # [(车型名, cap_m3, fixed_cost), ...] 逐车展开
    for vt in vehicle_types:
        for _ in range(pool[vt["name"]]):
            fleet.append((vt["name"], float(vt["cap_m3"]), float(vt.get("fixed_cost") or 0)))
    n_vehicles = len(fleet)
    if n_vehicles == 0:
        raise ValueError("车辆池为空：vehicle_types 与 vehicle_pool 展开后没有可用车辆")

    # 数据问题预筛（缺坐标/缺窗口/超容量）——不进模型，进 unrouted 分档
    dm_float = [[0.0] * n for _ in range(n)]
    coord_ok = [True] * n
    for i in range(n):
        if nodes[i] not in coord and i != 0:
            coord_ok[i] = False
            continue
        xi, yi = dataset_coord(dataset, nodes[i])
        for j in range(i + 1, n):
            if nodes[j] not in coord and j != 0:
                continue
            xj, yj = dataset_coord(dataset, nodes[j])
            d = haversine_km(xi, yi, xj, yj)
            dm_float[i][j] = dm_float[j][i] = d

    dm = [[int(dm_float[i][j] * 100) for j in range(n)] for i in range(n)]   # km×100 弧成本
    travel_min = [[dm_float[i][j] / max(speed_kmh, 0.1) * 60.0 for j in range(n)]
                  for i in range(n)]

    dem_all = [0.0] + [float(x.get("demand") or 0) for x in info[1:]]

    # 数据坏节点（缺坐标 / loader 显式标 has_window=False）**不进模型**——
    # 罚金法弃不掉（弧成本 0 时求解器照样白访问）；过滤重排后模型根本不认识它们，
    # 求解后直接进 unrouted 的「数据问题」档。缺窗缺省（None）不视为坏（tp05 风格无窗）。
    bad = {i for i in range(1, n)
           if not coord_ok[i] or (info[i].get("has_window") is False)}
    keep = [0] + [i for i in range(1, n) if i not in bad]
    pos = {old: new for new, old in enumerate(keep)}     # 原索引 → 模型索引
    n_m = len(keep)
    nodes = [nodes[i] for i in keep]
    info = [info[i] for i in keep]
    dm_float = [[dm_float[a][b] for b in keep] for a in keep]
    dm = [[dm[a][b] for b in keep] for a in keep]
    travel_min = [[travel_min[a][b] for b in keep] for a in keep]
    dem_i = [dem_all[i] for i in keep]
    service_i = [0.0] + [float(x.get("service_min") if x.get("service_min") is not None
                                else service_minutes) for x in info[1:]]
    ready_i = [0] + [int(x["ready"]) if x.get("ready") is not None else 0 for x in info[1:]]
    due_i = [time_horizon] + [int(x["deadline"]) if x.get("deadline") is not None
                              else time_horizon for x in info[1:]]
    has_window = [False] + [bool(x.get("has_window")) for x in info[1:]]

    mgr = pywrapcp.RoutingIndexManager(n_m, n_vehicles, 0)
    routing = pywrapcp.RoutingModel(mgr)

    def dist_cb(fi, ti):
        return dm[mgr.IndexToNode(fi)][mgr.IndexToNode(ti)]

    transit = routing.RegisterTransitCallback(dist_cb)
    routing.SetArcCostEvaluatorOfAllVehicles(transit)

    # 容量维：体积 m³ ×1000 整数化；每车型各自容量上限
    def demand_cb(fi):
        return int(dem_i[mgr.IndexToNode(fi)] * 1000)

    demand_idx = routing.RegisterUnaryTransitCallback(demand_cb)
    routing.AddDimensionWithVehicleCapacity(
        demand_idx, 0, [int(cap * 1000) for _, cap, _ in fleet], True, "capacity")

    # 时间维：行驶+装货，允许等待（slack）；窗口/班次硬约束
    def time_cb(fi, ti):
        a, b = mgr.IndexToNode(fi), mgr.IndexToNode(ti)
        return int(travel_min[a][b] + service_i[a])

    time_idx = routing.RegisterTransitCallback(time_cb)
    horizon = int(time_horizon)
    routing.AddDimension(time_idx, horizon, horizon, False, "time")
    time_dim = routing.GetDimensionOrDie("time")
    for i in range(n_m):
        if has_window[i]:
            time_dim.CumulVar(mgr.NodeToIndex(i)).SetRange(int(ready_i[i]), int(due_i[i]))
    if shift_minutes:
        for v in range(n_vehicles):
            # 班次工时硬上限：收班时刻 ≤ shift（RoutingDimension 没有硬 UpperBound 助手，
            # 直接对收班 IntVar SetMax——ortools 9.15 实测可用）
            time_dim.CumulVar(routing.End(v)).SetMax(int(shift_minutes))

    # 固定费（可选）；drop 罚金=大值（无法服务的节点进 unrouted 分档，不静默丢）。
    # 坑（实测 ortools 9.15，2026-11-29）：这版 Python 绑定 SetFixedCostOfVehicle
    # 参数顺序与官方文档相反——是 (cost, vehicle)，按文档 (vehicle, cost) 传会
    # C++ CHECK 失败直接 abort 进程（vehicle<vehicles_ (10000 vs 2)）。
    if include_fixed_cost:
        for v, (_, _, fixed) in enumerate(fleet):
            routing.SetFixedCostOfVehicle(int(fixed * 100), v)
    penalty = int(sum(dm_float[0]) * 100 + 10_000_000) if n_m > 1 else 10_000_000
    for i in range(1, n_m):
        # 正常节点罚金巨大：只有真的排不进才 drop，进 unrouted 分档（数据坏节点已过滤出模型）
        routing.AddDisjunction([mgr.NodeToIndex(i)], penalty)

    search = pywrapcp.DefaultRoutingSearchParameters()
    search.first_solution_strategy = routing_enums_pb2.FirstSolutionStrategy.PATH_CHEAPEST_ARC
    search.local_search_metaheuristic = routing_enums_pb2.LocalSearchMetaheuristic.GUIDED_LOCAL_SEARCH
    search.time_limit.FromSeconds(int(time_limit_sec))

    t0 = time.time()
    sol = routing.SolveWithParameters(search)
    solve_sec = time.time() - t0

    routes, dropped = [], []
    for v in range(n_vehicles):
        idx = routing.Start(v)
        route, arrival = [], []
        while not routing.IsEnd(idx):
            node_i = mgr.IndexToNode(idx)
            route.append(node_i)
            if sol is not None:
                arrival.append(round(float(sol.Min(time_dim.CumulVar(idx))), 1))
            idx = sol.Value(routing.NextVar(idx)) if sol else mgr.IndexToNode(idx)
        route.append(mgr.IndexToNode(idx))
        if len(route) <= 2:
            continue
        stops = len(route) - 2
        r_dem = sum(dem_i[a] for a in route)
        dist = sum(dm_float[a][b] for a, b in zip(route, route[1:]))
        tname, cap, fixed = fleet[v]
        mileage = cost_per_km * dist
        cost = (fixed if include_fixed_cost else 0.0) + mileage
        routes.append({
            "route_no": len(routes) + 1,
            "asset": tname,
            "cap_m3": cap,
            "stops": stops,
            "sequence": [nodes[i] for i in route],   # 8.2 线路图：逐站序列（含首尾 depot）
            "demand_m3": round(float(r_dem), 3),
            "utilization": round(float(r_dem) / cap, 4) if cap else None,
            "distance_km": round(float(dist), 2),
            "fixed_cost": round(float(fixed if include_fixed_cost else 0.0), 2),
            "mileage_cost": round(float(mileage), 2),
            "cost": round(float(cost), 2),
            "first_stop": nodes[route[1]],
            "last_stop": nodes[route[-2]],
            "arrival_min": arrival[1:],     # 逐站到达时刻（分钟；验收 6.3 无超窗用）
            "start_min": round(float(sol.Min(time_dim.CumulVar(routing.Start(v)))), 1) if sol else None,
            "end_min": round(float(sol.Max(time_dim.CumulVar(routing.End(v)))), 1) if sol else None,
            "stop_nodes": [nodes[a] for a in route[1:-1]],
        })

    if sol is not None:
        for i in range(1, n_m):
            idx = mgr.NodeToIndex(i)
            if sol.Value(routing.NextVar(idx)) == idx:      # drop 掉的节点
                dropped.append(nodes[i])

    # 不可行归因（6.3 分档）：数据问题（过滤出模型的）→ 车型不足 → 容量不足 → 时间窗/班次；
    # 池总容量 < 总需求时优先报「车型不足」（6.2 验收口径：如实点名，不静默绕开）
    pool_cap = sum(cap for _, cap, _ in fleet)
    demand_all = float(sum(dem_all[1:]))
    pool_short = demand_all > pool_cap + 1e-9
    orig_nodes = [dataset["depot"]] + [x["name"] for x in dataset["nodes"]]
    bad_names = {orig_nodes[i] for i in bad}
    dropped_set = set(dropped)
    pos_of_name = {nm: j for j, nm in enumerate(nodes)}   # 模型内索引（nodes 已过滤重排）
    unrouted_nodes = []
    for i, nm in enumerate(orig_nodes[1:], start=1):
        if nm not in bad_names and nm not in dropped_set:
            continue
        src = dataset["nodes"][i - 1]
        if nm not in coord:
            reason = "数据问题（缺经纬度）"
        elif src.get("has_window") is False:
            reason = "数据问题（缺取货时间窗）"
        elif pool_short:
            reason = (f"车型不足（车辆池总容量 {pool_cap:.0f} m³ < 总需求 "
                      f"{demand_all:.1f} m³，请增车或换更大车型）")
        else:
            j = pos_of_name[nm]
            nd = dict(src)
            nd["node"] = nm
            nd["has_coord"] = True
            nd["_round_trip_min"] = travel_min[0][j] + travel_min[j][0] + service_i[j]
            nd["_earliest_arrival_min"] = travel_min[0][j]
            reason = _reason_of(nd, caps, speed_kmh, service_i[j], shift_minutes)
        unrouted_nodes.append({"node": nm,
                               "demand_m3": float(src.get("demand") or 0),
                               "reason": reason})

    served_dem = sum(r["demand_m3"] for r in routes)
    total_dist = round(float(sum(r["distance_km"] for r in routes)), 2)
    total_cost = round(float(sum(r["cost"] for r in routes)), 2)
    by_type = {}
    for r in routes:
        by_type[r["asset"]] = by_type.get(r["asset"], 0) + 1

    return {
        "dataset": dataset["id"],
        "depot": dataset["depot"],
        "params": {"cost_per_km": cost_per_km, "include_fixed_cost": include_fixed_cost,
                   "speed_kmh": speed_kmh, "service_minutes": service_minutes,
                   "shift_minutes": shift_minutes,
                   "time_limit_sec": int(time_limit_sec),
                   "vehicle_pool": dict(pool),
                   "vehicle_types": [dict(t) for t in vehicle_types]},
        "routes": routes,
        "summary": {"route_count": len(routes), "total_distance_km": total_dist,
                    "total_cost": total_cost, "stops": sum(r["stops"] for r in routes),
                    "demand_total_m3": round(float(sum(dem_i[1:])), 3),
                    "demand_served_m3": round(float(served_dem), 3),
                    "unrouted_count": len(unrouted_nodes),
                    "routes_by_type": by_type,
                    "solve_time_sec": round(float(solve_sec), 1)},
        "unrouted_nodes": unrouted_nodes,
        "vehicles_used": len(routes),
        "fleet_size": n_vehicles,
    }

