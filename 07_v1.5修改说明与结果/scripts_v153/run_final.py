# -*- coding: utf-8 -*-
"""v1.5.3（主入口默认聚合）最终重跑：A+L 三档 默认聚合 vs 逐单对比。"""
import sys, json, time
from pathlib import Path
import pandas as pd
REPO = Path(r"C:/Users/Anji/Desktop/九域途策算法模块_20261221")
SRC = Path(r"C:/Users/Anji/Desktop/_tmp_v153/01_算法模块/src")
sys.path.insert(0, str(REPO / "01_算法模块" / "scripts"))
sys.path.insert(0, str(REPO / "07_v1.5修改说明与结果" / "scripts"))
sys.path.insert(0, str(SRC))
from _real_loader import load_routes, load_orders, build_route_index, build_limits, build_pairs, summarize, ORDERS
for _k in list(sys.modules):
    if _k.startswith("omniroute_algo"):
        del sys.modules[_k]
sys.path.insert(0, str(SRC))
from omniroute_algo.scheduler import SchedulePolicy, solve_schedule
import omniroute_algo
print("src:", omniroute_algo.__file__)
routes = load_routes(); orders = load_orders(); idx = build_route_index(routes); limits, meta = build_limits(routes)
st = pd.read_csv(ORDERS, encoding='utf-8-sig', dtype=str, usecols=['order_code', 'order_state'])
al = [o for o, s in zip(orders, st.order_state) if s in ('A', 'L')]
pairs = build_pairs(al, idx)
pops = {'fast': SchedulePolicy.fast(), 'standard': SchedulePolicy.standard(), 'precise': SchedulePolicy()}

out = {"meta": {"orders": len(pairs), "title": "v1.5.3 主入口默认聚合（chunk_size=20）"}}
for name in ('fast', 'standard', 'precise'):
    # 默认入口（聚合）
    t = time.perf_counter()
    res = solve_schedule(pairs, pops[name], limits, verify=False)
    wall = time.perf_counter() - t
    s = summarize(res, wall)
    s["aggregation"] = res.stats.get("aggregation")
    out[f"{name}_agg"] = s
    print(f"[{name} agg] wall={wall:.1f}s on={s['on_time']} late={s['late']} un={s['unassigned']} "
          f"freight={s['freight_total']} park={s['holding_cost_total']} cong={s['congestion_cost_total']} total={s['total_cost']} "
          f"comp={s['aggregation']['compression_ratio']}")
    # 逐单（chunk_size=1）对照
    t = time.perf_counter()
    res2 = solve_schedule(pairs, pops[name], limits, verify=False, chunk_size=1)
    wall2 = time.perf_counter() - t
    s2 = summarize(res2, wall2)
    out[f"{name}_per"] = s2
    print(f"[{name} per] wall={wall2:.1f}s on={s2['on_time']} late={s2['late']} un={s2['unassigned']} "
          f"freight={s2['freight_total']} total={s2['total_cost']}")
Path("v1.5.3_A+L_final.json").write_text(json.dumps(out, ensure_ascii=False, default=str, indent=2), encoding="utf-8")
print("saved")
