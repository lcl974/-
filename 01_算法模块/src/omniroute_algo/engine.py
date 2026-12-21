"""求解引擎装配（S6）：把实体 + 策略 → 候选 → 两阶段 → 兜底/备选。

本模块只做**纯装配**，不含任何 IO：

    order_routes:  [(Order, [Route, ...]), ...]     # 后端匹配好的候选路由
        │  build_candidates（按策略时间窗算预计到达）
        ▼
    candidate_groups: [[Candidate, ...], ...]
        │  fallback.plan（S2 约束 → S4 容量修复 → S5 兜底/备选）
        ▼
    [OrderPlan, ...]

口径（Q1.2）：`HARD_FILTER`（约束淘汰）与 `SOFT_SCORE`（目标排序）分阶段，
阶段内口径固定；容量修复在软评分之后、兜底之前。

后端负责「订单 → 候选路由」的匹配（RouteIndex，保持报告与求解同口径），
引擎不重写匹配逻辑，只消费匹配结果。
"""
from __future__ import annotations

from .constraints import Candidate, candidate
from .entities import Order, Route
from .fallback import OrderPlan, plan
from .policy import SolvePolicy
from .timewindow import resolve_window

__all__ = ["build_candidates", "solve"]


def build_candidates(order: Order, routes, policy: SolvePolicy) -> list[Candidate]:
    """按策略时间窗把 (订单, 路由) 组装成候选。

    时间窗是**唯一出口**（`timewindow`）：发运时刻含 16:00 顺延，截止口径由
    `policy.time_rules` 决定，`hard` 由 `policy.enforce_deadline` 决定。
    """
    rules = policy.time_rules
    window = resolve_window(
        order,
        hard=policy.enforce_deadline,
        mode=rules.deadline_mode,
        cutoff_hour=rules.late_cutoff_hour,
        shift_hours=rules.late_shift_hours,
    )
    return [candidate(order, route, window) for route in routes or ()]


def solve(order_routes, *, policy: SolvePolicy, blocks=None, ledger=None) -> list[OrderPlan]:
    """装配并求解。

    `order_routes`：`[(Order, [Route, ...]), ...]`；顺序即输出顺序（确定性）。
    `blocks`：禁运快照（`{scope, rcd, leg_key, from, to}`），与校验/配置同源。
    `ledger`：可选外部容量台账（不传则按 `policy.road_daily_default` 新建）。
    """
    groups = [build_candidates(order, routes, policy) for order, routes in order_routes or ()]
    return plan(groups, policy=policy, blocks=blocks, ledger=ledger)
