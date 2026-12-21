# -*- coding: utf-8 -*-
"""容量顺延 · 最优档（时间展开 LP）——主人 2026-12-02 13:09 批准、14:15 小马任务书开工。

与快速档（postpone.py 贪心）同一套业务口径（方案文档 §八三轮拍板）：
· 发运日可变：每单最早可发日 = 就绪次日（available_time+1）；最晚发运日 = 离港日 − 运输天数
  （比贪心版更准：不是「发运 ≤ 离港」，是「发运+运输天数 ≤ 离港」——发运了还得赶得上船）
· 每日扣额：城市×方式×日 上限（与内核同源 _city_cap_of 四级回退，合计闸与 OD 闸取最紧）
· 船期硬约束：范围外变量不存在（硬编码进变量域），排不进的台数=误船（不可改签）
· 可换方式：组的候选路由 = 同 OD 全部候选（跨方式），最优解自己挑
· 补班开关 overtime_allowed 预留（默认 False=额度硬）
· 组聚合（与 A3 同哲学，不按单离散）：组 = (路由OD键, 就绪日, 离港日)，LP 连续台数

与贪心的差别（主人 13:09 定性）：贪心逐日排队=第一天排法锁死后面、整体非最优；
本模型把「发运日」作为决策变量一次求全局最优（时间展开 time-expanded）。

两阶段求解（14:49 主人拍板，默认开）：①min 运输成本+误船罚 → C*；②加「成本≤C*(1+1e-6)」
约束、目标换成总积压台·天最少重求——成本一分不多花、同成本下尽量早发（严格保证非近似）。
误船罚两步都保留（「尽量全安排」是业务要求，不属于成本vs积压权衡）。第二阶段因 C* 约束
不可行时人话报错，不悄悄回退罚项。two_phase=False=旧单阶段积压罚项模式（对比开关保留）。

规模与降级（14:15 任务书 2/3，硬性）：
· 变量数 = Σ组(候选路由×可选发运日)：≤10 万整解（全局最优）；10–30 万按周滚动+lookahead
  并明示「滚动近似」；>30 万**不改算法**——抛人话异常让用户自己改选（禁止隐性兜底）
· 求解超时/未证明最优 → 如实 proved_optimal=False + note 注明，绝不假装最优
· 求解器：PuLP+HiGHS（highspy 内嵌）
输出 report 与贪心版同构（消费端零改动），mode="optimal"/"rolling" + proved_optimal
（结果页标签「含顺延·最优」+ 副标注「已证明最优/未证明最优/滚动近似」用）。
"""
from __future__ import annotations

import math
from collections import defaultdict
from datetime import date, timedelta

from solverbox.solvers import _city_cap_of

# 降级链阈值（14:15 任务书硬性口径，不许静默换算法）
VAR_LIMIT_FULL = 100_000        # ≤10 万：整解（全局最优）
VAR_LIMIT_ROLLING = 300_000     # 10–30 万：按周滚动+lookahead，明示「滚动近似」
                                # >30 万：不改算法，人话报错让用户改选
ROLLING_WINDOW_DAYS = 7         # 滚动步长（按周）
ROLLING_LOOKAHEAD_DAYS = 14     # 每次向后看 14 天（防「最后一天挤爆」短视）
BACKLOG_PENALTY = 1.0           # [单阶段旧模式] 积压罚金：每台每天——保留做对比开关
MISSED_PENALTY = 10_000.0       # 误船罚金：每台（大罚——最优解尽量全安排）
COST_CAP_REL_TOL = 1e-6         # 两阶段第二阶段成本上限的相对容差（14:50 任务书 1，防浮点误判不可行）
DEFAULT_TIME_LIMIT_SEC = 300


def _limit(caps, city, mode, day, dest):
    """生效额度（台/天）——与内核/贪心同式：合计闸与 OD 闸取最紧；None=无限制。

    ⚠ 已知口径差（2026-12-14 记录，同 `postpone._limit_for`）：内核已改为**按消耗段**取
    城市公路池，本模块仍按路由 `trans_mode` 取键 ⇒ 开顺延时联运的首/末公路段在城市公路池
    里不计账，可能与 `audit.H6` 对不上。计划 8084 `postpone=False` 未触发。"""
    cc_all = _city_cap_of(caps, city, mode, day, "")
    cc_od = _city_cap_of(caps, city, mode, day, dest)
    cc = [x for x in (cc_all, cc_od) if x is not None]
    return min(cc) if cc else None


def _build_groups(ds, assigned):
    """组聚合：组 = (路由OD键, 就绪日, 离港日)。路由 OD 键用订单原路由的 (起运仓, dest)——
    同 OD 全部候选路由天然同池（换方式自由）。运力闸键用订单 (src_city, dest_wh)（与内核一致）。
    ⚠ OD 键 2026-12-14 从 `src_city` 收束到 `src_wh`（与内核候选匹配同源）：用城市会把
    同城别的仓的线路塞进「顺延换路」候选，顺延等于顺手换仓发运。
    返回 (groups, od_pool, skipped)；缺就绪/缺路由的单跳过并计数。"""
    orders = {o.order_code: o for o in ds.orders}
    qty_of = {o.order_code: int(getattr(o, "quantity", 1) or 1) for o in ds.orders}
    od_pool: dict = defaultdict(list)
    for rp in ds.routes.values():
        od_pool[(rp.src_wh, rp.dest)].append(rp)
    for k in od_pool:
        od_pool[k].sort(key=lambda r: (getattr(r, "cost", None) is None,
                                       getattr(r, "cost", None) or 0, r.rcd))
    groups: dict = {}
    skipped = {"no_ready": 0, "no_route": 0}
    for d in assigned:
        o = orders.get(d.order_code)
        rp = ds.routes.get(d.rcd)
        if rp is None:
            skipped["no_route"] += 1
            continue
        if not o or not o.available_time:
            skipped["no_ready"] += 1
            continue
        ready = (o.available_time + timedelta(days=1)).date()
        sail = o.smil_leaving_time.date() if o.smil_leaving_time else None
        key = (rp.src_wh, rp.dest, ready, sail)
        g = groups.setdefault(key, {"qty": 0.0, "codes": [], "odkey": (rp.src_wh, rp.dest),
                                    "ready": ready, "sail": sail,
                                    "src_city": o.src_city, "dest_wh": o.dest_wh})
        g["qty"] += qty_of.get(d.order_code, 1)
        g["codes"].append(d.order_code)
    # 日期异常组（14:31 小马核查①）：就绪晚于离港 / 跨度>90 天＝脏或演示数据——
    # 不进模型（模型里它们只会全变误船/异常积压），单列计数不污染积压统计
    gl, anomaly = [], {"count": 0, "qty": 0.0}
    for g in groups.values():
        gap = (g["sail"] - g["ready"]).days if g["sail"] else None
        if gap is not None and (gap < 0 or gap > 90):
            anomaly["count"] += 1
            anomaly["qty"] += g["qty"]
            continue
        gl.append(g)
    return gl, od_pool, {**skipped, "anomaly": anomaly}


def _solve_window(win, od_pool, caps, t_start, t_end,
                  overtime, time_limit, two_phase=True):
    """解一个时间窗。win=组子集；返回 (placed_by_group, missed_qty_by_gi, statuses, n_vars, sec)。
    placed_by_group: {gi: [{rcd, mode, day, qty}]}（仅该窗时间域内的流量）。
    两阶段（14:49 主人拍板，默认）：①min 运输成本+误船罚 → C*；②加约束「同 C*(1+1e-6)」
    换目标 min 总积压台·天——成本一分不多花、同成本下尽量早发（严格保证，非罚项近似）。
    第二阶段若因 C* 约束不可行 → 人话异常如实报错，不悄悄回退单阶段罚项（任务书 4）。"""
    import pulp
    import time as _time

    days = [t_start + timedelta(days=i) for i in range((t_end - t_start).days + 1)]
    prob = pulp.LpProblem("postpone_optimal", pulp.LpMinimize)
    x: dict = {}
    y = {}
    backlog_terms = []                       # 每变量的积压台·天系数（两阶段第二阶段目标用）
    for gi, g in enumerate(win):
        cands = od_pool.get(g["odkey"], [])
        for ri, rp in enumerate(cands):
            otd_ceil = int(math.ceil(float(rp.otd_days or 0)))
            last = ((g["sail"] - timedelta(days=otd_ceil)) if g["sail"] else t_end)
            for day in days:
                if g["ready"] <= day <= last:
                    k = (gi, ri, day.isoformat())
                    x[k] = pulp.LpVariable(f"x_{gi}_{ri}_{day.isoformat()}", lowBound=0)
                    bd = (date.fromisoformat(k[2]) - g["ready"]).days
                    backlog_terms.append(bd * x[k])
        # 未安排量（误船）：罚大金 → 最优解尽量全安排（两阶段的两步都含它）
        y[gi] = pulp.LpVariable(f"y_{gi}", lowBound=0)

    cost_terms = []
    for (gi, ri, ds_str), var in x.items():
        rp = od_pool[win[gi]["odkey"]][ri]
        cost_terms.append(float(getattr(rp, "cost", None) or 0) * var)
    # 组平衡：安排 + 误船 = 组需求
    for gi, g in enumerate(win):
        gv = [v for (gi2, _ri, _d), v in x.items() if gi2 == gi]
        prob += pulp.lpSum(gv) + y[gi] == g["qty"], f"bal_{gi}"

    # 容量闸：(订单src_city, 路由mode, 日) 扣额；合计与 OD 闸取最紧
    cap_terms: dict = defaultdict(list)
    for (gi, ri, ds_str), var in x.items():
        g = win[gi]
        rp = od_pool[g["odkey"]][ri]
        lim = _limit(caps, g["src_city"], rp.trans_mode, ds_str, g["dest_wh"])
        if lim is not None:
            cap_terms[(g["src_city"], rp.trans_mode, ds_str, float(lim))].append(var)
    for (city, mode, ds_str, lim), terms in cap_terms.items():
        if overtime:                        # 补班开关：额度不设上界（预留，结果注明含补班）
            continue
        prob += pulp.lpSum(terms) <= lim, f"cap_{city}_{mode}_{ds_str}"

    # 求解器用 CBC 子进程（PULP_CBC_CMD）而非进程内 pulp.HiGHS：内核 A3/A5 的 Windows 默认
    # 就是 pulp.HiGHS（进程内 highspy）——本模块在内核求解后再跑，实测进程内再开 HiGHS
    # 会让后续内核求解全部 Not Solved（highspy 全局状态被污染）。CBC 子进程零污染，
    # 与 HiGHS 同数据同一最优值（solverbox 选型注释背书）；LP 规模 ≤10 万变量 CBC 秒级够用。
    solver = pulp.PULP_CBC_CMD(msg=False, timeLimit=time_limit)
    t0 = _time.perf_counter()

    def _extract():
        placed: dict = defaultdict(list)
        missed: dict = {}
        for (gi, ri, ds_str), var in x.items():
            v = var.varValue or 0
            if v > 1e-6:
                rp = od_pool[win[gi]["odkey"]][ri]
                placed[gi].append({"rcd": rp.rcd, "mode": rp.trans_mode,
                                   "day": ds_str, "qty": float(v)})
        for gi, var in y.items():
            mv = var.varValue or 0
            if mv > 1e-6:
                missed[gi] = float(mv)
        return dict(placed), missed

    if two_phase:
        # 第一阶段：min 运输成本 + 误船罚（误船最少+最便宜是第一优先级，不属于「成本vs积压」权衡）
        prob += pulp.lpSum(cost_terms) + MISSED_PENALTY * pulp.lpSum(y.values())
        prob.solve(solver)
        st1 = pulp.LpStatus.get(prob.status, "UNKNOWN")
        if st1 != "Optimal":
            sec = round(_time.perf_counter() - t0, 2)
            return {}, {}, [st1], len(x), round(_time.perf_counter() - t0, 2)
        c_star = pulp.value(prob.objective)
        # 第二阶段：成本不许变差（相对容差防浮点）+ 目标换成总积压台·天最少。
        # pulp 换目标：直接重设 prob.objective；旧目标表达式不进约束，须显式加成本上限。
        prob += (pulp.lpSum(cost_terms) + MISSED_PENALTY * pulp.lpSum(y.values())
                 <= c_star * (1.0 + COST_CAP_REL_TOL)), "cost_cap_phase2"
        prob.objective = pulp.lpSum(backlog_terms)
        prob.solve(solver)
        st2 = pulp.LpStatus.get(prob.status, "UNKNOWN")
        sec = round(_time.perf_counter() - t0, 2)
        if st2 not in ("Optimal", "Not Solved", "Undefined"):
            # Infeasible=C* 约束把模型卡死（浮点或建模问题）——如实抛，不悄悄回退罚项
            raise ValueError(
                f"顺延·最优：第二阶段（同成本下优先早发）不可行（状态 {st2}）。"
                "这是模型内部错误，请把 run_id 反馈给管理员，不要重试。")
        placed, missed = _extract()
        return placed, missed, [st1, st2], len(x), sec

    # 单阶段旧模式（two_phase=False，保留做对比）：成本+积压罚+误船罚一起权衡
    penalty_terms = []
    for (gi, ri, ds_str), var in x.items():
        rp = od_pool[win[gi]["odkey"]][ri]
        bd = (date.fromisoformat(ds_str) - win[gi]["ready"]).days
        penalty_terms.append((float(getattr(rp, "cost", None) or 0)
                              + BACKLOG_PENALTY * bd) * var)
    prob += pulp.lpSum(penalty_terms) + MISSED_PENALTY * pulp.lpSum(y.values())
    prob.solve(solver)
    sec = round(_time.perf_counter() - t0, 2)
    status = pulp.LpStatus.get(prob.status, "UNKNOWN")
    placed, missed = _extract()
    return placed, missed, [status], len(x), sec


def optimal_postpone(ds, assigned: list, city_caps: dict,
                     overtime_allowed: bool = False,
                     time_limit_sec: int = DEFAULT_TIME_LIMIT_SEC,
                     max_missed_rows: int = 50,
                     two_phase: bool = True) -> dict:
    """时间展开最优档入口。规模判定→整解/滚动/人话报错（不许静默换算法）。
    two_phase（14:49 主人拍板，默认开）：两阶段求解——①min 成本+误船罚 → C*；
    ②成本≤C*（1e-6 相对容差）+ 目标换总积压台·天 → 同成本下尽量早发（严格保证）。
    False=旧单阶段积压罚项模式（保留做对比）。"""
    groups, od_pool, skipped = _build_groups(ds, assigned)
    if not groups:
        return {"mode": "optimal", "applied": False, "note": "无可排队的安排单"}

    def var_count(sub, t_start, t_end):
        n = 0
        for g in sub:
            for rp in od_pool.get(g["odkey"], []):
                otd_ceil = int(math.ceil(float(rp.otd_days or 0)))
                last = ((g["sail"] - timedelta(days=otd_ceil)) if g["sail"] else t_end)
                lo, hi = max(g["ready"], t_start), min(last, t_end)
                if hi >= lo:
                    n += (hi - lo).days + 1
        return n

    day0 = min(g["ready"] for g in groups)
    dayN = max((g["sail"] or g["ready"]) for g in groups)
    v_full = var_count(groups, day0, dayN)
    if v_full > VAR_LIMIT_ROLLING:
        # 不静默换算法：人话报错让用户自己改选（14:15 任务书：超 30 万才提示改选）
        raise ValueError(
            f"顺延·最优：当前数据规模约 {v_full:,} 个决策变量，超出最优档上限（{VAR_LIMIT_ROLLING:,}）。"
            "请缩小数据范围（如按出发城市/时间段拆分测算）后再勾选顺延。")

    rolling = v_full > VAR_LIMIT_FULL
    placed: dict = defaultdict(list)        # 组 key → got 列表
    missed_qty = 0.0
    statuses, solve_secs, var_peak = [], [], 0
    if not rolling:
        p, m, st, nv, sec = _solve_window(groups, od_pool, city_caps, day0,
                                          dayN + timedelta(days=1),
                                          overtime_allowed, time_limit_sec,
                                          two_phase=two_phase)
        for gi, got in p.items():
            placed[groups[gi]["odkey"] + (groups[gi]["ready"], groups[gi]["sail"])] = got
        missed_qty = sum(m.values())
        statuses, solve_secs, var_peak = list(st), [sec], nv
    else:
        # 按周滚动 + lookahead（结果明示「滚动近似」）：每窗解 ready≤窗末 的组，
        # 时间域向后看 14 天；只取发运日落在窗内的流量定案，窗外流量整组留下轮重解。
        pending = list(groups)
        t = day0
        while t <= dayN and pending:
            w_end = min(t + timedelta(days=ROLLING_WINDOW_DAYS - 1), dayN)
            l_end = min(w_end + timedelta(days=ROLLING_LOOKAHEAD_DAYS - ROLLING_WINDOW_DAYS), dayN)
            sub = [g for g in pending if g["ready"] <= w_end]
            if not sub:
                t = w_end + timedelta(days=1)
                continue
            p, m, st, nv, sec = _solve_window(sub, od_pool, city_caps, t, l_end,
                                              overtime_allowed, time_limit_sec,
                                              two_phase=two_phase)
            statuses.extend(st)
            solve_secs.append(sec)
            var_peak = max(var_peak, nv)
            missed_qty += sum(m.values())
            settled_keys = set()
            for gi, got in p.items():
                g = sub[gi]
                in_win = [it for it in got if date.fromisoformat(it["day"]) <= w_end]
                if in_win:
                    placed[g["odkey"] + (g["ready"], g["sail"])] = in_win
                    settled_keys.add(gi)
            pending = [g for i, g in enumerate(sub) if i not in settled_keys] + \
                      [g for g in pending if g["ready"] > w_end]
            t = w_end + timedelta(days=1)

    proved = all(s == "Optimal" for s in statuses)
    # ── 汇总指标（与贪心同构，消费端零改动） ──
    rcd_of = {rp.rcd: rp for rp in ds.routes.values()}
    qty_of = {o.order_code: int(getattr(o, "quantity", 1) or 1) for o in ds.orders}
    orig_rcd = {d.order_code: d.rcd for d in assigned}
    backlog_sum = 0.0
    backlog_max = 0
    n_units = 0.0
    dist: dict = defaultdict(float)
    daily: dict = defaultdict(lambda: {"shipped": 0.0})
    switched_cnt = switched_qty = 0
    cost_delta = 0.0
    missed_orders = []
    used_by_cmd: dict = defaultdict(float)      # (city, mode, day) → 实际发运台数（瓶颈视图）
    for g in groups:
        got = placed.get(g["odkey"] + (g["ready"], g["sail"]), [])
        if not got:
            if missed_qty and len(missed_orders) < max_missed_rows and g["sail"]:
                missed_orders.append({"order_code": g["codes"][0],
                                      "sail": g["sail"].isoformat(),
                                      "qty": round(g["qty"], 2)})
            continue
        remain = g["qty"]
        alloc: dict = defaultdict(float)
        for item in sorted(got, key=lambda i: (i["day"], i["rcd"])):
            fill = min(item["qty"], max(remain, 0.0))
            if fill <= 1e-6:
                continue
            left = fill
            bd = (date.fromisoformat(item["day"]) - g["ready"]).days
            oc = rcd_of.get(item["rcd"])
            for code in g["codes"]:
                if left <= 1e-6:
                    break
                free = qty_of.get(code, 1) - alloc.get(code, 0.0)
                if free <= 1e-6:
                    continue
                take = min(free, left)
                alloc[code] += take
                left -= take
                backlog_sum += take * bd
                backlog_max = max(backlog_max, bd)
                dist[bd] += take
                daily[item["day"]]["shipped"] += take
                used_by_cmd[(g["src_city"], item["mode"], item["day"])] += take
                n_units += take
                o_rcd = orig_rcd.get(code)
                if o_rcd and o_rcd != item["rcd"]:
                    switched_cnt += 1
                    switched_qty += take
                if oc is not None and getattr(rcd_of.get(o_rcd), "cost", None) is not None \
                        and getattr(oc, "cost", None) is not None:
                    cost_delta += (oc.cost - rcd_of[o_rcd].cost) * take
            remain -= fill
    # 瓶颈城市×日视图（14:50 主人点头）：公共函数在 postpone.bottleneck_rows（口径单点）
    from solverbox.postpone import bottleneck_rows
    bottleneck = bottleneck_rows(used_by_cmd, city_caps)
    report = {
        "mode": "rolling" if rolling else "optimal",
        "applied": True,
        "proved_optimal": proved,
        "two_phase": bool(two_phase),
        "prefer_early": bool(two_phase and proved),   # 同成本下已优先早发（标签副标注用）
        "overtime_allowed": bool(overtime_allowed),
        "vars_estimated": v_full,
        "vars_peak": var_peak,
        "orders": int(round(n_units)),
        "units_qty": round(n_units, 2),
        "no_sail_kept": skipped["no_ready"] + skipped["no_route"],
        "date_anomaly_count": skipped["anomaly"]["count"],
        "date_anomaly_qty": round(skipped["anomaly"]["qty"], 2),
        "backlog_avg_days": round(backlog_sum / n_units, 2) if n_units else 0,
        "backlog_max_days": int(backlog_max),
        "backlog_dist": {str(k): v for k, v in sorted(dist.items())},
        "missed_count": None,               # LP 台数口径：误船按台数报，单数见明细抽样
        "missed_qty": round(missed_qty, 2),
        "missed_orders": missed_orders,
        "mode_switched_count": switched_cnt,
        "mode_switched_qty": round(switched_qty, 2),
        "cost_delta": round(cost_delta, 2),
        "solve_sec": round(sum(solve_secs), 2),
        "daily": [{"date": d, **v} for d, v in sorted(daily.items())],
        "bottleneck": bottleneck,
        "cap_cities": sorted({c for (c, m, cd, dt) in city_caps}),
    }
    report["note"] = (
        "顺延·最优" + ("（滚动近似）" if rolling else "")
        + ("·两阶段（同成本下优先早发）" if two_phase else "·单阶段积压罚项（对比模式）")
        + ("" if proved else "：时间上限内出当前最好解，未证明最优")
        + f"：安排 {int(round(n_units)):,} 台，平均积压 {report['backlog_avg_days']} 天、"
        + f"最长 {report['backlog_max_days']} 天；误船 {round(missed_qty):,} 台；"
        + f"换方式 {switched_cnt:,} 单；求解 {report['solve_sec']} 秒")
    return report


def postpone_optimal_note(rep: dict) -> str:
    """run.message 追加用的一句话。"""
    if not rep or not rep.get("applied"):
        return ""
    return f"；{rep.get('note', '含顺延·最优')}"
