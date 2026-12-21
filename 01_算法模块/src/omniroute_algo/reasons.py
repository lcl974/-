"""未安排原因码与中文文案（校验器 / 引擎 / 输出共用）。

口径来源（2026-12-04）：

- 硬船期超期 = 求解阶段直接淘汰，原因按 **数量/时效** 区分：
  `DEADLINE_INFEASIBLE`（时效赶不上）与 `CAPACITY_INFEASIBLE`（运力不够）分开；
- 无解兜底（Q2.2）：必须运走 → 公路直发 + 风险告警，原因仍如实记录；
- 原因码是**算法内部枚举**，后端落库时再映射成前端枚举（不改既有 API）。
"""
from __future__ import annotations

# —— 数据/匹配类 ——
NO_ROUTE = "NO_ROUTE"                     # 该 OD 无候选路由
MISSING_START_TIME = "MISSING_START_TIME"  # 缺可发运时间
MISSING_SCHEDULE = "MISSING_SCHEDULE"      # 缺船期/截单时间

# —— 约束淘汰类 ——
NO_FEASIBLE_ROUTE = "NO_FEASIBLE_ROUTE"    # 有候选但全被淘汰（旧口径兜底）
DEADLINE_MISS = "DEADLINE_MISS"            # 该候选晚于截单（逐候选留痕）
DEADLINE_INFEASIBLE = "DEADLINE_INFEASIBLE"  # 时效不可行（最快也赶不上）
LINE_BLOCKED = "LINE_BLOCKED"              # 路由/区段在运输期禁运
VOYAGE_CANCELLED = "VOYAGE_CANCELLED"      # 航次取消
VOYAGE_DELAY_MISS = "VOYAGE_DELAY_MISS"    # 船期顺延后赶不上
MODE_EXCLUDED = "MODE_EXCLUDED"            # 运输方式未勾选
OVER_COST = "OVER_COST"                    # 超过单台上限

# —— 运力类 ——
CAPACITY_INFEASIBLE = "CAPACITY_INFEASIBLE"  # 运力不足（站台/线路/城市）

# —— v1.1 软约束分理（2026-12-21）：迟到大罚 + 超容大罚 + 缺口透明 ——
LATE_DEADLINE = "LATE_DEADLINE"            # 迟到分理：到港晚于离港时刻（分理时间不足）
CAPACITY_OVERFLOW = "CAPACITY_OVERFLOW"    # 超运力分理（超池上限）
STORAGE_OVERFLOW = "STORAGE_OVERFLOW"      # 超库容分理（在库/在港超容）
DATA_GAP = "DATA_GAP"                      # 缺运力/库容数据（已记缺口清单，不默认无限）
SAILING_PASSED = "SAILING_PASSED"          # 已过船期：可发运时间已晚于本班船离港（时间窗倒挂）
NEXT_SAILING = "NEXT_SAILING"              # 迟到单可改配下一班（由输入班期表判定）

LABELS = {
    NO_ROUTE: "无候选路由方案",
    MISSING_START_TIME: "缺少可发运时间",
    MISSING_SCHEDULE: "缺少船期或截单时间",
    NO_FEASIBLE_ROUTE: "无可行路由方案",
    DEADLINE_MISS: "晚于截单时间",
    DEADLINE_INFEASIBLE: "时效不可行：最快方式也赶不上截止",
    LINE_BLOCKED: "路由或区段在运输期间禁运",
    VOYAGE_CANCELLED: "航次已取消",
    VOYAGE_DELAY_MISS: "船期顺延后赶不上",
    MODE_EXCLUDED: "运输方式未勾选",
    OVER_COST: "超过单台成本上限",
    CAPACITY_INFEASIBLE: "运力不足",
    LATE_DEADLINE: "迟到分理：到港晚于离港时刻（分理时间不足）",
    CAPACITY_OVERFLOW: "超运力分理：池用量超过上限",
    STORAGE_OVERFLOW: "超库容分理：在库/在港台数超过库容",
    DATA_GAP: "缺运力/库容数据",
    SAILING_PASSED: "已过船期：可发运时间晚于本班船离港",
    NEXT_SAILING: "迟到后可改配下一班船",
}


def label(code: str) -> str:
    """原因码 → 中文文案；未知码原样返回（不静默吞掉）。"""
    return LABELS.get(code or "", code or "")
