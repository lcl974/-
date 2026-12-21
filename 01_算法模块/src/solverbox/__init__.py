"""solverbox —— 物流网络求解内核（黑盒化独立包，P0 2026-11-24）。

分层：
· types.py   数据契约（Order/RoutePlan/Dataset…）+ 段链重建 + 导入核查（纯函数）
· solvers.py 求解内核（六算法 + 约束体系 + 调整/对偶），第三方依赖（PuLP/OR-Tools）
  全部为函数内延迟 import，本包不依赖任何数据库/文件系统——
  数据由适配器构造 types.Dataset 后传入，内核只管算。

命名注意：solvers 内部函数名沿用仓内历史编号（solve_a1_greedy 等），
仅限本仓代码使用；对外（HTTP API/日志/审计）一律走网关档位
（fast/standard/optimal/auto，映射在 P1 网关层完成），不得泄漏内部编号。
"""
from .types import (Dataset, Order, QualityIssue, RoutePlan, TplSegment,
                    _chain_segments, check_import, issues_quarantined)
from .solvers import (CONSTRAINT_TYPES, CONTAINER_BRANDS, OBJ_INT_SCALE,
                      OBJECTIVE_LABELS, SolveResult, TRAINS_TO_VEHICLES,
                      UNASSIGNED_PENALTY, Unassigned, Decision,
                      build_constraint_defs, capacity_shadow_prices,
                      carrier_cutoff_days, constraint_support, deadline_of,
                      normalize_constraints, objective_type_label,
                      prefilter_routes, solve_a0_history, solve_a1_greedy,
                      solve_a2_mincost, solve_a3_milp, solve_a4_heuristic,
                      solve_a5_cpsat, solve_adjust)

__all__ = [
    # 数据契约
    "Order", "TplSegment", "RoutePlan", "QualityIssue", "Dataset",
    "check_import", "issues_quarantined",
    # 求解结果契约
    "Decision", "Unassigned", "SolveResult",
    # 约束体系
    "CONSTRAINT_TYPES", "constraint_support", "normalize_constraints",
    "prefilter_routes", "build_constraint_defs",
    # 求解内核
    "objective_type_label", "carrier_cutoff_days", "deadline_of",
    "solve_a0_history", "solve_a1_greedy", "solve_a2_mincost",
    "solve_a3_milp", "solve_a4_heuristic", "solve_a5_cpsat",
    "solve_adjust", "capacity_shadow_prices",
    # 常量
    "OBJECTIVE_LABELS", "OBJ_INT_SCALE", "TRAINS_TO_VEHICLES",
    "UNASSIGNED_PENALTY", "CONTAINER_BRANDS",
]
