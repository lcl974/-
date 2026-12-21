"""对外契约层：档位注册表 + 内外部口径映射 + 请求翻译校验。

唯一事实源：docs\\黑盒算法服务_设计与对接规范_20261124.md 第四节/第八节。
本模块是把「对外 JSON」翻译成「内核入参」的唯一位置——
main.py 之外任何地方不得出现内部算法函数名。
"""
from __future__ import annotations

# ── 档位注册表（规范第八节）─────────────────────────────────────────
# 内核引擎在此集中注册；以后新增档位 = 加一行，网关其余代码不改。
# 已开放 fast / standard / optimal 三档（2026-11-24 A5 放行）；auto 尚未实现，不登记。
TIER_ENGINES = {
    # tier: (引擎注册名——仅本模块内可见, engine kwargs 模板——只放该引擎签名真接受的参数)
    # ⚠ fast 原先 kwargs 为空 ⇒ 完全不吃产能闸，会把全部订单排上：计划 8101 / run 5619
    #   实测 8,760 单全排上、`audit.H6`（产能日额度，运能是硬约束）报 17,754 处，方案不可确认。
    #   2026-12-14 给 A1 接上与 A3/A5 同源的 `_capacity_terms` 后开闸——三档对产能同口径，
    #   H6 才能收敛到 0。（代价：fast 从「可分离精确」变成「贪心 + 产能闸可行解」。）
    "fast": ("greedy_separable", {"capacity": True}),
    "standard": ("milp_capacity", {"capacity": True}),
    "optimal": ("cpsat_capacity", {"capacity": True}),
}
# optimal 与 standard 是两套独立建模，互为交叉验证：安排数、总成本、未安排集合
# 必须一致；逐单路线**允许不同**——存在多条等价最省路线时两者会各选一条
# （2026-11-24 实测 36,958 单数据：7,216 单路线不同、总成本零差、未安排集合相同）。
OPEN_TIERS = ("fast", "standard", "optimal")
_EXPECTED_S = {"fast": 5, "standard": 15, "optimal": 60}   # capabilities 展示的典型耗时
_PRECISION = {"fast": "approximate", "standard": "optimal", "optimal": "optimal"}

OBJECTIVES = ("min_total_cost", "min_total_otd", "min_weighted")

# ── 数据源档位 ──────────────────────────────────────────────────────
DATA_PROFILES = ("json_push", "v2_oracle", "plan_snapshot", "llamasoft")

# 计划快照（JY_BASE_PLAN_ORDER.SNAPSHOT）格式版本。
# 快照 JSON 里若带 schema_version 就按它校验；没有则按 v1 处理并记警告
# （现有快照都没有该字段，见 2026-11-24 实测）。读到不认识的版本必须明确报错，
# 绝不允许静默跳过字段后算出一堆「未安排」。
SNAPSHOT_SCHEMA_VERSION = 1

# v1 快照必须提供的**键**（键不存在＝格式问题，明确报错）。
# 注意：键存在但值为空**不算**格式问题——真实数据里确有订单 src_city 为空
# （实测 1,294 单），这类订单在求解阶段按「无可用路线」进未安排清单，是业务口径，
# 不能在适配层硬拒（否则整批计划都算不了）。
# ⚠ 订单↔路由匹配靠 **(order_src_wh_name, order_dest_wh_name)**（2026-12-14 收束到仓级）；
# 起运城市只用于城市运力池扣额，不再参与匹配。因此 `order_src_wh_name` **必须列为必填键**
# ——它若从快照里整键消失，`src_wh` 会一律为空，全库订单**静默**判「无候选」，
# 正是本文件开头警告的「静默跳过字段后算出一堆未安排」（值可以为空，键不能没有）。
SNAPSHOT_REQUIRED_FIELDS = (
    "order_code", "available_time", "smil_leaving_time",
    "order_src_city", "order_src_wh_name", "order_dest_wh_name",
)
# 主键类字段还要求非空（空订单号无法建决策行）
SNAPSHOT_NON_EMPTY_FIELDS = ("order_code",)
# v1 快照的可选字段（缺失按空值处理，不影响求解正确性）
SNAPSHOT_OPTIONAL_FIELDS = (
    "vin", "vesselvoyage",
    "order_src_province",
    "order_dest_province", "order_dest_city",
    "order_real_mode", "src_out_time", "dest_in_time",
    "cost", "cost_source", "order_state", "requestentrytime",
    "requestporttime", "omni_source",
)


class SnapshotFormatError(ValueError):
    """计划快照格式问题 → HTTP 400，message 必须说清是格式问题而不是数据为空。"""

# ── 运输方式口径映射 ────────────────────────────────────────────────
# 内部路由口径字母（历史约定）：R=公路 / S=公水联运 / W=公铁联运。
# 对外用英文枚举（规范 4.3 示例 "rail"）；字母含义两表不同（订单表 S=水路），
# 这里统一按「路由主导方式」对外：R→road、W→rail、S→water。
MODE_OUT = {"R": "road", "W": "rail", "S": "water"}
MODE_IN = {v: k for k, v in MODE_OUT.items()}

# 未安排原因对外映射（规范示例 "deadline_missed"）
REASON_OUT = {
    "NO_ROUTE": "no_route",
    "NO_FEASIBLE_ROUTE": "deadline_missed",
    "MISSING_SCHEDULE": "missing_schedule",
    # 内部码已于 2026-11-25 改为中性 CAP_LIMIT（二进制里不留原名），对外枚举保持 capacity_exceeded
    "CAP_LIMIT": "capacity_exceeded",
    # ── 候选资格判定（2026-12-15）新增的对外码 ──
    # 全部取自 `omniroute.audit.UNASSIGNED_CODES` 的合法集合，Team 侧照收；
    # 前端 `utils/format.js` 的 reasonNames 已有前四个的中文标签。
    "DEADLINE_INFEASIBLE": "deadline_infeasible",
    "MODE_EXCLUDED": "mode_excluded",
    "OVER_COST": "over_cost",
    "LINE_BLOCKED": "line_blocked",
    "PINNED_ROUTE_EXCLUDED": "pinned_route_excluded",
}

# 求解状态对外映射（规范 4.3 硬性约束：只写这四个值）
STATUS_OUT = {
    "OPTIMAL": "optimal",
    "FEASIBLE": "feasible",
    "INFEASIBLE": "infeasible",
    "TIMEOUT": "timeout",
}

# 对外约束名（capabilities 宣传的即真支持的；required_modes 内核无原语，不宣传）。
# 2026-12-05 对齐 V2 测算页：新增 coverage_otd（时效覆盖）；constraints 同时接受
# V2 rules 数组形状（[{type,...}, ...]）——两层形状同一套，规则将来可直接互导。
SUPPORTED_CONSTRAINTS = ("mode_share_min", "forbidden_modes", "station_open_close", "coverage_otd")
# 内核约束原语（solvers.CONSTRAINT_TYPES 同名）：mode_share / coverage_otd /
# forbid_modes / must_open_close
RULE_TYPES = ("mode_share", "coverage_otd", "forbid_modes", "must_open_close")


class ContractError(ValueError):
    """请求违反对外契约 → HTTP 400。message 直接给调用方（人话，无内部细节）。"""


def translate_objective(obj: dict | None) -> dict:
    """对外 objective {"type","weights"} → 内核 objective dict。未识别 400。"""
    if obj is None:
        return {}
    if not isinstance(obj, dict):
        raise ContractError("objective 必须是对象")
    t = obj.get("type") or "min_total_cost"
    if t not in OBJECTIVES:
        raise ContractError(f"未识别的 objective.type: {t!r}，可选 {list(OBJECTIVES)}")
    out: dict = {"primary": t}
    w = obj.get("weights")
    if w is not None:
        if not isinstance(w, dict):
            raise ContractError("objective.weights 必须是对象 {cost, otd}")
        out["weights"] = {"cost": float(w.get("cost", 0.7)),
                          "otd": float(w.get("otd", 0.3))}
    return out


def _mode_letter(m) -> str:
    """方式名 → 内核字母：road/rail/water（或大小写混写）查 MODE_IN；R/W/S 直通。"""
    s = str(m or "").strip()
    low = s.lower()
    if low in MODE_IN:
        return MODE_IN[low]
    if s.upper() in ("R", "W", "S"):
        return s.upper()
    raise ContractError(f"方式名未识别: {m!r}，可选 road/rail/water 或 R/W/S")


def _rule_from_dict(rule: dict, index: int) -> dict:
    """V2 rules 数组单条 → 内核约束原语。校验不过就 400（不静默删、不丢给内核变不可行，
    与 V2 _validate_rules 同一口径）。"""
    if not isinstance(rule, dict):
        raise ContractError(f"constraints[{index}] 必须是对象")
    t = rule.get("type")
    if t not in RULE_TYPES:
        raise ContractError(
            f"constraints[{index}] 规则类型 {t!r} 暂不支持（当前支持："
            "方式占比 mode_share / 时效覆盖 coverage_otd / 禁用运输方式 forbid_modes / "
            "必开必关节点 must_open_close）")
    if t == "mode_share":
        mode = _mode_letter(rule.get("mode"))
        value = rule.get("value")
        if not isinstance(value, (int, float)) or not (0 <= float(value) <= 1):
            raise ContractError(f"constraints[{index}] 方式占比要填 0~1 之间的比例")
        op = rule.get("op") or ">="
        if op not in (">=", "<="):
            raise ContractError(f"constraints[{index}] 占比方向只支持 >= / <=")
        return {"type": "mode_share", "mode": mode,
                "op": op, "value": float(value)}
    if t == "coverage_otd":
        value = rule.get("value")
        if not isinstance(value, (int, float)) or not (0 <= float(value) <= 1):
            raise ContractError(f"constraints[{index}] 时效覆盖率要填 0~1 之间的比例")
        hours = rule.get("window_hours")
        if hours is None:
            hours = 48                     # 缺省 48 小时；显式 0 不算缺省，走下面的越界拒绝
        if not isinstance(hours, (int, float)) or not (0 < float(hours) <= 24 * 30):
            raise ContractError(f"constraints[{index}] 时效覆盖小时数要填 1~720")
        op = rule.get("op") or ">="
        if op not in (">=", "<="):
            raise ContractError(f"constraints[{index}] 覆盖方向只支持 >= / <=")
        return {"type": "coverage_otd", "window_hours": float(hours),
                "op": op, "value": float(value)}
    if t == "forbid_modes":
        modes = rule.get("modes") or ([rule["mode"]] if rule.get("mode") else [])
        if isinstance(modes, str):
            modes = [modes]
        out = [_mode_letter(m) for m in modes]
        if not out:
            raise ContractError(f"constraints[{index}] forbid_modes 需要至少一种方式")
        return {"type": "forbid_modes", "modes": out}
    # must_open_close
    open_nodes = [str(n) for n in (rule.get("must_open") or []) if str(n).strip()]
    close_nodes = [str(n) for n in (rule.get("must_close") or []) if str(n).strip()]
    if not open_nodes and not close_nodes:
        raise ContractError(f"constraints[{index}] must_open_close 需要至少一个节点")
    return {"type": "must_open_close", "must_open": open_nodes, "must_close": close_nodes}


def translate_constraints(cs) -> list[dict]:
    """对外 constraints → 内核约束列表（CONSTRAINT_TYPES 原语）。两种形状都收：

    · **数组**（2026-12-05 对齐 V2 测算页的 rules 形状，推荐）：
      [{"type": "mode_share", "mode": "rail", "op": ">=", "value": 0.3},
       {"type": "coverage_otd", "window_hours": 48, "op": ">=", "value": 0.95},
       {"type": "forbid_modes", "modes": ["road"]},
       {"type": "must_open_close", "must_open": [...], "must_close": [...]}]
      方式名接受 road/rail/water 或 R/W/S；占比/覆盖率 0~1。
    · **对象**（兼容本服务第 1 批旧形状）：mode_share_min / forbidden_modes /
      station_open_close 三键，口径不变。
    未识别一律 400（不静默忽略）。"""
    if cs is None:
        return []
    if isinstance(cs, list):
        return [_rule_from_dict(rule, i) for i, rule in enumerate(cs)]
    if not isinstance(cs, dict):
        raise ContractError("constraints 必须是对象或规则数组")
    out: list[dict] = []

    share = cs.get("mode_share_min")
    if share is not None:
        if not isinstance(share, dict) or not share:
            raise ContractError("constraints.mode_share_min 必须是非空对象，键为方式名（road/rail/water）")
        for mode, value in share.items():
            if mode not in MODE_IN:
                raise ContractError(f"mode_share_min 方式名未识别: {mode!r}，可选 road/rail/water")
            out.append({"type": "mode_share", "mode": MODE_IN[mode],
                        "op": ">=", "value": float(value)})

    forbidden = cs.get("forbidden_modes")
    if forbidden:
        if not isinstance(forbidden, list):
            raise ContractError("constraints.forbidden_modes 必须是数组")
        modes = []
        for m in forbidden:
            if m not in MODE_IN:
                raise ContractError(f"forbidden_modes 方式名未识别: {m!r}，可选 road/rail/water")
            modes.append(MODE_IN[m])
        out.append({"type": "forbid_modes", "modes": modes})

    soc = cs.get("station_open_close")
    if soc:
        if not isinstance(soc, list):
            raise ContractError("constraints.station_open_close 必须是数组")
        close, open_ = [], []
        for item in soc:
            if not isinstance(item, dict) or not item.get("station") \
                    or item.get("action") not in ("open", "close"):
                raise ContractError('station_open_close 元素格式：{"station": 站点名, "action": "open"|"close"}')
            (close if item["action"] == "close" else open_).append(str(item["station"]))
        out.append({"type": "must_open_close", "must_close": close, "must_open": open_})

    unknown = set(cs) - {"mode_share_min", "forbidden_modes", "station_open_close",
                         "required_modes", "hard_violation_policy"}
    if unknown:
        raise ContractError(f"constraints 含未识别字段: {sorted(unknown)}")
    if "required_modes" in cs and cs["required_modes"]:
        raise ContractError("constraints.required_modes 当前版本暂不支持，请省略或改用 mode_share_min")
    return out


def translate_time_policy(tp: dict | None) -> str:
    """时效口径三档（2026-12-04 与 V2 版对齐，公式常量与 V2 time_model 同源）：
    {"mode": "table" | "formula" | "table_then_formula"}，缺省/空 = table（现行行为）。
    返回 mode 字符串，由 runner 在适配后、求解前应用（apply_time_model）。"""
    if not tp:
        return "table"
    if not isinstance(tp, dict):
        raise ContractError('time_policy 必须是对象，如 {"mode": "table_then_formula"}')
    mode = tp.get("mode") or "table"
    if mode not in ("table", "formula", "table_then_formula"):
        raise ContractError(
            f"未识别的 time_policy.mode: {mode!r}，当前可用 "
            f"['table', 'formula', 'table_then_formula']")
    return mode


def resolve_postpone(options: dict | None) -> str:
    """容量顺延开关（2026-12-04 与 V2 版对齐）：options.postpone ∈
    ''（缺省，不做）/ "greedy"（贪心按日排队）/ "optimal"（时间展开最优·两阶段）。
    顺延需要调用方在 capacity.node_capacity 里给出城市运力行——没给=无闸可查，
    照常求解但不排队（响 meta.postpone.note 里如实说明）。"""
    options = options or {}
    p = options.get("postpone") or ""
    if p not in ("", "greedy", "optimal"):
        raise ContractError(
            f'未识别的 options.postpone: {p!r}，当前可用 ["", "greedy", "optimal"]')
    return p


def resolve_tier(options: dict | None) -> tuple[str, int | None, float | None]:
    """options.algorithm → (档位, time_limit_s, gap)。未识别档位/非法 gap 400。"""
    options = options or {}
    tier = options.get("algorithm") or "standard"
    if tier not in OPEN_TIERS:
        raise ContractError(
            f"未识别的 options.algorithm: {tier!r}，当前可用 {list(OPEN_TIERS)}")
    tl = options.get("time_limit_s")
    if tl is not None:
        tl = int(tl)
        if not (1 <= tl <= 1800):
            raise ContractError("options.time_limit_s 取值 1~1800 秒")
    gap = options.get("gap")
    if gap is not None:
        gap = float(gap)
        if not (0 < gap < 0.2):
            raise ContractError("options.gap 取值应为 (0, 0.2) 之间的相对最优性容差")
        # optimal 档是 CP-SAT 搜索，没有相对间隙概念——明确拒绝而不是静默忽略
        if tier != "standard":
            raise ContractError(
                f"options.gap 仅 standard 档有效；{tier} 档请用 time_limit_s 控制搜索时长")
    return tier, tl, gap


def resolve_rail_options(options: dict | None) -> tuple[bool, dict | None, int | None]:
    """铁路两参+每列台数（2026-12-05 对齐 V2 测算页，7.4/G4 同源语义）：

    · options.rail_whole_train: bool —— 整列上界（W 方式上限 floor 到整列，默认 1 列=290 台；
      不足一列=该城铁路当日无运力，诚实语义）。
    · options.rail_train_units: int 1~2000 —— 每列台数覆盖（默认 290；页面可填 100/290 等），
      仅在整列开启时生效。
    · options.rail_priority: {"enabled": bool, "min_share": 0~100 百分数|null}
      —— 铁路优先=尽量多走铁路、成本其次（两段字典序）；min_share>0 才是硬下限
      （内核吃 0~1 小数）。enabled=false/缺省 → None（不开启）。

    返回 (whole_train, rail_priority, train_units)。"""
    options = options or {}
    whole = bool(options.get("rail_whole_train") or False)
    units_raw = options.get("rail_train_units")
    units: int | None = None
    if units_raw is not None and units_raw != "":
        if not isinstance(units_raw, int) or isinstance(units_raw, bool) \
                or not (1 <= units_raw <= 2000):
            raise ContractError("options.rail_train_units 要填 1~2000 的整数（每列台数）")
        units = units_raw
        if not whole:
            raise ContractError("options.rail_train_units 只在整列上界开启时有效——请先勾选整列")
    rp_raw = options.get("rail_priority")
    rp: dict | None = None
    if isinstance(rp_raw, dict):
        if rp_raw.get("enabled"):
            share = rp_raw.get("min_share")
            if share is None:
                share = 0
            if not isinstance(share, (int, float)) or not (0 <= float(share) <= 100):
                raise ContractError("options.rail_priority.min_share 要填 0~100 之间的百分数")
            rp = {"min_share": round(float(share) / 100, 4)}
        # enabled=false → 不开启（None），静默忽略其余键；enabled 缺省按 false
    elif rp_raw not in (None, {}, False):
        raise ContractError('options.rail_priority 格式：{"enabled": bool, "min_share": 0~100|null}')
    return whole, rp, units


def tier_support(tier: str) -> str:
    """档位的约束支持级别（capabilities/结果说明用）。"""
    return _PRECISION.get(tier, "approximate")
