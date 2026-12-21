"""约束抽象与校验（S2）。

设计要点（Q1.4）：**约束定义只有一份**。校验模块与求解插件都消费同一个
`Constraint` 对象——校验器先跑一遍给出 `Violation`，求解插件再据此淘汰候选，
不会出现「页面校验说不行、求解器却选它」的两套口径。

约束分两类：

- **候选级**（本模块已实现）：运输方式、单台上限、整条/区段禁运、硬截止；
- **资源级**（S4 的 `ResourceCapacity`）：站台/线路×日运力，按候选占用量聚合。

`blocks` 由后端 `ConstraintService.snapshot()` 产出（ROUTE / LEG，带时间窗），
本模块把它翻译成 `RouteBlock` / `LegBlock`，与后端 `effective_start_time` 口径一致。
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Iterable, Sequence

from . import reasons
from .entities import MODES, Order, Route, Segment
from .policy import SolvePolicy
from .timewindow import TimeWindow


@dataclass(frozen=True)
class Violation:
    """一条候选被淘汰的原因。`code` 见 `reasons`，`detail` 给人看。"""

    code: str
    detail: str = ""
    target: str = ""

    def as_dict(self) -> dict:
        return {"type": self.code, "target": self.target, "detail": self.detail}


@dataclass(frozen=True)
class Candidate:
    """一次候选评估的上下文：订单 + 路由 + 时间窗 + 预计到达。

    `shifted_days`：相对「可发运日最早那天」往后挪了几天（0 = 当天发运）。
    可发运日只是**最早可发**，不是「必须当天发运」（2026-12-11 主人定），
    **不设上限**，边界只有**截单日期**，见 `capacity.scan_horizon` / `capacity.first_fit`。
    """

    order: Order
    route: Route
    window: TimeWindow
    arrival: datetime | None
    shifted_days: int = 0

    @property
    def on_time(self) -> bool:
        return self.window.feasible(self.arrival)

    def shifted(self, days: int) -> "Candidate":
        """把发运日整体后移 `days` 天（到达随之后移，累计记在 `shifted_days`）。"""
        step = int(days or 0)
        if step <= 0 or self.window.dispatch is None:
            return self
        window = replace(self.window, dispatch=self.window.dispatch + timedelta(days=step))
        return Candidate(self.order, self.route, window,
                         window.arrival(self.route.otd_days),
                         self.shifted_days + step)


def candidate(order: Order, route: Route, window: TimeWindow) -> Candidate:
    return Candidate(order, route, window, window.arrival(route.otd_days))


def _parse_dt(value) -> datetime | None:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        try:
            parsed = datetime.fromisoformat(str(value))
        except (TypeError, ValueError):
            return None
    # 与 solverbox 同款（2026-12-17 计划2 教训）：统一本地钟面 naive，防混比。
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone().replace(tzinfo=None)
    return parsed


def _overlaps(start: datetime, end: datetime | None,
              block_from: datetime, block_to: datetime | None) -> bool:
    """两个时间区间是否相交；`None` 表示无上界。"""
    return (block_to is None or start <= block_to) and (end is None or block_from <= end)


class Constraint:
    """约束基类：所有约束实现 `check(candidate) -> Violation | None`。"""

    kind = "constraint"

    def check(self, c: Candidate) -> Violation | None:  # pragma: no cover - 抽象
        raise NotImplementedError


@dataclass(frozen=True)
class AllowedModes(Constraint):
    """运输方式白名单（按路由主导方式 `trans_mode`）。"""

    modes: tuple[str, ...] = MODES
    kind = "mode"

    def check(self, c: Candidate) -> Violation | None:
        if c.route.trans_mode not in self.modes:
            return Violation(reasons.MODE_EXCLUDED,
                             f"运输方式 {c.route.trans_mode or '空'} 未勾选",
                             self.kind)
        return None


@dataclass(frozen=True)
class MaxCost(Constraint):
    """单台成本上限。"""

    limit: Decimal
    kind = "cost"

    def check(self, c: Candidate) -> Violation | None:
        if c.route.cost > self.limit:
            return Violation(reasons.OVER_COST,
                             f"成本 {c.route.cost} 超过单台上限 {self.limit}", self.kind)
        return None


@dataclass(frozen=True)
class HardDeadline(Constraint):
    """硬船期：到达晚于截止即淘汰。软窗（policy.enforce_deadline=False）不加此约束。"""

    kind = "deadline"

    def check(self, c: Candidate) -> Violation | None:
        if c.window.deadline is None or c.arrival is None:
            return None
        if c.arrival > c.window.deadline:
            late = (c.arrival - c.window.deadline).total_seconds() / 3600.0
            return Violation(reasons.DEADLINE_MISS,
                             f"晚于截单 {late:.1f} 小时", self.kind)
        return None


@dataclass(frozen=True)
class RouteBlock(Constraint):
    """整条方案在 [from, to] 期间禁运（与运输期 [dispatch, arrival] 相交即命中）。"""

    rcd: str
    block_from: datetime
    block_to: datetime | None = None
    kind = "route_block"

    def check(self, c: Candidate) -> Violation | None:
        if self.rcd and c.route.rcd != self.rcd:
            return None
        if c.window.dispatch is None or c.arrival is None:
            return None
        if _overlaps(c.window.dispatch, c.arrival, self.block_from, self.block_to):
            return Violation(reasons.LINE_BLOCKED,
                             f"路由 {self.rcd} 在运输期间禁运", self.rcd)
        return None


@dataclass(frozen=True)
class LegBlock(Constraint):
    """某一区段在 [from, to] 期间禁运（按该段实际占用时间判定）。"""

    leg_key: str
    block_from: datetime
    block_to: datetime | None = None
    kind = "leg_block"

    def check(self, c: Candidate) -> Violation | None:
        if not self.leg_key or c.window.dispatch is None:
            return None
        offsets = c.route.offsets()
        for segment, (offset_in, offset_out) in zip(c.route.segments, offsets):
            if segment.leg_key != self.leg_key:
                continue
            seg_in = c.window.dispatch + timedelta(days=offset_in)
            seg_out = c.window.dispatch + timedelta(days=offset_out)
            if _overlaps(seg_in, seg_out, self.block_from, self.block_to):
                return Violation(reasons.LINE_BLOCKED,
                                 f"区段 {self.leg_key} 在运输期间禁运",
                                 segment.leg_key)
        return None


def validate(c: Candidate, constraints: Iterable[Constraint]) -> list[Violation]:
    """跑一遍全部约束，返回全部命中（用于「为什么没选它」的完整留痕）。"""
    hits = []
    for constraint in constraints or ():
        hit = constraint.check(c)
        if hit is not None:
            hits.append(hit)
    return hits


def first_violation(c: Candidate, constraints: Iterable[Constraint]) -> Violation | None:
    """短路版：返回第一条命中（求解插件淘汰候选时用）。"""
    for constraint in constraints or ():
        hit = constraint.check(c)
        if hit is not None:
            return hit
    return None


def constraints_from_policy(policy: SolvePolicy,
                            blocks: Sequence[dict] | None = None) -> list[Constraint]:
    """把策略 + 禁运快照装配成**同一份**约束列表（校验与求解共用）。

    - 方式白名单 / 单台上限来自 `SolvePolicy`；
    - 硬截止只在 `enforce_deadline=True` 时加入（软窗交给惩罚，不淘汰）；
    - `blocks` 每项形如 `{scope: ROUTE|LEG, rcd, leg_key, from, to}`。
    """
    out: list[Constraint] = []
    if policy.allowed_modes and policy.allowed_modes != MODES:
        out.append(AllowedModes(tuple(policy.allowed_modes)))
    if policy.max_cost_per_order is not None:
        out.append(MaxCost(Decimal(str(policy.max_cost_per_order))))
    if policy.enforce_deadline:
        out.append(HardDeadline())

    for block in blocks or ():
        start = _parse_dt(block.get("from"))
        if start is None:
            continue
        end = _parse_dt(block.get("to"))
        if (block.get("scope") or "ROUTE").upper() == "LEG":
            key = block.get("leg_key") or ""
            if key:
                out.append(LegBlock(key, start, end))
        elif block.get("rcd"):
            out.append(RouteBlock(block["rcd"], start, end))
    return out


def block_notes(constraints: Iterable[Constraint]) -> list[str]:
    """给校验/结果留痕的简短说明。"""
    notes = []
    for c in constraints or ():
        if isinstance(c, (RouteBlock, LegBlock)):
            notes.append(f"{c.kind}:{c.rcd if isinstance(c, RouteBlock) else c.leg_key}")
    return notes
