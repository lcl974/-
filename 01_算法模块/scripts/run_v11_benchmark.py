#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""v1.1 排程器实测（2026-12-21）：v1.0 基线 vs v1.1，两套场景。

数据与口径
- 订单：`03_订单数据/OMNI订单_20261221.csv`（98,330 单）；
  **计划池 = order_state ∈ {A, L}（未发运）→ 14,469 单**，与系统「计划编制」同口径。
- 线路：数据包只有订单、没有 RCD/TPL 主表 → 按订单 OD 构造 **2 条假设直达线路**
  （R 公路 / W 铁路；订单 order_real_mode 实际只有这 2 种，无 S 水路），里程取 `solverbox/data/城市间里程_20261202.csv`。
- 产能/库容：数据包没有点线表 → 按 `build_assumed_limits` 的规则生成**假设承载配置**
  （只为验证机制：紧张度排序 / 拥挤加价 / 城市兜底 / 库容 / 缺口清单）。
- 本脚本输出的是「机制验证 + 对比」用数，**不代表真实业务方案**。

用法：python 01_算法模块/scripts/run_v11_benchmark.py [--sample N]
"""
from __future__ import annotations

import argparse
import collections
import csv
import json
import math
import sys
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "01_算法模块" / "src"
sys.path.insert(0, str(SRC))

from omniroute_algo.entities import Route, Segment, Order  # noqa: E402
from omniroute_algo.engine import solve as solve_v10       # noqa: E402
from omniroute_algo.policy import SolvePolicy              # noqa: E402
from omniroute_algo.capacity import CapacityLedger, ResourceCapacity  # noqa: E402
from omniroute_algo.scheduler import (SchedulePolicy, solve_schedule,  # noqa: E402
                                      STATUS_ON_TIME, STATUS_LATE, STATUS_UNASSIGNED,
                                      _slots, _n_max)
from omniroute_algo.timewindow import resolve_window       # noqa: E402

CSV_PATH = ROOT / "03_订单数据" / "OMNI订单_20261221.csv"
KM_PATH = SRC / "solverbox" / "data" / "城市间里程_20261202.csv"
OUT_DIR = ROOT / "04_v1.1修改说明与结果"
PLAN_STATES = ("A", "L")

CST = timezone(timedelta(hours=8))

# 假设线路参数：方式 → (速度 km/天, 固定附加天数, 单价 元/km)
HYPOTHETICAL_MODES = {
    "R": (800.0, 0.0, 1.60),
    "W": (550.0, 0.5, 0.95),
}
MODE_CN = {"R": "公路", "W": "铁路"}
ROUTE_MODES = ("R", "W")       # 与订单 order_real_mode 实际取值一致（无 S）


def load_km() -> dict:
    km = {}
    with open(KM_PATH, encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            try:
                km[(row["src_city"], row["dest_city"])] = float(row["km"] or 0)
            except Exception:
                pass
    return km


def load_rows() -> list[dict]:
    with open(CSV_PATH, encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def route_for(row: dict, mode: str, km_map: dict) -> Route:
    km = km_map.get((row["order_src_city"], row["order_dest_city"]), 1200.0)
    km = km if km > 0 else 50.0
    speed, extra, rate = HYPOTHETICAL_MODES[mode]
    otd = max(0.5, round((km / speed + extra) * 2) / 2)
    cost = round(km * rate + (150.0 if mode == "W" else 0.0), 2)
    seg = Segment(seq=1, line_code="", src_name=row["order_src_wh_name"],
                  src_city=row["order_src_city"], dest_name=row["order_dest_wh_name"],
                  dest_city=row["order_dest_city"], trans_mode=mode,
                  otd_days=otd, cost=Decimal(str(cost)))
    return Route(rcd=f"HYPO|{row['order_src_wh_name']}|{row['order_dest_wh_name']}|{mode}",
                 rc=f"RC|{row['order_src_city']}|{row['order_dest_city']}",
                 src_city=row["order_src_city"], dest=row["order_dest_wh_name"],
                 trans_mode=mode, segments=(seg,))


def build_order_routes(rows: list[dict], km_map: dict) -> list[tuple]:
    pairs = []
    for r in rows:
        o = Order.from_mapping(r)
        routes = [route_for(r, m, km_map) for m in ROUTE_MODES]
        pairs.append((o, routes))
    return pairs


def build_assumed_limits(pairs) -> tuple[dict, dict]:
    """按「JIT 日（最晚按时发运日）需求峰值」生成假设的运力/库容配置（元数据写进结果说明）。

    - 每单取代表路线：能按时的里运费最低者（不能按时则取 n_max 最大者）；
    - 在 JIT 日统计每个池的日需求（库容 = 当日在库台数）峰值；
    - 额度 = ceil(峰值 × 0.80)，库容 = ceil(峰值 × 0.90)；
    - 每 5 个仓留 1 个不配仓级 → 用它所在城市共享池（city-point / city-storage）验「城市兜底」；
    - 单量最小的城市整城不配（仓级城市级都缺）→ 进缺口清单（验「缺口清单」）。
    """
    pol = SchedulePolicy()
    src_whs = sorted({o.src_wh for o, _ in pairs if o.src_wh})
    dst_whs = sorted({o.dest_wh for o, _ in pairs if o.dest_wh})
    city_cnt = collections.Counter(o.src_city for o, _ in pairs if o.src_city)
    gap_city = min(sorted(city_cnt), key=lambda c: city_cnt[c])
    fb_src = {w for i, w in enumerate(src_whs) if i % 5 == 4}
    fb_dst = {w for i, w in enumerate(dst_whs) if i % 5 == 3}

    cap_day: collections.Counter = collections.Counter()
    sto_day: collections.Counter = collections.Counter()

    def _eff(kind: str, key: str, fb: str | None):
        wh = key.split(":", 1)[1] if ":" in key else key
        city = fb.split(":", 1)[1] if fb and ":" in fb else ""
        if city == gap_city:
            return None
        if kind == "capacity":
            if key.startswith("point:"):
                return fb if (wh in fb_src or wh in fb_dst) else key
            if key.startswith("city-road:"):
                return key
            return None
        if kind == "storage" and key.startswith("storage:"):
            return fb if (wh in fb_src or wh in fb_dst) else key
        return None

    for o, routes in pairs:
        w = resolve_window(o, hard=False, mode=pol.deadline_mode,
                           cutoff_hour=pol.late_cutoff_hour, shift_hours=pol.late_shift_hours)
        if w.dispatch is None or w.deadline is None:
            continue
        cands = [(_n_max(w.dispatch, r.otd_days, w.deadline), r) for r in routes]
        on = [(nm, r) for nm, r in cands if nm >= 0]
        if on:
            nm, r = min(on, key=lambda x: (x[1].cost_missing, x[1].cost, x[1].otd_days, x[1].rcd))
        else:
            nm, r = max(cands, key=lambda x: (x[0], -x[1].cost))
        d = w.dispatch + timedelta(days=max(0, nm))
        arr = d + timedelta(days=float(r.otd_days))
        for kind, key, fb, day, qty in _slots(o, r, d, arr, w, pol):
            pool = _eff(kind, key, fb)
            if pool is None:
                continue
            if kind == "capacity":
                cap_day[(pool, day)] += qty
            else:
                sto_day[(pool, day)] += qty

    def _peaks(counter):
        out: dict = {}
        for (pool, _day), v in counter.items():
            if v > out.get(pool, 0):
                out[pool] = v
        return out

    def _top(peaks, n=5):
        return [{"pool": p, "peak": round(v, 1)}
                for p, v in sorted(peaks.items(), key=lambda kv: -kv[1])[:n]]

    cap_peaks, sto_peaks = _peaks(cap_day), _peaks(sto_day)
    limits: dict[str, float] = {}
    for pool, v in cap_peaks.items():
        limits[pool] = float(max(3, math.ceil(v * 0.80)))
    for pool, v in sto_peaks.items():
        limits[pool] = float(max(5, math.ceil(v * 0.90)))

    meta = {
        "gap_city": gap_city,
        "city_fallback_src_whs": sorted(fb_src),
        "city_fallback_dst_whs": sorted(fb_dst),
        "rules": "JIT 日峰值需求；额度=ceil(峰值×0.80)（偏紧），库容=ceil(峰值×0.90)；"
                 "每5个仓留1个走城市共享池；最小单量城市整城不配→进缺口清单",
        "num_limits": len(limits),
        "top_capacity_peaks": _top(cap_peaks),
        "top_storage_peaks": _top(sto_peaks),
    }
    return limits, meta


def run_v10_baseline(pairs, rows, limits) -> dict:
    """v1.0（现算法，硬船期 + 容量台账）同数据基线。只认 point:* 仓级池（无城市兜底/无库容）。"""
    caps = {}
    for k, v in limits.items():
        if k.startswith("point:") or k.startswith("city-road:"):
            caps[k] = ResourceCapacity.from_mapping({"key": k, "scope": "POINT", "capacity": v})
    ledger = CapacityLedger(capacities=caps, road_daily_default=None)
    policy = SolvePolicy()
    t0 = time.perf_counter()
    plans = solve_v10(pairs, policy=policy, ledger=ledger)
    elapsed = time.perf_counter() - t0
    shape = collections.Counter()
    reasons = collections.Counter()
    for p in plans:
        if p.is_fallback:
            shape["fallback"] += 1
        elif p.assigned:
            shape["assigned"] += 1
        else:
            shape["unassigned"] += 1
        if p.reason_code:
            reasons[p.reason_code] += 1
    return {"elapsed_s": round(elapsed, 3), "orders": len(plans), "shape": dict(shape),
            "reason_codes": dict(reasons.most_common())}


def write_csv(items, path: Path):
    cols = ["order_code", "status", "rcd", "trans_mode", "dispatch", "arrival", "deadline",
            "shifted_days", "late_hours", "holding_days", "freight", "holding_cost",
            "congestion_cost", "late_penalty", "overflow_capacity", "overflow_storage",
            "overflow_penalty", "total_cost", "reasons", "detail"]
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        for it in items:
            w.writerow({
                "order_code": it.order_code, "status": it.status,
                "rcd": it.route.rcd if it.route else "",
                "trans_mode": it.route.trans_mode if it.route else "",
                "dispatch": it.dispatch.isoformat() if it.dispatch else "",
                "arrival": it.arrival.isoformat() if it.arrival else "",
                "deadline": it.deadline.isoformat() if it.deadline else "",
                "shifted_days": it.shifted_days, "late_hours": round(it.late_hours, 4),
                "holding_days": it.holding_days, "freight": str(it.freight),
                "holding_cost": str(it.holding_cost), "congestion_cost": str(it.congestion_cost),
                "late_penalty": str(it.late_penalty),
                "overflow_capacity": round(it.overflow_capacity, 4),
                "overflow_storage": round(it.overflow_storage, 4),
                "overflow_penalty": str(it.overflow_penalty), "total_cost": str(it.total_cost),
                "reasons": "|".join(it.reasons), "detail": it.detail,
            })


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--sample", type=int, default=0, help="只跑前 N 单（调试用）")
    ap.add_argument("--no-baseline", action="store_true")
    args = ap.parse_args()

    t_all = time.perf_counter()
    km_map = load_km()
    all_rows = load_rows()
    plan_rows = [r for r in all_rows if r["order_state"] in PLAN_STATES]
    if args.sample:
        plan_rows = plan_rows[: args.sample]
    print(f"CSV 全量 {len(all_rows)} 单；计划池 A+L = {len(plan_rows)} 单", flush=True)

    pairs = build_order_routes(plan_rows, km_map)
    limits, limits_meta = build_assumed_limits(pairs)

    out = {
        "meta": {
            "date": "2026-12-21",
            "csv": str(CSV_PATH.name), "rows_all": len(all_rows),
            "plan_pool": "order_state in {A,L}", "orders_plan": len(plan_rows),
            "assumed_routes": "per OD: R/W 直达假设线路（公路/铁路，与订单 order_real_mode 一致；里程→otd/成本见 HYPOTHETICAL_MODES）",
            "limits_meta": limits_meta,
            "note": "假设路网+假设产能配置，仅验证算法机制，不代表真实业务方案",
        },
        "scenarios": {},
    }

    # 固定 v1.1 口径（贪心、只 tightness 起点）以便复现 v1.1 的选优结果
    # （v1.2 起 SchedulePolicy() 默认带改进与多起点，报表超容也改为按占用分摊口径）
    def _v11_policy():
        # 固定 v1.1 口径：贪心 + tightness 单起点 + 旧拥挤阶梯，无预留/放宽
        return SchedulePolicy(improve_passes=0, priority_trials=("tightness",),
                              congestion_ladder=(), reserve_rigid=False, widen_on_late=False)

    # ---- 场景 S1：无产能/库容数据（全部记缺口）----
    res_s1 = solve_schedule(pairs, _v11_policy(), {}, verify=False)
    out["scenarios"]["S1_无产能数据"] = {"v11": res_s1.as_dict()}
    print("\n[S1 无产能数据] v1.1:", json.dumps(res_s1.stats, ensure_ascii=False), flush=True)
    print(f"  gap 条目 {len(res_s1.data_gaps)}，fallback 条目 {len(res_s1.fallbacks)}")

    # ---- 场景 S2：假设产能 + 库容 ----
    sc2 = {}
    if not args.no_baseline:
        sc2["v10_baseline"] = run_v10_baseline(pairs, plan_rows, limits)
        print("[S2 假设产能] v1.0 基线:", json.dumps(sc2["v10_baseline"], ensure_ascii=False), flush=True)
    res_s2 = solve_schedule(pairs, _v11_policy(), limits, verify=False)
    sc2["v11"] = res_s2.as_dict()
    out["scenarios"]["S2_假设产能"] = sc2
    print("[S2 假设产能] v1.1:", json.dumps(res_s2.stats, ensure_ascii=False), flush=True)
    print(f"  gap 条目 {len(res_s2.data_gaps)}，fallback 条目 {len(res_s2.fallbacks)}")

    # 样例（按单号排序取前 15 条 + 迟到/溢出各 5 条）
    by_code = sorted(res_s2.items, key=lambda it: it.order_code)
    samples = [it.as_dict() for it in by_code[:10]]
    late = [it.as_dict() for it in by_code if it.status == STATUS_LATE][:5]
    over = [it.as_dict() for it in by_code if it.overflow_capacity > 0 or it.overflow_storage > 0][:5]
    out["samples"] = {"first10": samples, "late5": late, "overflow5": over}
    out["meta"]["total_elapsed_s"] = round(time.perf_counter() - t_all, 2)

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    with open(OUT_DIR / "求解结果_v1.1.json", "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    write_csv(res_s2.items, OUT_DIR / "求解明细_场景S2_v1.1.csv")
    print(f"\n写出: {OUT_DIR / '求解结果_v1.1.json'}")
    print(f"写出: {OUT_DIR / '求解明细_场景S2_v1.1.csv'} ({len(res_s2.items)} 行)")


if __name__ == "__main__":
    main()
