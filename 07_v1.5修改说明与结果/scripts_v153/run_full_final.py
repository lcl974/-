# -*- coding: utf-8 -*-
"""v1.5.3 全量 98,330：默认入口聚合 vs 逐单（fast）。"""
import sys, json, time
from pathlib import Path
import pandas as pd
REPO = Path(r"C:/Users/Anji/Desktop/九域途策算法模块_20261221")
SRC = Path(r"C:/Users/Anji/Desktop/_tmp_v153/01_算法模块/src")
sys.path.insert(0, str(REPO / "01_算法模块" / "scripts"))
sys.path.insert(0, str(REPO / "07_v1.5修改说明与结果" / "scripts"))
sys.path.insert(0, str(SRC))
from _real_loader import load_routes, load_orders, build_route_index, build_limits, build_pairs, summarize
for _k in list(sys.modules):
    if _k.startswith("omniroute_algo"):
        del sys.modules[_k]
sys.path.insert(0, str(SRC))
from omniroute_algo.scheduler import SchedulePolicy, solve_schedule
import omniroute_algo
print("src:", omniroute_algo.__file__)
routes = load_routes(); orders = load_orders(); idx = build_route_index(routes); limits, meta = build_limits(routes)
pairs = build_pairs(orders, idx)
pol = SchedulePolicy.fast()

t = time.perf_counter()
res = solve_schedule(pairs, pol, limits, verify=False)   # 默认聚合
wall = time.perf_counter() - t
s = summarize(res, wall); s["aggregation"] = res.stats.get("aggregation")
Path("v1.5.3_full_agg_final.json").write_text(json.dumps(s, ensure_ascii=False, default=str, indent=2), encoding="utf-8")
print("AGG wall", round(wall,1), "elapsed", s.get("elapsed_s"), "agg", s["aggregation"],
      "\n  on", s["on_time"], "late", s["late"], "un", s["unassigned"], "transportable", s["transportable"],
      "non_trans", s["non_transportable"], "cost", s["total_cost"])

t = time.perf_counter()
res2 = solve_schedule(pairs, pol, limits, verify=False, chunk_size=1)   # 逐单
wall2 = time.perf_counter() - t
s2 = summarize(res2, wall2)
Path("v1.5.3_full_per_final.json").write_text(json.dumps(s2, ensure_ascii=False, default=str, indent=2), encoding="utf-8")
print("PER wall", round(wall2,1), "elapsed", s2.get("elapsed_s"),
      "\n  on", s2["on_time"], "late", s2["late"], "un", s2["unassigned"], "transportable", s2["transportable"],
      "non_trans", s2["non_transportable"], "cost", s2["total_cost"])
