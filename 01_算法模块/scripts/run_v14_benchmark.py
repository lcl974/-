#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""v1.4 提速对比试验（2026-12-21）：精简选项 + 槽位模板快路径 + 多起点并行。

口径与 v1.1~v1.3 完全一致：计划池 A+L 14,469 单；假设线路 R/W（订单 order_real_mode 实际方式）；
S2 紧配置 = 运力 ceil(峰值×0.80)、库容 ceil(峰值×0.90)；金额同上。

内容：
一、A+L S2 三档预设：v1.3 口径 vs v1.4（逐单结果比对 + 用时）
二、A+L S2 分项消融（单起点贪心）：基线 / 只开精简 / 精简+快路径
三、全量 98,330 单：v1.4 三档用时（极速/标准/精排并行），对比 v1.3 全量实测（全量98k_v1.3实测.json）

用法：python 01_算法模块/scripts/run_v14_benchmark.py [--only al|full|all]
输出：04_v1.4对比试验结果/对比试验_v1.4.json（每项即时落盘）、求解明细_场景S2_v1.4.csv
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT / "01_算法模块" / "src"))
sys.path.insert(0, str(HERE))

import run_v11_benchmark as base                       # noqa: E402
import run_v12_benchmark as v12                        # noqa: E402
from omniroute_algo.scheduler import SchedulePolicy, solve_schedule  # noqa: E402

OUT_DIR = ROOT / "04_v1.4对比试验结果"
OUT_JSON = OUT_DIR / "对比试验_v1.4.json"


def sig(res):
    """逐单签字：用于验证「提速前后结果逐单一致」。"""
    out = []
    for it in res.items:
        out.append((it.order_code, it.status, it.route.rcd if it.route else None,
                    str(it.dispatch), str(it.arrival), it.shifted_days,
                    round(it.late_hours, 6), str(it.freight), str(it.holding_cost),
                    str(it.congestion_cost), round(it.overflow_capacity, 4),
                    round(it.overflow_storage, 4), tuple(it.reasons), it.holding_days))
    return out


def summarize(res, wall):
    row = v12.summarize(res)
    row["wall_s"] = round(wall, 2)
    row["sig"] = sig(res)
    return row


def strip(row):
    return {k: v for k, v in row.items() if k != "sig"}


def run_one(pairs, limits, policy, name):
    t = time.perf_counter()
    res = solve_schedule(pairs, policy, limits, verify=False)
    wall = time.perf_counter() - t
    return res, summarize(res, wall)


def diff_count(a, b):
    return sum(1 for x, y in zip(a, b) if x != y) + abs(len(a) - len(b))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", default="all", choices=["al", "full", "all"])
    args = ap.parse_args()

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    doc = {"meta": {"date": "2026-12-21", "version": "v1.4",
                    "routes": "R/W 假设直达线路（与订单 order_real_mode 一致）",
                    "note": "线路/产能为假设配置，仅验证机制与性能；用时为本机单进程（并行档为多进程）"},
           "al_s2": {}, "al_ablation": {}, "full_98k": {}, "checks": {}}
    if OUT_JSON.exists():                 # --only al / full 分次跑时合并，不互相覆盖
        old = json.loads(OUT_JSON.read_text(encoding="utf-8"))
        for k in ("al_s2", "al_ablation", "full_98k", "checks"):
            doc[k].update(old.get(k) or {})
        doc["meta"].update(old.get("meta") or {})

    def save():
        with open(OUT_JSON, "w", encoding="utf-8") as f:
            json.dump(doc, f, ensure_ascii=False, indent=2)

    km = base.load_km()
    rows = base.load_rows()

    if args.only in ("al", "all"):
        plan_rows = [r for r in rows if r["order_state"] in base.PLAN_STATES]
        pairs = base.build_order_routes(plan_rows, km)
        limits, meta = v12.build_limits(pairs, 0.80, 0.90)
        doc["meta"]["s2_limits"] = meta
        print(f"A+L = {len(pairs)} 单；S2 池数 {len(limits)}", flush=True)

        # ---- 一、三档预设：v1.3 口径 vs v1.4 ----
        v13 = dict(lean_options=False, fast_path=False)
        presets = [
            ("极速档", SchedulePolicy(improve_passes=0, priority_trials=("tightness",), **v13),
             SchedulePolicy.fast()),
            ("标准档", SchedulePolicy(improve_passes=1, priority_mode="code", priority_trials=(), **v13),
             SchedulePolicy.standard()),
            ("精排-串行", SchedulePolicy(**v13),
             SchedulePolicy(parallel_trials=False)),
            ("精排-并行", None,
             SchedulePolicy(parallel_trials=True)),
        ]
        for label, pol13, pol14 in presets:
            if pol13 is not None:
                _, r13 = run_one(pairs, limits, pol13, label)
                doc["al_s2"][f"{label}|v1.3"] = strip(r13)
                save()
                print(f"[A+L] {label} v1.3: {r13['wall_s']}s obj={r13['elapsed_s']} "
                      f"over={r13['slot_over']} cash="
                      f"{float(r13['freight_total']) + float(r13['holding_cost_total']):.2f}", flush=True)
            res14, r14 = run_one(pairs, limits, pol14, label)
            doc["al_s2"][f"{label}|v1.4"] = strip(r14)
            save()
            print(f"[A+L] {label} v1.4: {r14['wall_s']}s over={r14['slot_over']} "
                  f"cash={float(r14['freight_total']) + float(r14['holding_cost_total']):.2f} "
                  f"trials={[t.get('mode') for t in (r14.get('trials') or [])]}", flush=True)
            if pol13 is not None:
                d = diff_count(r13["sig"], r14["sig"])
                doc["checks"][f"{label}|v1.3-vs-v1.4"] = {"diff_items": d,
                                                           "identical": d == 0,
                                                           "speedup": round(r13["wall_s"] / r14["wall_s"], 2)}
                print(f"      逐单一致? diff={d} 提速 {r13['wall_s']/r14['wall_s']:.2f}x", flush=True)
            if label == "精排-串行":
                serial_sig = r14["sig"]
                serial_wall = r14["wall_s"]
            if label == "精排-并行":
                d = diff_count(serial_sig, r14["sig"])
                doc["checks"]["精排|串行-vs-并行"] = {"diff_items": d, "identical": d == 0,
                                                       "speedup": round(serial_wall / r14["wall_s"], 2)}
                print(f"      串行 vs 并行 逐单一致? diff={d} 提速 {serial_wall/r14['wall_s']:.2f}x", flush=True)
                base.write_csv(res14.items, OUT_DIR / "求解明细_场景S2_v1.4.csv")

        # ---- 二、分项消融（单起点贪心） ----
        ab = [("v1.3贪心(基线)", SchedulePolicy(improve_passes=0, priority_trials=("tightness",), **v13)),
              ("v1.4-只开精简", SchedulePolicy(improve_passes=0, priority_trials=("tightness",),
                                          lean_options=True, fast_path=False)),
              ("v1.4-精简+快路径", SchedulePolicy.fast())]
        prev = None
        for label, pol in ab:
            res, row = run_one(pairs, limits, pol, label)
            doc["al_ablation"][label] = strip(row)
            save()
            d = diff_count(prev, row["sig"]) if prev is not None else 0
            prev = row["sig"]
            doc["checks"][f"消融|{label}"] = {"diff_items": d, "identical": d == 0}
            print(f"[消融] {label}: {row['wall_s']}s over={row['slot_over']} diff_vs_prev={d}", flush=True)

    if args.only in ("full", "all"):
        pairs_all = base.build_order_routes(rows, km)
        limits, meta = v12.build_limits(pairs_all, 0.80, 0.90)
        doc["meta"]["full_orders"] = len(pairs_all)
        doc["meta"]["full_limits"] = meta
        print(f"全量 = {len(pairs_all)} 单；S2 池数 {len(limits)}", flush=True)
        runs = [("极速档", SchedulePolicy.fast()),
                ("标准档", SchedulePolicy.standard()),
                ("精排-并行", SchedulePolicy(parallel_trials=True))]
        for label, pol in runs:
            res, row = run_one(pairs_all, limits, pol, label)
            doc["full_98k"][label] = strip(row)
            save()
            print(f"[全量] {label}: {row['wall_s']}s on={row['on_time']} late={row['late']} "
                  f"un={row['unassigned']} over={row['slot_over']} hold={row['holding_days_total']} "
                  f"cash={float(row['freight_total']) + float(row['holding_cost_total']):.2f}",
                  flush=True)

    save()
    print("done", flush=True)


if __name__ == "__main__":
    main()
