"""1.0 系统接口轻薄适配层（不动 v1.5.2 内核）。

负责：
1. `to_schedule_policy(solve_policy)`：`omniroute_algo.policy.SolvePolicy` -> `SchedulePolicy`；
2. `to_order_plans(result, order_routes)`：`ScheduleResult` -> `list[OrderPlan]`。
"""
from __future__ import annotations

from decimal import Decimal
from typing import Mapping, Sequence

from .entities import Order, Route
from .fallback import OrderPlan, RiskWarning
from .policy import SolvePolicy
from .scheduler import (
    ScheduleItem,
    SchedulePolicy,
    ScheduleResult,
    STATUS_LATE,
    STATUS_UNASSIGNED,
)


def to_schedule_policy(solve_policy: SolvePolicy | None = None) -> SchedulePolicy:
    """将 1.0 `SolvePolicy` 转换为 v1.5.2 `SchedulePolicy`。"""
    if solve_policy is None:
        return SchedulePolicy()

    modes = tuple(
        m.upper()
        for m in (getattr(solve_policy, "allowed_modes", None) or ("R", "W"))
        if m and m.upper() in ("R", "W")
    ) or ("R", "W")

    kwargs: dict = {
        "allowed_modes": modes,
    }
    tr = getattr(solve_policy, "time_rules", None)
    if tr is not None:
        if getattr(tr, "deadline_mode", None):
            kwargs["deadline_mode"] = str(tr.deadline_mode)
        if getattr(tr, "late_cutoff_hour", None) is not None:
            kwargs["late_cutoff_hour"] = int(tr.late_cutoff_hour)
        if getattr(tr, "late_shift_hours", None) is not None:
            kwargs["late_shift_hours"] = int(tr.late_shift_hours)

    if getattr(solve_policy, "max_cost_per_order", None) is not None:
        kwargs["max_cost_per_order"] = Decimal(str(solve_policy.max_cost_per_order))

    return SchedulePolicy(**kwargs)


def _warnings_for_item(it: ScheduleItem) -> tuple[RiskWarning, ...]:
    warns: list[RiskWarning] = []
    if it.status == STATUS_UNASSIGNED:
        warns.append(RiskWarning(code="UNASSIGNED", message=it.note or "未安排"))
    elif it.status == STATUS_LATE:
        warns.append(RiskWarning(code="LATE_DEADLINE", message=it.note or f"迟到 {it.late_hours:.1f} 小时"))
    if it.overflow_capacity > 1e-9:
        warns.append(RiskWarning(code="CAPACITY_OVERFLOW", message=f"超运力 {it.overflow_capacity:g} 台·日"))
    if it.overflow_storage > 1e-9:
        warns.append(RiskWarning(code="STORAGE_OVERFLOW", message=f"超库容 {it.overflow_storage:g} 台·日"))
    return tuple(warns)


def to_order_plans(
    result: ScheduleResult,
    order_routes: Sequence[tuple[Order, Sequence[Route]]] | None = None,
) -> list[OrderPlan]:
    """将 v1.5.2 `ScheduleResult` 转换为 1.0 `list[OrderPlan]`。"""
    order_map: dict[str, Order] = {}
    route_map: dict[tuple[str, str], Route] = {}
    if order_routes:
        for o, rs in order_routes:
            order_map[o.order_code] = o
            for r in rs:
                route_map[(o.order_code, r.rcd)] = r

    plans: list[OrderPlan] = []
    for it in result.items:
        order = order_map.get(it.order_code)
        route = route_map.get((it.order_code, it.rcd)) if it.rcd else None
        plans.append(
            OrderPlan(
                order=order,
                chosen=route,
                warnings=_warnings_for_item(it),
                reason=it.reasons[0] if it.reasons else "",
            )
        )
    return plans
