#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""v1.2 对比试验（2026-12-21）：多场景 × 多版本 × 关键口径消融。

场景（同一份订单、同一套假设线路）：
- S1 无产能数据：limits = {}，只比路线/发运日选择（验证缺口清单与"无池不约束"）。
- S2 紧配置：运力=ceil(JIT日峰值×0.80)、库容=ceil(JIT日峰值×0.90)（与 v1.1 同配置）。
- S3 极紧配置：运力=ceil(峰值×0.65)、库容=ceil(峰值×0.75)，压溢出/迟到极限。

版本 / 变体：
- v1.0 基线（原 engine.solve，硬船期 + 只认 point:*/city-road:* 仓级池）；
- v1.1 旧结果（读 04_v1.1修改说明与结果/求解结果_v1.1.json，旧报表口径）；
- v1.2 贪心（improve_passes=0，选优键与 v1.1 完全一致）；
- v1.2 改进 1/2 轮（improve_passes=1/2，1-opt 全局一致接受）；
- v1.2 多起点（priority_trials = tightness+slack / tightness+deadline）；
- 消融：无拥挤加价（surcharge=0）、按运费比例加价（rate=0.05）、
        input 顺序、slack 顺序、候选只留 1 条（破坏 1+1+1）。

输出：04_v1.2对比试验结果/对比试验_v1.2.json（每跑完一项即时落盘）
      04_v1.2对比试验结果/求解明细_场景S2_最优_v1.2.csv

用法：python 01_算法模块/scripts/run_v12_benchmark.py [--only S1,S2,S3]
"""
from __future__ import annotations

import argparse
import json
import math
import sys
import time
from decimal import Decimal
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT / "01_算法模块" / "src"))
sys.path.insert(0, str(HERE))

import run_v11_benchmark as base                       # noqa: E402
from omniroute_algo.scheduler import (SchedulePolicy, solve_schedule,  # noqa: E402
                                      STATUS_LATE, STATUS_ON_TIME, STATUS_UNASSIGNED)

OUT_DIR = ROOT / "04_v1.2对比试验结果"
OUT_JSON = OUT_DIR / "对比试验_v1.2.json"
V11_JSON = ROOT / "04_v1.1修改说明与结果" / "求解结果_v1.1.json"


# ---------------------------------------------------------------- 假设产能配置

def build_limits(pairs, cap_k: float, sto_k: float) -> tuple[dict, dict]:
    """按 JIT 日峰值生成假设产能：运力 ceil(峰值×cap_k)、库容 ceil(峰值×sto_k)。

    与 run_v11_benchmark.build_assumed_limits 同规则，只放开系数（供 S2/S3 共用）：
    每 5 个仓留 1 个走城市共享池；最小单量城市整城不配（缺口清单）。
    """
    import collections
    from datetime import timedelta

    pol = SchedulePolicy()
    src_whs = sorted({o.src_wh for o, _ in pairs if o.src_wh})
    dst_whs = sorted({o.dest_wh for o, _ in pairs if o.dest_wh})
    city_cnt = collections.Counter(o.src_city for o, _ in pairs if o.src_city)
    gap_city = min(sorted(city_cnt), key=lambda c: city_cnt[c])
    fb_src = {w for i, w in enumerate(src_whs) if i % 5 == 4}
    fb_dst = {w for i, w in enumerate(dst_whs) if i % 5 == 3}
    cap_day: collections.Counter = collections.Counter()
    sto_day: collections.Counter = collections.Counter()

    def _eff(kind, key, fb):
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
        w = base.resolve_window(o, hard=False, mode=pol.deadline_mode,
                                cutoff_hour=pol.late_cutoff_hour,
                                shift_hours=pol.late_shift_hours)
        if w.dispatch is None or w.deadline is None:
            continue
        cands = [(base._n_max(w.dispatch, r.otd_days, w.deadline), r) for r in routes]
        on = [(nm, r) for nm, r in cands if nm >= 0]
        if on:
            nm, r = min(on, key=lambda x: (x[1].cost_missing, x[1].cost, x[1].otd_days, x[1].rcd))
        else:
            nm, r = max(cands, key=lambda x: (x[0], -x[1].cost))
        d = w.dispatch + timedelta(days=max(0, nm))
        arr = d + timedelta(days=float(r.otd_days))
        for kind, key, fb, day, qty in base._slots(o, r, d, arr, w, pol):
            pool = _eff(kind, key, fb)
            if pool is None:
                continue
            (cap_day if kind == "capacity" else sto_day)[(pool, day)] += qty

    def _peaks(counter):
        out = {}
        for (pool, _day), v in counter.items():
            if v > out.get(pool, 0):
                out[pool] = v
        return out

    cap_peaks, sto_peaks = _peaks(cap_day), _peaks(sto_day)
    limits = {}
    for pool, v in cap_peaks.items():
        limits[pool] = float(max(3, math.ceil(v * cap_k)))
    for pool, v in sto_peaks.items():
        limits[pool] = float(max(5, math.ceil(v * sto_k)))
    meta = {"cap_k": cap_k, "sto_k": sto_k, "num_limits": len(limits),
            "gap_city": gap_city, "rules": f"运力=ceil(峰值×{cap_k})，库容=ceil(峰值×{sto_k})"}
    return limits, meta


# ---------------------------------------------------------------- 结果摘要

def summarize(res) -> dict:
    st = res.stats
    return {
        "elapsed_s": st["elapsed_s"],
        "orders": st["orders"],
        "on_time": st["on_time"], "late": st["late"], "unassigned": st["unassigned"],
        "late_hours_total": st["late_hours_total"],
        "slot_over": st.get("slot_over"),
        "with_overflow_capacity": st["with_overflow_capacity"],
        "with_overflow_storage": st["with_overflow_storage"],
        "holding_days_total": st["holding_days_total"],
        "freight_total": st["freight_total"],
        "holding_cost_total": st["holding_cost_total"],
        "congestion_cost_total": st["congestion_cost_total"],
        "late_penalty_total": st["late_penalty_total"],
        "overflow_penalty_total": st["overflow_penalty_total"],
        "reasons": st["reasons"],
        "improve_accepted": st.get("improve_accepted"),
        "trials": st.get("trials"),
        "num_gaps": len(res.data_gaps), "num_fallbacks": len(res.fallbacks),
    }


def run_variant(pairs, limits, **kw):
    # v1.2 口径固定：旧拥挤阶梯（50% 三等分）、无刚性预留、无放宽召回（v1.3 起默认已改新口径）
    params = dict(congestion_ladder=(), reserve_rigid=False, widen_on_late=False)
    params.update(kw)
    pol = SchedulePolicy(**params)
    t = time.perf_counter()
    res = solve_schedule(pairs, pol, limits, verify=False)
    t = time.perf_counter() - t
    out = summarize(res)
    out["wall_s"] = round(t, 2)
    return out, res


def save(doc):
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    with open(OUT_JSON, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, indent=2)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", default="S1,S2,S3")
    args = ap.parse_args()
    only = {x.strip() for x in args.only.split(",") if x.strip()}

    t_all = time.perf_counter()
    km = base.load_km()
    rows_all = base.load_rows()
    plan_rows = [r for r in rows_all if r["order_state"] in base.PLAN_STATES]
    pairs = base.build_order_routes(plan_rows, km)
    limits_s2, meta_s2 = build_limits(pairs, 0.80, 0.90)
    limits_s3, meta_s3 = build_limits(pairs, 0.65, 0.75)
    print(f"订单 A+L={len(pairs)}；S2 limits={len(limits_s2)} S3 limits={len(limits_s3)}", flush=True)

    doc = {"meta": {
        "date": "2026-12-21", "csv": base.CSV_PATH.name, "orders_plan": len(pairs),
        "plan_pool": "order_state in {A,L}", "assumed_routes": "R/W 直达假设线路（公路/铁路，与订单 order_real_mode 一致）",
        "limits_s2": meta_s2, "limits_s3": meta_s3,
        "note": "假设路网+假设产能，仅验证算法机制与相对优劣，不代表真实业务方案",
    }, "scenarios": {}, "v11_old": {}}

    if V11_JSON.exists():
        old = json.load(open(V11_JSON, encoding="utf-8"))
        for name, sc in old.get("scenarios", {}).items():
            doc["v11_old"][name] = sc.get("v11", {}).get("stats")

    best_s2 = None

    def record(sc_name, variant, res, extra=None):
        row = summarize(res)
        if extra:
            row.update(extra)
        doc["scenarios"].setdefault(sc_name, {})[variant] = row
        save(doc)
        so = row.get("slot_over") or {}
        print(f"[{sc_name}] {variant}: {row['elapsed_s']}s on={row['on_time']} late={row['late']} "
              f"un={row['unassigned']} slot_over={so} hold={row['holding_days_total']} "
              f"freight={row['freight_total']} holdc={row['holding_cost_total']} "
              f"cong={row['congestion_cost_total']} acc={row['improve_accepted']}", flush=True)

    # ============================ S1 无产能 ============================
    if "S1" in only:
        sc = "S1_无产能"
        for name, kw in [
            ("v1.2_greedy", dict(improve_passes=0)),
            ("v1.2_imp1", dict(improve_passes=1)),
            ("v1.2_imp1_trials", dict(improve_passes=1, priority_trials=("tightness", "slack"))),
        ]:
            _, res = run_variant(pairs, {}, **kw)
            record(sc, name, res)
            if name == "v1.2_imp1":
                doc["scenarios"][sc][name]["gaps"] = res.data_gaps
                save(doc)

    # ============================ S2 紧配置 ============================
    if "S2" in only:
        sc = "S2_紧配置"
        doc["scenarios"][sc + "_v10_baseline"] = base.run_v10_baseline(pairs, plan_rows, limits_s2)
        save(doc)
        print("[S2] v1.0 基线:", json.dumps(doc["scenarios"][sc + "_v10_baseline"], ensure_ascii=False), flush=True)
        variants = [
            ("v1.2_greedy", dict(improve_passes=0)),
            ("v1.2_imp1", dict(improve_passes=1)),
            ("v1.2_imp2", dict(improve_passes=2)),
            ("v1.2_imp1_trials_ts", dict(improve_passes=1, priority_trials=("tightness", "slack"))),
            ("v1.2_imp1_trials_td", dict(improve_passes=1, priority_trials=("tightness", "deadline"))),
            ("abl_no_congestion", dict(improve_passes=0, congestion_surcharge=Decimal("0"))),
            ("abl_rate05", dict(improve_passes=1, congestion_rate=Decimal("0.05"))),
            ("abl_input_order", dict(improve_passes=0, priority_mode="input", priority_trials=())),
            ("abl_slack_order", dict(improve_passes=0, priority_mode="slack", priority_trials=())),
            ("abl_cand1", dict(improve_passes=0, candidate_limit=1)),
        ]
        for name, kw in variants:
            _, res = run_variant(pairs, limits_s2, **kw)
            record(sc, name, res)
            if name in ("v1.2_imp1", "v1.2_imp1_trials_ts", "v1.2_imp1_trials_td"):
                base.write_csv(res.items, OUT_DIR / f"求解明细_场景S2_{name}.csv")
            if name == "v1.2_imp1_trials_ts":
                best_s2 = res
        doc["scenarios"][sc]["labels"] = {k: v for k, v in doc["v11_old"].items()}

    # ============================ S3 极紧配置 ============================
    if "S3" in only:
        sc = "S3_极紧配置"
        doc["scenarios"][sc + "_v10_baseline"] = base.run_v10_baseline(pairs, plan_rows, limits_s3)
        save(doc)
        print("[S3] v1.0 基线:", json.dumps(doc["scenarios"][sc + "_v10_baseline"], ensure_ascii=False), flush=True)
        for name, kw in [
            ("v1.2_greedy", dict(improve_passes=0)),
            ("v1.2_imp1", dict(improve_passes=1)),
            ("v1.2_imp1_trials_ts", dict(improve_passes=1, priority_trials=("tightness", "slack"))),
        ]:
            _, res = run_variant(pairs, limits_s3, **kw)
            record(sc, name, res)

    doc["meta"]["total_elapsed_s"] = round(time.perf_counter() - t_all, 1)
    save(doc)
    print(f"完成，总耗时 {doc['meta']['total_elapsed_s']}s -> {OUT_JSON}", flush=True)


if __name__ == "__main__":
    main()
