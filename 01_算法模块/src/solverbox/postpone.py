# -*- coding: utf-8 -*-
"""容量顺延 · 快速档（贪心按日排队）——主人 2026-12-02 13:09 批准开工。

口径（方案文档 docs/容量顺延模型_方案_20261202.md §八拍板纪要）：
· 发运日可变：每单最早可发日 = 就绪次日（available_time+1，现行 D+1 备车集货口径）；
  最晚 = 航次离港日（船期硬约束，过了离港日还没排上额度 = 误船 SHIP_MISSED，不可改签）
· 每日扣额：城市×方式×日 上限（项目运力表；城市额度=各仓之和，一层，主人 12:55 定）
· 队列优先：昨日结转队列先占当日额度；队内按「离港日紧的先走」（同离港按就绪早的先走）
  ——防止把当天额度让给离港日宽裕的单，挤掉赶船的
· 顺延可换方式（主人拍）：队列单重试时依次试 原路由 → 同 OD 其它候选路由（不同方式），
  换了如实计数（mode_switched）
· 补班开关 overtime_allowed 预留（主人拍：本轮不做，默认 False=额度是硬的）
· 缺离港日的单：不适用顺延，按原解保持（单列计数，不混进误船数）

定位纪律（主人命名令 + 14:08 两档定稿）：顺延不是新算法，不出现 A6/顺延版 等名字；
前台两档（标准一/标准二），本贪心引擎**对外不上架**（14:08 主人拍快速档下线），
保留用途：①时间展开最优档的解质量校准对照 ②大样例/超限场景兜底复现；
历史 run 的「含顺延·贪心」标签照常显示（快照里有报告就显示）。

输入是现行求解结果（res.assigned）+ 项目运力表 city_caps，输出 report 存 run 快照
顶层 postpone_report（结果页读它出标签与积压/误船数字）。decisions 主数据零改动
（首版顺延只出统计口径，不动每单落库明细）。
"""
from __future__ import annotations

from collections import defaultdict
from datetime import timedelta

from solverbox.solvers import _city_cap_of   # 内核同款四级回退查闸——口径单点，不另造一套


def _limit_for(caps: dict, city: str, mode: str, day: str, dest: str):
    """该 城市×方式×日 的生效额度（台/天）——与内核约束同式：合计闸与 OD 闸取最紧；
    None=无限制（该城市×方式没配运力=不排队，与内核「未配置=无限不拦」一致）。

    ⚠ 已知口径差（2026-12-14 记录）：内核已改为**按消耗段**取城市公路池（联运的首/末公路段
    也吃该城市的公路额度），本模块仍按候选路由的 `trans_mode` 取键。所以开了顺延
    （`postpone`）时，公铁联运的首/末公路段在城市公路池里仍不计账，可能与 `audit.H6` 对不上。
    这批数据（计划 8084）`postpone=False` 未触发；要开顺延前先把这里改成逐段取键。"""
    cc_all = _city_cap_of(caps, city, mode, day, "")
    cc_od = _city_cap_of(caps, city, mode, day, dest)
    cc = [x for x in (cc_all, cc_od) if x is not None]
    return min(cc) if cc else None


def bottleneck_rows(used_by_cmd: dict, caps: dict, max_rows: int = 200) -> list:
    """瓶颈城市×日视图（14:50 主人点头，贪心/最优两引擎共用，口径单点）。
    used_by_cmd: {(city, mode, day_str): 实际发运台数}；只列配了每日闸的（无闸=无限不拦）。
    上限取合计闸（dest=""，与 used 的全部目的地合计口径自洽）；
    状态：顶满（used≥上限）/接近（≥80%）/正常；排序=连续顶满天数降序→用量占比。"""
    from datetime import date as _date
    cmd_days: dict = defaultdict(set)
    for (c, m, d) in used_by_cmd:
        cmd_days[(c, m)].add(d)
    out = []
    for (c, m), dset in cmd_days.items():
        if _limit_for(caps, c, m, min(dset), "") is None:
            continue                        # 该城市×方式没配每日闸 → 不列
        streak = best = 0
        prev_full = None
        rows_cmd = []
        for d in sorted(dset):
            used = used_by_cmd[(c, m, d)]
            day_lim = _limit_for(caps, c, m, d, "")
            if day_lim is None:
                continue
            full = used >= day_lim - 1e-6
            if full and prev_full is not None and \
                    (_date.fromisoformat(d) - prev_full).days == 1:
                streak += 1
            elif full:
                streak = 1
            else:
                streak = 0
            prev_full = _date.fromisoformat(d) if full else None
            best = max(best, streak)
            rows_cmd.append({"city": c, "mode": m, "date": d,
                             "used": round(used, 2), "limit": float(day_lim),
                             "status": ("顶满" if full
                                        else ("接近" if used >= 0.8 * day_lim else "正常"))})
        for r in rows_cmd:
            r["max_full_streak"] = best
            out.append(r)
    out.sort(key=lambda r: (-r["max_full_streak"],
                            -(r["used"] / r["limit"] if r["limit"] else 0),
                            r["date"]))
    return out[:max_rows]                   # 防脏数据撑爆快照；正常场景远小于此


def greedy_postpone(ds, assigned: list, city_caps: dict,
                    overtime_allowed: bool = False,
                    max_missed_rows: int = 50) -> dict:
    """贪心按日排队。assigned=内核解（RouteDecision 列表）；返回 report dict。

    语义：原解已保证船期可行（赶不上的早标 REAL_DEADLINE_MISSED 了）；
    本函数只回答「若运力是硬闸、发运日可顺延，这些单怎么排队、谁误船、积压多少」。
    """
    # ── 组装排队单元：就绪日 / 离港日 / 候选路由（原路由优先 + 同 OD 其它方式） ──
    orders = {o.order_code: o for o in ds.orders}
    qty_of = {o.order_code: int(getattr(o, "quantity", 1) or 1) for o in ds.orders}
    # 同 OD 候选：按 **起运仓 + 目的库** 过滤（换方式=同起讫换路由；成本升序，原路由置顶）
    # ⚠ 键与内核候选匹配同源（2026-12-14 收束到仓级）：用 `src_city` 会把同城别的仓的
    # 线路塞进「顺延换路」的候选里，等于顺延顺手把货挪到别的仓库发运。
    cands_by_od: dict = defaultdict(list)
    for rp in ds.routes.values():
        cands_by_od[(rp.src_wh, rp.dest)].append(rp)
    for k in cands_by_od:
        cands_by_od[k].sort(key=lambda r: (r.cost if getattr(r, "cost", None) is not None else 1e18,
                                           r.rcd))

    units = []
    no_sail = 0
    date_anomaly = {"count": 0, "qty": 0}
    for d in assigned:
        o = orders.get(d.order_code)
        if o is None:
            continue
        ready = (o.available_time + timedelta(days=1)).date() if o.available_time else None
        sail = o.smil_leaving_time.date() if o.smil_leaving_time else None
        if ready is None:
            continue                      # 无就绪时刻 → 无法排队，保持原解
        rp = ds.routes.get(d.rcd)
        if rp is None:
            continue
        if sail is None:
            no_sail += 1                  # 无船期：不适用顺延，按原解保持，单列不混误船
            continue                      # 不进队列（无截止就永无终态，挂着反而失真）
        gap_days = (sail - ready).days
        if gap_days < 0 or gap_days > 90:
            # 日期异常（14:31 小马核查①）：就绪晚于离港 / 跨度>90 天＝脏或演示数据，
            # 单独列出不进积压/误船统计——别让日历相减出的异常天数污染平均值
            date_anomaly["count"] += 1
            date_anomaly["qty"] += qty_of.get(d.order_code, 1)
            continue
        cands = ([rp] + [r for r in cands_by_od.get((rp.src_wh, rp.dest), [])
                         if r.rcd != rp.rcd])
        units.append({"code": d.order_code, "rcd": d.rcd, "qty": qty_of.get(d.order_code, 1),
                      "ready": ready, "sail": sail,
                      # 运力闸口径与内核一致：城市=订单 src_city、目的地=订单 dest_wh
                      #（不是路由的 src_city/dest——两者可能不同，内核闸按订单维度查）
                      "src_city": o.src_city, "dest_wh": o.dest_wh,
                      "cands": cands, "orig_mode": rp.trans_mode,
                      "orig_cost": getattr(rp, "cost", None)})

    if not units:
        return {"mode": "greedy", "applied": False, "note": "无可排队的安排单"}

    # ── 按日循环：队列优先（离港日紧的先走）→ 新单再进 → 每日扣额 ──
    day0 = min(u["ready"] for u in units)
    # 终点日多留一天：过离港日的误船判定发生在 sail+1（离港日当天仍可发，d ≤ sail）
    dayN = max((u["sail"] or u["ready"]) for u in units) + timedelta(days=1)
    used: dict = defaultdict(float)                 # (city, mode, day_str) → 已发
    queue: list = []                                # 昨日结转
    pending = sorted(units, key=lambda u: (u["ready"], u["sail"] or u["ready"]))
    shipped: list = []
    missed: list = []
    switched: list = []
    daily: dict = {}                                # day_str → {shipped, queued_end}
    pi = 0
    day = day0
    while day <= dayN:
        ds_str = day.isoformat()
        pool = queue + [u for u in pending[pi:] if u["ready"] == day]
        pi += len(pool) - len(queue)
        pool.sort(key=lambda u: (u["sail"] or u["ready"], u["ready"]))
        still = []
        for u in pool:
            placed = False
            if u["sail"] is not None and day > u["sail"]:
                missed.append(u)                    # 过离港日=误船（终态，不改签）
                continue
            for cand in u["cands"]:
                lim = _limit_for(city_caps, u["src_city"], cand.trans_mode,
                                 ds_str, u["dest_wh"])
                if lim is None:                     # 该城市×方式没配运力=无限制
                    placed = True
                else:
                    key = (u["src_city"], cand.trans_mode, ds_str)
                    if used[key] + u["qty"] <= lim or overtime_allowed:
                        used[key] += u["qty"]
                        placed = True
                if placed:
                    if cand.rcd != u["rcd"]:
                        switched.append(u)          # 换了路由/方式（如实计数）
                    shipped.append({**u, "ship_day": day, "rcd": cand.rcd,
                                    "mode": cand.trans_mode,
                                    "cost_delta": ((cand.cost - u["orig_cost"]) * u["qty"]
                                                   if (getattr(cand, "cost", None) is not None
                                                       and u["orig_cost"] is not None) else 0.0)})
                    break
            if not placed:
                still.append(u)
        queue = still
        daily[ds_str] = {"shipped": sum(s["qty"] for s in shipped
                                        if s["ship_day"].isoformat() == ds_str),
                         "queued_end": sum(u["qty"] for u in queue)}
        day += timedelta(days=1)

    # ── 指标 ──
    backlogs = [(s["ship_day"] - s["ready"]).days for s in shipped]
    n = len(shipped)
    dist: dict = defaultdict(float)
    for s in shipped:
        dist[(s["ship_day"] - s["ready"]).days] += s["qty"]
    caps_cities = sorted({c for (c, m, cd, dt) in city_caps})
    report = {
        "mode": "greedy",
        "applied": True,
        "overtime_allowed": bool(overtime_allowed),
        "orders": n,
        "units_qty": sum(s["qty"] for s in shipped),
        "no_sail_kept": no_sail,
        "date_anomaly_count": date_anomaly["count"],
        "date_anomaly_qty": date_anomaly["qty"],
        "backlog_avg_days": round(sum(backlogs) / n, 2) if n else 0,
        "backlog_max_days": max(backlogs) if backlogs else 0,
        "backlog_dist": {str(k): v for k, v in sorted(dist.items())},
        "missed_count": len(missed),
        "missed_qty": sum(u["qty"] for u in missed),
        "missed_orders": [{"order_code": u["code"], "sail": (u["sail"].isoformat()
                            if u["sail"] else None), "qty": u["qty"]} for u in missed[:max_missed_rows]],
        "mode_switched_count": len(switched),
        "mode_switched_qty": sum(u["qty"] for u in switched),
        "cost_delta": round(sum(s.get("cost_delta", 0.0) for s in shipped), 2),
        "daily": [{"date": d, **v} for d, v in sorted(daily.items())],
        "bottleneck": bottleneck_rows(used, city_caps),
        "cap_cities": caps_cities,
    }
    report["note"] = (f"顺延·贪心（快速档）：{n} 单排队，平均积压 {report['backlog_avg_days']} 天、"
                      f"最长 {report['backlog_max_days']} 天；误船 {len(missed)} 单"
                      f"{'' if overtime_allowed else '（额度是硬的）'}"
                      + (f"；换方式 {len(switched)} 单" if switched else ""))
    return report


def postpone_note(rep: dict) -> str:
    """run.message 追加用的一句话（结果页/任务列表可见）。"""
    if not rep or not rep.get("applied"):
        return ""
    return f"；{rep.get('note', '含顺延')}"
