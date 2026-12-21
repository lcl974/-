"""成本与软时间窗惩罚（纯函数，无 IO）。

口径（P-b / P-c，2026-12-04）：

- 软窗基准 = 订单截单时间 `smil_leaving_time`；
- 超期即按惩罚率计费，默认 **100 元/小时**（LINEAR，晚到方向，不封顶）；
- 成本拆成「真实运输成本」与「惩罚成本」，分别返回、分别展示。

船期是硬约束，超期在硬约束阶段即淘汰，所以硬船期下这里通常为 0；
内销（软窗，`enforce_deadline=False`）才会真正累计惩罚。

本模块不 import 任何 DB / API 模块（Q1.1a），只接收纯数据。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP

from .models import (DEFAULT_PENALTY_RATE, CostBreakdown, PenaltyHit, PenaltyRule)

PENNY = Decimal("0.01")
CST = timezone(timedelta(hours=8))

# 默认规则：未命中任何库表规则时使用 —— 晚到 100 元/小时，LINEAR，不封顶。
DEFAULT_LATE_RULE = PenaltyRule(
    direction="LATE", penalty_type="LINEAR", rate=DEFAULT_PENALTY_RATE,
)

# FORMULA 白名单：只允许注册过的函数号，禁止把任意表达式写进库（防注入）。
# 新增公式在这里登记，库里 `FORMULA_CODE` 只能引用这些键。
FORMULAS = {
    # 线性：小时 × 单价
    "LINEAR_100": lambda hours, rule: Decimal(str(hours)) * Decimal("100"),
    # 指数：单价 × (e^(小时/24) − 1)，用于「拖得越久罚得越狠」
    "EXP_24": lambda hours, rule: rule.rate * (
        Decimal(str(2.718281828 ** (hours / 24.0))) - Decimal("1")),
}


def _money(value) -> str:
    return str(Decimal(str(value or "0")).quantize(PENNY, rounding=ROUND_HALF_UP))


def _as_decimal(value) -> Decimal:
    if value in (None, ""):
        return Decimal("0")
    return Decimal(str(value))


def _parse(value) -> datetime | None:
    """把 ISO 串/时间对象统一成带时区的 datetime；无法解析返回 None。"""
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        try:
            parsed = datetime.fromisoformat(str(value))
        except (TypeError, ValueError):
            return None
    if parsed.tzinfo is None:          # 库里 TIMESTAMP 读回来可能丢时区，按业务时区补
        parsed = parsed.replace(tzinfo=CST)
    return parsed


def hours_between(later, earlier) -> float:
    """`later - earlier` 的小时数；任一为空返回 0。"""
    a, b = _parse(later), _parse(earlier)
    if a is None or b is None:
        return 0.0
    return (a - b).total_seconds() / 3600.0


def penalty_amount(hours: float, rule: PenaltyRule) -> Decimal:
    """按规则把「超期小时」换算成惩罚金额（元），保留两位。"""
    hours = max(0.0, float(hours or 0.0))
    kind = (rule.penalty_type or "LINEAR").upper()
    if kind == "FLAT":
        amount = rule.rate
    elif kind == "STEP":
        amount = _step_amount(hours, rule.steps)
    elif kind == "FORMULA":
        amount = _formula_amount(hours, rule)
    else:                              # LINEAR（含未知类型兜底）
        amount = Decimal(str(hours)) * _as_decimal(rule.rate)
    if rule.cap is not None:
        amount = min(amount, _as_decimal(rule.cap))
    return amount.quantize(PENNY, rounding=ROUND_HALF_UP)


def _step_amount(hours: float, steps) -> Decimal:
    """阶梯：取第一个满足 `from <= 小时 < to` 的区间值。"""
    for low, high, value in (steps or ()):
        if hours >= float(low) and (high is None or hours < float(high)):
            return _as_decimal(value)
    return Decimal("0")


def _formula_amount(hours: float, rule: PenaltyRule) -> Decimal:
    func = FORMULAS.get((rule.formula_code or "").upper())
    if func is None:                   # 未登记公式 → 退回线性，不静默归零
        return Decimal(str(hours)) * _as_decimal(rule.rate)
    return func(hours, rule)


def evaluate(arrive, deadline, rule: PenaltyRule) -> PenaltyHit | None:
    """晚到命中：`arrive > deadline` 时返回命中，否则 None。"""
    if rule is None:
        rule = DEFAULT_LATE_RULE
    hours = hours_between(arrive, deadline)
    if hours <= 0:
        return None
    return PenaltyHit(direction="LATE", hours=hours,
                      amount=penalty_amount(hours, rule),
                      rule_id=rule.rule_id, penalty_type=rule.penalty_type)


def match_rule(rules, *, direction: str = "LATE", category: str = "",
               rcd: str = "", trans_mode: str = "") -> PenaltyRule:
    """在规则集中挑最匹配的一条：**层级**（计划 > 全局 > 默认）→ 具体度 → priority → id。

    通配（空字段）视为匹配任意值；没有任何命中时返回默认 100 元/小时规则。
    """
    best = None
    best_key = None
    for rule in rules or ():
        if (rule.direction or "LATE").upper() != direction.upper():
            continue
        for actual, wanted in ((category, rule.category), (rcd, rule.rcd),
                               (trans_mode, rule.trans_mode)):
            if wanted and str(actual or "").upper() != str(wanted).upper():
                break
        else:
            key = (rule.layer_rank, rule.specificity,
                   int(rule.priority or 0), int(rule.rule_id or 0))
            if best_key is None or key > best_key:
                best, best_key = rule, key
    if best is not None:
        return best
    # 方向不同（例如只配了 EARLY）时也回落到默认晚到规则，避免「超期却零惩罚」。
    return DEFAULT_LATE_RULE


def cost_of(decision: dict, rules=(), *, category: str = "") -> CostBreakdown:
    """算一条决策的成本拆分（只对已安排的单计惩罚）。"""
    real = _as_decimal(decision.get("route_cost")) if decision.get("status") == "ASSIGNED" else Decimal("0")
    if decision.get("status") != "ASSIGNED":
        return CostBreakdown(real_cost=real, penalty_cost=Decimal("0"))
    rule = match_rule(rules, direction="LATE", category=category,
                      rcd=str(decision.get("selected_rcd") or ""),
                      trans_mode=str(decision.get("route_trans_mode") or ""))
    hit = evaluate(decision.get("planned_dest_in_time"),
                   decision.get("smil_leaving_time"), rule)
    penalty = hit.amount if hit else Decimal("0")
    return CostBreakdown(real_cost=real, penalty_cost=penalty)


def annotate_decisions(decisions: list[dict], rules=(), *,
                       category_of=None) -> list[dict]:
    """就地给每条决策补 `real_cost` / `penalty_cost` / `penalty_hours`。

    `category_of(decision)` 可注入品类（当前口径 = 品牌）。新字段都是**附加**字段，
    不改既有 `route_cost`，老读取侧不受影响。
    """
    for decision in decisions:
        category = category_of(decision) if category_of else ""
        breakdown = cost_of(decision, rules, category=category)
        decision["real_cost"] = _money(breakdown.real_cost)
        decision["penalty_cost"] = _money(breakdown.penalty_cost)
        if decision.get("status") == "ASSIGNED":
            hours = hours_between(decision.get("planned_dest_in_time"),
                                  decision.get("smil_leaving_time"))
            decision["penalty_hours"] = round(max(0.0, hours), 2)
    return decisions
