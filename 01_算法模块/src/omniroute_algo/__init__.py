"""omniroute_algo —— 途策自建**算法层**（纯 Python，无 IO）。

本包是算法侧的分层设计落地，与后端 `backend/src/omniroute` 解耦，也与
`solverbox`（旧黑盒内核）解耦：不 import 任何数据库 / HTTP / ORM / API 模块，
只接收纯数据（dataclass / dict），因此可单测、可复用、可被后端或算法服务同时调用。

## 与后端的分工

- **算法层（本包）**：领域实体、时间窗、策略覆盖、约束抽象与校验、目标/成本。
- **后端（`backend/src/omniroute`）**：数据库读写、HTTP、请求解析。把 `JY_GOV_*`
  / `JY_SIM_PLAN_*` 读出来组装成纯数据后交给本包（IO 见 `omniroute/penalty.py`）。

## 分层（Q1.1a / Q1.2 / Q1.3）

| 模块 | 职责 | 阶段 |
|---|---|---|
| `models` | 成本拆分、惩罚规则与命中（领域实体） | 已建 |
| `cost` | 成本/软时间窗惩罚纯函数 | 已建 |
| `entities` | `Order` / `Route` / `Segment` 等领域实体（与 ORM 分离） | S1 |
| `timewindow` | 时间口径唯一出口：就绪/发运/截止，硬船期 vs 软内销 | S1 |
| `policy` | 三层覆盖 `全局 → 计划 → 请求` 的求解策略 | S1 |
| `constraints` | `Constraint` 抽象 + 校验器（校验与求解插件共用同一份定义） | S2 |
| `reasons` | 未安排原因码与中文文案（校验/引擎/输出共用） | S2 |
| `objective` | `Objective` / `CostFunction`：真实成本 + 软窗惩罚进排序 | S3 |
| `capacity` | `ResourceCapacity` / `CapacityLedger`：资源×日容量与容量修复 | S4 |
| `fallback` | 公路兜底 + 风险告警 + 每单 2 备选 | S5 |
| `engine` | 两阶段总装：实体+策略 → 候选 → 约束 → 容量 → 兜底/备选 | S6 |
| `scheduler` | v1.4 排程器：软罚分理 / 城市兜底 + 缺口清单 / 库容 / 停车费 / 1-opt 改进 / 多起点 / 刚性预留 / Pareto 候选 / 放宽召回；`solve_schedule(verify=True)` 默认求解后自动验算 | S8 |
| `verify` | 求解结果独立验算：运单头尾相接 / 出发+运输 ≤ 离港 / 成本与资源复算；报告挂在 `ScheduleResult.verify_report` | S9 |

后续阶段：前端展示（S7）、求解内核插件化。
"""
from .models import (CostBreakdown, OBJECTIVE_MODES, SCORE_TERMS,  # noqa: F401
                     PenaltyHit, PenaltyRule, Weights)
from .cost import (DEFAULT_LATE_RULE, annotate_decisions, cost_of, evaluate,  # noqa: F401
                   match_rule, penalty_amount)
from .entities import MODES, MODE_LABELS, Order, Route, Segment  # noqa: F401
from .objective import CostFunction, Objective, Score, best, rank, score_of  # noqa: F401
from .capacity import (DEFAULT_ROAD_CITY_DAILY, CapacityDecision,  # noqa: F401
                       CapacityLedger, ResourceCapacity, allocate,
                       capacity_violation, capacity_violations, city_road_key,
                       from_effective_items, line_key, point_key, requirements,
                       usage_of)
from .policy import SolvePolicy, TimeRules, resolve_policy  # noqa: F401
from .fallback import (Alternative, OrderPlan, RiskWarning, alternatives_for,  # noqa: F401
                       plan, road_fallback)
from .engine import build_candidates, solve  # noqa: F401
from .timewindow import TimeWindow, resolve_window  # noqa: F401
from .scheduler import (ScheduleItem, SchedulePolicy, ScheduleResult,  # noqa: F401
                        ResourceBook, retain_routes, solve_schedule,
                        STATUS_LATE, STATUS_ON_TIME, STATUS_UNASSIGNED)
from .verify import (VerifyReport, Violation, verify_schedule, waybills,  # noqa: F401
                     write_waybills_csv, items_from_csv, segment_times)
from .aggregate import (aggregate_order_routes, expand_schedule_items,  # noqa: F401
                        solve_schedule_aggregated)
from .policy_advisor import (POLICY_SCHEMA, PRESETS, PolicyRecommendation,  # noqa: F401
                             ValidationResult, get_policy_schema, recommend_policy,
                             translate_hierarchy, validate_policy)

__all__ = [
    "CostBreakdown", "OBJECTIVE_MODES", "SCORE_TERMS", "PenaltyHit", "PenaltyRule", "Weights",
    "DEFAULT_LATE_RULE", "annotate_decisions", "cost_of", "evaluate",
    "match_rule", "penalty_amount",
    "MODES", "MODE_LABELS", "Order", "Route", "Segment",
    "CostFunction", "Objective", "Score", "best", "rank", "score_of",
    "DEFAULT_ROAD_CITY_DAILY", "CapacityDecision", "CapacityLedger", "ResourceCapacity",
    "allocate", "capacity_violation", "capacity_violations", "city_road_key",
    "from_effective_items", "line_key", "point_key", "requirements", "usage_of",
    "Alternative", "OrderPlan", "RiskWarning", "alternatives_for", "plan", "road_fallback",
    "build_candidates", "solve",
    "SolvePolicy", "TimeRules", "resolve_policy",
    "TimeWindow", "resolve_window",
    "ScheduleItem", "SchedulePolicy", "ScheduleResult", "ResourceBook",
    "retain_routes", "solve_schedule",
    "STATUS_ON_TIME", "STATUS_LATE", "STATUS_UNASSIGNED",
    "VerifyReport", "Violation", "verify_schedule", "waybills",
    "write_waybills_csv", "items_from_csv", "segment_times",
    "aggregate_order_routes", "expand_schedule_items", "solve_schedule_aggregated",
    "POLICY_SCHEMA", "PRESETS", "PolicyRecommendation", "ValidationResult",
    "get_policy_schema", "recommend_policy", "translate_hierarchy", "validate_policy",
]
