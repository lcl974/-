"""领域实体：成本拆分、惩罚规则与命中。

刻意与 ORM/数据库实体分离（Q1.3）：这里只有行为与不变量，不带任何库表知识。

> 2026-12-04 从 `backend/src/omniroute/algo/models.py` 迁入 algorithm 仓，
> 作为自建算法层的领域实体。后端只做 IO，通过 `omniroute_algo` 复用本定义。
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal


# 默认惩罚率：P-c（2026-12-04）—— 一旦超期先按 100 元/小时计算，晚到方向。
DEFAULT_PENALTY_RATE = Decimal("100")
DEFAULT_PENALTY_TYPE = "LINEAR"
DIRECTIONS = ("EARLY", "LATE")
PENALTY_TYPES = ("LINEAR", "STEP", "FLAT", "FORMULA")


@dataclass(frozen=True)
class PenaltyRule:
    """一条软时间窗惩罚规则。

    `category` / `rcd` / `trans_mode` 为空表示通配（匹配更具体的规则优先）。
    阶梯用 `steps`：`(from_hours, to_hours|None, value)`，`to_hours=None` 表示无上限。
    `formula_code` 是白名单公式号（禁止任意表达式入库，防注入）。
    """

    direction: str = "LATE"
    penalty_type: str = DEFAULT_PENALTY_TYPE
    rate: Decimal = DEFAULT_PENALTY_RATE
    cap: Decimal | None = None
    formula_code: str = ""
    steps: tuple[tuple[float, float | None, Decimal], ...] = ()
    category: str = ""
    rcd: str = ""
    trans_mode: str = ""
    priority: int = 0
    rule_id: int | None = None
    # 来源层级（Q1.1b 覆盖链）：request=页面请求（2026-12-16 惩罚设置进页面后加的，最高）
    # > plan=计划级 / global=全局级 / default=策略默认值。
    # 匹配时**层级优先**（请求覆盖计划、计划覆盖全局），同层再看具体度、priority、id。
    layer: str = "global"

    @property
    def specificity(self) -> int:
        """具体度：命中的限定维度越多越优先（品类 > 线路 > 方式）。"""
        return sum(bool(v) for v in (self.category, self.rcd, self.trans_mode))

    @property
    def layer_rank(self) -> int:
        """层级优先级：请求 3 > 计划 2 > 全局 1 > 默认 0；未知值按全局处理。"""
        return {"request": 3, "plan": 2, "global": 1, "default": 0}.get(
            (self.layer or "global").lower(), 1)


@dataclass(frozen=True)
class PenaltyHit:
    """一次超期命中的结果。`hours` 为超期小时，`amount` 为惩罚金额（元）。"""

    direction: str
    hours: float
    amount: Decimal
    rule_id: int | None = None
    penalty_type: str = DEFAULT_PENALTY_TYPE


@dataclass(frozen=True)
class CostBreakdown:
    """成本拆分：真实运输成本 + 惩罚成本，二者独立展示。"""

    real_cost: Decimal = Decimal("0")
    penalty_cost: Decimal = Decimal("0")

    @property
    def total(self) -> Decimal:
        return self.real_cost + self.penalty_cost


# 目标函数可用的评分项（S3）。`total_cost` 是真实 + 惩罚（综合），
# `late_hours` 供「尽量少超期」类目标使用。
SCORE_TERMS = ("real_cost", "penalty_cost", "total_cost", "otd_days", "late_hours")

# 目标档位（Q3.2：允许多目标，仅后台调整）：
#   min_real_cost   只压真实运输成本（忽略惩罚，惩罚仅作展示）
#   min_total_cost  压综合成本（真实 + 惩罚），默认
#   min_otd         压时效（越快越好）
#   min_weighted    加权求和（真实/惩罚/时效可配权重）
#   lexicographic   字典序（按 objective_priority 逐项比）
OBJECTIVE_MODES = ("min_real_cost", "min_total_cost", "min_otd", "min_weighted", "lexicographic")


@dataclass(frozen=True)
class Weights:
    """`min_weighted` 的权重。单位不同（元 / 天），由后台按业务标定。"""

    real_cost: float = 1.0
    penalty: float = 1.0
    otd: float = 0.0

    @classmethod
    def from_mapping(cls, mapping) -> "Weights":
        if mapping is None:
            return cls()
        if isinstance(mapping, cls):
            return mapping
        get = mapping.get
        return cls(
            real_cost=float(get("real_cost", 1.0)),
            penalty=float(get("penalty", get("penalty_cost", 1.0))),
            otd=float(get("otd", get("otd_days", 0.0))),
        )

