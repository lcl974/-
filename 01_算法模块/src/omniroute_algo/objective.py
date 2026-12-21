"""目标函数与成本函数（S3）。

口径（P-b / P-c / Q3.2，2026-12-04）：

- **硬船期**照旧在约束层淘汰（`HardDeadline`），本模块只管**在可行候选之间排序**；
- **内销软窗**不淘汰，超期按惩罚成本进目标（默认 100 元/小时），因此「便宜但严重晚到」
  会被综合成本压下去；
- 目标/**多目标**只由后台调（`SolvePolicy.objective_mode` / `weights` / `objective_priority`），
  前端不暴露；
- 后端 `total_cost` 语义不变：本模块的 `Score` 只是**算法内部排序依据**，不改落库字段。

单位说明：`min_weighted` 把「元」和「天」加权求和，权重由后台标定；若不做标定，
优先用 `min_total_cost`（纯金额）或 `lexicographic`（逐项比、无单位混合）。
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from .constraints import Candidate
from .cost import DEFAULT_LATE_RULE, penalty_amount
from .models import (OBJECTIVE_MODES, SCORE_TERMS, Weights)
from .models import PenaltyRule

ZERO = Decimal("0")


@dataclass(frozen=True)
class Score:
    """一条候选的评分明细（真实成本 / 惩罚 / 综合 / 时效 / 超期小时）。"""

    real_cost: Decimal = ZERO
    penalty_cost: Decimal = ZERO
    otd_days: float = 0.0
    late_hours: float = 0.0

    @property
    def total_cost(self) -> Decimal:
        return self.real_cost + self.penalty_cost

    def term(self, name: str) -> float:
        """按评分项取数值，供字典序目标使用。"""
        key = (name or "").strip().lower()
        if key == "real_cost":
            return float(self.real_cost)
        if key == "penalty_cost":
            return float(self.penalty_cost)
        if key == "total_cost":
            return float(self.total_cost)
        if key == "otd_days":
            return float(self.otd_days)
        if key == "late_hours":
            return float(self.late_hours)
        raise ValueError(f"未知评分项 {name!r}，只允许 {list(SCORE_TERMS)}")


@dataclass(frozen=True)
class CostFunction:
    """把候选算成 `Score`：真实成本取路由成本，惩罚取软窗超期。"""

    late_rule: PenaltyRule = DEFAULT_LATE_RULE

    @classmethod
    def from_policy(cls, policy) -> "CostFunction":
        return cls(late_rule=getattr(policy, "late_rule", None) or DEFAULT_LATE_RULE)

    def evaluate(self, c: Candidate) -> Score:
        late = max(0.0, c.window.late_hours(c.arrival))
        penalty = penalty_amount(late, self.late_rule) if late > 0 else ZERO
        return Score(real_cost=c.route.cost, penalty_cost=penalty,
                     otd_days=c.route.otd_days, late_hours=late)


@dataclass(frozen=True)
class Objective:
    """排序目标。`sort_key` 越小越优（升序）。"""

    mode: str = "min_total_cost"
    weights: Weights = Weights()
    priority: tuple[str, ...] = ("penalty_cost", "real_cost", "otd_days")

    def __post_init__(self):
        mode = str(self.mode or "min_total_cost").strip().lower()
        if mode not in OBJECTIVE_MODES:
            raise ValueError(f"未知目标 {self.mode!r}，只允许 {list(OBJECTIVE_MODES)}")
        object.__setattr__(self, "mode", mode)
        object.__setattr__(self, "weights", Weights.from_mapping(self.weights))
        object.__setattr__(self, "priority", _norm_priority(self.priority))

    @classmethod
    def from_policy(cls, policy) -> "Objective":
        return cls(
            mode=getattr(policy, "objective_mode", "min_total_cost"),
            weights=getattr(policy, "weights", None) or Weights(),
            priority=getattr(policy, "objective_priority", None) or (),
        )

    def weighted_score(self, score: Score) -> float:
        w = self.weights
        return (w.real_cost * float(score.real_cost)
                + w.penalty * float(score.penalty_cost)
                + w.otd * float(score.otd_days))

    def sort_key(self, c: Candidate, score: Score) -> tuple:
        """候选排序键。开头固定放「缺价」标记（缺价永远最后），结尾放 `rcd` 保证**确定性**。"""
        head = (c.route.cost_missing,)
        tail = (str(c.route.rcd or ""),)
        if self.mode == "min_real_cost":
            return head + (score.real_cost, score.otd_days) + tail
        if self.mode == "min_total_cost":
            return head + (score.total_cost, score.otd_days) + tail
        if self.mode == "min_otd":
            return head + (score.otd_days, float(score.total_cost)) + tail
        if self.mode == "min_weighted":
            return head + (self.weighted_score(score), float(score.total_cost), score.otd_days) + tail
        # lexicographic：按 priority 逐项比；项名前缀 `-` 表示该项取负（越大越优）。
        terms = []
        for name in self.priority:
            descending = name.startswith("-")
            value = score.term(name.lstrip("-"))
            terms.append(-value if descending else value)
        return head + tuple(terms) + tail


def _norm_priority(priority) -> tuple[str, ...]:
    if not priority:
        return ("penalty_cost", "real_cost", "otd_days")
    out = []
    for raw in priority:
        name = str(raw or "").strip().lower()
        if not name:
            continue
        bare = name.lstrip("-")
        if bare not in SCORE_TERMS:
            raise ValueError(f"未知评分项 {raw!r}，只允许 {list(SCORE_TERMS)}（可加前缀 - 表示越大越优）")
        out.append(name)
    return tuple(out) or ("penalty_cost", "real_cost", "otd_days")


def score_of(c: Candidate, objective: Objective, cost_fn: CostFunction | None = None) -> Score:
    return (cost_fn or CostFunction()).evaluate(c)


def rank(candidates, objective: Objective, cost_fn: CostFunction | None = None) -> list[Candidate]:
    """按目标从优到劣排序（返回新列表，不改输入）。"""
    fn = cost_fn or CostFunction()
    return sorted(candidates or (),
                  key=lambda c: objective.sort_key(c, fn.evaluate(c)))


def best(candidates, objective: Objective, cost_fn: CostFunction | None = None) -> Candidate | None:
    """最优候选；无候选返回 None。"""
    ranked = rank(candidates, objective, cost_fn)
    return ranked[0] if ranked else None
