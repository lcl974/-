"""结果序列化：内核 SolveResult → 规范 4.3 的 summary / result / meta。

三处硬性约束（规范 4.3）：
· meta.solve_status 只写 optimal/feasible/timeout/infeasible；
· mode/reason 用对外英文枚举（contracts.MODE_OUT / REASON_OUT）；
· 不输出任何内部编号。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from solverbox.types import Dataset
from solverbox.solvers import SolveResult
from solverbox.eligibility import RULE_NAMES

from .contracts import MODE_OUT, REASON_OUT, STATUS_OUT

_CN_TZ = timezone(timedelta(hours=8))


def iso8601_cn(dt: datetime | None) -> str | None:
    """对外时间统一成「上海时区、单时区」的 ISO 8601 串（全服务唯一出口）。

    内部时间有两种来源，必须分开处理：
    · **naive** —— Excel 读入、内核计算（按上海时间理解），补上 +08:00
    · **aware** —— Oracle TIMESTAMP、带 +08:00 的 json_push 输入，
      `isoformat()` **本身就输出时区**，再手工拼一次会得到
      `"2026-09-17T00:00:00+08:00+08:00"` 这种非法串。

    非法串的后果不是显示难看：前端 `new Date()` 直接 Invalid Date、整页渲染崩；
    客户环境若是 Java/C#，解析会抛异常。所以**永远 isoformat() 一次性产出**，
    不做字符串拼接（2026-11-26 主人踩到：库里 run 241/242/243/259/329
    各 9,374 行 planned_dest_in_time 都是双时区）。
    """
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_CN_TZ)      # 无时区信息 → 按上海时间解释
    else:
        dt = dt.astimezone(_CN_TZ)          # 有的话换算过来，输出恒为 +08:00
    return dt.isoformat(timespec="seconds")


def _late_hours(res: SolveResult) -> dict[str, float]:
    """逐单超期小时（planned_dest_in_time 超过交付截止的小时数，向上取 0）。"""
    out: dict[str, float] = {}
    for d in res.assigned:
        late = 0.0
        if d.deadline is not None and d.planned_dest_in_time > d.deadline:
            late = (d.planned_dest_in_time - d.deadline).total_seconds() / 3600.0
        out[d.order_code] = late
    return out


def _public_message(res: SolveResult) -> str | None:
    """对外人话：只说结果与规模，不暴露求解器类型/模型规模/内部原因码。

    未安排单的措辞按原因分布动态生成（2026-11-24 主人定）：
    · 无未安排 → 「结果为最优方案」
    · 全是不可行类（无路线 / 时效不可行 / 缺时间）→ 说明是这些客观原因
    · 含容量限制 → 单独点出因容量被挡的单数
    原文案「未达到最优性证明」会让人误以为求解器没算完，已废弃。
    """
    st = STATUS_OUT.get(res.solve_status, res.solve_status.lower())
    n = len(res.unassigned)

    # 铁路优先的人话报告（G4，主人 12-01 定「如实报不静默降级」）：内核 message 是
    # 业务措辞、无求解器细节，白名单直通——否则会被下面通用文案吞掉，
    # 用户看不到「铁路最多只能安排 X 台（占比 Y%）」这个关键信息。
    msg = res.message or ""
    if st == "infeasible" and "铁路最多只能安排" in msg:
        return msg
    if st == "timeout":
        base = "求解超时，结果为当前最优可行方案"
        return base + (f"；尚有 {n} 单未安排" if n else "")
    if st == "infeasible":
        return "在当前约束下无可行方案"

    if n == 0:
        return "已完成求解，结果为最优方案"

    # 内部码 2026-11-25 起为 CAP_LIMIT（原 CAPACITY_EXCEEDED，二进制不留原名）
    cap = sum(1 for u in res.unassigned if "CAP" in (u.reason_code or ""))
    if cap == 0:
        return f"已完成求解；{n} 单因无可用路线或时效不可行未能安排，其余为最优方案"
    return f"已完成求解；{n} 单未能安排（其中 {cap} 单因容量限制），其余为最优方案"


def build_response(res: SolveResult, ds: Dataset, tier: str,
                   elapsed_s: float) -> dict:
    """组装 4.3 完成态响应（api 模式）。"""
    assigned_orders = len(ds.orders) - len(res.unassigned)
    late_map = _late_hours(res)

    decisions = []
    mode_stat: dict[str, dict] = {}
    for d in res.assigned:
        mode = MODE_OUT.get(d.trans_mode, d.trans_mode)
        decisions.append({
            "order_code": d.order_code,
            "route_id": d.rcd,
            "mode": mode,
            "cost": round(d.cost, 2),
            "planned_depart": iso8601_cn(d.planned_src_out_time),
            "planned_arrive": iso8601_cn(d.planned_dest_in_time),
            "on_time": late_map[d.order_code] <= 0,
            "late_hours": round(late_map[d.order_code], 2),
        })
        st = mode_stat.setdefault(mode, {"orders": 0, "units": 0, "cost": 0.0})
        st["orders"] += 1
        st["units"] += int(d.split or 1)
        st["cost"] += d.cost
    total_units = sum(int(d.split or 1) for d in res.assigned) or 1
    mode_summary = [
        {"mode": m, "orders": st["orders"], "units": st["units"],
         "cost": round(st["cost"], 2), "share": round(st["orders"] / len(res.assigned), 4) if res.assigned else 0.0}
        for m, st in sorted(mode_stat.items(), key=lambda kv: -kv[1]["orders"])
    ]

    unassigned = []
    for u in res.unassigned:
        # gap_hours = 最快可行方式仍差的小时（slack 为负即缺口；无船期对照则为 null）
        gap = round(-u.min_vessel_slack_hours, 2) if (
            u.min_vessel_slack_hours is not None and u.min_vessel_slack_hours < 0) else (
            0.0 if u.min_vessel_slack_hours is not None else None)
        unassigned.append({
            "order_code": u.order_code,
            "reason": REASON_OUT.get(u.reason_code, u.reason_code.lower()),
            "gap_hours": gap,
            "suggestion": u.suggestion or None,
            # ── 拒因溯源（2026-12-15）：主人要求「未安排理由要写清是算法的哪一个环节、
            # 输入订单的什么原因分不出来」。这七项一一对应 eligibility 的结论：
            # reason_code  内部码原样（Team 侧按自己在用码表落库）
            # rule/rule_name   H1..H10 + 中文名（哪条硬约束）
            # stage         候选匹配 / 候选期过滤 / 运力扣减 / 求解后复算（哪个环节）
            # field/value/threshold  输入订单或路由上的哪个字段、它的实际值、规则要求
            # detail        上面四项串成的一句话
            "reason_code": u.reason_code,
            "rule": getattr(u, "rule", "") or None,
            "rule_name": RULE_NAMES.get(getattr(u, "rule", "") or "") or None,
            "stage": getattr(u, "stage", "") or None,
            "field": getattr(u, "field", "") or None,
            "value": getattr(u, "value", "") or None,
            "threshold": getattr(u, "threshold", "") or None,
            "detail": getattr(u, "trace_detail", "") or u.reason_desc or None,
            # 候选数 / 可行数：区分「一条线都没有」与「有线但都过不了」
            "candidate_route_count": u.candidate_route_count,
            "feasible_candidate_count": u.feasible_candidate_count,
        })

    rail_orders = mode_stat.get("rail", {}).get("orders", 0)
    return {
        "task_id": res.run_id,
        "status": "done",
        "tier": tier,
        "summary": {
            "total_orders": len(ds.orders),
            "assigned": len(res.assigned),
            "unassigned": len(res.unassigned),
            "total_cost": round(res.total_cost, 2),
            "total_units": sum(int(d.split or 1) for d in res.assigned),
            "rail_share": round(rail_orders / assigned_orders, 4) if assigned_orders else 0.0,
            # 总在途天数（2026-12-05 对齐 V2）：时效目标的结果指标，页面要显示它
            "total_otd_days": round(getattr(res, "total_otd_days", 0.0) or 0.0, 1),
        },
        "result": {
            "decisions": decisions,
            "unassigned": unassigned,
            "mode_summary": mode_summary,
            "route_count": len(ds.routes) - len(ds.quarantined),
            "quarantined_routes": len(ds.quarantined),
        },
        "meta": {
            "solve_status": STATUS_OUT.get(res.solve_status, res.solve_status.lower()),
            "elapsed_s": round(elapsed_s, 2),
            # 内核 message 含求解器类型/模型规模等实现细节，不对外（P3 脱敏红线）；
            # 对外只给结果状态的中性说明，诊断信息留在服务端日志。
            "message": _public_message(res),
            # ⚠ 顺延报告**不再回传**（2026-12-14 主人定「顺延结果不回传，只给 RCD 方案」）。
            # 顺延是台数口径的 what-if（按「城市×方式×日」把已在方案里的单重新排期），
            # 它不产出逐单 RCD、也不回写决策；把它回传会让页面显示一套方案里并不存在的排期。
            # 对外只有一份方案：`result.decisions` 里的线路 / 发运日 / 到达 / 成本。
            # 顺延明细留在服务端日志（见 `service.runner._solve_in_process`）。
            # 档位与规则达成报告（2026-12-05 对齐 V2）：desc 是人话规则描述，可对外；
            # runner 落库时直接读这里（此前读的是不存在的键，恒空——顺手修正）。
            "tier": tier,
            "constraint_report": getattr(res, "constraint_report", None) or None,
            # 候选资格生效口径（2026-12-15）：证明本次真的用上了允许方式 / 单台上限 /
            # 禁运 / 指定路由；没下发就如实记「全放开」，不许把「后端没传」记成「已生效」。
            "eligibility": getattr(res, "eligibility_report", None) or None,
        },
    }


def snapshot_payload(resp: dict) -> dict:
    """快照 = 对外响应全量（长期保留；将来随项目删除清理，TODO）。"""
    return resp
