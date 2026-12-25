# -*- coding: utf-8 -*-
import sys, json
from pathlib import Path
from collections import Counter
import pandas as pd
REPO = Path(r"C:/Users/Anji/Desktop/九域途策算法模块_20261221")
SRC = Path(r"C:/Users/Anji/Desktop/_tmp_v153/01_算法模块/src")
sys.path.insert(0, str(REPO / "07_v1.5修改说明与结果" / "scripts"))
from _real_loader import load_routes, load_orders, build_route_index, build_limits, build_pairs, ORDERS
for k in list(sys.modules):
    if k.startswith("omniroute_algo"): del sys.modules[k]
sys.path.insert(0, str(SRC))
from omniroute_algo.scheduler import SchedulePolicy, solve_schedule
routes = load_routes(); orders = load_orders(); idx = build_route_index(routes); limits, meta = build_limits(routes)
pairs = build_pairs(orders, idx)
pol = SchedulePolicy.fast()
res_a = solve_schedule(pairs, pol, limits, verify=False)
res_p = solve_schedule(pairs, pol, limits, verify=False, chunk_size=1)
ma = {i.order_code: i for i in res_a.items}
mp = {i.order_code: i for i in res_p.items}
diff = [c for c in ma if ma[c].category != mp[c].category]
kinds = Counter()
for c in diff:
    a, p = ma[c], mp[c]
    kinds[(p.category, a.category, tuple(p.class_reasons or ()), tuple(a.class_reasons or ()), a.category == "TRANSPORTABLE")] += 1
for k, v in kinds.most_common(12):
    print(v, k)
# 详细一条
for c in diff[:3]:
    a, p = ma[c], mp[c]
    print("\n==", c)
    print(" agg:", a.category, a.status, "route", a.route.rcd if a.route else None, "disp", a.dispatch, "arr", a.arrival, "cls", a.class_reasons, "overCap", a.overflow_capacity, "overSto", a.overflow_storage)
    print(" per:", p.category, p.status, "route", p.route.rcd if p.route else None, "disp", p.dispatch, "arr", p.arrival, "cls", p.class_reasons, "overCap", p.overflow_capacity, "overSto", p.overflow_storage)
