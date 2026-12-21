#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""v1.3 补充试验：停车费（holding_per_day）对照 + 紧急度四档排序（urgency）。

同一份订单（计划池 A+L 14,469 单）、同一套假设线路（仅 R 公路 / W 铁路直达）与假设产能：
- S2 紧配置：运力 = ceil(峰值×0.80)、库容 = ceil(峰值×0.90)；
- S3 极紧：运力 = ceil(峰值×0.65)、库容 = ceil(峰值×0.75)。

问题：
1. 有了停车费，会不会还不如「早发优先」（无停车费）？→ 对照 code+停车费 vs code+无停车费；
2. 紧急度四档排序（公路急 → 铁路急公路宽 → 不能铁路公路宽 → 都宽 → 都赶不上）是否比 FIFO（code）好？

输出：04_v1.3对比试验结果/停车费与紧急度试验.json（每跑完一项即时落盘）

用法：python 01_算法模块/scripts/run_v13_urgency_exp.py
"""
from __future__ import annotations

import json
import sys
import time
from decimal import Decimal
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT / "01_算法模块" / "src"))
sys.path.insert(0, str(HERE))

import run_v11_benchmark as base                       # noqa: E402
import run_v12_benchmark as v12                        # noqa: E402
from omniroute_algo.scheduler import SchedulePolicy, solve_schedule  # noqa: E402

OUT_DIR = ROOT / "04_v1.3对比试验结果"
OUT_JSON = OUT_DIR / "停车费与紧急度试验.json"


def _pol(mode: str, holding: float, imp: int, thr: float = 5.0) -> SchedulePolicy:
    return SchedulePolicy(priority_mode=mode, priority_trials=(),
                          holding_per_day=Decimal(str(holding)),
                          improve_passes=imp, urgency_threshold_days=thr)


def variants(sc: str) -> list[tuple[str, SchedulePolicy]]:
    out = [
        ("code+停车费5元 imp1", _pol("code", 5, 1)),
        ("code无停车费0元 imp1", _pol("code", 0, 1)),
        ("code+停车费5元 imp2", _pol("code", 5, 2)),
    ]
    if sc == "S2":
        out += [
            ("urgency(5天)+停车费 imp1", _pol("urgency", 5, 1, 5)),
            ("urgency(5天)+停车费 imp2", _pol("urgency", 5, 2, 5)),
            ("urgency(3天)+停车费 imp1", _pol("urgency", 5, 1, 3)),
            ("urgency(7天)+停车费 imp1", _pol("urgency", 5, 1, 7)),
        ]
    else:
        out += [
            ("urgency(5天)+停车费 imp1", _pol("urgency", 5, 1, 5)),
        ]
    return out


def main():
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    km = base.load_km()
    plan_rows = [r for r in base.load_rows() if r["order_state"] in base.PLAN_STATES]
    pairs = base.build_order_routes(plan_rows, km)
    limits = {
        "S2": v12.build_limits(pairs, 0.80, 0.90)[0],
        "S3": v12.build_limits(pairs, 0.65, 0.75)[0],
    }
    doc = {
        "meta": {
            "date": "2026-12-21", "version": "v1.3",
            "orders_plan": len(pairs),
            "assumed_routes": "仅 R 公路 / W 铁路直达假设线路（订单无 S 水路）",
            "note": "停车费=5 元/台·日待装；无停车费=0（等价早发优先）；假设产能仅验证机制",
        },
        "scenarios": {},
    }

    def save():
        with open(OUT_JSON, "w", encoding="utf-8") as f:
            json.dump(doc, f, ensure_ascii=False, indent=2)

    print(f"计划池 A+L = {len(pairs)} 单；S2={len(limits['S2'])} 池, S3={len(limits['S3'])} 池", flush=True)
    for sc in ("S2", "S3"):
        for name, pol in variants(sc):
            t = time.perf_counter()
            res = solve_schedule(pairs, pol, limits[sc], verify=False)
            row = v12.summarize(res)
            row["wall_s"] = round(time.perf_counter() - t, 2)
            row["policy"] = (f"mode={pol.priority_mode} thr={pol.urgency_threshold_days} "
                             f"holding={pol.holding_per_day} imp={pol.improve_passes}")
            doc["scenarios"].setdefault(sc, {})[name] = row
            save()
            so = row["slot_over"]
            print(f"[{sc}] {name}: {row['elapsed_s']}s slot_over={so} hold_days={row['holding_days_total']} "
                  f"freight={row['freight_total']} holdc={row['holding_cost_total']} "
                  f"cong={row['congestion_cost_total']} acc={row['improve_accepted']}", flush=True)
    print("done ->", OUT_JSON, flush=True)


if __name__ == "__main__":
    main()
