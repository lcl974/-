"""无解兜底与备选（S5）。

口径（Q2.2 / Q2.3 / Q2.4，2026-12-04）：

- **必须运走**：硬约束下无解（运力不足 / 时效赶不上 / 方式不匹配）时，
  改走**最快公路**直发，并带**风险告警**；原因仍如实记录；
- **顺延优先于弃单**（2026-12-11 主人定，二次确认「不用设置限制，能满足截单都可以」）：
  可发运日只是「最早可发」，运力按自然日重置，当天排满就往后逐日试，**不设上限**，
  唯一边界是**截单日期**（`policy.max_shift_days` 给了数才当扫描上限，`None` = 不限）；
- **原因区分**：`CAPACITY_INFEASIBLE`（运力不够，且顺延到截单仍不够）与
  `DEADLINE_INFEASIBLE`（时效赶不上）分开，前端据此提示；
- **备选**：每个已安排订单固定给最多 `alternatives_limit`（默认 **2**）个**可行**备选，
  含成本与预计到达；**不动态算资源占用**（Q2.3），只看硬约束是否通过。

本模块纯函数，不 import 任何 DB / HTTP / ORM。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from . import reasons
from .capacity import CapacityLedger, capacity_violation, usage_items
from .constraints import (Candidate, Constraint, constraints_from_policy,
                          first_violation, validate)
from .objective import CostFunction, Objective, rank
from .policy import SolvePolicy

ZERO = Decimal("0")

# 风险告警：兜底/违约时随决策一起回传，前端提示「这条是兜底，有风险」。
RISK_CAPACITY = "RISK_CAPACITY"
RISK_DEADLINE = "RISK_DEADLINE"
RISK_MODE_OVERRIDE = "RISK_MODE_OVERRIDE"
RISK_LINE_BLOCKED = "RISK_LINE_BLOCKED"
RISK_FALLBACK = "RISK_FALLBACK"

RISK_LABELS = {
    RISK_CAPACITY: "运力不足：已改走最快公路兜底",
    RISK_DEADLINE: "时效风险：最快公路仍晚于截止",
    RISK_MODE_OVERRIDE: "已无视订单要求方式，改走公路兜底",
    RISK_LINE_BLOCKED: "兜底公路在运输期禁运",
    RISK_FALLBACK: "无可行方案：已公路兜底，请人工复核",
}


@dataclass(frozen=True)
class RiskWarning:
    """一条兜底风险告警。`code` 见 `RISK_*`，`detail` 给人看。"""

    code: str
    detail: str = ""
    target: str = ""

    @classmethod
    def of(cls, code: str, detail: str = "", target: str = "") -> "RiskWarning":
        return cls(code, detail or RISK_LABELS.get(code, code), target)

    def as_dict(self) -> dict:
        return {"type": self.code, "target": self.target, "detail": self.detail}


@dataclass(frozen=True)
class Alternative:
    """一个可行备选（Q2.3：给成本 + 预计到达，不算资源占用）。"""

    rcd: str
    trans_mode: str
    real_cost: Decimal = ZERO
    penalty_cost: Decimal = ZERO
    total_cost: Decimal = ZERO
    otd_days: float = 0.0
    eta: datetime | None = None
    on_time: bool = True

    @classmethod
    def of(cls, c: Candidate, cost_fn: CostFunction) -> "Alternative":
        score = cost_fn.evaluate(c)
        return cls(
            rcd=c.route.rcd, trans_mode=c.route.trans_mode,
            real_cost=score.real_cost, penalty_cost=score.penalty_cost,
            total_cost=score.total_cost, otd_days=c.route.otd_days,
            eta=c.arrival, on_time=c.on_time,
        )

    def as_dict(self) -> dict:
        return {
            "rcd": self.rcd, "trans_mode": self.trans_mode,
            "real_cost": str(self.real_cost), "penalty_cost": str(self.penalty_cost),
            "total_cost": str(self.total_cost), "otd_days": self.otd_days,
            "eta": self.eta.isoformat() if self.eta else None, "on_time": self.on_time,
        }


@dataclass(frozen=True)
class OrderPlan:
    """一单的最终安排：正选 / 兜底 / 未安排 + 风险 + 备选。

    `blockers`：被容量拦下时逐候选的命中明细（`target` = 候选 rcd，`detail` 带资源键与余量，
    含「顺延到上限仍不够」的口径）。页面据此回答「明明有这条 RCD，为什么没选」。
    """

    order_code: str
    candidate: Candidate | None
    reason_code: str | None = None
    is_fallback: bool = False
    warnings: tuple[RiskWarning, ...] = ()
    alternatives: tuple[Alternative, ...] = ()
    blockers: tuple[Violation, ...] = ()
    # 已安排单实际占用的「资源 × 日 × 台数」→ 决策的 `capacity_usage`（H10 留痕）。
    usage: tuple[dict, ...] = ()

    @property
    def shifted_days(self) -> int:
        return int(getattr(self.candidate, "shifted_days", 0) or 0) if self.candidate else 0

    @property
    def assigned(self) -> bool:
        return self.candidate is not None

    @property
    def rcd(self) -> str | None:
        return self.candidate.route.rcd if self.candidate else None


def alternatives_for(feasible, chosen: Candidate | None, *,
                     objective: Objective, cost_fn: CostFunction,
                     limit: int = 2) -> tuple[Alternative, ...]:
    """在**可行**候选里取前 `limit` 个（排除正选），给成本 + 预计到达。

    只看硬约束是否通过（Q2.3），不动态算资源占用。
    """
    if limit <= 0:
        return ()
    chosen_rcd = chosen.route.rcd if chosen else None
    ranked = rank([c for c in feasible if c.route.rcd != chosen_rcd], objective, cost_fn)
    return tuple(Alternative.of(c, cost_fn) for c in ranked[:limit])


def road_fallback(group, *, fallback_mode: str = "R") -> Candidate | None:
    """最快公路兜底：只按 `otd → 成本 → rcd` 取最优公路候选；无公路返回 None。"""
    roads = [c for c in group or () if (c.route.trans_mode or "").upper() == fallback_mode.upper()]
    if not roads:
        return None
    return min(roads, key=lambda c: (c.route.otd_days, float(c.route.cost),
                                     c.route.cost_missing, str(c.route.rcd or "")))


def _feasible(group, constraints: list[Constraint]) -> list[Candidate]:
    return [c for c in group or () if first_violation(c, constraints) is None]


def _reason_when_unassigned(group, feasible, constraints, ledger: CapacityLedger) -> str:
    """无解原因分流：时效 > 运力 > 其它（方式/成本/禁运）。"""
    if not group:
        return reasons.NO_ROUTE
    if not feasible:
        hits = [v.code for c in group for v in validate(c, constraints)]
        if hits and all(code == reasons.DEADLINE_MISS for code in hits):
            return reasons.DEADLINE_INFEASIBLE
        return hits[0] if hits else reasons.NO_FEASIBLE_ROUTE
    # 有可行候选却全安排不上 → 只可能是容量拦下（Q2.2 分流）
    if any(capacity_violation(c, ledger) for c in feasible):
        return reasons.CAPACITY_INFEASIBLE
    return reasons.NO_FEASIBLE_ROUTE


def _fallback_warnings(fallback: Candidate, reason_code: str | None,
                       policy: SolvePolicy, constraints: list[Constraint]) -> tuple[RiskWarning, ...]:
    warnings: list[RiskWarning] = []
    if reason_code == reasons.DEADLINE_INFEASIBLE or not fallback.on_time:
        warnings.append(RiskWarning.of(RISK_DEADLINE))
    if reason_code == reasons.CAPACITY_INFEASIBLE:
        warnings.append(RiskWarning.of(RISK_CAPACITY))
    if fallback.order.real_mode and fallback.route.trans_mode != fallback.order.real_mode:
        warnings.append(RiskWarning.of(RISK_MODE_OVERRIDE,
                                       target=f"{fallback.order.real_mode}→{fallback.route.trans_mode}"))
    if first_violation(fallback, constraints) is not None:
        hit = first_violation(fallback, constraints)
        if hit.code == reasons.LINE_BLOCKED:
            warnings.append(RiskWarning.of(RISK_LINE_BLOCKED, target=hit.target))
    if not warnings:
        warnings.append(RiskWarning.of(RISK_FALLBACK))
    return tuple(warnings)


def plan(candidate_groups, *, policy: SolvePolicy, objective: Objective | None = None,
         cost_fn: CostFunction | None = None, ledger: CapacityLedger | None = None,
         blocks=None, alternative_limit: int | None = None) -> list[OrderPlan]:
    """S4 容量修复 + S5 兜底/备选 的确定性总装。

    - 先用同一份约束（S2）筛出可行候选，交给容量修复（S4）；
    - 未安排的单走最快公路兜底并带风险告警（Q2.2）；原因区分时效 / 运力；
    - 已安排的单附最多 `alternatives_limit` 个可行备选（Q2.3），不算资源占用。
    """
    objective = objective or Objective.from_policy(policy)
    cost_fn = cost_fn or CostFunction.from_policy(policy)
    ledger = ledger if ledger is not None else CapacityLedger(road_daily_default=policy.road_daily_default)
    limit = policy.alternatives_limit if alternative_limit is None else alternative_limit
    constraints = constraints_from_policy(policy, blocks)

    from .capacity import allocate                       # 延迟 import，避免顶层环
    decisions = allocate(
        [_feasible(group, constraints) for group in candidate_groups or ()],
        objective=objective, cost_fn=cost_fn, ledger=ledger,
        constraints=constraints, max_shift_days=policy.max_shift_days)
    # 原因判定用**分配结束时的台账快照**，避免后续公路兜底的占用把「运力不足」误判成超容。
    probe = CapacityLedger(capacities=ledger.capacities,
                           road_daily_default=ledger.road_daily_default,
                           used=dict(ledger.used))

    plans: list[OrderPlan] = []
    for group, decision in zip(candidate_groups or (), decisions):
        feasible = _feasible(group, constraints)
        order_code = group[0].order.order_code if group else decision.order_code
        if decision.candidate is not None:
            plans.append(OrderPlan(
                order_code, decision.candidate,
                alternatives=alternatives_for(feasible, decision.candidate,
                                              objective=objective, cost_fn=cost_fn, limit=limit),
                usage=decision.usage))
            continue

        reason_code = _reason_when_unassigned(group, feasible, constraints, probe)
        fallback_candidate = road_fallback(group, fallback_mode=policy.fallback_mode)
        if fallback_candidate is None:
            plans.append(OrderPlan(order_code, None, reason_code,
                                   warnings=(RiskWarning.of(RISK_FALLBACK,
                                                            "无公路候选可兜底"),),
                                   blockers=decision.violations))
            continue
        ledger.commit(fallback_candidate)                # 记录真实占用，便于 overflows() 暴露超容
        warnings = _fallback_warnings(fallback_candidate, reason_code, policy, constraints)
        plans.append(OrderPlan(
            order_code, fallback_candidate, reason_code, is_fallback=True,
            warnings=warnings,
            alternatives=alternatives_for(feasible, fallback_candidate,
                                          objective=objective, cost_fn=cost_fn, limit=limit),
            blockers=decision.violations,
            usage=usage_items(fallback_candidate)))
    return plans
