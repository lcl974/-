# -*- coding: utf-8 -*-
import sys, time, json
from pathlib import Path
REPO = Path(r"C:/Users/Anji/Desktop/九域途策算法模块_20261221")
sys.path.insert(0, str(REPO / "01_算法模块" / "scripts"))
sys.path.insert(0, str(REPO / "07_v1.5修改说明与结果" / "scripts"))
from _real_loader import load_routes, load_orders, build_route_index, build_limits, build_pairs, ORDERS
for k in list(sys.modules):
    if k.startswith("omniroute_algo"):
        del sys.modules[k]
sys.path.insert(0, r"C:/Users/Anji/Desktop/_tmp_v153/01_算法模块/src")
import pandas as pd
from omniroute_algo.scheduler import SchedulePolicy, solve_schedule
import omniroute_algo
print("module:", omniroute_algo.__file__)

routes = load_routes(); orders = load_orders(); idx = build_route_index(routes); limits, meta = build_limits(routes)
st = pd.read_csv(ORDERS, encoding='utf-8-sig', dtype=str, usecols=['order_code', 'order_state'])
al = [o for o, s in zip(orders, st.order_state) if s in ('A', 'L')]
pairs = build_pairs(al, idx)

pol = SchedulePolicy.fast()
t = time.perf_counter()
res = solve_schedule(pairs, pol, limits, verify=True)   # 默认入口，不传 chunk_size
wall = time.perf_counter() - t
s = res.stats
print("aggregation:", s.get("aggregation"))
vr = res.verify_report
print("verify ok:", vr.ok, "errors:", len(vr.errors), "warns:", len(vr.warnings), "elapsed:", round(vr.elapsed_s,3))
for e in vr.errors[:8]:
    print("  ERR:", e)
print("cost:", json.dumps({k: s.get(k) for k in ('orders','on_time','late','unassigned','transportable','non_transportable','total_cost')}, ensure_ascii=False, default=str))
print("wall:", round(wall, 2))
