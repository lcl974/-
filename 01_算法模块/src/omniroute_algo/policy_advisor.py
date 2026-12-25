"""算法参数白盒化顾问：中文 Schema、层级校验、场景预设与数据画像自动推荐。

供后端直出 API：
  - `get_policy_schema()`      → `GET /api/schedule/policy-schema`
  - `recommend_policy(...)`    → `POST /api/schedule/recommend-policy`
  - `validate_policy(...)`     → 人工覆写参数后的安全区间与层级校验
  - `translate_hierarchy(...)` → 前端顶部「优先级翻译条」文案
"""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from datetime import timedelta
from decimal import Decimal
from typing import Any, Mapping, Sequence

from .capacity import ResourceCapacity
from .entities import Order, Route
from .scheduler import SchedulePolicy
from .timewindow import resolve_window

ZERO = Decimal("0")


# ---------------------------------------------------------------- 中文 Schema

POLICY_SCHEMA: tuple[dict[str, Any], ...] = (
    {
        "key": "late_order_penalty",
        "label": "迟到单罚（按单）",
        "group": "penalty",
        "type": "decimal",
        "default": "100000000",
        "min": 0,
        "max": 10000000000,
        "unit": "元/单",
        "description": "只要到达晚于船离港时间即计罚一次，决定“保船期”的最高优先级。",
        "impact_up": "宁可承受更多超运力/超库容与绕路运费，也要压低迟到单数。",
        "advanced": True,
    },
    {
        "key": "late_hour_penalty",
        "label": "迟到小时罚",
        "group": "penalty",
        "type": "decimal",
        "default": "10",
        "min": 0,
        "max": 10000,
        "unit": "元/小时",
        "description": "在迟到单罚之上叠加的温和小时罚，防止必迟到单躺平选更晚的路线。",
        "impact_up": "必迟到订单会优先选晚点更少的路线，即使运费略高。",
        "advanced": True,
    },
    {
        "key": "capacity_overflow_penalty",
        "label": "超运力惩罚",
        "group": "penalty",
        "type": "decimal",
        "default": "5000",
        "min": 0,
        "max": 1000000,
        "unit": "元/台·日",
        "description": "线路、站台或城市公路池超过当日上限时的软约束罚金。",
        "impact_up": "更积极错峰或改走有余量的路线，减少超运力爆仓。",
        "advanced": False,
    },
    {
        "key": "storage_overflow_penalty",
        "label": "超库容惩罚",
        "group": "penalty",
        "type": "decimal",
        "default": "3000",
        "min": 0,
        "max": 1000000,
        "unit": "元/台·日",
        "description": "起点仓待发或目的仓到港待装在库台数超过库容上限时的软约束罚金。",
        "impact_up": "更积极推迟发运（JIT）或避开库容吃紧的港口/仓库。",
        "advanced": False,
    },
    {
        "key": "congestion_surcharge",
        "label": "拥挤加价基数",
        "group": "penalty",
        "type": "decimal",
        "default": "50",
        "min": 0,
        "max": 5000,
        "unit": "元/台·次",
        "description": "池占用率超过阈值后按阶梯（1/3/4 档）加收的虚拟引导价，非真实现金成本。",
        "impact_up": "提前把流量从快满的池分流到空闲池，削峰填谷。",
        "advanced": True,
    },
    {
        "key": "congestion_threshold",
        "label": "拥挤启动阈值",
        "group": "penalty",
        "type": "float",
        "default": 0.5,
        "min": 0.1,
        "max": 1.0,
        "unit": "比例",
        "description": "运力池日占用率达到该比例后开始触发拥挤加价。",
        "impact_up": "更晚才开始分流，允许池子装得更满后再加价。",
        "advanced": True,
    },
    {
        "key": "holding_per_day",
        "label": "集港前停车费",
        "group": "penalty",
        "type": "decimal",
        "default": "0.1",
        "min": 0,
        "max": 500,
        "unit": "元/台·日",
        "description": "到港早于集港时间（requestentrytime）时按日计收的小额引导价，把发运往 JIT 推。",
        "impact_up": "更倾向晚发运、少在港提前停放；切忌设得接近运费。",
        "advanced": True,
    },
    {
        "key": "holding_mode",
        "label": "停车费口径",
        "group": "switch",
        "type": "enum",
        "default": "entry",
        "options": ["entry", "sailing"],
        "unit": "",
        "description": "entry=早于集港时间才计费；sailing=旧口径（到港至离港全程计费）。",
        "impact_up": "改为 sailing 会显著拉高停车费总值并把发运推得更晚。",
        "advanced": True,
    },
    {
        "key": "reserve_rigid",
        "label": "刚性单预留席位",
        "group": "switch",
        "type": "bool",
        "default": True,
        "unit": "",
        "description": "仅 1 条按时路线或 1 个按时发运日的订单优先占位，并扣减弹性单可见额度。",
        "impact_up": "保护唯一解订单不被弹性单挤掉。",
        "advanced": False,
    },
    {
        "key": "widen_on_late",
        "label": "迟到单放宽召回",
        "group": "switch",
        "type": "bool",
        "default": True,
        "unit": "",
        "description": "迟到或未分理且候选曾被裁剪的订单，自动放宽到全量路线重试一次。",
        "impact_up": "略微增加耗时，但减少因候选裁剪导致的误迟到。",
        "advanced": True,
    },
    {
        "key": "improve_passes",
        "label": "1-opt 改进轮数",
        "group": "solver",
        "type": "int",
        "default": 2,
        "min": 0,
        "max": 5,
        "unit": "轮",
        "description": "贪心占位后回头重排的轮数（0=纯贪心极速；1=标准；2=精排）。",
        "impact_up": "显著降低拥挤加价与局部超容，但耗时相应增加。",
        "advanced": False,
    },
    {
        "key": "priority_mode",
        "label": "贪心排序口径",
        "group": "solver",
        "type": "enum",
        "default": "tightness",
        "options": ["tightness", "code", "deadline", "slack", "urgency", "input"],
        "unit": "",
        "description": "首轮逐单占位的优先级（tightness=先紧张池；deadline=先急船期；code=FIFO）。",
        "impact_up": "不同排序会影响稀缺运力先分给哪批订单。",
        "advanced": True,
    },
    {
        "key": "chunk_size",
        "label": "聚合切块上限",
        "group": "solver",
        "type": "int",
        "default": 20,
        "min": 1,
        "max": 200,
        "unit": "台/块",
        "description": "同质订单打包进单个代理块的最大车数（1=不聚合精确逐单；20=推荐平衡点）。",
        "impact_up": "大幅提速（10~20×），但块过大时分流粒度变粗。",
        "advanced": False,
    },
    {
        "key": "late_cutoff_hour",
        "label": "截单小时",
        "group": "time",
        "type": "int",
        "default": 16,
        "min": 0,
        "max": 23,
        "unit": "点",
        "description": "每日截单时间点（默认 16:00），晚于该时刻的可发运订单按 late_shift_hours 顺延。",
        "impact_up": "放宽截单时刻，更多下午订单可赶上当日发运。",
        "advanced": False,
    },
    {
        "key": "verify",
        "label": "自动独立验算",
        "group": "switch",
        "type": "bool",
        "default": False,
        "unit": "",
        "description": "求解完是否同步运行 verify.py 双账本复算（建议仅终版锁单或离线对账开启）。",
        "impact_up": "增加独立校验保障，但会产生额外耗时。",
        "advanced": False,
    },
)

SCHEMA_BY_KEY: dict[str, dict[str, Any]] = {f["key"]: f for f in POLICY_SCHEMA}


# ---------------------------------------------------------------- 场景预设

PRESETS: dict[str, dict[str, Any]] = {
    "balanced": {
        "label": "常规均衡",
        "summary": "容量宽裕或常规日常批次，兼顾按时率、低超容与求解速度。",
        "policy": {
            "late_order_penalty": Decimal("100000000"),
            "late_hour_penalty": Decimal("10"),
            "capacity_overflow_penalty": Decimal("5000"),
            "storage_overflow_penalty": Decimal("3000"),
            "congestion_surcharge": Decimal("50"),
            "congestion_threshold": 0.5,
            "holding_per_day": Decimal("0.1"),
            "holding_mode": "entry",
            "reserve_rigid": True,
            "widen_on_late": True,
            "improve_passes": 1,
            "priority_mode": "code",
            "priority_trials": (),
        },
        "chunk_size": 20,
        "verify": False,
    },
    "congested": {
        "label": "爆仓抗拥堵",
        "summary": "高峰期或城市公路/港口池超载 >120%，加大超容与拥挤罚并启用 2 轮重排削峰。",
        "policy": {
            "late_order_penalty": Decimal("100000000"),
            "late_hour_penalty": Decimal("10"),
            "capacity_overflow_penalty": Decimal("8000"),
            "storage_overflow_penalty": Decimal("4000"),
            "congestion_surcharge": Decimal("100"),
            "congestion_threshold": 0.5,
            "holding_per_day": Decimal("0.1"),
            "holding_mode": "entry",
            "reserve_rigid": True,
            "widen_on_late": True,
            "improve_passes": 2,
            "priority_mode": "tightness",
            "priority_trials": ("tightness", "code"),
        },
        "chunk_size": 20,
        "verify": False,
    },
    "urgent_sailing": {
        "label": "死保船期/急单",
        "summary": "临近开船或紧急单占比 >20%，优先保障不甩货并加大晚点小时罚。",
        "policy": {
            "late_order_penalty": Decimal("100000000"),
            "late_hour_penalty": Decimal("100"),
            "capacity_overflow_penalty": Decimal("3000"),
            "storage_overflow_penalty": Decimal("2000"),
            "congestion_surcharge": Decimal("50"),
            "congestion_threshold": 0.7,
            "holding_per_day": Decimal("0.5"),
            "holding_mode": "entry",
            "reserve_rigid": True,
            "widen_on_late": True,
            "improve_passes": 1,
            "priority_mode": "deadline",
            "priority_trials": ("deadline", "tightness"),
        },
        "chunk_size": 10,
        "verify": False,
    },
    "cost_saving": {
        "label": "降本优先",
        "summary": "船期相对宽裕、允许轻微超容缓冲，重点压低真实运费。",
        "policy": {
            "late_order_penalty": Decimal("10000000"),
            "late_hour_penalty": Decimal("1"),
            "capacity_overflow_penalty": Decimal("1500"),
            "storage_overflow_penalty": Decimal("1000"),
            "congestion_surcharge": Decimal("20"),
            "congestion_threshold": 0.8,
            "holding_per_day": Decimal("0.05"),
            "holding_mode": "entry",
            "reserve_rigid": True,
            "widen_on_late": True,
            "improve_passes": 1,
            "priority_mode": "tightness",
            "priority_trials": (),
        },
        "chunk_size": 20,
        "verify": False,
    },
    "quick_preview": {
        "label": "快速试算",
        "summary": "前端调参预览专用：大切块 + 0 轮改进 + 关闭验算，1~15 秒内出结果。",
        "policy": {
            "late_order_penalty": Decimal("100000000"),
            "late_hour_penalty": Decimal("10"),
            "capacity_overflow_penalty": Decimal("5000"),
            "storage_overflow_penalty": Decimal("3000"),
            "congestion_surcharge": Decimal("50"),
            "congestion_threshold": 0.5,
            "holding_per_day": Decimal("0.1"),
            "holding_mode": "entry",
            "reserve_rigid": True,
            "widen_on_late": False,
            "improve_passes": 0,
            "priority_mode": "tightness",
            "priority_trials": ("tightness",),
        },
        "chunk_size": 50,
        "verify": False,
    },
    "final_lock": {
        "label": "正式下发/锁单",
        "summary": "终版排产计划：细粒度切块 + 双起点精排 + 独立双账本验算。",
        "policy": {
            "late_order_penalty": Decimal("100000000"),
            "late_hour_penalty": Decimal("10"),
            "capacity_overflow_penalty": Decimal("5000"),
            "storage_overflow_penalty": Decimal("3000"),
            "congestion_surcharge": Decimal("50"),
            "congestion_threshold": 0.5,
            "holding_per_day": Decimal("0.1"),
            "holding_mode": "entry",
            "reserve_rigid": True,
            "widen_on_late": True,
            "improve_passes": 2,
            "priority_mode": "tightness",
            "priority_trials": ("tightness", "code"),
        },
        "chunk_size": 10,
        "verify": True,
    },
}


# ---------------------------------------------------------------- 结果结构

@dataclass
class ValidationResult:
    ok: bool
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    hierarchy_summary: str = ""

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class PolicyRecommendation:
    preset: str
    preset_label: str
    policy: SchedulePolicy
    policy_overrides: dict[str, Any]
    chunk_size: int
    verify: bool
    metrics: dict[str, Any]
    reasons: list[str]
    data_warnings: list[str]
    validation: ValidationResult

    def as_dict(self) -> dict[str, Any]:
        overrides_json = {
            k: (str(v) if isinstance(v, Decimal) else v)
            for k, v in self.policy_overrides.items()
        }
        return {
            "preset": self.preset,
            "preset_label": self.preset_label,
            "policy_overrides": overrides_json,
            "chunk_size": self.chunk_size,
            "verify": self.verify,
            "metrics": self.metrics,
            "reasons": self.reasons,
            "data_warnings": self.data_warnings,
            "validation": self.validation.as_dict(),
        }


# ---------------------------------------------------------------- 校验与翻译

def get_policy_schema() -> dict[str, Any]:
    """供前端渲染表单与场景卡片的完整元信息。"""
    presets_out = {}
    for pid, pdata in PRESETS.items():
        presets_out[pid] = {
            "label": pdata["label"],
            "summary": pdata["summary"],
            "policy": {
                k: (str(v) if isinstance(v, Decimal) else list(v) if isinstance(v, tuple) else v)
                for k, v in pdata["policy"].items()
            },
            "chunk_size": pdata["chunk_size"],
            "verify": pdata["verify"],
        }
    return {"fields": list(POLICY_SCHEMA), "presets": presets_out}


def translate_hierarchy(policy: SchedulePolicy) -> str:
    """将抽象惩罚数字翻译成前端顶部「优先级翻译条」白话说明。"""
    parts: list[str] = []
    if policy.late_order_penalty > ZERO:
        if policy.capacity_overflow_penalty > ZERO:
            eq_cap = policy.late_order_penalty / policy.capacity_overflow_penalty
            parts.append(f"保住 1 单不迟到 ≈ 宁可超运力 {eq_cap:,.0f} 台·日")
        else:
            parts.append(f"迟到单罚 {policy.late_order_penalty:,.0f} 元/单")
        if policy.storage_overflow_penalty > ZERO:
            eq_sto = policy.late_order_penalty / policy.storage_overflow_penalty
            parts.append(f"≈ 超库容 {eq_sto:,.0f} 台·日")
    else:
        parts.append("当前未启用迟到单罚（将按运费与超容成本权衡）")

    if policy.late_hour_penalty > ZERO:
        parts.append(f"晚到 10 小时多罚 {policy.late_hour_penalty * 10:,.0f} 元")
    else:
        parts.append("未启用迟到小时罚（迟到时长不参与二次排序）")

    if policy.capacity_overflow_penalty > ZERO and policy.congestion_surcharge > ZERO:
        max_cong = policy.congestion_surcharge * 4
        parts.append(f"满档拥挤引导价上限 {max_cong:,.0f} 元/台")

    return "；".join(parts) + "。"


def validate_policy(
    policy: SchedulePolicy,
    *,
    chunk_size: int = 20,
    avg_freight: float | None = None,
) -> ValidationResult:
    """检查参数范围与权重层级是否自洽（防业务误调）。"""
    errors: list[str] = []
    warnings: list[str] = []

    if policy.late_order_penalty < ZERO:
        errors.append("迟到单罚不能为负数。")
    if policy.late_hour_penalty < ZERO:
        errors.append("迟到小时罚不能为负数。")
    if policy.capacity_overflow_penalty < ZERO:
        errors.append("超运力惩罚不能为负数。")
    if policy.storage_overflow_penalty < ZERO:
        errors.append("超库容惩罚不能为负数。")
    if policy.congestion_surcharge < ZERO:
        errors.append("拥挤加价基数不能为负数。")
    if policy.holding_per_day < ZERO:
        errors.append("停车费不能为负数。")
    if not (0.0 < float(policy.congestion_threshold) <= 1.0):
        errors.append("拥挤启动阈值必须在 (0, 1] 区间内。")
    if int(policy.improve_passes) < 0 or int(policy.improve_passes) > 10:
        errors.append("1-opt 改进轮数必须在 0~10 之间。")
    if int(chunk_size) < 1:
        errors.append("聚合切块上限 chunk_size 必须 ≥ 1。")

    # 层级合理性告警
    if policy.late_order_penalty == ZERO:
        warnings.append("迟到单罚为 0：求解器可能主动放弃船期来省运费或躲超容。")
    if policy.late_order_penalty > ZERO and policy.capacity_overflow_penalty >= policy.late_order_penalty:
        warnings.append("超运力惩罚 ≥ 迟到单罚：求解器会宁可迟到也不超运力。")
    if policy.late_order_penalty > ZERO and policy.storage_overflow_penalty >= policy.late_order_penalty:
        warnings.append("超库容惩罚 ≥ 迟到单罚：求解器会宁可迟到也不超库容。")
    if policy.late_order_penalty > ZERO and (policy.congestion_surcharge * 4) >= policy.late_order_penalty:
        warnings.append("满档拥挤加价 ≥ 迟到单罚：拥挤引导价可能反压船期优先级。")
    if policy.late_hour_penalty == ZERO and policy.late_order_penalty > ZERO:
        warnings.append("迟到小时罚为 0：必迟到订单会改挑最便宜但晚点更久的路线。")
    if avg_freight is not None and avg_freight > 0:
        if float(policy.holding_per_day) * 5 >= avg_freight:
            warnings.append(
                f"停车费过高（{policy.holding_per_day} 元/台·日）："
                f"停 5 天即接近单车平均运费 {avg_freight:,.0f} 元，可能干扰选路。"
            )
    elif float(policy.holding_per_day) >= 100:
        warnings.append(f"停车费偏高（{policy.holding_per_day} 元/台·日），建议维持在 0.05~1 元/台·日。")

    return ValidationResult(
        ok=(len(errors) == 0),
        errors=errors,
        warnings=warnings,
        hierarchy_summary=translate_hierarchy(policy),
    )


# ---------------------------------------------------------------- 数据画像与自动推荐

def _extract_limit(val: Any) -> float | None:
    if isinstance(val, ResourceCapacity):
        return val.limit
    if val is None:
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def recommend_policy(
    order_routes: Sequence[tuple[Order, Sequence[Route]]],
    limits: Mapping[str, Any] | None = None,
    *,
    scene_hint: str | None = None,
    manual_overrides: Mapping[str, Any] | None = None,
) -> PolicyRecommendation:
    """轻量级数据体检（不执行求解），输出推荐预设、覆盖参数、诊断理由与数据缺口告警。"""
    n_orders = len(order_routes)
    no_route_orders = 0
    no_route_od: set[tuple[str, str]] = set()
    urgent_orders = 0
    total_with_routes = 0
    freight_samples: list[float] = []
    city_day_demand: Counter[tuple[str, str]] = Counter()
    dest_day_demand: Counter[tuple[str, str]] = Counter()

    base_pol = SchedulePolicy()
    for order, routes in order_routes:
        rlist = list(routes)
        if not rlist:
            no_route_orders += 1
            no_route_od.add((order.src_wh or "", order.dest_wh or ""))
            continue
        total_with_routes += 1
        min_cost = min(float(r.cost) for r in rlist)
        freight_samples.append(min_cost)
        min_otd = min(float(r.otd_days) for r in rlist)

        w = resolve_window(
            order,
            hard=False,
            mode=base_pol.deadline_mode,
            cutoff_hour=base_pol.late_cutoff_hour,
            shift_hours=base_pol.late_shift_hours,
        )
        qty = float(order.quantity or 1.0)
        if w.dispatch is not None:
            d_iso = w.dispatch.date().isoformat()
            if order.src_city:
                city_day_demand[(order.src_city, d_iso)] += qty
            if order.dest_wh:
                dest_day_demand[(order.dest_wh, d_iso)] += qty
        if w.dispatch is not None and w.deadline is not None:
            jit_disp = w.deadline - timedelta(days=min_otd)
            n_max_days = (jit_disp - w.dispatch).total_seconds() / 86400.0
            if n_max_days <= 3.0:
                urgent_orders += 1

    # 检查池配置中的 0 容量与峰值利用率（粗估）
    zero_limit_pools: list[str] = []
    peak_ratio = 0.0
    peak_pool = ""
    if limits:
        for key, raw in limits.items():
            lim = _extract_limit(raw)
            if lim is None:
                continue
            if lim <= 0.0:
                zero_limit_pools.append(str(key))
                continue
            if key.startswith("city-road:"):
                city = key[len("city-road:"):]
                max_d = max((q for (c, _d), q in city_day_demand.items() if c == city), default=0.0)
                r = max_d / lim
                if r > peak_ratio:
                    peak_ratio, peak_pool = r, f"{key}（粗估峰值 {max_d:.0f}/{lim:.0f}）"
            elif key.startswith("storage:"):
                wh = key[len("storage:"):]
                max_d = max((q for (w, _d), q in dest_day_demand.items() if w == wh), default=0.0)
                r = max_d / lim
                if r > peak_ratio:
                    peak_ratio, peak_pool = r, f"{key}（粗估峰值 {max_d:.0f}/{lim:.0f}）"

    no_route_ratio = (no_route_orders / n_orders) if n_orders else 0.0
    urgent_ratio = (urgent_orders / total_with_routes) if total_with_routes else 0.0
    avg_freight = (sum(freight_samples) / len(freight_samples)) if freight_samples else None

    # ---- 选择推荐预设 ----
    reasons_list: list[str] = []
    data_warnings: list[str] = []

    if scene_hint and scene_hint in PRESETS:
        preset_id = scene_hint
        reasons_list.append(f"按人工指定场景选择预设「{PRESETS[preset_id]['label']}」。")
    elif peak_ratio > 1.2:
        preset_id = "congested"
        reasons_list.append(
            f"检测到池日需求峰值显著超载（{peak_pool}，利用率 {peak_ratio:.2f}× > 1.20×），"
            "自动推荐「爆仓抗拥堵」预设，提高超容罚与拥挤引导价并开启 2 轮重排。"
        )
    elif urgent_ratio > 0.2:
        preset_id = "urgent_sailing"
        reasons_list.append(
            f"检测到紧急单占比偏高（{urgent_ratio * 100:.1f}% 订单缓冲 ≤ 3 天），"
            "自动推荐「死保船期/急单」预设，优先保船期并提高小时罚至 100 元/小时。"
        )
    else:
        preset_id = "balanced"
        reasons_list.append("未检测到严重爆仓或高比例急单，默认推荐「常规均衡」预设。")

    preset_cfg = PRESETS[preset_id]
    overrides: dict[str, Any] = dict(preset_cfg["policy"])
    chunk_size = int(preset_cfg["chunk_size"])
    verify_flag = bool(preset_cfg["verify"])

    # 按规模动态调整 chunk_size（未强制锁单时）
    if scene_hint not in ("final_lock", "quick_preview"):
        if n_orders < 5000:
            chunk_size = 1
            reasons_list.append(f"订单量较小（{n_orders:,} 单 < 5,000），推荐 chunk_size=1 精确逐单求解。")
        elif n_orders > 30000:
            chunk_size = 20
            reasons_list.append(f"订单量较大（{n_orders:,} 单 > 30,000），推荐 chunk_size=20 聚合降维求解。")

    # 合入人工覆写
    if manual_overrides:
        for k, v in manual_overrides.items():
            if k == "chunk_size":
                chunk_size = int(v)
            elif k == "verify":
                verify_flag = bool(v)
            elif hasattr(SchedulePolicy, k):
                meta = SCHEMA_BY_KEY.get(k)
                if meta and meta["type"] == "decimal" and not isinstance(v, Decimal):
                    overrides[k] = Decimal(str(v))
                else:
                    overrides[k] = v
        reasons_list.append(f"已合入 {len(manual_overrides)} 项人工覆写参数。")

    # ---- 数据缺口告警（调参数无法解决的问题） ----
    if zero_limit_pools:
        sample = "、".join(zero_limit_pools[:5])
        suffix = f" 等 {len(zero_limit_pools)} 个池" if len(zero_limit_pools) > 5 else ""
        data_warnings.append(
            f"源数据存在容量=0 的池：{sample}{suffix}。调高/调低惩罚无法消除这类超容，请先核实是否漏配。"
        )
    if no_route_orders > 0:
        data_warnings.append(
            f"有 {no_route_orders:,} 单（{no_route_ratio * 100:.1f}%，涉及 {len(no_route_od)} 组 OD）无可用路线。"
            "这类订单会直接进入 UNASSIGNED，调惩罚无效，请补齐线路主表。"
        )

    final_policy = SchedulePolicy(**overrides)
    validation = validate_policy(final_policy, chunk_size=chunk_size, avg_freight=avg_freight)

    metrics = {
        "order_count": n_orders,
        "no_route_orders": no_route_orders,
        "no_route_od_count": len(no_route_od),
        "no_route_ratio": round(no_route_ratio, 4),
        "urgent_orders": urgent_orders,
        "urgent_ratio": round(urgent_ratio, 4),
        "peak_pool_ratio": round(peak_ratio, 4),
        "peak_pool": peak_pool,
        "zero_limit_pool_count": len(zero_limit_pools),
        "avg_min_freight": round(avg_freight, 2) if avg_freight is not None else None,
    }
    return PolicyRecommendation(
        preset=preset_id,
        preset_label=preset_cfg["label"],
        policy=final_policy,
        policy_overrides=overrides,
        chunk_size=chunk_size,
        verify=verify_flag,
        metrics=metrics,
        reasons=reasons_list,
        data_warnings=data_warnings,
        validation=validation,
    )
