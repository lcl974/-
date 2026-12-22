# -*- coding: utf-8 -*-
"""v1.0 交付包原样算法 × 真数据（JY_BASE_ROUTE 704 条 + 运力/库容表 + 98,330 订单）。

用法: python _v10_run.py al|full
只读 v1.0 导出的源码（_v10_pkg/...），不碰仓库当前 v1.4 工作树。
"""
from __future__ import annotations

import collections
import json
import sys
import time
from decimal import Decimal
from pathlib import Path

ROOT = Path("D:/2026-12-21-09-28-59")
V10_SRC = ROOT / "_v10_pkg" / "01_算法模块" / "src"
sys.path.insert(0, str(V10_SRC))

import pandas as pd  # noqa: E402

from omniroute_algo.capacity import (CapacityLedger, ResourceCapacity,  # noqa: E402
                                     SCOPE_CITY_ROAD, SCOPE_LINE)
from omniroute_algo.engine import solve  # noqa: E402
from omniroute_algo.entities import Order, Route, Segment  # noqa: E402
from omniroute_algo.policy import SolvePolicy  # noqa: E402

DATA = Path("C:/Users/Anji/Desktop/测试数据")
ZIP_DIR = DATA / "plan-tables_20261203_1032"
XLSX = DATA / "路由与线路明细-含价格时间-含库容运力.xlsx"
ORDERS = Path("C:/Users/Anji/Desktop/九域途策算法模块_20261221/03_订单数据/OMNI订单_20261221.csv")


def load_routes():
    b = pd.read_excel(ZIP_DIR / "JY_BASE_ROUTE.xlsx", "数据")
    routes = []
    for s in b.PAYLOAD:
        p = json.loads(s)
        segs = tuple(
            Segment(
                seq=int(x.get("segment_seq") or 0),
                line_code=str(x.get("tpl_code") or ""),
                src_name=str(x.get("src_name") or ""),
                src_city=str(x.get("src_city") or ""),
                dest_name=str(x.get("dest_name") or ""),
                dest_city=str(x.get("dest_city") or ""),
                trans_mode=str(x.get("trans_mode") or "").upper(),
                otd_days=float(x.get("otd") or 0.0),
                cost=Decimal(str(x.get("cost") or "0")),
            )
            for x in p.get("segments") or []
        )
        routes.append(Route(
            rcd=str(p["rcd"]), rc=str(p.get("rc") or ""),
            src_city=str(p.get("src_city") or ""), dest=str(p.get("dest_name") or ""),
            trans_mode=str(p.get("trans_mode") or "").upper(), segments=segs,
            declared_split=str(p.get("split_number") or ""),
            cost_missing=str(p.get("cost_source") or "").upper() == "MISSING",
        ))
    return routes


def load_orders():
    df = pd.read_csv(ORDERS, encoding="utf-8-sig", dtype=str)
    return [Order.from_mapping(r) for r in df.to_dict("records")], df


def build_route_index(routes):
    idx: dict[tuple[str, str], list[Route]] = {}
    for r in routes:
        if not r.segments:
            continue
        key = (r.segments[0].src_name, r.dest)
        idx.setdefault(key, []).append(r)
    return idx


def build_capacities():
    """v1.0 只认 city-road / line / point 三类池：真数据只配前两类（库容 v1.0 无此概念）。"""
    caps: dict[str, ResourceCapacity] = {}
    pc = pd.read_excel(ZIP_DIR / "JY_BASE_POINT_CAPACITY.xlsx", "数据")
    city_rows = pc[(pc["NODE_TYPE"] == "CITY") & (pc["CAPACITY_CATEGORY"] == "OUTBOUND_CAPACITY")
                   & (pc["IS_DISABLED"] != 1)]
    for _, r in city_rows.iterrows():
        val = r["CAPACITY"]
        if pd.isna(val) or float(val) <= 0:
            continue
        k = f"city-road:{r['NODE_NAME']}"
        caps[k] = ResourceCapacity(key=k, scope=SCOPE_CITY_ROAD, limit=float(val))
    cap = pd.read_excel(XLSX, "运力信息")
    tpl_cap: dict[str, float] = {}
    for _, r in cap.iterrows():
        tpl = r["参考TPL编码"]
        val = r["运力值(台/天)"]
        if pd.isna(tpl) or str(tpl).strip() == "" or pd.isna(val):
            continue
        tpl_cap[str(tpl)] = float(val)
    routes = load_routes()
    for rt in routes:
        for seg in rt.segments:
            v = tpl_cap.get(seg.line_code)
            if v is None or v <= 0:
                continue
            k = f"line:{rt.rcd}:{seg.line_code}"
            caps[k] = ResourceCapacity(key=k, scope=SCOPE_LINE, limit=v)
    return caps


def main():
    scope = sys.argv[1] if len(sys.argv) > 1 else "al"
    t0 = time.perf_counter()
    routes = load_routes()
    orders, df = load_orders()
    idx = build_route_index(routes)
    caps = build_capacities()
    t_load = time.perf_counter() - t0

    if scope == "al":
        orders = [o for o, s in zip(orders, df["order_state"].tolist()) if s in ("A", "L")]
    pairs = [(o, list(idx.get((o.src_wh, o.dest_wh), ()))) for o in orders]
    n_routes = sum(1 for _, rs in pairs if rs)
    print(f"scope={scope} orders={len(pairs)} with_routes={n_routes} load_s={t_load:.1f}", flush=True)

    policy = SolvePolicy()  # 交付包默认口径：硬船期、允许 R/W/S、城市公路未配=不限、公路兜底
    ledger = CapacityLedger(capacities=caps, road_daily_default=None)
    t = time.perf_counter()
    plans = solve(pairs, policy=policy, ledger=ledger)
    wall = time.perf_counter() - t

    # ---- 汇总 ----
    reasons = collections.Counter()
    warn = collections.Counter()
    modes = collections.Counter()
    shift_hist = collections.Counter()
    assigned = fallback = unassigned = late = 0
    late_hours = 0.0
    cost_total = Decimal("0")
    cost_by_scope = collections.defaultdict(Decimal)
    usage_key_prefix = collections.Counter()
    late_by_reason = collections.Counter()
    fallback_late = 0
    for p in plans:
        c = p.candidate
        if c is None:
            unassigned += 1
            reasons[p.reason_code or "?"] += 1
            continue
        assigned += 1
        if p.is_fallback:
            fallback += 1
            reasons[p.reason_code or "?"] += 1
            for w in p.warnings:
                warn[w.code] += 1
        modes[c.route.trans_mode] += 1
        shift_hist[min(c.shifted_days, 30)] += 1
        cost_total += c.route.cost
        cost_by_scope[scope] += c.route.cost
        w = c.window
        if w.deadline is not None and c.arrival is not None and c.arrival > w.deadline:
            late += 1
            lh = (c.arrival - w.deadline).total_seconds() / 3600.0
            late_hours += lh
            late_by_reason[p.reason_code or ("FALLBACK_LATE" if p.is_fallback else "?")] += 1
            if p.is_fallback:
                fallback_late += 1
        for u in p.usage:
            usage_key_prefix[u["pool"].split("|")[0]] += 1

    # 台账超容
    ov = ledger.overflows()
    ov_by_scope = collections.Counter()
    ov_sum = collections.Counter()
    ov_slots = collections.Counter()
    ov_keys = collections.Counter()
    for row in ov:
        k = row["key"]
        kind = "city-road" if k.startswith("city-road:") else ("line" if k.startswith("line:") else "point")
        ov_by_scope[kind] += 1
        ov_sum[kind] += row["used"] - row["limit"]
        ov_slots[k] += 1
        ov_keys[k] += row["used"] - row["limit"]

    out = {
        "scope": scope, "version": "v1.0-original",
        "orders": len(plans), "with_routes": n_routes, "wall_s": round(wall, 2),
        "load_s": round(t_load, 1),
        "assigned": assigned, "normal": assigned - fallback, "fallback": fallback,
        "unassigned": unassigned,
        "late": late, "late_hours_total": round(late_hours, 2),
        "fallback_late": fallback_late,
        "late_by_reason": dict(late_by_reason),
        "reasons": dict(reasons), "warnings": dict(warn),
        "modes": dict(modes),
        "shift_days": {"mean": round(sum(k * v for k, v in shift_hist.items()) / max(1, assigned), 2),
                       "shifted_orders": assigned - shift_hist.get(0, 0),
                       "max_clipped": max(shift_hist) if shift_hist else 0,
                       "hist_capped30": {str(k): shift_hist[k] for k in sorted(shift_hist)}},
        "cost_total": str(cost_total),
        "overflow_slots_by_kind": dict(ov_by_scope),
        "overflow_qty_by_kind": {k: round(v, 1) for k, v in ov_sum.items()},
        "overflow_top_keys": ov_keys.most_common(12),
        "caps": {"city_road": {k.split(":", 1)[1]: v.limit for k, v in caps.items() if k.startswith("city-road:")},
                 "line_pools": sum(1 for k in caps if k.startswith("line:"))},
    }
    path = ROOT / f"v10_real_{scope}.json"
    path.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(out, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
