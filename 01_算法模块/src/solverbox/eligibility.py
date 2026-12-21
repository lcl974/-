"""候选资格判定 —— H1–H10 里「在候选期就能判死」的那几条，**唯一事实源**。

为什么要单开这一层（2026-12-15 主人定「所有约束的规则需要加一个底线」）：

· 此前三档各写一遍 `if arr <= deadline`：快速档（A1 贪心）、标准一（A3 MILP）、
  标准二（A5 CP-SAT）**只判时效**。H4（允许方式）与 H5（单台上限）在 solverbox
  侧根本没有转发通道（backend 的 `_json_push_body` 从来没下发过 `allowed_modes` /
  `max_cost_per_order`）⇒ 用户勾了「只走铁路」「单台成本 ≤ X」，排出来的方案里照样
  有公路线、超价线；事后按 `omniroute.audit` 复算，H4/H5 一算全红、方案不可确认。
  H7（指定路由）同理：只进了 audit 的 `pins`，没进求解器。
· 判定散在三处 ⇒ 换个档位排出来的单不一样，用户没法解释「为什么快速能排上、
  标准一排不上」，更没法解释「为什么这一单没有满足的路由」。

所以这里只做一件事：**一个纯函数 + 一份阻断项清单**。三档都从这里取 feasible 集，
并且每条被拦掉的候选都必须能回答主人问的四个问题：

    哪个环节（stage）· 哪条规则（rule）· 输入订单/路由的哪个字段（field）·
    那个字段是什么值、规则要求什么（value / threshold）· 一句人话（detail）

刻意**不判**的东西（各自的归属写清楚，免得又长成第二套复算）：

· H6 产能日额度 —— 要跨单累积（同池同日累加），只能在引擎内按序扣减；
· H8 结构不变式 / H10 产能留痕 —— 产出之后的校验，不是「候选能不能用」；
· H9 时间基准 —— 判的是**发运日期**（16:00 规则 + 整数天顺延），不是线路本身；
  引擎取 `earliest_dispatch` 时已满足下界，后端 `remote_solver._team_start` 又把时刻
  对齐回平台口径（两边只差时刻、不差日期），所以这里只在 `check_dispatch` 里留一个
  可单独调用的日期检查，不塞进逐候选判定（同一单所有候选共用同一个发运日）。

⚠ 改这里的判定口径 = 改求解口径。`omniroute.audit` 是**独立实现**的复算，
两边必须同结论（同一条线路不能在求解侧可行、复算侧违约）。`tests/test_eligibility.py`
对两边的 H1–H5 做双向对照。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta

from .types import Order, RoutePlan

MODES = ("R", "W", "S")
MODE_LABEL = {"R": "公路", "W": "铁路", "S": "水路"}

# 规则 → 人话。与 `omniroute.audit.RULES` 同字面，但**故意各写一份**：
# 判定方（这里）与被审计方引用同一份枚举，等于自证。
RULE_NAMES = {
    "H1": "候选合法性", "H2": "禁运", "H3": "截单", "H4": "运输方式",
    "H5": "单台上限", "H6": "产能日额度", "H7": "指定路由",
    "H8": "结构不变式", "H9": "时间基准", "H10": "产能留痕完整性",
}

# ── 环节（stage）：主人问「算法的哪一个环节」时，答案必须是这一组里的一个 ──
STAGE_MATCH = "候选匹配"        # 订单(起运仓,目的地) → 路由池
STAGE_FILTER = "候选期过滤"     # 逐条候选过 H1/H2/H3/H4/H5/H7
STAGE_CAPACITY = "运力扣减"     # 逐日池额度扣减（H6）
STAGE_POST = "求解后复算"       # 产出后按 H1–H10 独立复算兜底

# 阻断规则 → 未安排原因码（全部取自 `omniroute.audit.UNASSIGNED_CODES` 的合法集合）
REASON_OF_RULE = {
    "H1": "NO_ROUTE",                 # 候选键都对不上：本质就是「没有这条线」
    "H2": "LINE_BLOCKED",
    "H3": "DEADLINE_INFEASIBLE",
    "H4": "MODE_EXCLUDED",
    "H5": "OVER_COST",
    "H7": "PINNED_ROUTE_EXCLUDED",
}

# 同一单被多条规则拦时，「谁是真凶」的次序：**越靠前越具体、越容易处置**。
# 例：某单 3 条候选里 2 条禁运、1 条赶不上 —— 说「禁运」比说「时效」有用得多。
RULE_PRIORITY = ("H2", "H7", "H4", "H5", "H3", "H1")

# 处置建议（人话里的一栏，与原因码一一对应）
SUGGESTION_OF_RULE = {
    "H1": "核对订单起运仓/目的地与路由表 RCD_DEST 列是否一致",
    "H2": "等禁运解除后改发运日，或补一条不停运的线路",
    "H3": "放宽到港时间 / 换更早航次 / 补一条更快的线路",
    "H4": "在求解参数里勾上该运输方式，或补一条已勾方式的线路",
    "H5": "提高单台成本上限，或补一条成本更低的线路",
    "H7": "核对指定路由是否仍在本计划可用路由池内（被移除的话换成 PREFER）",
}

SEP = "|"


def make_blocker(rule: str, stage: str, key: str, value, expect: str,
                 detail: str) -> dict:
    """一条阻断项。`key`/`value`/`expect` 就是答「输入订单的什么原因」。"""
    return {"rule": rule,
            "rule_name": RULE_NAMES.get(rule, rule),
            "stage": stage,
            "field": key,
            "value": "" if value is None else str(value),
            "threshold": expect,
            "detail": detail,
            "reason": REASON_OF_RULE.get(rule, "NO_FEASIBLE_ROUTE")}


@dataclass
class QualifyContext:
    """一次求解的**约束快照**（不是当前配置：改过配置不该让当时的方案变样）。"""
    allowed_modes: tuple[str, ...] = MODES
    enforce_deadline: bool = True
    # 单台成本上限（元）。None = 不设上限（页面入口已移除，字段保留兼容旧调用方）。
    max_cost_per_order: float | None = None
    # 禁运区间：`constraints.snapshot()["blocks"]`，形
    # {"scope": "ROUTE"|"LEG", "rcd": "RCD...", "leg_key": "W|仓|站", "from": iso, "to": iso}
    blocks: tuple = ()
    # 人工指定路由：order_code -> {"pin_mode": "PIN"|"PREFER", "rcd": ..., "source": ...}
    pins: dict = field(default_factory=dict)
    # 顺延出发上限（天）。None = 不设上限（由截单收口）。
    max_shift_days: int | None = None

    @classmethod
    def from_policy(cls, policy: dict | None) -> "QualifyContext":
        """从下发体的 `parameters` 段构造（缺键=按「全放开」的现行口径，不猜）。"""
        p = policy or {}
        raw_modes = p.get("allowed_modes")
        if raw_modes:
            modes = tuple(str(m).strip().upper() for m in raw_modes if str(m).strip())
        else:
            modes = MODES
        raw_max = p.get("max_cost_per_order")
        try:
            max_cost = None if raw_max in (None, "") else float(raw_max)
        except (TypeError, ValueError):
            max_cost = None
        raw_shift = p.get("max_shift_days")
        try:
            shift = None if raw_shift in (None, "") else max(0, int(raw_shift))
        except (TypeError, ValueError):
            shift = None
        pins = p.get("pins") or {}
        return cls(allowed_modes=modes or MODES,
                   enforce_deadline=bool(p.get("enforce_deadline", True)),
                   max_cost_per_order=max_cost,
                   blocks=tuple(p.get("blocks") or ()),
                   pins=pins if isinstance(pins, dict) else {},
                   max_shift_days=shift)

    def as_report(self) -> dict:
        """进 `meta` 的口径留痕：证明这一档**真的**用上了这些约束。"""
        return {"allowed_modes": list(self.allowed_modes),
                "max_cost_per_order": self.max_cost_per_order,
                "enforce_deadline": self.enforce_deadline,
                "blocks": len(self.blocks),
                "pins": len(self.pins),
                "max_shift_days": self.max_shift_days}


# ---------------------------------------------------------------- 逐条判定

def _leg_key(seg) -> str:
    return SEP.join((str(seg.trans_mode or ""),
                     str(seg.src_wh or ""), str(seg.dest_wh or "")))


def _segment_offsets(route: RoutePlan) -> list[tuple[float, float]]:
    """逐段累计的 `[起点偏移, 终点偏移]`（天）。与 `audit.segment_offsets` 同口径。"""
    out, cursor = [], 0.0
    for seg in route.segments:
        end = cursor + float(seg.otd_days or 0)
        out.append((cursor, end))
        cursor = end
    return out


def _blocked(route: RoutePlan, ctx: QualifyContext,
             dispatch: datetime, arrive: datetime) -> tuple[str, str] | None:
    """禁运命中 → (人话, 禁运区间原文)。整线按 [发运, 到达] 相交判，区段按段自身时间窗判。"""
    def _iso_dt(text):
        dt = datetime.fromisoformat(str(text))
        # 治理层数据可能带时区（aware）而引擎内发运/到达是 naive——2026-12-17 计划2
        # 同病预防：统一剥成本地钟面 naive 再比（astimezone 归本地，钟面不变）。
        return dt.astimezone().replace(tzinfo=None) if dt.tzinfo is not None else dt
    for block in ctx.blocks:
        if block.get("scope") == "LEG":
            continue
        if block.get("rcd") and str(block["rcd"]) != route.rcd:
            continue
        start = _iso_dt(block["from"])
        end = _iso_dt(block["to"]) if block.get("to") else None
        if arrive >= start and (end is None or dispatch <= end):
            return ("整线禁运", f"{block.get('from')}~{block.get('to') or '永久'}")
    for seg, (offset_in, offset_out) in zip(route.segments, _segment_offsets(route)):
        key = _leg_key(seg)
        for block in ctx.blocks:
            if block.get("scope") != "LEG" or block.get("leg_key") != key:
                continue
            start = _iso_dt(block["from"])
            end = _iso_dt(block["to"]) if block.get("to") else None
            seg_in = dispatch + timedelta(days=offset_in)
            seg_out = dispatch + timedelta(days=offset_out)
            if seg_out >= start and (end is None or seg_in <= end):
                return ("区段禁运", f"{key} {block.get('from')}~{block.get('to') or '永久'}")
    return None


def check_candidate(order: Order, route: RoutePlan, ctx: QualifyContext,
                    dispatch: datetime | None,
                    deadline: datetime | None) -> list[dict]:
    """这一条候选对这一单**能不能用**。返回阻断项清单，空列表 = 可用。

    阻断项按「先报最具体的」排序，调用方取第一条当主因即可。
    """
    out: list[dict] = []
    arrive = (dispatch + timedelta(days=route.otd_days)) if dispatch else None
    # 2026-12-16 主人定「晚于开船 = 赶不上船」：H3 的到达要用**带时刻**的口径
    # （16 点切日的发运时刻 + otd 整数天），与 Team 的展示/惩罚标注
    # （`effective_start_time` + otd）同一粒度。引擎内的 dispatch 是 00:00
    # （运力闸按自然日重置），只差时刻成分，按日差平移到平台发运时刻上。
    # 不做这一步，「当天到但晚于开船」的 322 单会在 00:00 粒度下永远判可行。
    if arrive is not None:
        base = _platform_base(order)
        if base is not None:
            arrive = (base + timedelta(days=max(0, (dispatch.date() - base.date()).days))
                      + timedelta(days=route.otd_days))

    # H1 候选合法性：匹配键必须是 (起运仓, 目的地)。
    # `_candidates` 已按同键过滤，这里是**防线**：路由被上层放宽到城市级时，
    # 不能让「同城别的仓」的线路静默混进来（计划 8084 实测 47% 就是这么错的）。
    route_lane = (route.src_wh, route.dest)
    order_lane = (order.src_wh or "", order.dest_wh or "")
    if route_lane != order_lane:
        out.append(make_blocker(
            "H1", STAGE_MATCH, "order_src_wh_name / order_dest_wh_name",
            f"{order_lane[0] or '（空）'} → {order_lane[1] or '（空）'}",
            f"路由必须同键（该线为 {route_lane[0] or '（空）'} → {route_lane[1] or '（空）'}）",
            f"线路 {route.rcd} 的起运仓/目的地与订单不一致"))

    # H7 指定路由（PIN 只能走指定的那条；PREFER 允许回退，不在这里拦）
    pin = ctx.pins.get(order.order_code) or {}
    pinned_rcd = (pin or {}).get("rcd")
    if (pin or {}).get("pin_mode") == "PIN" and pinned_rcd and route.rcd != pinned_rcd:
        out.append(make_blocker(
            "H7", STAGE_FILTER, "order_routes.pin_rcd", route.rcd,
            f"PIN 指定必须走 {pinned_rcd}",
            f"该单人工指定了 {pinned_rcd}，线路 {route.rcd} 不在指定范围"))

    # H4 运输方式
    if route.trans_mode not in ctx.allowed_modes:
        out.append(make_blocker(
            "H4", STAGE_FILTER, "allowed_modes", route.trans_mode,
            "、".join(MODE_LABEL.get(m, m) for m in ctx.allowed_modes),
            f"线路 {route.rcd} 是 {MODE_LABEL.get(route.trans_mode, route.trans_mode)}"
            f"（{route.trans_mode}），本次未勾选该方式"))

    # H5 单台上限
    if ctx.max_cost_per_order is not None and route.cost > ctx.max_cost_per_order:
        out.append(make_blocker(
            "H5", STAGE_FILTER, "max_cost_per_order", round(route.cost, 2),
            f"≤ {ctx.max_cost_per_order:g}",
            f"线路 {route.rcd} 单台成本 {route.cost:,.2f} 元，超过上限 "
            f"{ctx.max_cost_per_order:g} 元"))

    # H2 禁运（要发运/到达时刻才判得出，缺时间时交给 H3 的 MISSING_SCHEDULE 分支）
    if dispatch and arrive:
        hit = _blocked(route, ctx, dispatch, arrive)
        if hit:
            out.append(make_blocker(
                "H2", STAGE_FILTER, "blocks", f"发运 {dispatch:%Y-%m-%d} → 到达 {arrive:%Y-%m-%d}",
                "运输区间不得与禁运区间相交",
                f"线路 {route.rcd} {hit[0]}（{hit[1]}）"))

    # H3 截单（2026-12-16 主人定口径：截止 = **开船时刻**，晚于开船 = 赶不上船，
    # 与惩罚标注同一口径；旧「离港日末」已废，不再为安排率保留）
    if ctx.enforce_deadline and deadline and arrive and arrive > deadline:
        gap = round((arrive - deadline).total_seconds() / 3600, 1)
        out.append(make_blocker(
            "H3", STAGE_FILTER, "smil_leaving_time", f"{deadline:%Y-%m-%d %H:%M}",
            f"到达须 ≤ 开船时刻 {deadline:%m-%d %H:%M}（赶不上船）",
            f"线路 {route.rcd} 需 {route.otd_days:g} 天，{dispatch:%m-%d %H:%M} 发运"
            f"→ {arrive:%m-%d %H:%M} 到达，晚于开船 {gap:g} 小时"))

    return out


def _platform_base(order: Order) -> datetime | None:
    """平台口径的可发运时刻（`available_time`，晚于 16:00 顺延次日 +12h）。

    与 `omniroute.audit.effective_start` / `omniroute.solver.effective_start_time`
    **同一条规则**，这里独立实现（判定方不能引用被审计方的函数，否则 H9 恒真）。
    """
    if order.available_time is None:
        return None
    base = order.available_time
    if base.time() > datetime(2000, 1, 1, 16, 0).time():
        base = base + timedelta(hours=12)
    return base


def check_dispatch(order: Order, dispatch: datetime,
                   ctx: QualifyContext) -> list[dict]:
    """H9 时间基准：发运**日期**不得早于引擎下界，且顺延不超上限。

    ⚠ 只判**日期**、不判时分 —— 这是设计出来的，不是漏了：

    求解侧的 `planned_depart` 恒为当日 **00:00**（运力闸按自然日重置），平台侧的
    `effective_start_time` 是「可发运时刻 + 整数天」；两边**只差时刻、不差日期**。
    后端转发结果时 `remote_solver._team_start` 逐单把「求解服务的日期 + 平台的口径」
    对齐成平台时刻，所以求解侧能决定的只有**日期**。

    此前这里直接比 `dispatch - available_time` 是否整日 ⇒ 09:00 就绪的单、引擎按
    「N 日就绪最早 N+1 自然日 00:00 发运」出 00:00，被算成「差 15 小时不是整日顺延」，
    **每一单都被判 H9 违反**（三档全线 0 单）。判据因此收束到日期：

    · 下界 = `Order.earliest_dispatch` 的日期（「N 日就绪最早 N+1 自然日发运」，
      且 16:00 后顺延到次日的单，下界自然跟着走）；
    · 顺延 = 相对平台可发运日的**整数天**（日期差天然是整数，不设上限时由 H3 截单收口）；
    · 上限 = `ctx.max_shift_days`（上层显式给数才校验）。

    引擎统一取 `earliest_dispatch`，天然满足下界；这个函数留给「引擎改发运日 /
    顺延扫描」的场合单独调用，不塞进逐候选判定（同一单所有候选共用同一个发运日）。
    """
    base = _platform_base(order)
    if base is None:
        return []
    floor = (order.earliest_dispatch or base).date()
    day = dispatch.date()
    shift = (day - base.date()).days
    bound = "无上限（由截单把关）" if ctx.max_shift_days is None else f"+{ctx.max_shift_days} 天"
    if day < floor:
        return [make_blocker(
            "H9", STAGE_FILTER, "available_time", f"{day:%Y-%m-%d}",
            f"发运日须 ≥ {floor:%Y-%m-%d}（就绪日次日；16:00 后顺延次日）",
            f"发运日 {day:%Y-%m-%d} 早于可发运日 {floor:%Y-%m-%d}"
            f"（就绪 {order.available_time:%Y-%m-%d %H:%M}）")]
    if ctx.max_shift_days is not None and shift > ctx.max_shift_days:
        return [make_blocker(
            "H9", STAGE_FILTER, "max_shift_days", f"顺延 {shift} 天",
            f"≤ {ctx.max_shift_days} 天（{bound}）",
            f"发运日 {day:%Y-%m-%d} 相对可发运日 {base:%Y-%m-%d} 顺延 {shift} 天，"
            f"超过上限 {ctx.max_shift_days} 天")]
    return []


# ---------------------------------------------------------------- 汇总成「一句话拒因」

def explain(order: Order, cands: list[RoutePlan], blocked: list,
            ctx: QualifyContext, dispatch: datetime | None,
            deadline: datetime | None, gap_hours: float | None = None) -> dict:
    """把「一堆候选被一堆规则拦掉」压成**一条主因 + 一条人话**。

    规则优先级用 `RULE_PRIORITY`（先具体后笼统），同优先级按拦掉的候选条数降序：
    说「3 条候选里 2 条禁运、1 条赶不上」时，主因必须是禁运 —— 那才是能处置的那条。
    """
    if not cands:
        field_key = "order_src_wh_name / order_dest_wh_name"
        return {
            "order_code": order.order_code,
            "reason_code": "NO_ROUTE",
            "rule": "H1",
            "rule_name": RULE_NAMES["H1"],
            "stage": STAGE_MATCH,
            "field": field_key,
            "value": f"{order.src_wh or '（空）'} → {order.dest_wh or '（空）'}",
            "threshold": "路由表里必须有一条同「起运仓 + 目的地」的线路",
            "detail": (f"起运仓「{order.src_wh or '（空）'}」→ 目的地「{order.dest_wh}」"
                       "在本计划可用路由池里一条线路都没有"
                       + ("（起运仓为空：没有起运物流点就没有可发运线路）"
                          if not order.src_wh else "")),
            "suggestion": ("补齐订单起运仓" if not order.src_wh
                           else "补一条该仓到该目的地的线路，或核对 RCD_DEST 列"),
            "count": 0,
        }

    # 每条候选取「第一条阻断项」当它的死因（阻断项本身已按具体度排序）
    causes = {}
    for route, blockers in blocked:
        if blockers:
            causes.setdefault(blockers[0]["rule"], []).append((route, blockers))

    if not causes:                       # 理论上不会发生（有候选且全通过就不该来这里）
        return {
            "order_code": order.order_code, "reason_code": "NO_FEASIBLE_ROUTE",
            "rule": "-", "rule_name": "-", "stage": STAGE_FILTER,
            "field": "-", "value": "-", "threshold": "-",
            "detail": "候选存在但未产生可行解（引擎内部未取用）",
            "suggestion": "重跑或联系管理员核查引擎", "count": 0,
        }

    rank = {rule: i for i, rule in enumerate(RULE_PRIORITY)}
    rule = min(causes, key=lambda r: (rank.get(r, len(rank)), -len(causes[r])))
    route, blockers = causes[rule][0]
    main = blockers[0]

    n_blocked = sum(len(v) for v in causes.values())
    detail = (f"{n_blocked}/{len(cands)} 条候选被拦，主因 {main['rule']} "
              f"{main['rule_name']}：{main['detail']}")
    if rule == "H3" and gap_hours is not None and gap_hours > 0:
        detail = (f"{len(cands)} 条候选全部赶不上截单：最快一条（{route.rcd}）仍需 "
                  f"{route.otd_days:g} 天，差 {gap_hours:g} 小时")
    others = {r: len(v) for r, v in causes.items() if r != rule}
    if others:
        detail += "；另有 " + "、".join(
            f"{RULE_NAMES.get(r, r)} {n} 条" for r, n in sorted(
                others.items(), key=lambda kv: rank.get(kv[0], len(rank))))

    suggestion = SUGGESTION_OF_RULE.get(rule, "核对线路与订单口径")
    if rule == "H3":
        suggestion = (f"差 {gap_hours:g} 小时赶不上：放宽到港时间 / 换更早航次 / "
                      "补一条更快的线路" if gap_hours and gap_hours > 0
                      else SUGGESTION_OF_RULE["H3"])

    return {
        "order_code": order.order_code,
        "reason_code": REASON_OF_RULE.get(rule, "NO_FEASIBLE_ROUTE"),
        "rule": rule,
        "rule_name": main["rule_name"],
        "stage": main["stage"],
        "field": main["field"],
        "value": main["value"],
        "threshold": main["threshold"],
        "detail": detail,
        "suggestion": suggestion,
        "count": n_blocked,
    }
