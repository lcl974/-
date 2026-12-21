#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""求解结果验算脚本（2026-12-21）：对 A+L 计划池的求解结果做独立复核并出报告。

流程：
  1. 读 `03_订单数据/OMNI订单_20261221.csv` 的 A+L（14,469 单），按与基准同口径造假设线路
     （默认 R 公路 / W 铁路单段；`--rails 3leg` 把铁路改成三张运单：短驳公路 → 铁路干线 → 配送公路）；
  2. 按 `--scenario` 造假设产能（S1 无产能 / S2 0.80·0.90 / S3 0.65·0.75）；
  3. 求解（或 `--items-csv` 读历史明细 CS）→ `verify_schedule()` 全量复算 →
     `05_验算报告/验算报告_<tag>.md/.json` + `运单明细_<tag>.csv`。

验算内容（详见 `omniroute_algo/verify.py`）：
  - 运单链：相邻段「上段终点 = 下段起点」「下段出发 ≥ 上段到达」「发运 + 各段时效 = 到达」；
  - 离港：到达 ≤ 离港（按时），否则必须标 LATE 且迟到小时对得上；铁路方案必须含铁路段；
  - 成本：运费/停车/迟到罚/超容罚/总成本逐项复算；
  - 资源：按池键规则独立累加每台·日占用，列超容池日并与 stats.slot_over 对账；
  - 汇总：逐单重算的 on_time/late/unassigned 与金额合计与 stats 对账。

用法：
  PYTHONPATH=src python scripts/verify_solution.py [--scenario S2] [--preset standard]
                                                   [--rails 3leg] [--items-csv path]
"""
from __future__ import annotations

import argparse
import collections
import json
import math
import sys
import time
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT / "01_算法模块" / "src"))
sys.path.insert(0, str(HERE))

import run_v11_benchmark as base                        # noqa: E402
import run_v12_benchmark as v12                         # noqa: E402
from omniroute_algo.entities import Order, Route, Segment  # noqa: E402
from omniroute_algo.scheduler import (SchedulePolicy, solve_schedule,  # noqa: E402
                                      _n_max)
from omniroute_algo.timewindow import resolve_window     # noqa: E402
from omniroute_algo.verify import (verify_schedule, waybills, write_waybills_csv,  # noqa: E402
                                   items_from_csv)

OUT_DIR = ROOT / "05_验算报告"
SCENARIOS = {
    "S1": None,                  # 无产能数据
    "S2": (0.80, 0.90),          # 紧配置（与 v1.1/v1.2/v1.3 主试验一致）
    "S3": (0.65, 0.75),          # 极紧配置
}
PRESETS = {"precise": SchedulePolicy.precise, "standard": SchedulePolicy.standard,
           "fast": SchedulePolicy.fast}


# ---------------------------------------------------------------- 三运单铁路线路

def rail3_route_for(row: dict, km_map: dict) -> Route:
    """把假设铁路线路拆成三张运单：短驳公路(0.5天) → 铁路干线 → 配送公路(0.5天)。

    成本沿用假设铁路总价（km×0.95 + 150），按 15% / 70% / 15% 分摊；站名取「城市+站」。
    """
    km = km_map.get((row["order_src_city"], row["order_dest_city"]), 1200.0)
    km = km if km > 0 else 50.0
    src_city, dest_city = row["order_src_city"], row["order_dest_city"]
    src_wh, dest_wh = row["order_src_wh_name"], row["order_dest_wh_name"]
    trunk = max(1.0, round((km / 550.0) * 2) / 2)
    total_cost = round(km * 0.95 + 150.0, 2)
    c1 = round(total_cost * 0.15, 2)
    c3 = round(total_cost * 0.15, 2)
    c2 = round(total_cost - c1 - c3, 2)
    st_a, st_b = f"{src_city}站", f"{dest_city}站"
    segs = (
        Segment(seq=1, src_name=src_wh, src_city=src_city, dest_name=st_a,
                dest_city=src_city, trans_mode="R", otd_days=0.5, cost=Decimal(str(c1))),
        Segment(seq=2, src_name=st_a, src_city=src_city, dest_name=st_b,
                dest_city=dest_city, trans_mode="W", otd_days=trunk, cost=Decimal(str(c2))),
        Segment(seq=3, src_name=st_b, src_city=dest_city, dest_name=dest_wh,
                dest_city=dest_city, trans_mode="R", otd_days=0.5, cost=Decimal(str(c3))),
    )
    return Route(rcd=f"HYPO3|{src_wh}|{dest_wh}|W", rc=f"RC|{src_city}|{dest_city}",
                 src_city=src_city, dest=dest_wh, trans_mode="W", segments=segs)


def build_pairs(rows: list[dict], km_map: dict, rails: str) -> list[tuple]:
    pairs = []
    for r in rows:
        o = Order.from_mapping(r)
        routes = []
        for m in base.ROUTE_MODES:
            if m == "W" and rails == "3leg":
                routes.append(rail3_route_for(r, km_map))
            else:
                routes.append(base.route_for(r, m, km_map))
        pairs.append((o, routes))
    return pairs


# ---------------------------------------------------------------- 假设产能（覆盖所有候选路线）

def build_limits_multi(pairs, cap_k: float, sto_k: float) -> tuple[dict, dict]:
    """按「所有候选路线 × 各自 JIT 发运日」的需求峰值造假设额度（多段线路也能覆盖到中途站/公路池）。"""
    pol = SchedulePolicy()
    src_whs = sorted({o.src_wh for o, _ in pairs if o.src_wh})
    dst_whs = sorted({o.dest_wh for o, _ in pairs if o.dest_wh})
    city_cnt = collections.Counter(o.src_city for o, _ in pairs if o.src_city)
    gap_city = min(sorted(city_cnt), key=lambda c: city_cnt[c])
    fb_src = {w for i, w in enumerate(src_whs) if i % 5 == 4}
    fb_dst = {w for i, w in enumerate(dst_whs) if i % 5 == 3}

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
            return None                       # 线路池 line: 不造（真实线路才配）
        if kind == "storage" and key.startswith("storage:"):
            return fb if (wh in fb_src or wh in fb_dst) else key
        return None

    cap_day: collections.Counter = collections.Counter()
    sto_day: collections.Counter = collections.Counter()
    for o, routes in pairs:
        w = resolve_window(o, hard=False, mode=pol.deadline_mode,
                           cutoff_hour=pol.late_cutoff_hour, shift_hours=pol.late_shift_hours)
        if w.dispatch is None or w.deadline is None:
            continue
        for r in routes:
            nm = _n_max(w.dispatch, r.otd_days, w.deadline)
            d = w.dispatch + timedelta(days=max(0, nm))
            arr = d + timedelta(days=float(r.otd_days))
            for kind, key, fb, day, qty in base._slots(o, r, d, arr, w, pol):
                pool = _eff(kind, key, fb)
                if pool is None:
                    continue
                (cap_day if kind == "capacity" else sto_day)[(pool, day)] += qty

    def _peaks(counter):
        out: dict = {}
        for (pool, _day), v in counter.items():
            out[pool] = max(out.get(pool, 0.0), v)
        return out

    limits: dict = {}
    for pool, v in _peaks(cap_day).items():
        limits[pool] = float(max(3, math.ceil(v * cap_k)))
    for pool, v in _peaks(sto_day).items():
        limits[pool] = float(max(5, math.ceil(v * sto_k)))
    meta = {"cap_k": cap_k, "sto_k": sto_k, "num_limits": len(limits), "gap_city": gap_city,
            "rules": f"运力=ceil(各候选路线JIT峰值×{cap_k})，库容=ceil(峰值×{sto_k})；"
                     f"每5个仓留1个走城市共享池；最小单量城市整城不配"}
    return limits, meta


# ---------------------------------------------------------------- 报告

def report_to_markdown(rep, meta: dict, wb_rows: list[dict], *, tag: str,
                       examples: int = 12) -> str:
    L: list[str] = []
    L.append(f"# 求解结果验算报告（{tag}）\n")
    L.append(f"- 结论：**{'通过（0 ERROR）' if rep.ok else '不通过'}** —— 验算 "
             f"{rep.summary.get('checked_orders', 0):,} 单，ERROR {len(rep.errors)} 条、"
             f"WARN {len(rep.warnings)} 条，用时 {rep.elapsed_s:.2f}s")
    L.append(f"- 输入：`{meta.get('orders_file')}` A+L 计划池 {meta.get('orders'):,} 单；"
             f"场景 {meta.get('scenario')}（{meta.get('limits_rules')}，额度池 {meta.get('num_limits')} 个）；"
             f"线路假设：{meta.get('rails_desc')}；策略：{meta.get('preset')}；"
             f"求解用时 {meta.get('solve_elapsed_s')}")
    if meta.get("items_csv"):
        L.append(f"- 待验结果来源：读回历史明细 `{meta['items_csv']}`（未重新求解）")
    L.append("")
    L.append("## 1. 验了什么\n")
    L.append("| # | 检查 | 口径 | 级别 |")
    L.append("|---|---|---|---|")
    checks = [
        ("覆盖", "输入每单恰好 1 条结果：不丢单、不重单、不多单", "ERROR"),
        ("线路选择", "选中的方案在该单候选路线里；运输方式在允许集合内", "ERROR"),
        ("运单串联", "相邻段「上段终点 = 下段起点」；下段出发不早于上段到达；段序号 1..N 连续", "ERROR"),
        ("时间链", "**发运时间 + 各段运输时间 = 到达时间**（段时效之和 = 全程时效）", "ERROR"),
        ("铁路三运单", "铁路方案必须含铁路段（缺 → ERROR）；段数 ≠ 期望运单数、"
                    "或不是 短驳→干线→配送 结构 → WARN", "ERROR/WARN"),
        ("离港", "**到达时间 ≤ 离港时间**（按时）；晚于离港必须标 LATE、迟到小时与 "
                "(到达-离港) 相符、原因码为 LATE_DEADLINE（或时间窗倒挂时 SAILING_PASSED）", "ERROR"),
        ("发运时刻", "不早于最早可发运（16:00 后顺延 12h）；必须是整天顺延；shifted_days 一致", "ERROR"),
        ("成本", "运费 = 路线逐段成本之和；待装天数 = 离港日-到达日；停车费 = 单价×天数；"
                "迟到罚、超容罚、总成本逐项复算", "ERROR"),
        ("资源", "按池键规则独立累加每台·日占用（仓级→城市兜底、起点仓回看 14 天、"
                "目的仓到港→离港前一日），列超容池日并与 stats.slot_over 对账", "WARN/ERROR"),
        ("汇总对账", "逐单重算的 on_time/late/unassigned、各金额合计与 stats 一致", "ERROR"),
    ]
    for i, (a, b, c) in enumerate(checks, 1):
        L.append(f"| {i} | {a} | {b} | {c} |")
    L.append("")
    L.append("> 口径说明：在目前这套数据模型里，**段级时间是按「发运时刻 + 逐段时效」累加出来的**"
             "（`ScheduleItem` 只落发运/到达两个时刻）。验算器独立重算这条链并与结果单的到达时间比对；"
             "如果未来输入带每段实际时间，可用 `verify_schedule(..., leg_times={订单号: [(出发,到达),…]})` "
             "直接核每段的衔接（已有单测覆盖：倒挂 → ERROR，空等 → WARN）。\n")
    L.append("## 2.  ERROR / WARN 明细\n")
    for title, vs in (("ERROR", rep.errors), ("WARN", rep.warnings)):
        by = rep._by_code(vs)
        if not by:
            L.append(f"**{title}：无**\n")
            continue
        L.append(f"**{title}**（按代码汇总）\n")
        L.append("| 代码 | 条数 | 含义 | 样例 |")
        L.append("|---|---:|---|---|")
        for code, info in by.items():
            sample = info["samples"][0]["message"] if info["samples"] else ""
            if len(info["samples"]) > 1:
                sample += f" 等 {info['count']} 条"
            L.append(f"| `{code}` | {info['count']} | {info['label']} | {sample} |")
        L.append("")
    L.append("## 3. 摘要数字（逐单复算）\n")
    s = rep.summary
    L.append("| 项 | 值 |")
    L.append("|---|---:|")
    for k, label in (("orders", "输入订单"), ("assigned", "已分理"), ("on_time", "按时"),
                     ("late", "迟到"), ("unassigned", "未分理"),
                     ("late_hours_total", "迟到小时合计"),
                     ("holding_days_total", "待装台·日"),
                     ("freight_total", "运费合计（元）"),
                     ("holding_cost_total", "停车费合计（元）"),
                     ("congestion_cost_total", "拥挤加价合计（元）"),
                     ("late_penalty_total", "迟到罚合计（元）"),
                     ("overflow_penalty_total", "超容罚合计（元）"),
                     ("total_cost", "总成本口径合计（元）"),
                     ("waybills", "运单总张数（已分理 × 段数）"),
                     ("rail_orders", "铁路方案单数"),
                     ("rail_expect_legs", "铁路期望段数")):
        if k in s:
            v = s[k]
            L.append(f"| {label} | {v if not isinstance(v, int) else format(v, ',')} |")
    L.append(f"| 分理方式分布 | {s.get('assigned_by_mode')} |")
    L.append(f"| 铁路方案段数分布 | {s.get('rail_leg_count_hist')} |")
    L.append(f"| 逐单占用回执核对 | {s.get('usage_trace_checked_orders', 0):,} 单 |")
    res = s.get("resource", {})
    L.append("")
    L.append("## 4. 资源复算\n")
    if not res.get("checked"):
        L.append("本次未传额度（无产能数据），跳过资源复算。\n")
    else:
        L.append(f"- 额度池 {res.get('pools_configured')} 个，实际占用池日 {res.get('pool_days_used'):,} 个；")
        L.append(f"- 池日真实超量：**运力 {res.get('over_capacity_units')} 台·日 / "
                 f"库容 {res.get('over_storage_units')} 台·日**，涉及池日 {res.get('over_pool_days')} 个；"
                 f"逐单分摊合计：运力 {res.get('item_share_capacity')} / 库容 {res.get('item_share_storage')}"
                 f"（涉及单：运力 {res.get('over_capacity_orders')} / 库容 {res.get('over_storage_orders')}）；")
        worst = res.get("worst") or []
        if worst:
            L.append("- 超得最多的池日（前 8）：")
            L.append("")
            L.append("| 池 | 日期 | 用量 | 额度 | 超 |")
            L.append("|---|---|---:|---:|---:|")
            for r in worst:
                L.append(f"| `{r['pool']}` | {r['day']} | {r['used']:g} | {r['limit']:g} | {r['over']:g} |")
        L.append("")
    L.append("## 5. 运单头尾衔接（样例）\n")
    if wb_rows:
        multi = [r for r in wb_rows if r["leg_count"] >= 2]
        sample_orders = []
        seen = set()
        for r in (multi or wb_rows):
            if r["order_code"] not in seen:
                seen.add(r["order_code"])
                sample_orders.append(r["order_code"])
            if len(sample_orders) >= 2:
                break
        shown = 0
        for code in sample_orders:
            rows = [r for r in wb_rows if r["order_code"] == code]
            L.append(f"**订单 `{code}`**（{rows[0]['leg_count']} 张运单，状态 {rows[0]['order_status']}，"
                     f"离港 {rows[0]['deadline']}）")
            L.append("")
            L.append("| 运单号 | 方式 | 起点 → 终点 | 出发 | 到达 | 时效(天) | 成本 | 与上一张衔接 | 离港余量(h) |")
            L.append("|---|---|---|---|---|---:|---:|---|---:|")
            for r in rows:
                L.append(f"| {r['waybill_no']} | {r['mode_cn']} | {r['src_name']} → {r['dest_name']} | "
                         f"{r['depart'][:16].replace('T', ' ')} | {r['arrive'][:16].replace('T', ' ')} | "
                         f"{r['otd_days']:g} | {r['cost']} | {r['link']} | {r['slack_hours']} |")
            L.append("")
            shown += 1
            if shown >= 2:
                break
        n_ok = sum(1 for r in wb_rows if r["link"] in ("START", "OK"))
        n_gap = sum(1 for r in wb_rows if r["link"] == "GAP")
        n_over = sum(1 for r in wb_rows if r["link"] == "OVERLAP")
        L.append(f"全量 {len(wb_rows):,} 张运单：首张/衔接正常 {n_ok:,} 张，留空 {n_gap} 张，"
                 f"时间倒挂 {n_over} 张；逐张见 `运单明细_{tag}.csv`。\n")
    else:
        L.append("（未生成运单明细）\n")
    L.append("## 6. 怎么复跑\n")
    L.append("```bash")
    cmd = f"PYTHONPATH=src python scripts/verify_solution.py --scenario {meta.get('scenario')} " \
          f"--preset {meta.get('preset')} --rails {meta.get('rails')}"
    L.append(cmd)
    L.append("```")
    L.append("")
    return "\n".join(L)


# ---------------------------------------------------------------- 主流程

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--scenario", choices=sorted(SCENARIOS), default="S2")
    ap.add_argument("--preset", choices=sorted(PRESETS), default="standard")
    ap.add_argument("--rails", choices=("single", "3leg"), default="single",
                    help="假设铁路线路：single=单段；3leg=三张运单（短驳→干线→配送）")
    ap.add_argument("--items-csv", default="", help="读既有明细 CSV 验算（不重新求解）")
    ap.add_argument("--expect-rail-legs", type=int, default=0,
                    help="铁路期望段数（默认：3leg 模式=3，single=不查）")
    ap.add_argument("--out-dir", default=str(OUT_DIR))
    ap.add_argument("--tag", default="")
    args = ap.parse_args()

    t0 = time.perf_counter()
    km_map = base.load_km()
    rows = [r for r in base.load_rows() if r["order_state"] in base.PLAN_STATES]
    pairs = build_pairs(rows, km_map, args.rails)
    scen = SCENARIOS[args.scenario]
    if scen is None:
        limits, limits_meta = {}, {"rules": "无产能数据（不限）", "num_limits": 0, "cap_k": None,
                                   "sto_k": None}
    elif args.rails == "single":
        # 与 v1.1/v1.2/v1.3/v1.4 主试验同口径的假设产能（单段线路）
        limits, limits_meta = v12.build_limits(pairs, scen[0], scen[1])
    else:
        # 三运单线路多了中途站/公路配送池，按「所有候选路线 × JIT 峰值」造额度才覆盖得到
        limits, limits_meta = build_limits_multi(pairs, scen[0], scen[1])
    expect_legs = args.expect_rail_legs or (3 if args.rails == "3leg" else 0) or None

    routes_by_code = {o.order_code: {r.rcd: r for r in rs} for o, rs in pairs}
    if args.items_csv:
        items = items_from_csv(args.items_csv)
        target = items
        solve_elapsed = None
        preset_desc = "（读回历史明细，未求解）"
    else:
        policy = PRESETS[args.preset]()
        ts = time.perf_counter()
        # verify=False：本脚本下方要按 --rails/--expect-rail-legs 显式验算（含三运单结构），
        # 避免 solve_schedule 内部默认验算白跑一遍
        res = solve_schedule(pairs, policy, limits or None, verify=False)
        solve_elapsed = round(time.perf_counter() - ts, 3)
        print(f"求解完成 {solve_elapsed}s：on_time={res.stats['on_time']} late={res.stats['late']} "
              f"unassigned={res.stats['unassigned']} slot_over={res.stats.get('slot_over')}", flush=True)
        items, target = res.items, res
        preset_desc = args.preset

    tag = args.tag or f"{args.preset}_{args.scenario}_{args.rails}"
    rep = verify_schedule(target, pairs, limits=limits if limits else None,
                          expect_rail_legs=expect_legs)
    wb = waybills(items, routes_by_code=routes_by_code)

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    meta = {
        "date": "2026-12-21", "tag": tag,
        "orders_file": "03_订单数据/OMNI订单_20261221.csv",
        "orders": len(pairs), "scenario": args.scenario,
        "limits": limits_meta, "limits_rules": limits_meta.get("rules"),
        "num_limits": limits_meta.get("num_limits"),
        "rails": args.rails,
        "rails_desc": ("R 公路单段 + W 铁路三运单（短驳公路 0.5 天 → 铁路干线 → 配送公路 0.5 天）"
                       if args.rails == "3leg" else "R 公路单段 + W 铁路单段（假设直达）"),
        "preset": preset_desc, "solve_elapsed_s": solve_elapsed,
        "items_csv": args.items_csv or None,
        "verify_elapsed_s": round(rep.elapsed_s, 3),
    }
    items_csv_path = out_dir / f"求解明细_{tag}.csv"
    base.write_csv(items, items_csv_path)
    json_path = out_dir / f"验算结果_{tag}.json"
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump({"meta": meta, "report": rep.as_dict()}, f, ensure_ascii=False, indent=1)
    wb_path = out_dir / f"运单明细_{tag}.csv"
    write_waybills_csv(wb, wb_path)
    md_path = out_dir / f"验算报告_{tag}.md"
    md_path.write_text(report_to_markdown(rep, meta, wb, tag=tag), encoding="utf-8")

    print(rep.to_text())
    print(f"总耗时 {round(time.perf_counter() - t0, 1)}s → {md_path} / {json_path} / "
          f"{wb_path} / {items_csv_path}", flush=True)


if __name__ == "__main__":
    main()
