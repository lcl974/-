"""求解策略与三层覆盖（S1）。

Q1.1b：策略三层覆盖，后者覆盖前者：

1. **全局层** `JY_GOV_*`（治理层）
2. **计划层** `JY_SIM_PLAN_*`（计划专有配置）
3. **请求层**（本次求解的 overlay）

IO 在后端：后端把这三种来源读成 `Mapping` 后按顺序传进来，本模块**不碰数据库**。
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from decimal import Decimal
from typing import Any, Mapping

from .cost import DEFAULT_LATE_RULE
from .entities import MODES
from .models import OBJECTIVE_MODES, SCORE_TERMS, PenaltyRule, Weights
from .timewindow import DEADLINE_MODES

_MISSING = object()


@dataclass(frozen=True)
class TimeRules:
    """时间口径参数（与 `timewindow` 配套）。"""

    deadline_mode: str = "sailing_time"   # sailing_time（默认，开船时刻） | sailing_eod（旧口径，兼容） | carrier_cutoff | none
    late_cutoff_hour: int = 16           # 晚于该点按次日凌晨发运
    late_shift_hours: int = 12


@dataclass(frozen=True)
class SolvePolicy:
    """一次求解生效的策略（已合并三层）。

    - `enforce_deadline=True`：硬船期（超期即淘汰）；
    - `enforce_deadline=False`：内销软窗（超期按 `late_rule` 计惩罚，不淘汰）。
    """

    allowed_modes: tuple[str, ...] = MODES
    enforce_deadline: bool = True
    max_cost_per_order: Decimal | None = None
    time_rules: TimeRules = field(default_factory=TimeRules)
    late_rule: PenaltyRule = DEFAULT_LATE_RULE
    # 目标（Q3.2，仅后台调整）：默认综合成本（硬船期下等于真实成本），软窗下含惩罚。
    objective_mode: str = "min_total_cost"
    weights: Weights = field(default_factory=Weights)
    objective_priority: tuple[str, ...] = ("penalty_cost", "real_cost", "otd_days")
    # 出发城市公路日运量默认（Q2.4）。2026-12-16 主人定「点线表没配全的地方 = 运力无限」：
    # 缺省 400 作废（None=不限），与 solverbox 三档口径一致（backend 同日摘掉了下发侧 defaults）。
    # 本引擎已在现役链路之外（仅 OMNIROUTE_SOLVER=algo 回退时用），但口径不能再各说各话。
    road_daily_default: float | None = None
    # 兜底方式（Q2.2：默认公路直发，无视订单要求方式）与备选个数（Q2.3：默认 2）。
    fallback_mode: str = "R"
    alternatives_limit: int = 2
    # 顺延出发的扫描上限（天）：`None` = **不设上限**（2026-12-11 主人定「能满足截单都可以」），
    # 边界由截单日期收口；`0` = 不许顺延；给数才是「最多只许顺延 N 天」。
    # 口径见 `capacity.scan_horizon` / `capacity.first_fit`。
    max_shift_days: int | None = None

    @property
    def window_hard(self) -> bool:
        """时间窗是否硬约束（=是否启用船期硬淘汰）。"""
        return self.enforce_deadline


def _get(layer, key):
    if layer is None:
        return _MISSING
    if isinstance(layer, Mapping):
        return layer.get(key, _MISSING)
    return getattr(layer, key, _MISSING)


def _norm_modes(value) -> tuple[str, ...]:
    modes = tuple(str(m).strip().upper() for m in value if str(m).strip())
    unknown = [m for m in modes if m not in MODES]
    if unknown:
        raise ValueError(f"未知运输方式 {unknown}，只允许 {list(MODES)}")
    return tuple(dict.fromkeys(modes)) or MODES


def _norm_deadline_mode(value) -> str:
    mode = str(value or "sailing_time").strip()
    if mode not in DEADLINE_MODES:
        raise ValueError(f"未知截止口径 {mode!r}，只允许 {list(DEADLINE_MODES)}")
    return mode


def _norm_objective_mode(value) -> str:
    mode = str(value or "min_total_cost").strip().lower()
    if mode not in OBJECTIVE_MODES:
        raise ValueError(f"未知目标 {value!r}，只允许 {list(OBJECTIVE_MODES)}")
    return mode


def _norm_priority(value) -> tuple[str, ...]:
    """字典序目标项；`-term` 表示该项越大越优。"""
    out = []
    for raw in value or ():
        name = str(raw or "").strip().lower()
        if not name:
            continue
        if name.lstrip("-") not in SCORE_TERMS:
            raise ValueError(f"未知评分项 {raw!r}，只允许 {list(SCORE_TERMS)}（可加前缀 - 表示越大越优）")
        out.append(name)
    return tuple(out) or ("penalty_cost", "real_cost", "otd_days")


def _apply(policy: SolvePolicy, layer) -> SolvePolicy:
    """把一层覆盖应用到策略上；缺省键忽略（不误清空）。"""
    if layer is None:
        return policy

    allowed = _get(layer, "allowed_modes")
    if allowed is not _MISSING and allowed is not None:
        policy = replace(policy, allowed_modes=_norm_modes(allowed))

    enforce = _get(layer, "enforce_deadline")
    if enforce is not _MISSING and enforce is not None:
        policy = replace(policy, enforce_deadline=bool(enforce))

    max_cost = _get(layer, "max_cost_per_order")
    if max_cost is not _MISSING:                       # 显式 None 表示清除上限
        policy = replace(policy, max_cost_per_order=(
            None if max_cost in (None, "") else Decimal(str(max_cost))))

    # 时间口径
    rules = policy.time_rules
    mode = _get(layer, "deadline_mode")
    if mode is not _MISSING and mode is not None:
        rules = replace(rules, deadline_mode=_norm_deadline_mode(mode))
    cutoff = _get(layer, "late_cutoff_hour")
    if cutoff is not _MISSING and cutoff is not None:
        rules = replace(rules, late_cutoff_hour=int(cutoff))
    shift = _get(layer, "late_shift_hours")
    if shift is not _MISSING and shift is not None:
        rules = replace(rules, late_shift_hours=int(shift))
    policy = replace(policy, time_rules=rules)

    # 惩罚规则：可直接给 late_rule，也可逐字段覆盖（rate/type/cap/formula_code）
    rule = policy.late_rule
    explicit = _get(layer, "late_rule")
    if explicit is not _MISSING and isinstance(explicit, PenaltyRule):
        rule = explicit
    else:
        changes: dict[str, Any] = {}
        for key, attr in (("late_rate", "rate"), ("late_type", "penalty_type"),
                          ("late_cap", "cap"), ("late_formula", "formula_code"),
                          ("late_priority", "priority")):
            value = _get(layer, key)
            if value is not _MISSING and value is not None:
                changes[attr] = (Decimal(str(value)) if attr in ("rate", "cap")
                                 else (str(value).upper() if attr == "penalty_type" else value))
        if changes:
            rule = replace(rule, **changes)
    policy = replace(policy, late_rule=rule)

    # 目标（Q3.2）：mode / weights / priority，均可逐层覆盖。
    mode = _get(layer, "objective_mode")
    if mode is _MISSING:
        mode = _get(layer, "objective")     # 兼容简写键
    if mode is not _MISSING and mode is not None:
        policy = replace(policy, objective_mode=_norm_objective_mode(mode))

    weights = _get(layer, "weights")
    if weights is not _MISSING and weights is not None:
        if isinstance(weights, Weights):
            policy = replace(policy, weights=weights)
        else:
            # 权重是子结构：只覆盖本层显式给的键，未给的沿用上一层（不误重置）。
            merged = {"real_cost": policy.weights.real_cost,
                      "penalty": policy.weights.penalty, "otd": policy.weights.otd}
            for src, dst in (("real_cost", "real_cost"), ("penalty", "penalty"),
                             ("penalty_cost", "penalty"), ("otd", "otd"),
                             ("otd_days", "otd")):
                if src in weights:
                    merged[dst] = weights[src]
            policy = replace(policy, weights=Weights.from_mapping(merged))

    priority = _get(layer, "objective_priority")
    if priority is not _MISSING and priority is not None:
        policy = replace(policy, objective_priority=_norm_priority(priority))

    road = _get(layer, "road_daily_default")
    if road is not _MISSING:                       # 显式 None 表示不限公路日运量
        policy = replace(policy, road_daily_default=(
            None if road in (None, "") else float(road)))

    fb_mode = _get(layer, "fallback_mode")
    if fb_mode is not _MISSING and fb_mode is not None:
        mode = str(fb_mode).strip().upper()
        if mode not in MODES:
            raise ValueError(f"未知兜底方式 {fb_mode!r}，只允许 {list(MODES)}")
        policy = replace(policy, fallback_mode=mode)

    limit = _get(layer, "alternatives_limit")
    if limit is not _MISSING and limit is not None:
        policy = replace(policy, alternatives_limit=max(0, int(limit)))

    shift = _get(layer, "max_shift_days")
    if shift is not _MISSING:
        # 显式给 None = 不设上限（页面/请求用它把上限「清掉」回到「只看截单日期」）。
        policy = replace(policy, max_shift_days=None if shift is None else max(0, int(shift)))
    return policy


def resolve_policy(*layers) -> SolvePolicy:
    """按传入顺序合并策略层（全局 → 计划 → 请求）。`None` 层跳过。"""
    policy = SolvePolicy()
    for layer in layers:
        policy = _apply(policy, layer)
    return policy
