# -*- coding: utf-8 -*-
"""三引擎基准（2026-12-07 主人拍板「增加不替换」）：A3(HiGHS) vs A3(CBC) vs A5(CP-SAT)
同一合成算例各跑一遍，比解质量/耗时/剔除率。
算例设计：多段路由（公路前端+铁路主干→全部路由有 W 段受站台发运闸），
站台闸偏紧 → 求解器必须「换路由换铁路日」做全局权衡 → MILP 有真实耦合难度。
"""
import os
import sys
import random
import time
from datetime import datetime, timedelta

sys.path.insert(0, r"D:\codex\物流网络规划_team_git\src")
from solverbox.types import Dataset, Order, RoutePlan, TplSegment
from solverbox.solvers import solve_a3_milp, solve_a5_cpsat

CITIES = [f"C{i:02d}" for i in range(6)]
WHSPOTS = [f"W{i:02d}" for i in range(10)]   # 铁路中转站台（受闸）
DESTS = [f"D{i:02d}" for i in range(10)]


def make_case(n_orders: int, od_pairs: int, n_days: int, station_units: float,
              seed: int = 42) -> Dataset:
    """确定性合成算例。每 OD 对 3 条两段路由（公路前端→铁路主干→到站），
    三档 otd/cost；站台发运闸 station_units 台/日（偏紧）。"""
    rnd = random.Random(seed)
    base = datetime(2026, 12, 10)
    routes: dict[str, RoutePlan] = {}
    rid = 0
    od_meta = {}
    for ci in range(od_pairs):
        src = CITIES[ci % len(CITIES)]
        station = WHSPOTS[ci % len(WHSPOTS)]
        dst = DESTS[ci % len(DESTS)]
        od_meta[ci] = (src, station, dst)
        # 三档路由：(公路前端 otd, 铁路 otd, 公路费, 铁路费)
        for k, (o1, o2, c1, c2) in enumerate([(1, 1, 100.0, 250.0),
                                              (2, 2, 60.0, 150.0),
                                              (1, 2, 80.0, 180.0)]):
            rid += 1
            segs = [
                TplSegment(tpl=f"T{rid}a", src_wh=src, src_city=src, dest_wh=station,
                           dest_city=station, trans_mode="R", otd_days=o1, cost=c1,
                           kilo=300.0, src_row=rid * 10),
                TplSegment(tpl=f"T{rid}b", src_wh=station, src_city=station, dest_wh=dst,
                           dest_city=dst, trans_mode="W", otd_days=o2, cost=c2,
                           kilo=900.0, src_row=rid * 10 + 1),
            ]
            routes[f"R{rid}"] = RoutePlan(rcd=f"R{rid}", rc=f"RC{rid}", src_city=src,
                                          dest=dst, trans_mode="S", declared_split="整",
                                          segments=segs)
    orders = []
    for i in range(n_orders):
        ci = rnd.randrange(od_pairs)
        src, _station, dst = od_meta[ci]
        d = base + timedelta(days=rnd.randrange(n_days))
        lv = d + timedelta(days=rnd.randrange(4, 9), hours=10)   # 离港=发运后 4~8 天 → otd4 内均可行
        orders.append(Order(order_code=f"O{i:06d}", available_time=d, src_province="P",
                            src_city=src, src_wh=src, dest_province="P", dest_city=dst,
                            dest_wh=dst, real_mode="R", vesselvoyage=f"V{ci}",
                            smil_leaving_time=lv, departure_base=src, arrival_base=dst,
                            cost=400.0, src_out_time=d, dest_in_time=lv))
    station_capacity = [{"side": "departure", "station_name": w,
                         "capacity_units": station_units} for w in WHSPOTS]
    return Dataset(data_version="bench-20261207", file_name="bench", orders=orders,
                   routes=routes, quarantined=set(), issues=[],
                   station_capacity=station_capacity, node_capacity=[])


def run_one(label: str, fn, ds: Dataset, run_id: str, time_limit: int = 300) -> dict:
    t0 = time.perf_counter()
    res = fn(ds, run_id=run_id, capacity=True, time_limit_sec=time_limit)
    wall = time.perf_counter() - t0
    elapsed = ((res.solve_end - res.solve_start).total_seconds()
               if res.solve_end and res.solve_start else wall)
    unassigned = sum(1 for d in getattr(res, "assigned", []) if d.cost is None) if False else None
    return {"label": label, "status": res.solve_status,
            "total_cost": res.total_cost, "engine_sec": round(elapsed, 2),
            "wall_sec": round(wall, 2),
            "assigned": len(getattr(res, "assigned", []) or []),
            "message": (res.message or "")[:60]}


def main():
    rows = []
    cases = [
        ("XL=100000单/400OD/21日/站台60台", dict(n_orders=100000, od_pairs=400, n_days=21,
                                                 station_units=60)),
    ]
    for case_name, kw in cases:
        ds = make_case(**kw)
        print(f"\n=== 算例 {case_name}：{len(ds.orders)} 单 / {len(ds.routes)} 路由 ===")
        # A3-HiGHS（现役默认引擎）
        os.environ["JIUYU_SOLVER_ORDER"] = "HiGHS"
        rows.append(run_one(f"{case_name} | A3-HiGHS", solve_a3_milp, ds, "bench-highs"))
        # A3-CBC（Linux 部署后备引擎）
        os.environ["JIUYU_SOLVER_ORDER"] = "PULP_CBC_CMD"
        rows.append(run_one(f"{case_name} | A3-CBC", solve_a3_milp, ds, "bench-cbc"))
        # A5 CP-SAT（Google OR-Tools 现役第二引擎）
        os.environ["JIUYU_SOLVER_ORDER"] = "HiGHS"
        rows.append(run_one(f"{case_name} | A5-CP-SAT", solve_a5_cpsat, ds, "bench-cpsat"))

    print("\n\n════ 三引擎基准结果 ════")
    print(f"{'算例 | 引擎':<38}{'状态':<12}{'目标成本':>16}{'引擎耗时s':>10}{'墙钟s':>8}  安排数")
    for r in rows:
        print(f"{r['label']:<38}{r['status']:<12}{r['total_cost']:>16,.0f}"
              f"{r['engine_sec']:>10}{r['wall_sec']:>8}  {r['assigned']}")


if __name__ == "__main__":
    main()
