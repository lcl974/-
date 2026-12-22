# -*- coding: utf-8 -*-
"""真数据基准：线路 JY_BASE_ROUTE(704) / 运力·库容(路由与线路明细 xlsx) / 订单 98,330。"""
from __future__ import annotations

import json
import sys
import time
from decimal import Decimal
from pathlib import Path

import pandas as pd

REPO = Path("C:/Users/Anji/Desktop/九域途策算法模块_20261221")
SRC = REPO / "01_算法模块" / "src"
sys.path.insert(0, str(SRC))
sys.path.insert(0, str(REPO / "01_算法模块" / "scripts"))

from omniroute_algo.entities import Order, Route, Segment  # noqa: E402

DATA = Path("C:/Users/Anji/Desktop/测试数据")
ZIP_DIR = DATA / "plan-tables_20261203_1032"
XLSX = DATA / "路由与线路明细-含价格时间-含库容运力.xlsx"
ORDERS = REPO / "03_订单数据" / "OMNI订单_20261221.csv"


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
    return [Order.from_mapping(r) for r in df.to_dict("records")]


def build_route_index(routes):
    idx: dict[tuple[str, str], list[Route]] = {}
    for r in routes:
        if not r.segments:
            continue
        key = (r.segments[0].src_name, r.dest)
        idx.setdefault(key, []).append(r)
    return idx


def build_limits(routes):
    """真数据产能/库容 → scheduler 池键。

    - 城市公路日运力：JY_BASE_POINT_CAPACITY CITY × OUTBOUND_CAPACITY（单位 R，CAPACITY 台/天）→ city-road:{城}
    - 分段运力：路由与线路明细·运力信息，按 TPL 取「运力值(台/天)」→ line:{rcd}:{tpl}
      （公路 400/600 台/天；铁路 290~1305 台/批，按天计）
    - 起点仓库容：路由与线路明细·库容信息 WAREHOUSE → storage:{仓}
    """
    limits: dict[str, float] = {}
    meta = {"city_road": {}, "line": {}, "storage": {}, "line_missing": []}

    # 1) 城市公路
    pc = pd.read_excel(ZIP_DIR / "JY_BASE_POINT_CAPACITY.xlsx", "数据")
    city_rows = pc[(pc["NODE_TYPE"] == "CITY") & (pc["CAPACITY_CATEGORY"] == "OUTBOUND_CAPACITY")
                   & (pc["IS_DISABLED"] != 1)]
    for _, r in city_rows.iterrows():
        val = r["CAPACITY"]
        if pd.isna(val) or float(val) <= 0:
            continue
        key = f"city-road:{r['NODE_NAME']}"
        limits[key] = float(val)
        meta["city_road"][key] = float(val)

    # 2) 分段运力（按 TPL；同一 TPL 值唯一）
    cap = pd.read_excel(XLSX, "运力信息")
    tpl_cap: dict[str, float] = {}
    for _, r in cap.iterrows():
        tpl = r["参考TPL编码"]
        val = r["运力值(台/天)"]
        if pd.isna(tpl) or str(tpl).strip() == "" or pd.isna(val):
            continue
        tpl_cap[str(tpl)] = float(val)
    for rt in routes:
        for seg in rt.segments:
            tpl = seg.line_code
            v = tpl_cap.get(tpl)
            if v is None or v <= 0:
                meta["line_missing"].append((rt.rcd, tpl))
                continue
            key = f"line:{rt.rcd}:{tpl}"
            limits[key] = v
            meta["line"][key] = v

    # 3) 库容（起点仓库）
    st = pd.read_excel(XLSX, "库容信息")
    wh = st[(st["节点类型(NODE_TYPE)"] == "WAREHOUSE")
            & (st["能力类别(CAPACITY_CATEGORY)"] == "STORAGE_CAPACITY")]
    for _, r in wh.iterrows():
        name, val = r["节点名称(NODE_NAME)"], r["能力总数(台)(CAPACITY)"]
        if pd.isna(val):
            continue
        key = f"storage:{name}"
        limits[key] = float(val)
        meta["storage"][key] = float(val)
    return limits, meta


def build_pairs(orders, idx):
    pairs = []
    for o in orders:
        pairs.append((o, list(idx.get((o.src_wh, o.dest_wh), ()))))
    return pairs


def summarize(res, wall):
    st = res.stats
    return {
        "wall_s": round(wall, 2), "elapsed_s": st["elapsed_s"], "orders": st["orders"],
        "on_time": st["on_time"], "late": st["late"], "unassigned": st["unassigned"],
        "late_hours_total": st["late_hours_total"],
        "slot_over": st.get("slot_over"),
        "with_overflow_capacity": st["with_overflow_capacity"],
        "with_overflow_storage": st["with_overflow_storage"],
        "holding_days_total": st["holding_days_total"],
        "freight_total": st["freight_total"], "holding_cost_total": st["holding_cost_total"],
        "congestion_cost_total": st["congestion_cost_total"],
        "late_penalty_total": st["late_penalty_total"],
        "overflow_penalty_total": st["overflow_penalty_total"],
        "total_cost": st.get("total_cost"),
        "reasons": st["reasons"], "improve_accepted": st.get("improve_accepted"),
        # ---- v1.5 新字段 ----
        "transportable": st.get("transportable"),
        "non_transportable": st.get("non_transportable"),
        "transportable_pct": st.get("transportable_pct"),
        "class_reasons": st.get("class_reasons"),
        "over_cap_units_total": st.get("over_cap_units_total"),
        "over_storage_units_total": st.get("over_storage_units_total"),
        "rail_waste_cost_total": st.get("rail_waste_cost_total"),
        "rail": st.get("rail"),
        "pool_usage": st.get("pool_usage"),
        "no_route_orders": st.get("no_route_orders"),
        "no_route_od_count": st.get("no_route_od_count"),
        "road_fallback": ({**{k: v for k, v in (st.get("road_fallback") or {}).items() if k != "od"},
                          "od": [{k: v for k, v in x.items() if k != "order_codes"}
                                 for x in ((st.get("road_fallback") or {}).get("od") or [])]}
                         if st.get("road_fallback") else None),
        "no_route_od_top": (st.get("no_route_od") or [])[:20],
        "weights": st.get("weights"),
        "improve_accepted_note": st.get("improve_accepted"),
        "trials": st.get("trials"),
        "num_gaps": len(res.data_gaps), "num_fallbacks": len(res.fallbacks),
        "gap_top": sorted(((g["kind"], g["key"], g.get("hits", 0)) for g in res.data_gaps),
                          key=lambda x: -x[2])[:15],
    }
