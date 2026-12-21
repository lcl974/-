#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""v1.3 对比试验（2026-12-21）：刚性预留 / 剩余容量阶梯 / Pareto 候选+裁剪记录 / 放宽召回 / 已过船期。

同一份订单（计划池 A+L 14,469 单）、同一套假设线路与假设产能（与 v1.1/v1.2 相同）：
- S1 无产能数据：limits = {}（比路线/发运日选择与缺口清单）；
- S2 紧配置：运力 = ceil(峰值×0.80)、库容 = ceil(峰值×0.90)；
- S3 极紧：运力 = ceil(峰值×0.65)、库容 = ceil(峰值×0.75)。

对照：
- v1.2 基线：旧拥挤阶梯（threshold 三等分）+ 无预留 + 无放宽；
- v1.3 默认（precise）：新阶梯（剩 50% 不加 / 20%~50% 一档 / <20% 三档）+ 刚性预留 + 放宽召回；
- 消融：旧阶梯、标准档、极速档、候选限 1（不放宽 vs 放宽）。

输出：04_v1.3对比试验结果/对比试验_v1.3.json（每跑完一项即时落盘）
      04_v1.3对比试验结果/求解明细_场景S2_v1.3.csv

用法：python 01_算法模块/scripts/run_v13_benchmark.py
"""
from __future__ import annotations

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

OUT_DIR = ROOT / "04_v1.3对比试验结果"
OUT_JSON = OUT_DIR / "对比试验_v1.3.json"


def summarize(res) -> dict:
    row = v12.summarize(res)
    st = res.stats
    row["widen_fixed"] = st.get("widen_fixed")
    row["reserve_slots"] = st.get("reserve_slots")
    row["candidate_trim"] = st.get("candidate_trim")
    return row


def _v12_baseline() -> SchedulePolicy:
    """v1.2 默认口径（旧拥挤阶梯 50% 三等分、无预留、无放宽、tightness+code 多起点 2 轮改进）。"""
    return SchedulePolicy(congestion_ladder=(), reserve_rigid=False,
                          widen_on_late=False, improve_passes=2,
                          priority_trials=("tightness", "code"))


def variants(sc: str) -> list[tuple[str, SchedulePolicy]]:
    if sc == "S1":
        return [("v1.2基线", _v12_baseline()), ("v1.3默认", SchedulePolicy())]
    if sc == "S2":
        return [
            ("v1.2基线", _v12_baseline()),
            ("v1.3默认", SchedulePolicy()),
            ("v1.3-旧阶梯", SchedulePolicy(congestion_ladder=())),
            ("v1.3-标准档", SchedulePolicy.standard()),
            ("v1.3-极速档", SchedulePolicy.fast()),
            ("v1.3-候选限1-不放宽", SchedulePolicy(candidate_limit=1, improve_passes=0,
                                             priority_trials=("tightness",),
                                             widen_on_late=False)),
            ("v1.3-候选限1-放宽", SchedulePolicy(candidate_limit=1, improve_passes=0,
                                           priority_trials=("tightness",),
                                           widen_on_late=True)),
        ]
    if sc == "S3":
        return [("v1.2基线", _v12_baseline()), ("v1.3默认", SchedulePolicy())]
    return []


def main():
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    doc = {
        "meta": {"date": "2026-12-21", "version": "v1.3",
                 "pool": "A+L 计划池（未发运）", "note": "线路/产能为假设配置，仅验证机制"},
        "scenarios": {}, "variants": {},
    }

    def save():
        with open(OUT_JSON, "w", encoding="utf-8") as f:
            json.dump(doc, f, ensure_ascii=False, indent=2)

    km = base.load_km()
    plan_rows = [r for r in base.load_rows() if r["order_state"] in base.PLAN_STATES]
    pairs = base.build_order_routes(plan_rows, km)
    limits = {
        "S1": {},
        "S2": v12.build_limits(pairs, 0.80, 0.90)[0],
        "S3": v12.build_limits(pairs, 0.65, 0.75)[0],
    }
    print(f"计划池 A+L = {len(pairs)} 单；limits: S2={len(limits['S2'])} 池, S3={len(limits['S3'])} 池",
          flush=True)

    for sc in ("S2", "S1", "S3"):
        lim = limits[sc]
        for name, pol in variants(sc):
            pol_label = f"ladder={pol.congestion_ladder} reserve={pol.reserve_rigid} " \
                        f"widen={pol.widen_on_late} imp={pol.improve_passes} " \
                        f"trials={pol.priority_trials or ('mode:' + pol.priority_mode,)} " \
                        f"cand_limit={pol.candidate_limit}"
            doc["variants"][f"{sc}|{name}"] = pol_label
            t = time.perf_counter()
            res = solve_schedule(pairs, pol, lim, verify=False)
            row = summarize(res)
            row["wall_s"] = round(time.perf_counter() - t, 2)
            row["policy"] = pol_label
            doc["scenarios"].setdefault(sc, {})[name] = row
            save()
            so = row["slot_over"]
            print(f"[{sc}] {name}: {row['elapsed_s']}s on={row['on_time']} late={row['late']} "
                  f"un={row['unassigned']} slot_over={so} hold={row['holding_days_total']} "
                  f"freight={row['freight_total']} holdc={row['holding_cost_total']} "
                  f"cong={row['congestion_cost_total']} widen={row['widen_fixed']} "
                  f"reserved={row['reserve_slots']} trim={row['candidate_trim']} "
                  f"reasons={row['reasons']}", flush=True)
            if sc == "S2" and name == "v1.3默认":
                base.write_csv(res.items, OUT_DIR / "求解明细_场景S2_v1.3.csv")
    print("done", flush=True)


if __name__ == "__main__":
    main()
