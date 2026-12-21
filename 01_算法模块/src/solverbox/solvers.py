"""求解器：A0 历史基线 / A1 可分离贪心（复刻 TPO exact-separable-route-choice）。

v1 口径（对齐线上）：无容量约束 → 各订单可分离 → 每单独立选
"赶得上船的最便宜可行 RCD" 即全局最优。
"""
from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from .eligibility import STAGE_FILTER, QualifyContext, check_candidate, check_dispatch, explain
from .types import Dataset, Order, RoutePlan, TplSegment


@dataclass
class Decision:
    order_code: str
    rcd: str
    rc: str
    trans_mode: str
    split: int
    kilo: float | None
    otd_days: float
    cost: float
    planned_src_out_time: datetime
    planned_dest_in_time: datetime
    deadline: datetime
    vessel_slack_hours: float          # deadline - arrival
    note: str = ""


@dataclass
class Unassigned:
    order_code: str
    vesselvoyage: str
    reason_code: str                   # NO_ROUTE / NO_FEASIBLE_ROUTE / MISSING_SCHEDULE
    reason_desc: str
    candidate_route_count: int
    feasible_candidate_count: int
    best_candidate_rcd: str
    best_candidate_cost: float | None
    best_candidate_otd: float | None
    min_vessel_slack_hours: float | None   # 可能为负
    suggestion: str
    # 第 11 批 G2 拒因溯源（2026-11-30）：CAP_LIMIT 的真实拒因元数据（带默认值，
    # 既有构造调用不受影响；其余 reason_code 恒为空串）。
    cap_kind: str = ""                 # city_cap / station_cap / none
    cap_city: str = ""                 # 城市闸=城市名；站台闸=站台名
    cap_mode: str = ""                 # 决策口径字母（R/W/S）
    cap_date: str = ""                 # 城市闸=发运日；站台闸=铁路发运日（YYYY-MM-DD）
    cap_limit: float | None = None     # 闸上限（台/天）
    cap_demand: float | None = None    # 该组该日需求（台）
    cap_slack: float | None = None     # 需求-上限（>0 真超）
    # ── 拒因溯源（2026-12-15 主人定「理由要写到环节+规则+字段+值」）──
    # 回答「算法的哪一个环节、输入订单的什么原因导致分不出来」：
    #   rule    H1..H10（非硬约束类为空串）
    #   stage   候选匹配 / 候选期过滤 / 运力扣减 / 求解后复算
    #   field   输入订单或路由上的字段名（如 smil_leaving_time / allowed_modes）
    #   value   该字段本次的实际值
    #   threshold 规则要求的阈值或口径
    #   trace_detail 一句话把上面四项串起来的完整说明
    # 全部带默认值：既有构造调用不受影响（与上面 G2 那组同一策略）。
    rule: str = ""
    stage: str = ""
    field: str = ""
    value: str = ""
    threshold: str = ""
    trace_detail: str = ""


@dataclass
class SolveResult:
    algorithm: str
    run_id: str
    solve_status: str                  # OPTIMAL / FEASIBLE / INFEASIBLE
    assigned: list[Decision] = field(default_factory=list)
    unassigned: list[Unassigned] = field(default_factory=list)
    total_cost: float = 0.0
    total_kilo: float = 0.0
    total_otd_days: float = 0.0
    solve_start: datetime = field(default_factory=datetime.now)
    solve_end: datetime | None = None
    message: str = ""
    # 约束满足状态（W2）：{support: guaranteed|approximate|unsupported, policy: fail|relax_with_flag,
    #                     status: SATISFIED|RELAXED|UNSUPPORTED, applied: [...], notes: [...]}
    constraint_report: dict = field(default_factory=dict)
    # 城市运力（运力约束简化版 2026-11-28；第 7 批键四段化）：
    #   city_caps_applied: 本次实际生效的 {"city|mode|date|dest": 台/天}
    #                      （date/dest 空=默认维；只列数据集里出现过的城市）
    #   city_day_usage: [{city, mode, date, units, cap}] 每 城市×方式×发运日 的实际发运量
    #                   （cap=该日生效的最紧闸——合计闸与 OD 闸取小；None=未配置，无限不拦）
    city_caps_applied: dict = field(default_factory=dict)
    city_day_usage: list = field(default_factory=list)
    # 候选资格判定的生效口径（2026-12-15）：三档都从 `eligibility` 取 feasible 集，
    # 这一份证明**本次真的**用上了 allowed_modes / 单台上限 / 禁运 / 指定路由 / 截单。
    # 没下发就如实记「全放开」，不许把「后端没传」记成「已生效」。
    eligibility_report: dict = field(default_factory=dict)

    @property
    def solve_time_sec(self) -> float:
        if self.solve_end is None:
            return 0.0
        return round((self.solve_end - self.solve_start).total_seconds(), 3)


# ⚠ 订单↔路线的匹配键（2026-12-14 收束）：**起运仓 + 目的地**（与 REQ-20261202-001 五版
# 一致）。此前比的是 `rp.src_city == order.src_city`，同一城市里十几个仓的线路会互通 ⇒
# 计划 8084 实测：已安排 12,201 单里 47% 走的是「同城别的仓」的线路，18.4% 的起运仓
# 在路由表里根本没有同名起点。业务口径是「货不会自己跑去别的仓库发运」，所以收束到仓级。
def _route_lane(rp: RoutePlan) -> tuple[str, str]:
    """路线的匹配键 = (起运仓, 目的地)。"""
    return (rp.src_wh, rp.dest)


def _order_lane(order: Order) -> tuple[str, str]:
    """订单的匹配键 = (起运仓, 目的地)。"""
    return (order.src_wh, order.dest_wh)


def _candidates(od_routes: dict, order: Order) -> list[RoutePlan]:
    """该单按「起运仓 + 目的地」匹配到的候选路线。

    **起运仓为空的订单判无候选**：没有起运物流点就没有可发运的线路。这是业务口径
    （计划 8084 有 1,827 单起运仓为空 ⇒ 一律 NO_ROUTE），不是数据异常，所以不能靠
    报错挡住，必须在这里兜。契约侧已把 `order_src_wh_name` 列为**必填键**
    （`contracts.SNAPSHOT_REQUIRED_FIELDS`）：键在、值为空是业务；**整键缺失**
    才是格式问题——否则全库订单会静默变成「无候选」。
    """
    if not order.src_wh:
        return []
    return od_routes.get(_order_lane(order), [])


def _route_eligible(rp: RoutePlan, order: Order) -> bool:
    """OD 匹配：RCD 起运仓 = 订单起运仓，RCD 目的地 = 订单目的物流点。"""
    return _route_lane(rp) == _order_lane(order)


def _arrival(dispatch: datetime, otd_days: float) -> datetime:
    return dispatch + timedelta(days=otd_days)


# ══════════════════════════════════════════════════════════════════
# 优化目标可选（2026-11-07 目标约束体系 §3.2）：objective=None 完全现行行为
#   {"primary": "min_total_cost"|"min_total_otd"|"min_weighted",
#    "weights": {"cost": 0.7, "otd": 0.3}}          # weights 仅 min_weighted 用
# 三种目标对求解器的映射：
#   候选排序键 / A2 流弧费用 / A3-A5 目标系数 —— 缺省成本，OTD 目标换 otd_days，
#   加权目标换 wc×cost/cost_scale + wo×otd_days（cost_scale=全部候选路由最大成本）
# ══════════════════════════════════════════════════════════════════

OBJECTIVE_LABELS = {
    "min_total_cost": "最小化总成本",
    "min_total_otd": "最小化总OTD",
    "min_weighted": "成本-OTD加权",
}
OBJ_INT_SCALE = 1000   # A2 流弧费用 / A5 CP-SAT 整数目标的分数缩放（保两位小数精度）


def objective_type_label(objective: dict | None) -> str:
    """run 汇总 objective_type 列的人读标签（缺省=成本最优，与建表默认一致）。"""
    o = objective or {}
    return OBJECTIVE_LABELS.get(o.get("primary") or "min_total_cost", "最小化总成本")


def _cost_scale_of(usable: dict[str, RoutePlan]) -> float:
    """加权目标的无量纲化基准：全部候选路由的最大成本（算一次，防除零）。"""
    return max((rp.cost for rp in usable.values()), default=0.0) or 1.0


def _weighted_score(rp: RoutePlan, objective: dict, cost_scale: float) -> float:
    w = objective.get("weights") or {}
    wc = float(w.get("cost", 0.7))
    wo = float(w.get("otd", 0.3))
    return wc * rp.cost / cost_scale + wo * rp.otd_days


def _route_key_fn(objective: dict | None, cost_scale: float):
    """候选排序键：缺省 (cost, otd, rcd)；OTD 最优 (otd, cost, rcd)；加权按分数。"""
    o = objective or {}
    primary = o.get("primary") or "min_total_cost"
    if primary == "min_total_otd":
        return lambda r: (r.otd_days, r.cost, r.rcd)
    if primary == "min_weighted":
        return lambda r: (_weighted_score(r, o, cost_scale), r.rcd)
    return lambda r: (r.cost, r.otd_days, r.rcd)


def _route_cost_fn(objective: dict | None, cost_scale: float):
    """弧费用/目标系数标量：缺省成本；OTD 最优取 otd_days；加权取分数。"""
    o = objective or {}
    primary = o.get("primary") or "min_total_cost"
    if primary == "min_total_otd":
        return lambda r: r.otd_days
    if primary == "min_weighted":
        return lambda r: _weighted_score(r, o, cost_scale)
    return lambda r: r.cost


# ══════════════════════════════════════════════════════════════════
# 约束原语（W2 2026-11-22）：4 类 + 支持矩阵 + 宽松策略
#   支持矩阵：MILP 家族（A3/A3CAP/A5/A5CAP）= guaranteed；A1/A4 = approximate（只做候选预过滤）；
#             A2/A2CAP = unsupported（最小费用流无 side-constraint 接口，传约束直接报错）
#   分母口径（主人定案）：mode_share / coverage_otd 的**分母 = 全部需求台数 total_qty 常量**，
#   不是「已安排量」——否则求解器可以靠甩单抬高占比，约束形同虚设。
# ══════════════════════════════════════════════════════════════════

CONSTRAINT_TYPES = ("mode_share", "coverage_otd", "forbid_modes", "must_open_close")
_MILP_ALGOS = {"A3_milp", "A3_milp_capacity", "A5_cpsat", "A5_cpsat_capacity"}


def constraint_support(algorithm: str) -> str:
    """约束支持级别：guaranteed / approximate / unsupported。"""
    if algorithm in _MILP_ALGOS:
        return "guaranteed"
    if algorithm in ("A1_separable_greedy", "A4_heuristic_capacity", "A4_heuristic"):
        return "approximate"
    return "unsupported"      # A2 最小费用流 / A0 历史基线


def normalize_constraints(spec) -> tuple[list[dict], str]:
    """把外部 spec 归一化成 (约束列表, 宽松策略)。
    容忍 {"constraints":{"hard":[…],"hard_violation_policy":"fail|relax_with_flag"}} / {"constraints":[…]} / […]。
    """
    policy = "fail"
    cons = spec
    if isinstance(spec, dict):
        c = spec.get("constraints", spec)
        if isinstance(c, dict):
            policy = str(c.get("hard_violation_policy") or spec.get("hard_violation_policy") or "fail")
            cons = c.get("hard") or []
        elif isinstance(c, list):
            cons = c
    if not isinstance(cons, list):
        cons = []
    out = [c for c in cons if isinstance(c, dict) and c.get("type") in CONSTRAINT_TYPES]
    policy = policy if policy in ("fail", "relax_with_flag") else "fail"
    return out, policy


def _route_touches(rp: RoutePlan, node: str) -> bool:
    return any(node in (s.src_wh, s.dest_wh) for s in rp.segments)


def prefilter_routes(usable: dict[str, RoutePlan], cons: list[dict]) -> tuple[dict[str, RoutePlan], list[str]]:
    """C6/C11 类约束的**候选预过滤**（所有算法共用，含 A1/A4）：
    forbid_modes（按路由口径 trans_mode）与 must_close（禁用经过该节点的路由）。
    返回 (过滤后路由表, 说明)。"""
    notes: list[str] = []
    banned_modes, banned_nodes = set(), set()
    for c in cons:
        if c["type"] == "forbid_modes":
            modes = c.get("modes") or ([c["mode"]] if c.get("mode") else [])
            if isinstance(modes, str):
                modes = [modes]
            banned_modes |= {str(m).upper() for m in modes if m}
        elif c["type"] == "must_open_close":
            banned_nodes |= set(c.get("must_close") or [])
    if not banned_modes and not banned_nodes:
        return usable, notes
    out = {}
    for rcd, rp in usable.items():
        if rp.trans_mode in banned_modes:
            continue
        if any(_route_touches(rp, n) for n in banned_nodes):
            continue
        out[rcd] = rp
    if banned_modes:
        notes.append(f"预过滤禁用方式 {sorted(banned_modes)}：路由 {len(usable)}→{len(out)}")
    if banned_nodes:
        notes.append(f"预过滤必关节点 {sorted(banned_nodes)}：路由 {len(out)}")
    return out, notes


def build_constraint_defs(x_pairs, total_qty: float, cons: list[dict]) -> list[dict]:
    """构造作用于模型变量的全局约束（仅 MILP 家族使用）。
    x_pairs: 可迭代的 (var, rp,[gid])；返回 [{id,type,op,rhs,terms,desc}]。
    mode_share / coverage_otd 的 rhs = value × total_qty（常量分母）。"""
    defs = []
    for i, c in enumerate(cons):
        t = c["type"]
        cid = str(c.get("id") or f"{t}_{i}")
        if t == "mode_share":
            mode = str(c.get("mode") or "").upper()
            value = float(c.get("value") or 0)
            op = "le" if str(c.get("op") or ">=").strip() in ("<=", "≤") else "ge"
            terms = [v for v, rp, *_ in x_pairs if rp.trans_mode == mode]
            defs.append({"id": cid, "type": t, "op": op, "rhs": value * total_qty,
                         "terms": terms, "desc": f"方式 {mode} 占比 {c.get('op', '>=')}{value:.0%}（分母=全部需求 {total_qty:,.0f} 台）"})
        elif t == "coverage_otd":
            hours = float(c.get("window_hours") or 48)
            value = float(c.get("value") or 0)
            op = "le" if str(c.get("op") or ">=").strip() in ("<=", "≤") else "ge"
            days = hours / 24.0
            terms = [v for v, rp, *_ in x_pairs if rp.otd_days <= days + 1e-9]
            defs.append({"id": cid, "type": t, "op": op, "rhs": value * total_qty,
                         "terms": terms, "desc": f"{hours:g} 小时达覆盖率 {c.get('op', '>=')}{value:.0%}（分母=全部需求）"})
        elif t == "must_open_close":
            for j, node in enumerate(c.get("must_open") or []):
                terms = [v for v, rp, *_ in x_pairs if _route_touches(rp, node)]
                defs.append({"id": f"{cid}_open{j}", "type": t, "op": "ge", "rhs": 1,
                             "terms": terms, "desc": f"必开节点「{node}」至少承接 1 台"})
    return defs


def _constraint_report(support: str, policy: str, status: str, applied: list[dict],
                       notes: list[str]) -> dict:
    return {"support": support, "policy": policy, "status": status,
            "applied": [{"id": a["id"], "type": a["type"], "desc": a["desc"]} for a in applied],
            "notes": notes}


def _cpsat_workers() -> int:
    """CP-SAT 的搜索 worker 数（2026-12-14 定位「optimal 档重跑结果不一样」）。

    or-tools 的既定行为：`num_search_workers > 1` 时**不保证可复现**（多 worker 并发搜
    不同子树，谁先撞到最优解就返回谁）。实测 plan 8084（24,547 单）连跑三次，已安排数与
    总成本都是 11,551 / 8,718,456.27，但**排上集合每次不同** —— 主人重跑同一档会看到
    排单变了，既没法对比也没法审计。

    `SOLVERBOX_CPSAT_WORKERS` 可覆盖（1 = 确定性，也是缺省）；想换速度就显式调大，
    但那时要接受「同输入不同输出」。
    """
    raw = (os.getenv("SOLVERBOX_CPSAT_WORKERS") or "").strip()
    if raw.isdigit() and int(raw) >= 1:
        return int(raw)
    return 1


def solve_a1_greedy(ds: Dataset, run_id: str, deadline_mode: str = "sailing_time",
                    objective: dict | None = None, constraints=None,
                    capacity: bool = False,
                    city_caps: dict | None = None,
                    capacity_carryover: bool = False,
                    allowed_modes=None, max_cost_per_order=None,
                    blocks=None, pins=None,
                    enforce_deadline: bool = True) -> SolveResult:
    """A1：每单独立选"能在离港日末前到达的最便宜 RCD"。

    · `capacity=False`（默认，纯可分离）→ 无容量维，逐单取最优 = **精确最优**。
    · `capacity=True`（2026-12-14 修 H6 起，`fast` 档默认开）→ 逐单贪心 + **产能闸在线扣减**：
      候选按目标序逐个试，第一个「时效可行、且它要占的三类池（城市 / 出发站台 / 到达站台）
      当日都还余量」的才拿下；时效可行但全部排不进去 → 判 `CAP_LIMIT`。

    ⚠ 为什么必须补这道闸：`fast` 档此前完全没有产能机制，会把**全部**订单排上，
    而 `audit.H6`（产能日额度，运能是硬约束、PIN 也不越）照实复算——
    计划 8101 / run 5619 实测 8,760 单全排上、**H6 报 17,754 处**，方案根本不可确认。
    取键一律走 `_capacity_terms`（与 A3/A5 同一套、按消耗段、带缺省额度兜底），
    绝不另写一套口径，否则求解与复算又会分叉。

    ⚠ 两点如实说明（不隐藏近似）：
      ① 扣减按 `ds.orders` 输入顺序，靠前的单先占池 ⇒ 结果**可行但非最优**，
         这正是「快速档」的定位；要最优请用标准/最优档。
      ② 本轮只接 H6 覆盖的三类池；线表闸（`_line_caps_of`）未接（它不在 H6 的
         `ENFORCED_KINDS` 里，本期线表实测 4 行全隔离）。
    """
    res = SolveResult(algorithm="A1_separable_greedy", run_id=run_id,
                      solve_status="OPTIMAL",
                      solve_start=datetime.now())
    usable = {rcd: rp for rcd, rp in ds.routes.items() if rcd not in ds.quarantined}
    cons, policy = normalize_constraints(constraints)
    qctx = _qualify_ctx(allowed_modes, max_cost_per_order, blocks, pins, enforce_deadline)
    res.eligibility_report = qctx.as_report()
    pre_notes: list[str] = []
    if cons:
        usable, pre_notes = prefilter_routes(usable, cons)
        global_types = [c["type"] for c in cons if c["type"] in ("mode_share", "coverage_otd")]
        res.constraint_report = _constraint_report(
            "approximate", policy, "APPROXIMATE",
            [{"id": c.get("id") or c["type"], "type": c["type"], "desc": "仅候选预过滤"} for c in cons],
            pre_notes + ([f"A1 逐单贪心无法保证全局约束：{global_types}"] if global_types else []))
    # OD → 候选路由（按目标排序：缺省成本升序，平手按 OTD 再按 rcd）
    cost_scale = _cost_scale_of(usable)
    key_fn = _route_key_fn(objective, cost_scale)
    od_routes: dict[tuple[str, str], list[RoutePlan]] = {}
    for rp in usable.values():
        od_routes.setdefault(_route_lane(rp), []).append(rp)
    for lst in od_routes.values():
        lst.sort(key=key_fn)

    # 产能闸（2026-12-14 修 H6）：与 A3/A5 完全同源的三类池 + 缺省额度。
    cap_by_station = _station_daily_capacity(ds) if capacity else {}
    in_caps = _station_arrival_daily_capacity(ds) if capacity else {}
    _dflt = (getattr(ds, "capacity_defaults", None) or {}) if capacity else {}
    used: dict[tuple, int] = {}          # (kind, key) -> 已占台数（逐单在线扣减）

    def _gate_of(o, rp, dispatch):
        """该候选要占的池 + 缺省额度兜底（`_capacity_terms` 单点口径）。"""
        return _capacity_terms(rp, dispatch, o.dest_wh, city_caps,
                               cap_by_station, in_caps, defaults=_dflt)

    # 城市日额度结转（③ 2026-12-16 主人定，默认关）：窗口首日取订单最早发运时刻。
    # ⚠ 2026-12-21 修：原先 `day0 = min(... for o in ds.orders ...)` 写在逐单循环里，
    #   每单都把全量订单扫一遍 → O(N²)（98,330 单 ≈ 97 亿次迭代），开 capacity=True
    #   后 8 分钟算不完（fast 档默认开容量闸，等于快速档不可用）。提到循环外只算一次。
    carry_day0 = ""
    if capacity and capacity_carryover:
        carry_day0 = min((o.earliest_dispatch.strftime("%Y-%m-%d")
                          for o in ds.orders if o.earliest_dispatch), default="")

    for o in ds.orders:
        cands = _candidates(od_routes, o)
        if not cands:
            # NO_ROUTE：先由资格判定给出精确措辞（含「起运仓为空」这类业务原因），
            # 再补上候选/可行计数与代价字段。
            info = explain(o, [], [], qctx, None, None)
            u = _trace_unassigned(Unassigned(
                o.order_code, o.vesselvoyage, info["reason_code"],
                info["detail"], 0, 0, "", None, None, None, info["suggestion"]), info)
            res.unassigned.append(u)
            continue
        dispatch = o.earliest_dispatch
        deadline = deadline_of(o, deadline_mode)
        if dispatch is None or deadline is None:
            res.unassigned.append(_missing_schedule_of(o, cands))
            continue
        # ── 候选期过滤（H1/H2/H3/H4/H5/H7 同一份口径，三档共用）──
        # 2026-12-15 前这里只有 `arr <= deadline`：H4（允许方式）/H5（单台上限）/
        # H7（指定路由）在求解侧根本没有通道，排出来的方案事后按 audit 复算会全红。
        feasible, blocked = [], []
        for rp in cands:
            b = check_candidate(o, rp, qctx, dispatch, deadline)
            if b:
                blocked.append((rp, b))
            else:
                feasible.append((rp, _arrival(dispatch, rp.otd_days)))
        # 发运时刻本身也要过 H9（整日顺延下界/上界）；不通过则整组不参与分理。
        if feasible:
            dblock = check_dispatch(o, dispatch, qctx)
            if dblock:
                blocked.extend((rp, dblock) for rp, _ in feasible)
                feasible = []
        # 产能闸在线扣减：按目标序逐个试，第一个「三类池当日都还有余量」的才拿下。
        # capacity=False 时退化为 feasible[0]（原行为逐字不变）。
        picked = None
        if feasible:
            if not capacity:
                picked = (feasible[0][0], feasible[0][1], ())
            else:
                # 城市日额度结转（③ 2026-12-16 主人定，默认关）：当日可用 = 额度 + 昨日末余量，
                # 余量 = max(0, 上日余量 + 上日额度 - 上日用量) 逐日递推（贪心在线判定用
                # 「已扣减台账」重放；窗口首日 `carry_day0` 已在循环外算好）。
                def _carry(city: str, mode: str, day: str) -> float:
                    if not capacity_carryover or not carry_day0 or day <= carry_day0:
                        return 0.0
                    from datetime import date as _date, timedelta as _td
                    carry, cur = 0.0, _date.fromisoformat(carry_day0)
                    end = _date.fromisoformat(day)
                    while cur < end:
                        d_iso = cur.isoformat()
                        cap_y = _city_cap_of(city_caps, city, mode, d_iso, "",
                                             default=_dflt.get("city_road"))
                        carry = max(0.0, carry + float(cap_y or 0.0)
                                    - used.get(("city", (city, mode, d_iso)), 0.0))
                        cur += _td(days=1)
                    return carry

                for rp, arr in feasible:
                    terms = _gate_of(o, rp, dispatch)
                    if all(used.get((kind, key), 0) + 1
                           <= cap + (_carry(key[0], key[1], key[2])
                                     if kind == "city" else 0.0) + 1e-9
                           for kind, key, cap in terms):
                        picked = (rp, arr, terms)
                        break
        # ── 订单自动顺延（2026-12-17 主人定「订单自动顺延是内置行为」，前台开关已撤）──
        # 当天三类池都装不下时**逐日往后试**：到截单为止（越顺越晚，某天撞 H3 截单即
        # 放弃——再往后只会更晚；截单为「不设截止」时按 400 天兜底，防循环挂在恒 0
        # 额度的池上）。顺延候选**完整重过资格判定**（禁运按运输期判，挪一天可能挪出
        # 窗口）；运力日桶按新发运日重查（自然日重置，昨天满不代表今天满），结转余量
        # 同样按新日链重算。能顺延成功的单不再判 CAP_LIMIT。
        picked_day = None
        if picked is None and feasible and capacity and deadline is not None:
            horizon = (deadline - dispatch).days if deadline < _NO_DEADLINE else _POSTPONE_SAFETY_DAYS
            horizon = max(0, min(horizon, _POSTPONE_SAFETY_DAYS))
            for ahead in range(1, horizon + 1):
                shifted = dispatch + timedelta(days=ahead)
                hit_deadline = False
                for rp, _arr in feasible:
                    blocked = check_candidate(o, rp, qctx, shifted, deadline)
                    if blocked:
                        if any(b["rule"] == "H3" for b in blocked):
                            hit_deadline = True     # 这天已超截单，再往后只会更晚
                            break
                        continue
                    terms = _gate_of(o, rp, shifted)
                    if all(used.get((kind, key), 0) + 1
                           <= cap + (_carry(key[0], key[1], key[2])
                                     if kind == "city" else 0.0) + 1e-9
                           for kind, key, cap in terms):
                        picked = (rp, _arrival(shifted, rp.otd_days), terms)
                        picked_day = shifted
                        break
                if picked is not None or hit_deadline:
                    break
        if picked is not None:
            rp, arr, terms = picked
            use_dispatch = picked_day or dispatch
            for kind, key, _cap in terms:
                used[(kind, key)] = used.get((kind, key), 0) + 1
            res.assigned.append(Decision(
                order_code=o.order_code, rcd=rp.rcd, rc=rp.rc,
                trans_mode=rp.trans_mode, split=len(rp.segments),
                kilo=rp.kilo, otd_days=rp.otd_days, cost=rp.cost,
                planned_src_out_time=use_dispatch, planned_dest_in_time=arr,
                deadline=deadline_of(o, deadline_mode),
                vessel_slack_hours=_slack_hours(o, arr),
                note=("成本最优可行方案" if picked_day is None
                      else f"当日运力已满，自动顺延至 {picked_day:%m-%d} 发运")
                     if objective is None
                     else (f"{objective_type_label(objective)}可行方案"
                           if picked_day is None
                           else f"{objective_type_label(objective)}可行方案"
                                f"（当日运力已满，自动顺延至 {picked_day:%m-%d} 发运）")))
        elif feasible:
            # 时效赶得上，但三类产能池当日报满 —— 与主求解同口径判 CAP_LIMIT，
            # 不许冒充「无路由」或「赶不上」。
            # ⚠ 拒因必须落到**真正满的那个池**：`_cap_gate_of` 比的是「整组当日需求 vs 额度」，
            # 快速档逐单（1 台/组）拿它永远判不出命中，只会退回 `none` 那句
            # 「未命中容量上限」，等于把运力不足说成别的。这里直接记阻塞池。
            rp, arr = feasible[0]
            gate = {"cap_kind": "none", "cap_city": "", "cap_mode": rp.trans_mode,
                    "cap_date": dispatch.strftime("%Y-%m-%d"),
                    "cap_limit": None, "cap_demand": 1.0, "cap_slack": None}
            worst = None
            for kind, key, cap in _gate_of(o, rp, dispatch):
                over = used.get((kind, key), 0) + 1 - cap
                if over > 0 and (worst is None or over > worst[0]):
                    worst = (over, kind, key, float(cap))
            if worst is not None:
                over, kind, key, cap = worst
                gate = {"cap_kind": "city_cap" if kind == "city" else "station_cap",
                        "cap_city": key[0],
                        "cap_mode": key[1] if kind == "city" else rp.trans_mode,
                        "cap_date": key[2] if kind == "city" else key[1],
                        "cap_limit": cap,
                        "cap_demand": float(used.get((kind, key), 0) + 1),
                        "cap_slack": float(over)}
            u = Unassigned(
                o.order_code, o.vesselvoyage, "CAP_LIMIT",
                "",   # 文案按真实拒因拼（`_cap_desc_of`），none 不冒充运力不足
                len(cands), len(feasible), rp.rcd, rp.cost, rp.otd_days,
                _slack_hours(o, arr),
                "改走有余量的线路 / 前移或后移发运日 / 增开铁路班列", **gate)
            u.reason_desc = _cap_desc_of(u)
            # H6 拒因溯源：把「哪个池、哪一天、额度多少、需求多少」写成环节+字段+值
            u = _apply_cap_trace(u)
            res.unassigned.append(u)
        else:
            # 全部候选被资格判定拦掉：主因 + 环节 + 字段 + 值 + 人话，一处生成。
            fastest = min(cands, key=lambda r: (r.otd_days, r.cost))
            arr = _arrival(dispatch, fastest.otd_days)
            gap = round((arr - deadline).total_seconds() / 3600, 2)
            info = explain(o, cands, blocked, qctx, dispatch, deadline, gap_hours=gap)
            u = _trace_unassigned(Unassigned(
                o.order_code, o.vesselvoyage, info["reason_code"],
                info["detail"], len(cands), 0, fastest.rcd, fastest.cost,
                fastest.otd_days, -gap, info["suggestion"]), info)
            res.unassigned.append(u)
    if capacity:
        # 生效运力清单 + 城市×方式×发运日实际用量（与 A3/A5 同源，报表/H10 留痕用）
        _apply_city_caps(res, ds, city_caps,
                         [(d.order_code, usable[d.rcd])
                          for d in res.assigned if d.rcd in usable])
    res.solve_end = datetime.now()
    res.total_cost = round(sum(d.cost for d in res.assigned), 2)
    res.total_kilo = round(sum(d.kilo or 0 for d in res.assigned), 1)
    res.total_otd_days = round(sum(d.otd_days for d in res.assigned), 1)
    served = len(res.assigned)
    unserved = len(res.unassigned)
    if unserved == 0:
        res.solve_status = "OPTIMAL"
    elif served > 0:
        # 有剔除子集 → 与线上口径一致报 FEASIBLE（全量最优见 message）
        res.solve_status = "FEASIBLE"
        res.message = ("部分订单无可行方案（partial_policy=solver-diagnosed-subset）；"
                       + ("已安排子集内为「贪心 + 产能闸」可行解（**非最优**，要最优请用标准/最优档）"
                          if capacity else "已安排子集内为精确最优（可分离）"))
    else:
        res.solve_status = "INFEASIBLE"
    return res


def solve_a0_history(ds: Dataset, run_id: str) -> SolveResult:
    """A0：不解题。订单「成本」列即历史实际方案的总成本，作为对比底线。"""
    res = SolveResult(algorithm="A0_history", run_id=run_id,
                      solve_status="OPTIMAL",
                      solve_start=datetime.now(), solve_end=datetime.now())
    res.total_cost = round(sum(o.cost or 0 for o in ds.orders), 2)
    res.message = ("历史实际方案（订单成本列合计），无 RCD 级决策明细；"
                   f"REAL_MODE 分布 W={sum(1 for o in ds.orders if o.real_mode=='W')} / "
                   f"R={sum(1 for o in ds.orders if o.real_mode=='R')}")
    return res


# ══════════════════════════════════════════════════════════════════
# A3：MILP（PuLP + HiGHS）
#   - v1 无容量：与 A1 同解，但由求解器证明全局最优
#   - v2 开容量：站台发运能力（列×290台/日）作为耦合约束，观察 A1 装不下时
#     MILP 如何在"换路由/换日期装不下就剔除"之间做全局取舍
# ══════════════════════════════════════════════════════════════════

TRAINS_TO_VEHICLES = 290   # 站台运能备注：1 列 = 290 台小车
UNASSIGNED_PENALTY = 10_000_000
RAIL_TRAIN_UNITS = 290   # 1 列 = 290 台（与站台运能同口径；7.4 整列上界用）

# ── 集港规则 v2（启发式口径，待业务确认船型清单） ──────────────────
# 规则来源：站台运能表备注「OTD: 滚装码头 T-2 澳新船 T-3 集装箱 T-7」
# 启发式：航次名含集装箱班轮品牌词 → T-7；其余（滚装/汽车船）→ T-2
CONTAINER_BRANDS = ("OOCL", "MSC", "COSCO", "CSCL", "APL", "CMA", "MAERSK",
                    "EVERGREEN", "HAPAG", "HMM", "YANG MING", "ZIM", "ONE V")


def carrier_cutoff_days(vesselvoyage: str) -> int:
    v = (vesselvoyage or "").upper()
    return 7 if any(b in v for b in CONTAINER_BRANDS) else 2


# 船期开关（2026-11-29 插单之二）deadline_mode="none" 的截止哨兵：无穷远=可行性全放行，
# REAL_DEADLINE_MISSED 不产生；展示/松弛参考口径仍用真实船期（见 _slack_hours）。
_NO_DEADLINE = datetime(9999, 12, 31, 23, 59, 59)
# 订单自动顺延（2026-12-17 内置行为）的兜底扫描上限（天）：截单会自然收口，这个上限
# 只防「船期开关关闭（无截止）+ 某资源额度恒为 0」把逐日试探挂死——与旧算法层的
# `_SAFETY_SCAN_DAYS` 同款兜底。
_POSTPONE_SAFETY_DAYS = 400


def deadline_of(order: Order, mode: str = "sailing_time"):
    """交付截止。**2026-12-16 主人定：默认 `sailing_time` = 开船时刻**——晚于开船就是
    赶不上船、不可行（与惩罚标注 `omniroute_algo.cost` 的口径完全一致；此前按
    「离港日末」判可行，「当天到但晚于开船」的 322 单被当可行安排，实际装不上船，
    主人拍板不再为安排率保留旧口径）。
    `sailing_eod`（离港日末）保留给历史快照重放，不再作默认；v2=集港截止；
    "none"=船期开关关闭，不施加截止（含缺离港时间的单——没有船期可赶，不因它剔除）。"""
    if mode == "none":
        return _NO_DEADLINE
    if order.smil_leaving_time is None:
        return None
    sailing = order.smil_leaving_time
    if mode == "carrier_cutoff":
        cutoff = sailing - timedelta(days=carrier_cutoff_days(order.vesselvoyage))
        return cutoff.replace(hour=23, minute=59, second=59, microsecond=0)
    if mode == "sailing_eod":
        return sailing.replace(hour=23, minute=59, second=59, microsecond=0)
    return sailing                                   # sailing_time（默认）：开船时刻


def _slack_hours(order: Order, arrive):
    """到港相对**开船时刻**的松弛（小时，供参考）。船期开关关闭时可行性不看船期，
    但这一栏仍按真实船期算——告诉用户这单离赶不上船还有多少余量。"""
    dl = deadline_of(order, "sailing_time")
    if dl is None or arrive is None:
        return None
    return round((dl - arrive).total_seconds() / 3600, 2)


def _first_rail_leg(rp: RoutePlan):
    """路由主干第一段铁路（trans_mode=W=铁路段）；公路直发路由返回 None。"""
    for i, s in enumerate(rp.segments):
        if s.trans_mode == "W":
            return i, s
    return None, None


def _rail_depart_day(rp: RoutePlan, dispatch: datetime) -> datetime:
    """铁路主干实际发运日 = 计划发运日 + 主干前端段的累计 OTD。"""
    idx, _ = _first_rail_leg(rp)
    if idx is None:
        return dispatch
    offset = sum(s.otd_days for s in rp.segments[:idx])
    return dispatch + timedelta(days=offset)


def _seg_pools(rp: RoutePlan, dispatch: datetime) -> list[tuple[TplSegment, datetime, datetime]]:
    """逐段资源占用（与硬约束检查 `omniroute.audit._demand` 同口径）：
    段出发日 = 计划发运日 + Σ前序段 OTD；段到达日 = 段出发日 + 本段 OTD。

    ⚠ 产能池的键必须取「消耗该资源的那一段」，**不能取路由整体属性**：
      · 公铁联运（路由口径 `W`）的首段是公路拖车——吃掉的是出发城市的公路额度；
        末段公路出的是到达城市的公路额度。
      · 运到站后还接着公路派送的路由，`rp.dest` 是**最终收货仓**而不是到达站台。
    2026-12-14 实测（计划 8084 标准档）：按路由整体方式取键 ⇒ 郑州 2026-11-08
    公路出发 2,630 台 / 额度 600（其中纯公路路由恰好 600、公铁联运首段 2,030 全裸过闸）。
    """
    rows: list[tuple[TplSegment, datetime, datetime]] = []
    cursor = dispatch
    for seg in rp.segments:
        # 与 remote_solver._segment_plan 完全同法（逐段累加 datetime，不是先求和再取整），
        # 否则小数 OTD（1.5 天）会让「段出发日」与硬约束检查差一天。
        arrive = cursor + timedelta(days=seg.otd_days)
        rows.append((seg, cursor, arrive))
        cursor = arrive
    return rows


def _station_daily_capacity(ds: Dataset) -> dict[str, float]:
    """出发侧站台日能力：capacity_units（台/天直填，点表接入 2026-12-04）优先；
    无直填时按列数 × 290 台（口径不变）。同名多行=多档位（芦潮港 1班+1.5班），累加。"""
    cap: dict[str, float] = {}
    for c in ds.station_capacity:
        if c.get("side") != "departure" or not c.get("station_name"):
            continue
        units = c.get("capacity_units")
        if units is None:
            trains = c.get("capacity_trains")
            units = (trains * TRAINS_TO_VEHICLES) if trains is not None else None
        if units:
            cap[c["station_name"]] = cap.get(c["station_name"], 0.0) + float(units)
    st_default = (getattr(ds, "capacity_defaults", None) or {}).get("station_out")
    if st_default:                     # 缺省额度：没配行的站台按通配行兜底（与检查侧同值）
        cap["*"] = float(st_default)
    return cap


def _station_arrival_daily_capacity(ds: Dataset) -> dict[str, float]:
    """到达侧站台日能力（收车闸原语，2026-12-05 主人要求点/线表全部参与计算）：
    side=arrival 行，直填值优先、班数×每班台数兜底，同名多档累加。口径=路由终点站收车
    （dest_wh 匹配站台名，_station_cap 后缀匹配兜底）；到达日=发运日+整条路由 OTD。"""
    cap: dict[str, float] = {}
    for c in ds.station_capacity:
        if c.get("side") != "arrival" or not c.get("station_name"):
            continue
        units = c.get("capacity_units")
        if units is None:
            trains = c.get("capacity_trains")
            units = (trains * TRAINS_TO_VEHICLES) if trains is not None else None
        if units:
            cap[c["station_name"]] = cap.get(c["station_name"], 0.0) + float(units)
    st_default = (getattr(ds, "capacity_defaults", None) or {}).get("station_in")
    if st_default:                     # 缺省额度（到达侧）：与检查侧 defaults 同值
        cap["*"] = float(st_default)
    return cap


def _line_caps_of(ds: Dataset) -> tuple[dict, dict]:
    """线路闸能力（线表原语，2026-12-05）：线表定位行分两级——
    seg_caps {(tpl, date): 台/天}（tpl 非空=按段约束）、route_caps {(rcd, date): 台/天}
    （tpl 空但 rcd 有=整条路由日承载）。date 空=每日通用上限。
    同键多档行累加（规范⑧）。mode 仅作展示；rc-only 行在分类层已进 located，这里
    无法定位唯一对象，跳过并留给报告（不猜）。"""
    seg: dict[tuple[str, str], float] = {}
    route: dict[tuple[str, str], float] = {}
    for it in getattr(ds, "line_capacity", None) or []:
        units = float(it.get("units") or 0)
        if units <= 0:
            continue
        tpl = str(it.get("tpl") or "").strip()
        rcd = str(it.get("rcd") or "").strip()
        date = str(it.get("date") or "").strip()
        if tpl:
            seg[(tpl, date)] = seg.get((tpl, date), 0.0) + units
        elif rcd:
            route[(rcd, date)] = route.get((rcd, date), 0.0) + units
    return seg, route


def _line_cap_at(caps: dict, key: str, day: str) -> float | None:
    """查线路能力：先 (key, 具体日)，再 (key, '')=每日通用上限；都没有=None 不拦。"""
    v = caps.get((key, day))
    if v is not None:
        return v
    return caps.get((key, ""))


def _station_cap(cap_map: dict[str, float], station: str, default: float | None = None) -> float | None:
    """查站台能力：先精确匹配，再后缀匹配（路由段叫「郑州圃田站」，运能表叫「圃田站」）,
    最后 `"*"` 通配行（缺省额度 `_station_daily_capacity` 注入）；都没有→ default（None=不拦）。"""
    if station in cap_map:
        return cap_map[station]
    for name, c in cap_map.items():
        if name != "*" and station.endswith(name):
            return c
    if "*" in cap_map:
        return cap_map["*"]
    return default


def _cap_gate_of(o, rp, dispatch_day, city_caps, ds, group_qty=None) -> dict:
    """G2 拒因溯源（第 11 批 2026-11-30）：CAP_LIMIT 单的真实拒因判定——只读纯函数，
    与求解同一套闸口径（_city_cap_of / _station_daily_capacity+_station_cap），不改任何求解结果。
    判定顺序：
      ① 城市运力闸：`_capacity_terms` 的城市项（按消耗段取键，OD 闸仍路由级）取最紧，
        **命中=闸配置存在且组需求超限**（闸存在但需求没顶满 → 不算命中，继续往下判）；
      ② 站台闸：非公路段的出发站台 `_station_cap`（后缀匹配），命中=有上限且组需求超限；
      ③ 都没命中 → cap_kind='none'：时效可行但未被任何容量闸拦住（全局优化取舍/启发式剔除），
        文案不许再冒充"运力不足"。
    cap_demand 口径=该组该日需求（group_qty，组=OD×就绪日×截止日——与任务书示例「需求 441，超 41」一致）。
    A4 启发式剔除分支有确定站台键、不走本函数（直接构造 station_cap 字段）。"""
    day = dispatch_day.strftime("%Y-%m-%d") if dispatch_day else ""
    mode = rp.trans_mode
    demand = float(group_qty) if group_qty is not None else None
    # 城市闸取键按消耗段（与引擎约束同源）：联运的首/末公路段也算该城市的公路额度
    cands: list[tuple[tuple, float]] = [
        (key, cap) for kind, key, cap in
        _capacity_terms(rp, dispatch_day, o.dest_wh, city_caps, {}, {}) if kind == "city"]
    cc_od = _city_cap_of(city_caps, o.src_city, mode, day, o.dest_wh)
    if cc_od is not None:
        cands.append(((o.src_city, mode, day, o.dest_wh), float(cc_od)))
    if cands:
        ckey, cc = min(cands, key=lambda kc: kc[1])
        if demand is not None and demand > cc:
            return {"cap_kind": "city_cap", "cap_city": ckey[0], "cap_mode": ckey[1],
                    "cap_date": ckey[2], "cap_limit": cc,
                    "cap_demand": demand, "cap_slack": round(demand - cc, 2)}
    if ds is not None:
        out_caps = _station_daily_capacity(ds)
        for kind, key, cap in _capacity_terms(rp, dispatch_day, o.dest_wh, None, out_caps, {}):
            if kind != "station_out":
                continue
            if demand is not None and demand > cap:
                return {"cap_kind": "station_cap", "cap_city": key[0], "cap_mode": mode,
                        "cap_date": key[1], "cap_limit": cap,
                        "cap_demand": demand, "cap_slack": round(demand - cap, 2)}
            break
    return {"cap_kind": "none", "cap_city": "", "cap_mode": mode, "cap_date": day,
            "cap_limit": None, "cap_demand": demand, "cap_slack": None}


def _cap_desc_of(u) -> str:
    """CAP_LIMIT 的 reason_desc 人话（含闸详情；none 不冒充运力不足）。"""
    kind = getattr(u, "cap_kind", "")
    if kind == "city_cap":
        return (f"时效可行但运力不足（城市 {u.cap_city} "
                f"{ {'R':'公路','W':'铁路','S':'水路'}.get(u.cap_mode, u.cap_mode) } "
                f"{int(u.cap_limit)} 台/天 · {u.cap_date} 该组需求 {int(u.cap_demand)}，超 {int(u.cap_slack)}）")
    if kind == "station_cap":
        return (f"时效可行但运力不足（站台 {u.cap_city} 上限 {int(u.cap_limit)} 台/天"
                f" · {u.cap_date} 该组需求 {int(u.cap_demand)}，超 {int(u.cap_slack)}）")
    return "时效可行但未安排（未命中容量上限）"


_MODE_NAMES = {"R": "公路", "W": "铁路", "S": "水路"}


def _cap_field_label(u) -> str:
    """CAP_LIMIT 的 `field`：说清是**哪条源字段 / 哪个闸**把这一单挡在了门外。

    ⚠ 城市闸是**按 城市 × 运输方式 × 发运日**分别计的（`city_caps_applied` 的键就是
    `城市|方式|日期|目的仓`），铁路行走的也是城市闸。因此不能给 `city_cap` 一律写
    「城市**公路**日额度」——2026-12-15 全量快速档实测 1,661 条 CAP_LIMIT 里绝大多数是
    **铁路**行，那个写法等于把铁路标成公路，正好踩在「未安排理由要更清晰」上。
    抽成一处、三档共用，免得下次又只改一处。
    """
    kind = getattr(u, "cap_kind", "") or ""
    if kind == "city_cap":
        return f"city_capacity（城市{_MODE_NAMES.get(getattr(u, 'cap_mode', '') or '', '')}日额度）"
    if kind == "station_cap":
        return "station_capacity（站台日额度）"
    return "capacity"


def _apply_cap_trace(u):
    """CAP_LIMIT 的溯源五件套（环节 / 规则 / 字段 / 取值 / 要求 / 说明）——一处生成、三档共用。

    分两种情形，**不许混着说**：

    · `cap_kind` 命中（`city_cap` / `station_cap`）：确实是某条日额度被顶满 ⇒ 写
      `环节=运力扣减`、`规则=H6`，并带上「哪个池、哪一天、额度多少、需求多少」。
    · `cap_kind == "none"`（`_cap_gate_of` ③）：时效可行、候选也**可行**，但逐单复算
      **没顶到任何日额度上限** —— 这时绝不能还写 H6 / 运力扣减，那等于把「本档全局优化
      没选中这一单」冒充成「被某条硬约束掐断」，页面上会出现「环节=运力扣减 / 闸=none /
      未命中容量上限」这种自相矛盾的句子。2026-12-15 标准一全量实测 **1,588 条全是这种**
      （快速档 1,661 条则 100% 可归属到具体池/日），所以这条分支必须如实说清。
      ⚠ 它**不等于**「算法没问题」：`闸=none` 说明归因口径拿不到证据，要不要顺着
      「累计占用 vs 组需求」继续挖（两档运力闸口径不一致），是另一件事。
    """
    kind = getattr(u, "cap_kind", "") or ""
    demand = getattr(u, "cap_demand", None)
    if kind and kind != "none":
        u.rule, u.stage = "H6", "运力扣减"
        u.field = _cap_field_label(u)
        u.value = f"{demand:g} 台" if demand is not None else "-"
        u.threshold = (f"{u.cap_limit:g} 台/天" if u.cap_limit is not None else "-")
        u.trace_detail = _cap_desc_of(u) + (
            f"｜环节=运力扣减 · 闸={kind}"
            + (f" · 池={u.cap_city} · 日={u.cap_date}" if u.cap_city else ""))
        return u
    u.rule, u.stage = "", "求解取舍"
    u.field = "selected_rcd（未被本档优化目标选中）"
    u.value = f"{demand:g} 台" if demand is not None else "-"
    u.threshold = "—（逐单复算未顶到任何日额度上限）"
    u.trace_detail = ("时效可行、候选可行，但本档全局优化没有选中本单；逐单复算也未顶到任何"
                      "城市 / 站台日额度上限（闸=none）；属求解取舍，不是某条硬约束把线掐断")
    return u


def _trace_unassigned(u, info: dict) -> object:
    """把 `eligibility.explain` 的结论写进未安排记录（环节+规则+字段+值+人话）。

    一处写入、三档共用：`reason_desc` 换成带溯源的完整说明，`suggestion` 换成按规则给的
    处置建议，六项溯源字段原样落进 Unassigned ——序列化层再把它们带到 Team 侧决策里。
    """
    u.rule = info.get("rule") or ""
    u.stage = info.get("stage") or STAGE_FILTER
    u.field = info.get("field") or ""
    u.value = info.get("value") or ""
    u.threshold = info.get("threshold") or ""
    u.trace_detail = info.get("detail") or ""
    if info.get("detail"):
        u.reason_desc = info["detail"]
    if info.get("suggestion"):
        u.suggestion = info["suggestion"]
    return u


def _missing_schedule_of(o, cands) -> object:
    """缺时间基准（H3 判不出来）：把「缺的是哪个字段」写进溯源，而不是笼统一句。"""
    missing = [label for label, value in
               (("AVIABLED_TIME（就绪时间）", o.available_time),
                ("SMIL_LEAVING_TIME（离港时间）", o.smil_leaving_time)) if value is None]
    keys = [name for name, value in
            (("available_time", o.available_time),
             ("smil_leaving_time", o.smil_leaving_time)) if value is None]
    head = cands[0] if cands else None
    return _trace_unassigned(Unassigned(
        o.order_code, o.vesselvoyage, "MISSING_SCHEDULE",
        f"订单缺 {'、'.join(missing)}，算不出发运时刻与截单时刻，整单不参与分理",
        len(cands), 0, head.rcd if head else "", head.cost if head else None,
        head.otd_days if head else None, None,
        "补齐订单的 AVIABLED_TIME / SMIL_LEAVING_TIME"), {
        "rule": "H3", "stage": STAGE_FILTER,
        "field": " / ".join(keys),
        "value": "、".join(missing) + " = 空",
        "threshold": "两列都必须有值（H3 截单才判得出）",
        "detail": f"缺 {'、'.join(missing)}：没有这两列就算不出最早发运时刻与截单时刻，"
                  "整单直接不参与分理",
        "suggestion": "补齐订单的 AVIABLED_TIME / SMIL_LEAVING_TIME 后重跑",
    })


def _qualify_ctx(allowed_modes, max_cost_per_order, blocks, pins,
                 enforce_deadline=True) -> QualifyContext:
    """引擎参数 → 资格判定上下文（**只此一处**，三档签名相同）。

    缺省全放开＝现行口径（不勾方式、不设上限、无禁运、无指定）：
    调用方没下发就不猜，避免「后端没传 = 悄悄收紧」。
    """
    return QualifyContext.from_policy({
        "allowed_modes": allowed_modes,
        "max_cost_per_order": max_cost_per_order,
        "blocks": blocks,
        "pins": pins,
        "enforce_deadline": enforce_deadline,
    })


# ══════════════════════════════════════════════════════════════════
# 城市运力（运力约束简化版 2026-11-28，口径主人锁定不可改）：
#   出发城市 × 方式 × 台/天；未配置=无限不拦；只在项目内（city_caps 由调用层传入）。
#   mode 用决策口径字母（R=公路 / W=铁路公铁 / S=水路公水）；
#   发运日 = 订单计划发运日（earliest_dispatch 的日期）——城市资源是发运上游，
#   与站台约束的"铁路主干实际发运日"（_rail_depart_day）口径不同、两层并存。
#   本期不做：按日不同 / 按线路限制 / 整列整车离散 / 多方式合计。
# ══════════════════════════════════════════════════════════════════

def _rail_train_caps(city_caps: dict | None, train_units: int = RAIL_TRAIN_UNITS) -> dict | None:
    """铁路整列上界（第 7 批 7.4，开关开启时在求解入口对 caps 预处理）：
    W 方式的上限 floor 到整列（1 列默认 290 台，与站台运能同口径；2026-12-05 起可由
    调用方传 train_units 覆盖，如 100），不强制凑满；
    不足一列（<train_units）→ 上界 0 = 该城铁路当日无运力（诚实语义）。公路/水路不动。
    预处理后的 caps 同时喂给约束点与解后统计——用量表 cap 直接显示整列倍数。"""
    if not city_caps:
        return city_caps
    units = max(1, int(train_units or RAIL_TRAIN_UNITS))
    out = {}
    for k, v in city_caps.items():
        if v is not None and str(k[1]) == "W":
            out[k] = (int(v) // units) * units
        else:
            out[k] = v
    return out


def _city_cap_of(city_caps: dict | None, city: str, mode: str,
                 date: str = "", dest: str = "", default: float | None = None) -> float | None:
    """查城市运力（台/天），回退链（运力二期 2026-11-29；mode-less 兜底级 2026-12-04）：
    (city,mode,date,dest) → (city,mode,date,'') → (city,mode,'',dest) → (city,mode,'','')
    → (city,mode)（旧 2 元组键，旧快照 rerun 兼容）→ (city,'','','')（不分方式的城市日
    出运总量行：OMNI 点表 CITY 行 UNIT 空、CAPACITY 直填；作为该城市无方式专行时的兜底闸，
    不与专行累加）。
    都没有→ `default`（缺省额度，`Dataset.capacity_defaults["city_road"]`）；None=无限不拦。
    ⚠ 「未配置=无限」只在**没给缺省额度**时成立；硬约束检查（`capacity.snapshot`）一直按
    缺省 300/290 判违规，不给缺省值 H6 永远收敛不到 0。
    date=发运日 YYYY-MM-DD；dest=目的地（订单 dest_wh 原值）；空串=默认维。
    约束语义：OD 行=只限该 OD；默认行=全部目的地合计——两行并存时调用方各查各的、两道闸串联。"""
    if not city_caps:
        return default
    c, m = str(city), str(mode)
    d, t = str(date or ""), str(dest or "")
    for key in ((c, m, d, t), (c, m, d, ""), (c, m, "", t), (c, m, "", ""), (c, m),
                (c, "", "", "")):
        v = city_caps.get(key)
        if v is not None:
            return v
    return default


def _capacity_terms(rp: RoutePlan, dispatch: datetime, dest_wh: str,
                    city_caps: dict | None, out_caps: dict, in_caps: dict,
                    defaults: dict | None = None,
                    ) -> list[tuple[str, tuple, float]]:
    """该「组×路由」要占用的**全部**产能池——三档引擎共用同一套取键，口径不许分叉。

    返回 `[(kind, key, cap)]`，kind ∈ `city` / `station_out` / `station_in`；
    cap 已解析成数值，**查不到额度的池不出键**（不猜）。
    `defaults` = 缺省额度（`Dataset.capacity_defaults`）：点表没给该节点配行时按它兜底；
    不传 ⇒ 退回「未配置=无限不拦」。⚠ 检查侧（`capacity.snapshot` 的 defaults）无论如何都按
    缺省值判违规，所以求解侧不给就等于两边口径分叉、H6 收敛不到 0。

    取键一律走 `_seg_pools`（按消耗段），即：
      · city        key=(城市, 方式, 段出发日)。公路段按**段出发城市**记 `R` 池 ⇒ 纯公路路由
                    与公铁联运的首/末公路段**共享同一个城市公路额度**（同一批卡车、同一条马路）；
                    非公路段按路由出发城市记 `W`/`S` 池（铁路整列上界 `_rail_train_caps` 的 W 行由此消费）。
      · station_out key=(出发站台, 段出发日)，只对非公路段。
      · station_in  key=(到达站台, 段到达日)，只对非公路段。
    """
    terms: list[tuple[str, tuple, float]] = []
    dflt = defaults or {}
    for seg, out_day, in_day in _seg_pools(rp, dispatch):
        mode = (seg.trans_mode or "").upper() or str(rp.trans_mode or "").upper()
        day = out_day.strftime("%Y-%m-%d")
        if city_caps is not None or dflt.get("city_road"):
            city = str(seg.src_city or rp.src_city) if mode == "R" else str(rp.src_city)
            cap = _city_cap_of(city_caps, city, mode, day, "",
                               default=dflt.get("city_road"))
            if cap is not None:
                terms.append(("city", (city, mode, day), float(cap)))
        if mode == "R":
            continue
        if out_caps or dflt.get("station_out"):
            st = str(seg.src_wh)
            cap = _station_cap(out_caps, st, default=dflt.get("station_out"))
            if cap is not None:
                terms.append(("station_out", (st, day), float(cap)))
        if in_caps or dflt.get("station_in"):
            dt = str(seg.dest_wh)
            cap = _station_cap(in_caps, dt, default=dflt.get("station_in"))
            if cap is not None:
                terms.append(("station_in", (dt, in_day.strftime("%Y-%m-%d")), float(cap)))
    return terms


def _carryover_pool_days(day0: str, day_terms: dict) -> tuple:
    """结转链的日历范围：`(首日, 末日)`（date）。

    首日取「池最早出现日」与 `day0`（求解窗口首日 = 订单最早发运日）的**较早者**——
    窗口开头没用完的额度也要结进池的首个占用日。
    """
    from datetime import date as _date

    first_pool = min(_date.fromisoformat(d) for d in day_terms)
    first = min(_date.fromisoformat(day0), first_pool) if day0 else first_pool
    return first, max(_date.fromisoformat(d) for d in day_terms)


def _city_carryover_lp(prob, lp, t_city, city_caps, dflt, day0: str, total_qty: float) -> None:
    """城市池约束的「额度结转」版（③ 2026-12-16 主人定，默认关）。

    未用完的额度滚入次日：当日可用 = 当日额度 + 昨日末余量；余量按**日历日**连续递推
    `carry_d = max(0, carry_{d-1} + cap_{d-1} - usage_{d-1})`（空日 usage=0、额度照结，
    首日余量 = 池首日前一日的额度，是常数）。逐日逐池建变量；只对 `city` 池做，
    站台/线路池与 OD 闸不结转（主人例子只点了城市，站台有收车节奏不适合滚存）。

    ⚠ `max` 必须用 big-M 分支**精确**线性化（`carry ≥ expr` / `carry ≤ expr + M·b` /
    `carry ≤ M·(1-b)`）：只写下界的话求解器会把 carry 抬到虚假高位、虚放宽后续各日，
    审计（`omniroute.audit` H6 按真实余量重放）必判违规、底线闸把好单退回——等于白算。
    约束名纯 ASCII（PuLP/HiGHS 的 MPS 撞名坑，见 A3 产能约束段主注释）。
    """
    from datetime import timedelta as _timedelta

    by_cm: dict[tuple[str, str], dict[str, list]] = {}
    for (city, mode, day), terms in t_city.items():
        by_cm.setdefault((city, mode), {})[day] = terms
    big = float(total_qty or 0)
    seq = 0
    for (city, mode), day_terms in sorted(by_cm.items()):
        def _cap(day_iso: str, _c=city, _m=mode) -> float:
            cap = _city_cap_of(city_caps, _c, _m, day_iso, "", default=(dflt or {}).get("city_road"))
            return float(cap) if cap is not None else 0.0
        first, last = _carryover_pool_days(day0, day_terms)
        m_pool = sum(_cap((first + _timedelta(days=k)).isoformat())
                     for k in range((last - first).days + 2)) + big   # big-M 紧致上界
        prev = None                     # 上一日历日的 carry（float 常数或 LpVariable）
        cur = first
        while cur <= last:
            day_iso = cur.isoformat()
            terms = day_terms.get(day_iso)
            cap_y = _cap((cur - _timedelta(days=1)).isoformat())
            prev_terms = day_terms.get((cur - _timedelta(days=1)).isoformat())
            usage_y = lp.lpSum(prev_terms) if prev_terms else 0
            if prev is None:
                carry = cap_y           # 首日：昨日（池外）无单无链，额度全结
            else:
                expr = prev + cap_y - usage_y
                carry = lp.LpVariable(f"ccy_{seq:04d}", lowBound=0, upBound=m_pool)
                b = lp.LpVariable(f"ccb_{seq:04d}", cat="Binary")
                seq += 1
                prob += carry >= expr
                prob += carry <= expr + m_pool * b
                prob += carry <= m_pool * (1 - b)
            if terms:
                prob += lp.LpConstraint(e=lp.lpSum(terms) - carry, sense=lp.LpConstraintLE,
                                        name=f"ccov_{seq:04d}", rhs=_cap(day_iso))
                seq += 1
            prev = carry
            cur += _timedelta(days=1)


def _city_carryover_cpsat(model, cc_terms, city_caps, dflt, day0: str, total_qty: int) -> None:
    """CP-SAT 版城市池「额度结转」链（口径见 `_city_carryover_lp`；系数必须整数）。"""
    from datetime import timedelta as _timedelta

    by_cm: dict[tuple[str, str], dict[str, list]] = {}
    for (city, mode, day), ts in cc_terms.items():
        by_cm.setdefault((city, mode), {})[day] = ts
    big = int(total_qty or 0)
    seq = 0
    for (city, mode), day_ts in sorted(by_cm.items()):
        def _cap(day_iso: str, _c=city, _m=mode) -> int:
            cap = _city_cap_of(city_caps, _c, _m, day_iso, "", default=(dflt or {}).get("city_road"))
            return int(float(cap)) if cap is not None else 0
        first, last = _carryover_pool_days(day0, day_ts)
        m_pool = sum(_cap((first + _timedelta(days=k)).isoformat())
                     for k in range((last - first).days + 2)) + big
        prev = None
        cur = first
        while cur <= last:
            day_iso = cur.isoformat()
            ts = day_ts.get(day_iso)
            cap_y = _cap((cur - _timedelta(days=1)).isoformat())
            prev_ts = day_ts.get((cur - _timedelta(days=1)).isoformat())
            usage_y = sum(prev_ts) if prev_ts else 0
            if prev is None:
                carry = cap_y
            else:
                expr = prev + cap_y - usage_y
                carry = model.NewIntVar(0, m_pool, f"ccy_{seq}")
                b = model.NewBoolVar(f"ccb_{seq}")
                seq += 1
                model.Add(carry >= expr)
                model.Add(carry <= expr + m_pool * b)
                model.Add(carry <= m_pool * (1 - b))
            if ts:
                model.Add(sum(ts) <= _cap(day_iso) + carry)
            prev = carry
            cur += _timedelta(days=1)


def _apply_city_caps(res: SolveResult, ds: Dataset, city_caps: dict | None,
                     assigned_pairs) -> None:
    """解完后统计：生效运力清单 + 每个 城市×方式×发运日 的实际发运量（按单=台）。

    取键与引擎约束同源（都走 `_capacity_terms` 的 city 项）——按消耗段记城市公路池；
    否则报表用量会与硬约束检查（`audit.H6`）对不上。OD 闸仍是路由级（见 `_capacity_terms` 注释）。
    """
    applied: dict[tuple[str, str, str, str], float] = {}
    od = {o.order_code: o for o in ds.orders}
    usage: dict[tuple[str, str, str], dict] = {}
    dflt = getattr(ds, "capacity_defaults", None) or {}
    for code, rp in assigned_pairs:
        o = od.get(code)
        if o is None or o.earliest_dispatch is None:
            continue
        day0 = o.earliest_dispatch.strftime("%Y-%m-%d")
        for kind, key, cap in _capacity_terms(rp, o.earliest_dispatch, o.dest_wh,
                                              city_caps, {}, {}, defaults=dflt):
            if kind != "city":
                continue
            city, mode, day = key
            applied[(city, mode, day, "")] = cap
            e = usage.get((city, mode, day))
            if e is None:
                e = usage[(city, mode, day)] = {"city": city, "mode": mode, "date": day,
                                                "units": 0, "cap": cap}
            e["units"] += 1
        cc_od = _city_cap_of(city_caps, o.src_city, rp.trans_mode, day0, o.dest_wh)
        if cc_od is not None:
            applied[(o.src_city, rp.trans_mode, day0, o.dest_wh)] = cc_od
    res.city_caps_applied = {f"{c}|{m}|{d}|{t}": v
                             for (c, m, d, t), v in sorted(applied.items())}
    res.city_day_usage = sorted(
        usage.values(), key=lambda r: (r["city"], r["mode"], r["date"]))


# ══════════════════════════════════════════════════════════════════
# A4：容量修复启发式（fix-and-optimize 风格）
#   阶段1 = A1 贪心初始解（不管容量）；阶段2 = 对超限的 站台×日，
#   把超出量按"改道代价最小"逐台挪到有余量的可行替代路由，迭代至收敛。
#   定位：MILP 变量爆炸的大规模场景替代品；质量用与 A2CAP/A3CAP 的 gap 衡量。
# ══════════════════════════════════════════════════════════════════

def solve_a4_heuristic(ds: Dataset, run_id: str, max_pass: int = 8,
                       deadline_mode: str = "sailing_time",
                       objective: dict | None = None, constraints=None) -> SolveResult:
    from collections import Counter

    res = SolveResult(algorithm="A4_heuristic_capacity", run_id=run_id,
                      solve_status="FEASIBLE", solve_start=datetime.now())
    usable = {rcd: rp for rcd, rp in ds.routes.items() if rcd not in ds.quarantined}
    cons, policy = normalize_constraints(constraints)
    pre_notes: list[str] = []
    if cons:
        usable, pre_notes = prefilter_routes(usable, cons)
        glob = [c["type"] for c in cons if c["type"] in ("mode_share", "coverage_otd", "must_open_close")]
        res.constraint_report = _constraint_report(
            "approximate", policy, "APPROXIMATE",
            [{"id": c.get("id") or c["type"], "type": c["type"], "desc": "仅候选预过滤"} for c in cons],
            pre_notes + ([f"A4 修复循环不保证全局约束：{glob}"] if glob else []))
    cost_scale = _cost_scale_of(usable)
    key_fn = _route_key_fn(objective, cost_scale)
    cost_fn = _route_cost_fn(objective, cost_scale)
    od_routes: dict[tuple[str, str], list[RoutePlan]] = {}
    for rp in usable.values():
        od_routes.setdefault(_route_lane(rp), []).append(rp)
    for lst in od_routes.values():
        lst.sort(key=key_fn)
    cap_by_station = _station_daily_capacity(ds)

    def rail_key(rp: RoutePlan, dispatch: datetime):
        _, rail = _first_rail_leg(rp)
        if rail is None:
            return None
        return (rail.src_wh, _rail_depart_day(rp, dispatch).strftime("%Y-%m-%d"))

    # ── 阶段1：A1 贪心初始解 + 每单可行清单预存（按成本升序，供修复阶段 O(1) 取替外） ──
    assign: dict[str, tuple[RoutePlan, datetime, datetime]] = {}   # order_code -> (rp, dispatch, arr)
    pre_infeasible: list[tuple[Order, str, int]] = []              # (order, reason, n_cands)
    od_by_code: dict[str, Order] = {o.order_code: o for o in ds.orders}
    feas_map: dict[str, list[tuple[RoutePlan, datetime]]] = {}     # order_code -> [(rp, arr)]
    for o in ds.orders:
        cands = _candidates(od_routes, o)
        if not cands:
            pre_infeasible.append((o, "NO_ROUTE", 0))
            continue
        dispatch, deadline = o.earliest_dispatch, deadline_of(o, deadline_mode)
        if dispatch is None or deadline is None:
            pre_infeasible.append((o, "MISSING_SCHEDULE", len(cands)))
            continue
        ok = [(rp, dispatch + timedelta(days=rp.otd_days))
              for rp in cands
              if dispatch + timedelta(days=rp.otd_days) <= deadline]
        if not ok:
            pre_infeasible.append((o, "REAL_DEADLINE_MISSED", len(cands)))
            continue
        ok.sort(key=lambda t: key_fn(t[0]))
        feas_map[o.order_code] = ok
        rp, arr = ok[0]
        assign[o.order_code] = (rp, dispatch, arr)

    # 站台×日 → 订单集合 倒排索引（修复阶段只触碰受影响的键）
    from collections import defaultdict
    sd_index: dict[tuple[str, str], set] = defaultdict(set)
    for code, (rp, dispatch, _) in assign.items():
        k = rail_key(rp, dispatch)
        if k:
            sd_index[k].add(code)

    def _cap(k):
        return _station_cap(cap_by_station, k[0]) if k else None

    # ── 阶段2：迭代修复（只扫受影响站台×日） ──
    n_rerouted = 0
    for _ in range(max_pass):
        overloaded = [(k, len(v) - int(_cap(k))) for k, v in sd_index.items()
                      if _cap(k) is not None and len(v) > _cap(k)]
        if not overloaded:
            break
        overloaded.sort(key=lambda t: -t[1])
        for key, excess in overloaded:
            # 改道代价小的先挪：feas_map 按目标升序 → 从头找第一个"有余量且异于当前"的替代
            scored = []
            for code in list(sd_index[key]):
                rp_now, dispatch, _ = assign[code]
                for rp2, arr2 in feas_map[code]:
                    if rp2.rcd == rp_now.rcd:
                        continue
                    k2 = rail_key(rp2, dispatch)
                    c2 = _cap(k2)
                    if k2 is not None and c2 is not None and len(sd_index[k2]) >= c2:
                        continue   # 目标站台也无余量
                    scored.append((cost_fn(rp2) - cost_fn(rp_now), code, rp2, arr2, k2))
                    break
            scored.sort(key=lambda t: t[0])
            for delta, code, rp2, arr2, k2 in scored[:max(0, excess)]:
                rp_old, dispatch, _ = assign[code]
                k_old = rail_key(rp_old, dispatch)
                if k_old:
                    sd_index[k_old].discard(code)
                sd_index[k2].add(code) if k2 else None
                assign[code] = (rp2, dispatch, arr2)
                n_rerouted += 1
                excess -= 1

    # ── 阶段3：仍超限的 → 剔除（替代最少的先剔） ──
    dropped: set[str] = set()
    for _ in range(max_pass):
        overloaded = [(k, len(v) - int(_cap(k))) for k, v in sd_index.items()
                      if _cap(k) is not None and len(v) > _cap(k)]
        if not overloaded:
            break
        for key, excess in sorted(overloaded, key=lambda t: -t[1]):
            cands = sorted(sd_index[key], key=lambda c: len(feas_map.get(c, [])))
            for code in cands[:max(0, excess)]:
                del assign[code]
                sd_index[key].discard(code)
                dropped.add((code, key))   # G2：连带站台×日键——拒因溯源用（A4 剔除必因站台闸）
                excess -= 1

    # ── 组装结果 ──
    od_by_code = {o.order_code: o for o in ds.orders}
    for o_code, (rp, dispatch, arr) in assign.items():
        o = od_by_code[o_code]
        res.assigned.append(Decision(
            order_code=o_code, rcd=rp.rcd, rc=rp.rc,
            trans_mode=rp.trans_mode, split=len(rp.segments),
            kilo=rp.kilo, otd_days=rp.otd_days, cost=rp.cost,
            planned_src_out_time=dispatch, planned_dest_in_time=arr,
            deadline=deadline_of(o, deadline_mode),
            vessel_slack_hours=_slack_hours(o, arr),
            note="启发式解（贪心+容量修复改道）"))
    for o, reason, n_cands in pre_infeasible:
        res.unassigned.append(Unassigned(
            o.order_code, o.vesselvoyage, reason,
            {"NO_ROUTE": "无候选路由方案",
             "MISSING_SCHEDULE": "缺就绪/离港时间",
             "REAL_DEADLINE_MISSED": "无法在离港日期前到达"}[reason],
            n_cands, 0, "", None, None, None,
            "补充路由 / 补齐时间字段 / 放宽到港"))
    for o_code, dropped_key in dropped:
        o = od_by_code[o_code]
        cands4 = _candidates(od_routes, o)
        cap_v = _cap(dropped_key) if dropped_key else None
        u = Unassigned(
            o_code, o.vesselvoyage, "CAP_LIMIT",
            "",   # 文案在下方按闸详情拼（G2 拒因溯源：A4 剔除必因站台闸）
            len(cands4), 0, "", None, None, None,
            "增开班列 / 改公路 / 前移就绪",
            cap_kind="station_cap", cap_city=(dropped_key[0] if dropped_key else ""),
            cap_mode=(cands4[0].trans_mode if cands4 else ""),
            cap_date=(dropped_key[1] if dropped_key else ""),
            cap_limit=(float(cap_v) if cap_v is not None else None),
            cap_demand=None, cap_slack=None)
        u.reason_desc = ("启发式修复后仍无可用站台容量"
                         + (f"（站台 {dropped_key[0]} 上限 {int(cap_v)} 台/天 · {dropped_key[1]}）"
                            if cap_v is not None else ""))
        # 与三档共用同一套溯源（此前这里只写了 `reason_desc`，环节/规则/字段全缺 ⇒
        # 一旦切到 A4，未安排明细的理由就整片不完整）。
        u = _apply_cap_trace(u)
        res.unassigned.append(u)

    res.solve_end = datetime.now()
    res.total_cost = round(sum(d.cost for d in res.assigned), 2)
    res.total_kilo = round(sum(d.kilo or 0 for d in res.assigned), 1)
    res.total_otd_days = round(sum(d.otd_days for d in res.assigned), 1)
    served, unserved = len(res.assigned), len(res.unassigned)
    res.solve_status = "OPTIMAL" if unserved == 0 else ("FEASIBLE" if served else "INFEASIBLE")
    res.message = (f"启发式：改道 {n_rerouted} 台，剔除 {len(dropped)} 台；"
                   f"pass 上限 {max_pass}")
    return res


# ══════════════════════════════════════════════════════════════════
# 决策级微调（D2 what-if 工作流）：在 baseline 决策上按迁移规则局部改道，
# 锁定未涉及订单，船期硬校验（不可行回退原决策），容量做前后对比报告。
# ══════════════════════════════════════════════════════════════════

def solve_adjust(ds: Dataset, base: list[Decision], moves: list[dict],
                 run_id: str, deadline_mode: str = "sailing_time"
                 ) -> tuple[SolveResult, list[dict]]:
    """把 baseline 中选了 from_rcd 的订单全部迁移到 to_rcd。

    继承原出发时间与 deadline；到达/成本/松弛按新路由重算。
    新路由不存在 / OD 不匹配 / 船期赶不上的订单**保留原决策**并计入冲突。
    返回 (结果, 迁移明细列表)；明细含迁移统计与迁移后超限的 站台×日。
    """
    res = SolveResult(algorithm="ADJUST_scenario", run_id=run_id,
                      solve_status="OPTIMAL", solve_start=datetime.now())
    usable = {rcd: rp for rcd, rp in ds.routes.items() if rcd not in ds.quarantined}
    orders_by_code = {o.order_code: o for o in ds.orders}
    move_map = {m["from_rcd"]: m["to_rcd"] for m in moves}
    cap_by_station = _station_daily_capacity(ds)

    stat = {m["from_rcd"]: {"from_rcd": m["from_rcd"], "to_rcd": m["to_rcd"],
                            "affected": 0, "migrated": 0, "schedule_conflict": 0,
                            "od_mismatch": 0, "cost_delta": 0.0,
                            "conflict_orders": []}
            for m in moves}

    def rail_load(decisions):
        """(站台, 铁路发运日) → 台数（与 A4 同口径：第一铁路段的到达站/发运日）。"""
        load: dict[tuple[str, str], float] = {}
        for d in decisions:
            rp = usable.get(d.rcd)
            if rp is None:
                continue
            rail_key_ = None
            _, rail = _first_rail_leg(rp)
            if rail is not None:
                day = _rail_depart_day(rp, d.planned_src_out_time)
                rail_key_ = (rail.dest_wh, str(day)[:10])
            if rail_key_:
                load[rail_key_] = load.get(rail_key_, 0) + 1
        return load

    load_before = rail_load(base)

    for d in base:
        o = orders_by_code.get(d.order_code)
        if o is None or d.rcd not in move_map:
            res.assigned.append(d)          # 未涉及订单：原样继承（锁定）
            continue
        s = stat[d.rcd]
        s["affected"] += 1
        rp = usable.get(move_map[d.rcd])
        if rp is None or rp.src_wh != o.src_wh or rp.dest != o.dest_wh:
            s["od_mismatch"] += 1
            s["conflict_orders"].append(
                {"order": d.order_code, "reason": f"{move_map[d.rcd]} 不存在或 OD 不匹配"})
            res.assigned.append(d)
            continue
        dispatch = d.planned_src_out_time
        arr = _arrival(dispatch, rp.otd_days)
        deadline = d.planned_dest_in_time + timedelta(hours=d.vessel_slack_hours)
        if dispatch is None or arr > deadline:
            s["schedule_conflict"] += 1
            s["conflict_orders"].append(
                {"order": d.order_code,
                 "reason": f"船期赶不上：新路由 {rp.otd_days} 天 vs 窗口 "
                           f"{round((deadline - dispatch).total_seconds()/3600, 1) if dispatch else '?'} 小时"})
            res.assigned.append(d)
            continue
        s["migrated"] += 1
        s["cost_delta"] += (rp.cost or 0) - (d.cost or 0)
        res.assigned.append(Decision(
            order_code=d.order_code, rcd=rp.rcd, rc=rp.rc,
            trans_mode=rp.trans_mode, split=len(rp.segments),
            kilo=rp.kilo, otd_days=rp.otd_days, cost=rp.cost,
            planned_src_out_time=dispatch, planned_dest_in_time=arr,
            deadline=deadline,
            vessel_slack_hours=round((deadline - arr).total_seconds() / 3600, 2),
            note=f"决策微调 {d.rcd}→{rp.rcd}"))

    # 容量对比：迁移后超限的 站台×日（报告不阻断——基线本身可能已超限）
    load_after = rail_load(res.assigned)
    over_after = []
    for (st, day), used in sorted(load_after.items()):
        cap = _station_cap(cap_by_station, st)
        if cap is not None and used > cap:
            over_after.append({"station": st, "date": day, "used": int(used),
                               "cap": int(cap), "used_before": int(load_before.get((st, day), 0))})
    for m in stat.values():
        m["cost_delta"] = round(m["cost_delta"], 2)
        m["capacity_overload_after"] = over_after
    details = list(stat.values())

    res.solve_end = datetime.now()
    res.total_cost = round(sum(d.cost for d in res.assigned), 2)
    res.total_kilo = round(sum(d.kilo or 0 for d in res.assigned), 1)
    res.total_otd_days = round(sum(d.otd_days for d in res.assigned), 1)
    mig = sum(m["migrated"] for m in details)
    conflict = sum(m["schedule_conflict"] + m["od_mismatch"] for m in details)
    res.message = (f"决策微调：迁移 {mig} 单，冲突回退 {conflict} 单"
                   + (f"，迁移后 {len(over_after)} 个站台日超容" if over_after else ""))
    return res, details


# ══════════════════════════════════════════════════════════════════
# LP 对偶定价：容量约束的影子价格——每 (站台, 日) 多 1 台运能值多少钱
# ══════════════════════════════════════════════════════════════════

def capacity_shadow_prices(ds: Dataset, deadline_mode: str = "sailing_time") -> dict[tuple[str, str], float]:
    """LP 松弛（连续变量）求容量对偶。返回 {(station, day): 元/台·日}，仅含 >0 的。"""
    import pulp as _p

    usable = {rcd: rp for rcd, rp in ds.routes.items() if rcd not in ds.quarantined}
    od_routes: dict[tuple[str, str], list[RoutePlan]] = {}
    for rp in usable.values():
        od_routes.setdefault(_route_lane(rp), []).append(rp)

    groups: dict[tuple, dict] = {}
    for o in ds.orders:
        d, dl = o.earliest_dispatch, deadline_of(o, deadline_mode)
        # ⚠ 组键必须带 **起运仓**（不是城市）：候选池按 `(src_wh, dest)` 建键，
        # 组键若只到城市，同城不同仓的订单会被并进一组、拿去查同一个候选池。
        key = (o.src_wh, o.dest_wh,
               d.strftime("%Y%m%d") if d else "", dl.strftime("%Y%m%d") if dl else "")
        g = groups.setdefault(key, {"qty": 0, "dispatch": d, "deadline": dl,
                                    "src_wh": o.src_wh, "src_city": o.src_city,
                                    "dest_wh": o.dest_wh,
                                    "pairs": []})
        g["qty"] += 1

    prob = _p.LpProblem("jiuyu_dual", _p.LpMinimize)
    cap_by_station = _station_daily_capacity(ds)
    x, u = {}, {}
    cap_terms: dict[tuple[str, str], list] = {}
    var_no = 0
    for i, (key, g) in enumerate(sorted(groups.items())):
        gid = f"g{i}"
        cands = od_routes.get((g["src_wh"], g["dest_wh"]), [])
        u[gid] = _p.LpVariable(f"u_{gid}", 0, g["qty"])
        terms = [u[gid]]
        for rp in cands:
            if g["dispatch"] is None or g["deadline"] is None:
                continue
            arr = g["dispatch"] + timedelta(days=rp.otd_days)
            if arr > g["deadline"]:
                continue
            var_no += 1
            v = _p.LpVariable(f"x_{gid}_{var_no}", 0, g["qty"])
            x[(gid, rp.rcd)] = (v, rp)
            terms.append(v)
            _, rail = _first_rail_leg(rp)
            if rail is not None:
                rday = _rail_depart_day(rp, g["dispatch"]).strftime("%Y-%m-%d")
                if _station_cap(cap_by_station, rail.src_wh) is not None:
                    cap_terms.setdefault((rail.src_wh, rday), []).append(v)
        g["pairs"] = terms
        prob += (_p.lpSum(terms) == g["qty"], f"assign_{gid}")
    prob += (_p.lpSum(cost * v for (gid, rcd), (v, rp) in x.items()
                      for cost in [rp.cost]) + UNASSIGNED_PENALTY * _p.lpSum(u.values()))
    for i, ((station, rday), ts) in enumerate(sorted(cap_terms.items())):
        cap = _station_cap(cap_by_station, station)
        prob += (_p.lpSum(ts) <= cap, f"cap_{i:04d}")
    prob.solve(_p.PULP_CBC_CMD(msg=False))

    duals: dict[tuple[str, str], float] = {}
    for i, ((station, rday), _) in enumerate(sorted(cap_terms.items())):
        name = f"cap_{i:04d}"
        con = prob.constraints.get(name)
        if con is not None and con.pi:
            duals[(station, rday)] = round(abs(con.pi), 2)
    return {k: v for k, v in sorted(duals.items(), key=lambda t: -t[1]) if v > 0}


# ══════════════════════════════════════════════════════════════════
# A5：CP-SAT 约束规划（OR-Tools 家族，与 MILP/流不同的算法分支）
#   同一模型第三种解法：CP-SAT 用传播+搜索（非单纯分支定界），整数变量原生，
#   常在可分解结构上比 MILP 快；对比价值=验证不同算法家族的规模曲线。
# ══════════════════════════════════════════════════════════════════

def solve_a5_cpsat(ds: Dataset, run_id: str, capacity: bool = False,
                   deadline_mode: str = "sailing_time", time_limit_sec: int = 600,
                   objective: dict | None = None, constraints=None,
                   city_caps: dict | None = None,
                   capacity_carryover: bool = False,
                   rail_whole_train: bool = False,
                   rail_priority: dict | None = None,
                   rail_train_units: int | None = None,
                   allowed_modes=None, max_cost_per_order=None,
                   blocks=None, pins=None,
                   enforce_deadline: bool = True) -> SolveResult:
    import math as _math

    from ortools.sat.python import cp_model

    algo = "A5_cpsat_capacity" if capacity else "A5_cpsat"
    if rail_whole_train:
        city_caps = _rail_train_caps(city_caps, rail_train_units or RAIL_TRAIN_UNITS)
    cons, policy = normalize_constraints(constraints)
    qctx = _qualify_ctx(allowed_modes, max_cost_per_order, blocks, pins, enforce_deadline)
    res = SolveResult(algorithm=algo, run_id=run_id, solve_status="OPTIMAL",
                      solve_start=datetime.now())
    res.eligibility_report = qctx.as_report()
    usable = {rcd: rp for rcd, rp in ds.routes.items() if rcd not in ds.quarantined}
    pre_notes: list[str] = []
    if cons:
        usable, pre_notes = prefilter_routes(usable, cons)
        res.constraint_report = _constraint_report("guaranteed", policy, "SATISFIED", [], pre_notes)
    cost_scale = _cost_scale_of(usable)
    key_fn = _route_key_fn(objective, cost_scale)
    cost_fn = _route_cost_fn(objective, cost_scale)
    od_routes: dict[tuple[str, str], list[RoutePlan]] = {}
    for rp in usable.values():
        od_routes.setdefault(_route_lane(rp), []).append(rp)
    for lst in od_routes.values():
        lst.sort(key=key_fn)

    groups: dict[tuple, dict] = {}
    for o in ds.orders:
        d, dl = o.earliest_dispatch, deadline_of(o, deadline_mode)
        # 人工 PIN 的单**单独成组**：它的候选集与同 OD 其他单不同（只能走指定线），
        # 混在一组会把「指定线路」摊到别人头上（H7 复算立刻报回退未留痕）。
        pin = qctx.pins.get(o.order_code) or {}
        pin_rcd = pin.get("rcd") if pin.get("pin_mode") == "PIN" else ""
        key = (o.src_wh, o.dest_wh,
               d.strftime("%Y%m%d") if d else "", dl.strftime("%Y%m%d") if dl else "",
               pin_rcd or "")
        g = groups.setdefault(key, {"qty": 0, "orders": [], "dispatch": d, "deadline": dl,
                                    "src_wh": o.src_wh, "src_city": o.src_city,
                                    "dest_wh": o.dest_wh, "pin_rcd": pin_rcd or "",
                                    "feasible": []})
        g["qty"] += 1
        g["orders"].append(o)

    cap_by_station = _station_daily_capacity(ds) if capacity else {}
    # 缺省额度（公路 300 / 站台 290）只在开容量时下发给引擎：检查侧一直按它判违规
    _dflt = (getattr(ds, "capacity_defaults", None) or {}) if capacity else {}
    # 收车闸与线路闸（2026-12-05 主人要求点/线表全部参与计算；与发运闸同随 capacity 开关）
    in_caps = _station_arrival_daily_capacity(ds) if capacity else {}
    line_seg, line_route = _line_caps_of(ds) if capacity else ({}, {})

    m = cp_model.CpModel()
    x, u = {}, {}
    cap_terms: dict[tuple[str, str], list] = {}
    cc_terms: dict[tuple[str, str, str], list] = {}
    cc_terms_od: dict[tuple[str, str, str, str], list] = {}
    in_terms: dict[tuple[str, str], list] = {}
    seg_terms: dict[tuple[str, str], list] = {}
    route_terms: dict[tuple[str, str], list] = {}
    for i, (k, g) in enumerate(sorted(groups.items())):
        gid = f"g{i}"
        u[gid] = m.NewIntVar(0, g["qty"], f"u_{gid}")
        terms = [u[gid]]
        # 候选资格（H1/H2/H3/H4/H5/H7 + H9）：与 A1/A3 同一份口径，见 eligibility.py。
        rep = g["orders"][0]
        blocked: list = []
        for rp in od_routes.get((g["src_wh"], g["dest_wh"]), []):
            if g["dispatch"] is None or g["deadline"] is None:
                continue
            b = check_candidate(rep, rp, qctx, g["dispatch"], g["deadline"])
            if b:
                blocked.append((rp, b))
                continue
            if g["dispatch"] is not None and check_dispatch(rep, g["dispatch"], qctx):
                blocked.append((rp, check_dispatch(rep, g["dispatch"], qctx)))
                continue
            arr = g["dispatch"] + timedelta(days=rp.otd_days)
            g["feasible"].append((rp, arr))
            v = m.NewIntVar(0, g["qty"], f"x_{gid}_{rp.rcd}")
            x[(gid, rp.rcd)] = (v, rp)
            terms.append(v)
            # 产能闸（出发站台 / 到达站台 / 城市公路）：三档共用 `_capacity_terms`，
            # 一律**按消耗段取键**。2026-12-14 前城市池按路由整体方式查 ⇒ 公铁联运的首/末
            # 公路段整段裸奔（郑州 11-08 实测 2,630 台 / 额度 600）。
            for kind, key, _cap in _capacity_terms(rp, g["dispatch"], g["dest_wh"],
                                                   city_caps, cap_by_station, in_caps,
                                                   defaults=_dflt):
                {"station_out": cap_terms, "station_in": in_terms,
                 "city": cc_terms}[kind].setdefault(key, []).append(v)
            # 城市 OD 闸：仍是路由级（城市→目的地）；这批数据没有 OD 行，暂不对齐消耗段
            cday = g["dispatch"].strftime("%Y-%m-%d")
            if _city_cap_of(city_caps, g["src_city"], rp.trans_mode, cday, g["dest_wh"]) is not None:
                cc_terms_od.setdefault((g["src_city"], rp.trans_mode, cday, g["dest_wh"]), []).append(v)
            # 线路闸：tpl 段级（段开始日=发运+Σ前序段 OTD）/ rcd 整条路由级（按发运日）
            if line_seg or line_route:
                cday = g["dispatch"].strftime("%Y-%m-%d")
                if _line_cap_at(line_route, rp.rcd, cday) is not None:
                    route_terms.setdefault((rp.rcd, cday), []).append(v)
                cum = 0.0
                for seg in rp.segments:
                    sday = (g["dispatch"] + timedelta(days=int(cum))).strftime("%Y-%m-%d")
                    if _line_cap_at(line_seg, seg.tpl, sday) is not None:
                        seg_terms.setdefault((seg.tpl, sday), []).append(v)
                    cum += seg.otd_days
        g["blocked"] = blocked
        m.Add(sum(terms) == g["qty"])
    if objective is None:
        obj_expr = (sum(rp.cost * v for (_, _), (v, rp) in x.items())
                    + UNASSIGNED_PENALTY * sum(u.values()))
    else:
        # CP-SAT 目标系数必须整数：分数×OBJ_INT_SCALE 取整（精度到千分位），罚系数同尺度
        obj_expr = (sum(int(round(cost_fn(rp) * OBJ_INT_SCALE)) * v
                        for (_, _), (v, rp) in x.items())
                    + UNASSIGNED_PENALTY * OBJ_INT_SCALE * sum(u.values()))
    m.Minimize(obj_expr)
    # ⚠ 额度**必须按 `_capacity_terms` 的同一口径重查**（含缺省兜底 `default=`）：
    # 出键侧用的是 `_city_cap_of(..., default=dflt["city_road"])` / `_station_cap(..., default=...)`，
    # 点表没给该城市/站台配行时额度来自缺省值。这里若不带同一个 default 重查，
    # 缺行池会查出 `None` ⇒ `int(None)` 直接崩（2026-12-14 实测：计划 8084 开容量闸跑 optimal 档
    # 崩在 `city` 约束上；A4 用 `_capacity_terms` 回传的 `cap` 建弧所以没暴露）。
    for i, ((st, rd), ts) in enumerate(sorted(cap_terms.items())):
        cap = _station_cap(cap_by_station, st, default=_dflt.get("station_out"))
        m.Add(sum(ts) <= int(cap))   # CP-SAT 无约束名；也因此天然无撞名问题
    for (st, aday), ts in sorted(in_terms.items()):
        m.Add(sum(ts) <= int(_station_cap(in_caps, st, default=_dflt.get("station_in"))))
    for (tpl, sday), ts in sorted(seg_terms.items()):
        m.Add(sum(ts) <= int(_line_cap_at(line_seg, tpl, sday)))
    for (rcd, rday), ts in sorted(route_terms.items()):
        m.Add(sum(ts) <= int(_line_cap_at(line_route, rcd, rday)))
    for (ccity, cmode, cday), ts in sorted(cc_terms.items()):
        if capacity_carryover:
            break   # 结转版在下面统一建链（约束形态不同：当日额度 + 昨日末余量）
        m.Add(sum(ts) <= int(_city_cap_of(city_caps, ccity, cmode, cday, "",
                                          default=_dflt.get("city_road"))))
    if capacity_carryover and cc_terms:
        # 城市日额度结转（③ 2026-12-16 主人定，默认关）：口径见 `_city_carryover_cpsat`。
        # OD 闸（cc_terms_od）不结转——它只限该 OD 的发运量，没有「余量滚存」的业务语义。
        _day0 = min((g["dispatch"].strftime("%Y-%m-%d")
                     for g in groups.values() if g["dispatch"]), default="")
        _city_carryover_cpsat(m, cc_terms, city_caps, _dflt, _day0,
                              int(sum(g["qty"] for g in groups.values())))
    for (ccity, cmode, cday, cdest), ts in sorted(cc_terms_od.items()):
        m.Add(sum(ts) <= int(_city_cap_of(city_caps, ccity, cmode, cday, cdest,
                                          default=_dflt.get("city_road"))))

    # ── 全局约束（W2）：分母 = 全部需求台数常量；整数化时 >= 取上界、<= 取下界（偏保守） ──
    active_defs: list[dict] = []
    if cons:
        total_qty_all = float(sum(g["qty"] for g in groups.values()))
        pairs = [(v, rp) for (v, rp) in x.values()]
        active_defs = build_constraint_defs(pairs, total_qty_all, cons)
        for d in active_defs:
            if not d["terms"]:
                continue
            if d["op"] == "ge":
                m.Add(sum(d["terms"]) >= int(_math.ceil(d["rhs"] - 1e-9)))
            else:
                m.Add(sum(d["terms"]) <= int(_math.floor(d["rhs"] + 1e-9)))

    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = float(time_limit_sec)
    solver.parameters.num_search_workers = _cpsat_workers()
    # 固定种子：单 worker 下「同输入 ⇒ 同输出」才有保证（见 `_cpsat_workers`）。
    solver.parameters.random_seed = 1
    # ── G4 铁路优先两段字典序（与 A3 同一手法：max 铁路台数 → 锁 R* → min 成本） ──
    # 开关关闭走 else=原单次求解，与现行行为一行不差。CP-SAT 重复 Minimize 覆盖旧目标。
    # 主人 2026-12-01 定案：rail_priority 传了（非空 dict）=铁路优先开启（两段字典序照跑）；
    # min_share>0 才是额外硬下限（可达性检查+可报不可行）；min_share=0/缺省=无占比下限，
    # 达不到任何比例都照常出方案——「铁路占比至少 X%」是独立开关，不随铁路优先隐含。
    rp_share = float((rail_priority or {}).get("min_share") or 0)
    rp_applied = None
    if rail_priority:
        rp_share = min(rp_share, 1.0)
        rp_total = float(sum(g["qty"] for g in groups.values()))
        rail_expr = sum(v for (v, rp) in x.values() if rp.trans_mode == "W")
        m.Minimize(-rail_expr)                 # 第一段：max 铁路台数
        status = solver.Solve(m)
        r_star = int(round(sum(solver.Value(v) for (v, rp) in x.values()
                               if rp.trans_mode == "W")))
        if rp_share > 1e-9 and r_star + 1e-6 < rp_share * rp_total:
            res.solve_end = datetime.now()
            res.solve_status = "INFEASIBLE"
            res.message = (f"铁路优先不可行：铁路最多只能安排 {r_star:,} 台"
                           f"（占比 {r_star / rp_total:.1%}），达不到要求的 {rp_share:.0%}。"
                           f"请把「铁路占比至少」调低，或放开其他约束后重试。")
            return res
        m.Add(rail_expr >= r_star)             # 第二段：锁定 R*
        m.Minimize(obj_expr)
        # ⚠ 第二段必须**真的再解一次**（CP-SAT 里 `Minimize` 只覆盖目标、不触发求解）：
        # 2026-12-14 实测漏了这一行 ⇒ 返回的是第一段的「铁路最多」解，**成本目标从未生效**，
        # 且安排数远低于实际可达（计划 8084：7,713 vs 标准档 11,551，少 3,838 单）。
        # A3（MILP）那边对应位置是 `prob.setObjective(orig_obj)` + `prob.solve(solver)`，两者必须对齐。
        status = solver.Solve(m)
        rp_applied = {"min_share": rp_share, "rail_target": r_star, "total": rp_total}
    else:
        status = solver.Solve(m)
    status_name = solver.StatusName(status)
    if cons and status == cp_model.INFEASIBLE:
        if policy == "relax_with_flag":
            # CP-SAT 不支持摘约束：无约束重解一次（只在真的不可行时发生）
            r2 = solve_a5_cpsat(ds, run_id, capacity=capacity, deadline_mode=deadline_mode,
                                time_limit_sec=time_limit_sec, objective=objective, constraints=None)
            r2.constraint_report = _constraint_report(
                "guaranteed", policy, "RELAXED", active_defs,
                pre_notes + ["硬约束无解，按 relax_with_flag 去掉约束重解"])
            return r2
        res.constraint_report = _constraint_report(
            "guaranteed", policy, "INFEASIBLE", active_defs,
            pre_notes + ["硬约束无解且 policy=fail"])
    elif cons:
        res.constraint_report = _constraint_report("guaranteed", policy, "SATISFIED",
                                                   active_defs, pre_notes)

    order_dec: dict[str, tuple[RoutePlan, datetime]] = {}
    got_offset: dict[str, int] = {}
    gi = {f"g{i}": g for i, (k, g) in enumerate(sorted(groups.items()))}
    for (gid, rcd), (v, rp) in x.items():
        qty = int(solver.Value(v))
        if qty <= 0:
            continue
        g = gi[gid]
        start = got_offset.get(gid, 0)
        for o in g["orders"][start:start + qty]:
            order_dec[o.order_code] = (rp, g["dispatch"] + timedelta(days=rp.otd_days))
        got_offset[gid] = start + qty
    for i, (k, g) in enumerate(sorted(groups.items())):
        unassigned_qty = g["qty"] - sum(1 for o in g["orders"] if o.order_code in order_dec)
        # 未安排明细在下方统一处理（与 A3 相同逻辑）

    od_by_code = {o.order_code: o for o in ds.orders}
    for o in ds.orders:
        hit = order_dec.get(o.order_code)
        if hit:
            rp, arr = hit
            dl = deadline_of(o, deadline_mode)
            res.assigned.append(Decision(
                order_code=o.order_code, rcd=rp.rcd, rc=rp.rc,
                trans_mode=rp.trans_mode, split=len(rp.segments),
                kilo=rp.kilo, otd_days=rp.otd_days, cost=rp.cost,
                planned_src_out_time=o.earliest_dispatch,
                planned_dest_in_time=arr, deadline=dl,
                vessel_slack_hours=_slack_hours(o, arr),
                note=("CP-SAT 容量场景" if capacity else "CP-SAT")))
        else:
            cands = _candidates(od_routes, o)
            pin = qctx.pins.get(o.order_code) or {}
            pin_rcd = pin.get("rcd") if pin.get("pin_mode") == "PIN" else ""
            gkey = (o.src_wh, o.dest_wh,
                    o.earliest_dispatch.strftime("%Y%m%d") if o.earliest_dispatch else "",
                    deadline_of(o, deadline_mode).strftime("%Y%m%d") if deadline_of(o, deadline_mode) else "",
                    pin_rcd or "")
            g = groups[gkey]
            feas = [rp for rp, _ in (g.get("feasible") or [])]
            if not cands:
                info = explain(o, [], [], qctx, None, None)
                res.unassigned.append(_trace_unassigned(Unassigned(
                    o.order_code, o.vesselvoyage, info["reason_code"], info["detail"],
                    0, 0, "", None, None, None, info["suggestion"]), info))
            elif o.earliest_dispatch is None or deadline_of(o, deadline_mode) is None:
                res.unassigned.append(_missing_schedule_of(o, cands))
            elif not feas:
                fastest = min(cands, key=lambda r: (r.otd_days, r.cost))
                arr = o.earliest_dispatch + timedelta(days=fastest.otd_days)
                gap = round((arr - deadline_of(o, deadline_mode)).total_seconds() / 3600, 2)
                info = explain(o, cands, g.get("blocked") or [], qctx,
                               o.earliest_dispatch, deadline_of(o, deadline_mode), gap_hours=gap)
                res.unassigned.append(_trace_unassigned(Unassigned(
                    o.order_code, o.vesselvoyage, info["reason_code"], info["detail"],
                    len(cands), 0, fastest.rcd, fastest.cost, fastest.otd_days,
                    -gap, info["suggestion"]), info))
            else:
                rp0, arr0 = feas[0], o.earliest_dispatch + timedelta(days=feas[0].otd_days)
                gate = _cap_gate_of(o, feas[0], o.earliest_dispatch, city_caps, ds, g["qty"])
                u = Unassigned(
                    o.order_code, o.vesselvoyage, "CAP_LIMIT",
                    "",   # G2：文案按真实拒因拼（_cap_desc_of），none 不冒充运力不足
                    len(cands), len(feas),
                    feas[0].rcd, feas[0].cost, feas[0].otd_days,
                    _slack_hours(o, arr0),
                    "增开班列 / 改公路", **gate)
                u.reason_desc = _cap_desc_of(u)
                u = _apply_cap_trace(u)
                res.unassigned.append(u)

    _apply_city_caps(res, ds, city_caps,
                     [(d.order_code, usable[d.rcd]) for d in res.assigned if d.rcd in usable])
    res.solve_end = datetime.now()
    res.total_cost = round(sum(d.cost for d in res.assigned), 2)
    res.total_kilo = round(sum(d.kilo or 0 for d in res.assigned), 1)
    res.total_otd_days = round(sum(d.otd_days for d in res.assigned), 1)
    served, unserved = len(res.assigned), len(res.unassigned)
    res.solve_status = "OPTIMAL" if unserved == 0 and status_name == "OPTIMAL" \
        else ("FEASIBLE" if served else "INFEASIBLE")
    res.message = (f"CP-SAT({status_name}) {'容量场景' if capacity else '无容量'}："
                   f"组 {len(groups)} / 变量 {len(x)} / 站台×日约束 {len(cap_terms)}"
                   + (f" / 城市运力约束 {len(cc_terms)}" if city_caps else "")
                   + "；"
                   f"worker=8")
    if rp_applied:
        # G4 达成人话（放 message 终值之后，防被覆盖；与 A3 同口径）；
        # 无下限态如实注记「无占比下限」（主人 2026-12-01 要求 4）
        rail_n = sum(1 for d in res.assigned if d.trans_mode == "W")
        total_n = len(ds.orders)
        achieved = (rail_n / total_n) if total_n else 0.0
        rp_applied["rail_done"] = rail_n
        if rp_applied["min_share"] > 1e-9:
            res.message += (f"；铁路优先：占比下限 {rp_applied['min_share']:.0%}，"
                            f"实际达成 {achieved:.1%}（铁路 {rail_n:,}/{total_n:,} 台）")
        else:
            res.message += (f"；铁路优先 · 无占比下限，已最大化铁路台数"
                            f"（铁路 {rail_n:,}/{total_n:,} 台，占比 {achieved:.1%}），成本其次")
    return res


# ══════════════════════════════════════════════════════════════════
# A2：Min-Cost Flow（OR-Tools）
#   网络：源 → 需求组 → 路由 → [站台×日 容量节点（铁路路由）] → 汇
#   单位流 = 1 台车；组→汇 有一条高罚金弧承载"装不下"的量
#   与 A3 同一可行域同一目标 → 互证 + 速度对比
# ══════════════════════════════════════════════════════════════════

def solve_a2_mincost(ds: Dataset, run_id: str, capacity: bool = False,
                     deadline_mode: str = "sailing_time",
                     objective: dict | None = None, constraints=None,
                     city_caps: dict | None = None,
                     rail_whole_train: bool = False,
                     rail_train_units: int | None = None) -> SolveResult:
    from ortools.graph.python import min_cost_flow

    algo = "A2_mincost_capacity" if capacity else "A2_mincost"
    if rail_whole_train:
        city_caps = _rail_train_caps(city_caps, rail_train_units or RAIL_TRAIN_UNITS)
    cons, policy = normalize_constraints(constraints)
    # 支持矩阵：最小费用流无 side-constraint 接口，全局约束无法表达 → 明确拒绝（不静默忽略）
    global_cons = [c for c in cons if c["type"] in ("mode_share", "coverage_otd", "must_open_close")]
    if global_cons:
        raise ValueError(
            f"{algo} 不支持全局约束 {[c['type'] for c in global_cons]}（支持矩阵：unsupported）——"
            f"请改用 A3/A3CAP/A5，或去掉这些约束")
    res = SolveResult(algorithm=algo, run_id=run_id, solve_status="OPTIMAL",
                      solve_start=datetime.now())
    usable = {rcd: rp for rcd, rp in ds.routes.items() if rcd not in ds.quarantined}
    if cons:
        usable, pre_notes = prefilter_routes(usable, cons)
        res.constraint_report = _constraint_report(
            "unsupported", policy, "PRE_FILTER_ONLY",
            [{"id": c.get("id") or c["type"], "type": c["type"], "desc": "仅候选预过滤"} for c in cons],
            pre_notes + ["A2 仅支持预过滤类（禁用方式/必关节点），全局占比/覆盖率类不支持"])
    cost_scale = _cost_scale_of(usable)
    key_fn = _route_key_fn(objective, cost_scale)
    cost_fn = _route_cost_fn(objective, cost_scale)
    od_routes: dict[tuple[str, str], list[RoutePlan]] = {}
    for rp in usable.values():
        od_routes.setdefault(_route_lane(rp), []).append(rp)
    for lst in od_routes.values():
        lst.sort(key=key_fn)

    # 需求组（与 A3 同键）
    groups: dict[tuple, dict] = {}
    for o in ds.orders:
        dispatch, deadline = o.earliest_dispatch, deadline_of(o, deadline_mode)
        key = (o.src_wh, o.dest_wh,
               dispatch.strftime("%Y%m%d") if dispatch else "",
               deadline.strftime("%Y%m%d") if deadline else "")
        g = groups.get(key)
        if g is None:
            g = {"qty": 0, "orders": [], "dispatch": dispatch, "deadline": deadline,
                 "src_wh": o.src_wh, "src_city": o.src_city, "dest_wh": o.dest_wh,
                 "feasible": []}
            groups[key] = g
        g["qty"] += 1
        g["orders"].append(o)

    cap_by_station = _station_daily_capacity(ds) if capacity else {}
    in_caps = _station_arrival_daily_capacity(ds) if capacity else {}
    _dflt = (getattr(ds, "capacity_defaults", None) or {}) if capacity else {}

    # ── 建图 ──
    # 注意：路由节点必须按「组×路由」一对一建——若跨组共享路由节点，
    # 流会借其他组日期的站台容量弧（时间旅行 bug），容量约束失效。
    S, T = 0, 1
    node_no = 2
    g_node: dict[tuple, int] = {}
    for k in groups:
        g_node[k] = node_no
        node_no += 1
    pair_node: dict[tuple, int] = {}          # (组key, rcd) -> 节点
    # 产能池：键 -> (池入节点, 池出节点)；瓶颈弧 池入→池出 的容量=额度
    sd_node: dict[tuple, tuple[int, int]] = {}   # (出发站台, 日)
    in_node: dict[tuple, tuple[int, int]] = {}   # (到达站台, 日)（收车闸）
    cd_node: dict[tuple, tuple[int, int]] = {}   # (city, mode, day) 城市合计运力
    cd_od_node: dict[tuple, tuple[int, int]] = {}   # (city, mode, day, dest) OD 运力
    node_of = {"station_out": sd_node, "station_in": in_node,
               "city": cd_node, "city_od": cd_od_node}
    total_qty = sum(g["qty"] for g in groups.values())
    n_sd_cons = 0
    n_cc_cons = 0

    smcf = min_cost_flow.SimpleMinCostFlow()
    smcf.set_node_supply(S, total_qty)
    smcf.set_node_supply(T, -total_qty)

    def add_arc(tail, head, cap, cost):
        smcf.add_arc_with_capacity_and_unit_cost(tail, head, int(cap), int(cost))

    feas_pairs: list[tuple[tuple, RoutePlan, datetime]] = []
    # 弧费用：缺省=成本取整（现行口径）；目标可选时按目标函数取值 ×OBJ_INT_SCALE 保精度
    arc_penalty = UNASSIGNED_PENALTY * (OBJ_INT_SCALE if objective is not None else 1)
    for k, g in groups.items():
        add_arc(S, g_node[k], g["qty"], 0)
        cands = od_routes.get((g["src_wh"], g["dest_wh"]), [])
        for rp in cands:
            if g["dispatch"] is None or g["deadline"] is None:
                continue
            arr = g["dispatch"] + timedelta(days=rp.otd_days)
            if arr <= g["deadline"]:
                feas_pairs.append((k, rp, arr))
                pn = node_no
                pair_node[(k, rp.rcd)] = pn
                node_no += 1
                arc_cost = (int(round(cost_fn(rp) * OBJ_INT_SCALE))
                            if objective is not None else round(rp.cost))
                add_arc(g_node[k], pn, g["qty"], arc_cost)
                # 产能闸可串联：pair → [池入 → 池出]… → T，瓶颈弧容量=额度。
                # ⚠ 旧写法给每个池节点各挂一条 T 弧、同时又留一条通往下道池的弧 ⇒ 流可以从
                # 另一条弧**绕过额度**（两道闸并存时超额）。2026-12-14 改成池入/池出对。
                # 取键一律**按消耗段**（`_capacity_terms`），与 A3/A5 同一套口径。
                tail = pn
                gates = _capacity_terms(rp, g["dispatch"], g["dest_wh"],
                                        city_caps, cap_by_station, in_caps, defaults=_dflt)
                # 城市 OD 闸（运力二期）：OD 闸只限该 OD，仍是路由级（城市→目的地）
                cday = g["dispatch"].strftime("%Y-%m-%d")
                cap_od = _city_cap_of(city_caps, g["src_city"], rp.trans_mode, cday, g["dest_wh"])
                if cap_od is not None:
                    gates.append(("city_od", (g["src_city"], rp.trans_mode, cday, g["dest_wh"]),
                                  float(cap_od)))
                for kind, key, cap in gates:
                    nodes = node_of[kind]
                    pair = nodes.get(key)
                    if pair is None:
                        # 每个池 = 「池入 → 池出」两个节点，瓶颈弧的容量才是真正的额度
                        pair = (node_no, node_no + 1)
                        nodes[key] = pair
                        node_no += 2
                        add_arc(pair[0], pair[1], int(cap), 0)
                        if kind.startswith("city"):
                            n_cc_cons += 1
                        else:
                            n_sd_cons += 1
                    add_arc(tail, pair[0], g["qty"], 0)
                    tail = pair[1]
                add_arc(tail, T, g["qty"], 0)
    for k, g in groups.items():
        add_arc(g_node[k], T, g["qty"], arc_penalty)

    status = smcf.solve()
    status_name = {0: "NOT_SOLVED", 1: "OPTIMAL", 2: "FEASIBLE",
                   3: "INFEASIBLE", 4: "UNBOUND"}.get(status, str(status))

    # ── 读流回填（组→组×路由 弧上的流量即分配量） ──
    order_dec: dict[str, tuple[RoutePlan, datetime]] = {}
    rp_by_pair = {(k, rp.rcd): (rp, arr) for k, rp, arr in feas_pairs}
    g_node_rev = {v: k for k, v in g_node.items()}
    pair_node_rev = {v: kk for kk, v in pair_node.items()}
    got_offset: dict[tuple, int] = {}   # 组内已取到的订单偏移（多条路由分摊同组时顺序取）
    for i in range(smcf.num_arcs()):
        tail, head, flow = smcf.tail(i), smcf.head(i), smcf.flow(i)
        if flow <= 0 or tail not in g_node_rev or head not in pair_node_rev:
            continue
        k = g_node_rev[tail]
        rp, arr = rp_by_pair[pair_node_rev[head]]
        start = got_offset.get(k, 0)
        n = int(flow)
        for o in groups[k]["orders"][start:start + n]:
            order_dec[o.order_code] = (rp, arr)
        got_offset[k] = start + n

    od_by_code = {o.order_code: o for o in ds.orders}
    for o in ds.orders:
        hit = order_dec.get(o.order_code)
        if hit:
            rp, arr = hit
            res.assigned.append(Decision(
                order_code=o.order_code, rcd=rp.rcd, rc=rp.rc,
                trans_mode=rp.trans_mode, split=len(rp.segments),
                kilo=rp.kilo, otd_days=rp.otd_days, cost=rp.cost,
                planned_src_out_time=o.earliest_dispatch,
                planned_dest_in_time=arr, deadline=deadline_of(o, deadline_mode),
                vessel_slack_hours=_slack_hours(o, arr),
                note=("容量约束下最小费用流最优" if capacity else "最小费用流最优")))
        else:
            cands = _candidates(od_routes, o)
            g = groups[(o.src_wh, o.dest_wh,
                        o.earliest_dispatch.strftime("%Y%m%d") if o.earliest_dispatch else "",
                        deadline_of(o, deadline_mode).strftime("%Y%m%d") if deadline_of(o, deadline_mode) else "")]
            if not cands or not g["feasible"]:
                fastest = min(cands, key=lambda r: (r.otd_days, r.cost)) if cands else None
                res.unassigned.append(Unassigned(
                    o.order_code, o.vesselvoyage,
                    "NO_ROUTE" if not cands else "REAL_DEADLINE_MISSED",
                    "无候选路由" if not cands else "无法在离港日期前到达",
                    len(cands), 0, fastest.rcd if fastest else "",
                    fastest.cost if fastest else None,
                    fastest.otd_days if fastest else None,
                    None, "补充路由 / 放宽到港时间"))
            else:
                rp, arr = g["feasible"][0]
                gate = _cap_gate_of(o, rp, o.earliest_dispatch, city_caps, ds, g["qty"])
                u = Unassigned(
                    o.order_code, o.vesselvoyage, "CAP_LIMIT",
                    "",   # G2：文案按真实拒因拼（_cap_desc_of），none 不冒充运力不足
                    len(cands), len(g["feasible"]), rp.rcd, rp.cost, rp.otd_days,
                    _slack_hours(o, arr),
                    "增开铁路班列 / 部分改公路直发 / 前移就绪日期", **gate)
                u.reason_desc = _cap_desc_of(u)
                res.unassigned.append(u)

    _apply_city_caps(res, ds, city_caps,
                     [(d.order_code, usable[d.rcd]) for d in res.assigned if d.rcd in usable])
    res.solve_end = datetime.now()
    res.total_cost = round(sum(d.cost for d in res.assigned), 2)
    res.total_kilo = round(sum(d.kilo or 0 for d in res.assigned), 1)
    res.total_otd_days = round(sum(d.otd_days for d in res.assigned), 1)
    served, unserved = len(res.assigned), len(res.unassigned)
    res.solve_status = "OPTIMAL" if unserved == 0 and status_name == "OPTIMAL" \
        else ("FEASIBLE" if served else "INFEASIBLE")
    res.message = (f"MinCostFlow({status_name}) "
                   f"{'容量场景' if capacity else '无容量'}：组 {len(groups)} / "
                   f"组×路由节点 {len(pair_node)} / 站台×日约束 {n_sd_cons}"
                   + (f" / 城市运力约束 {n_cc_cons}" if city_caps else "")
                   + "；"
                   + (f"[{objective_type_label(objective)}·目标缩放值] " if objective else "")
                   + f"总费用最优值 {int(smcf.optimal_cost()):,}")
    return res


def solve_a3_milp(ds: Dataset, run_id: str, capacity: bool = False,
                  deadline_mode: str = "sailing_time", time_limit_sec: int = 600,
                  objective: dict | None = None, constraints=None,
                  gap: float | None = None,
                  city_caps: dict | None = None,
                  capacity_carryover: bool = False,
                  rail_whole_train: bool = False,
                  rail_priority: dict | None = None,
                  rail_train_units: int | None = None,
                  allowed_modes=None, max_cost_per_order=None,
                  blocks=None, pins=None,
                  enforce_deadline: bool = True) -> SolveResult:
    import os

    import pulp

    algo = "A3_milp_capacity" if capacity else "A3_milp"
    if rail_whole_train:
        city_caps = _rail_train_caps(city_caps, rail_train_units or RAIL_TRAIN_UNITS)
    res = SolveResult(algorithm=algo, run_id=run_id, solve_status="OPTIMAL",
                      solve_start=datetime.now())
    usable = {rcd: rp for rcd, rp in ds.routes.items() if rcd not in ds.quarantined}
    cons, policy = normalize_constraints(constraints)
    qctx = _qualify_ctx(allowed_modes, max_cost_per_order, blocks, pins, enforce_deadline)
    res.eligibility_report = qctx.as_report()
    if cons:
        usable, pre_notes = prefilter_routes(usable, cons)
        res.constraint_report = _constraint_report("guaranteed", policy, "SATISFIED", [], pre_notes)
    cost_scale = _cost_scale_of(usable)
    key_fn = _route_key_fn(objective, cost_scale)
    cost_fn = _route_cost_fn(objective, cost_scale)
    od_routes: dict[tuple[str, str], list[RoutePlan]] = {}
    for rp in usable.values():
        od_routes.setdefault(_route_lane(rp), []).append(rp)
    for lst in od_routes.values():
        lst.sort(key=key_fn)

    # ── 需求组聚合：同 OD + 同发运日 + 同截止 的订单可行性相同 → 合并变量 ──
    # 组结构: key -> {qty, orders, dispatch, deadline, voyage, cands:[(rcd, arrive)], rail_station, rail_day}
    groups: dict[tuple, dict] = {}
    for o in ds.orders:
        dispatch, deadline = o.earliest_dispatch, deadline_of(o, deadline_mode)
        # 人工 PIN 的单单独成组（同 A5）：候选集与同 OD 其他单不同，混组会破坏 H7。
        pin = qctx.pins.get(o.order_code) or {}
        pin_rcd = pin.get("rcd") if pin.get("pin_mode") == "PIN" else ""
        key = (o.src_wh, o.dest_wh,
               dispatch.strftime("%Y%m%d") if dispatch else "",
               deadline.strftime("%Y%m%d") if deadline else "",
               pin_rcd or "")
        g = groups.get(key)
        if g is None:
            g = {"qty": 0, "orders": [], "dispatch": dispatch, "deadline": deadline,
                 "voyage": o.vesselvoyage, "src_wh": o.src_wh,
                 "src_city": o.src_city, "dest_wh": o.dest_wh,
                 "pin_rcd": pin_rcd or ""}
            groups[key] = g
        g["qty"] += 1
        g["orders"].append(o)

    cap_by_station = _station_daily_capacity(ds) if capacity else {}
    _dflt = (getattr(ds, "capacity_defaults", None) or {}) if capacity else {}

    # ── 变量与可行性预检 ──
    import pulp as _p
    prob = _p.LpProblem(f"jiuyu_{algo}", _p.LpMinimize)
    x: dict[tuple[str, str], _p.LpVariable] = {}
    u: dict[str, _p.LpVariable] = {}
    gi: dict[str, dict] = {}
    var_no = 0
    for gkey, g in groups.items():
        gid = f"g{len(gi)}"
        gi[gid] = g
        cands = od_routes.get((g["src_wh"], g["dest_wh"]), [])
        feasible = []
        rep = g["orders"][0]
        blocked: list = []
        for rp in cands:
            if g["dispatch"] is None or g["deadline"] is None:
                continue
            b = check_candidate(rep, rp, qctx, g["dispatch"], g["deadline"])
            if b:
                blocked.append((rp, b))
                continue
            dblock = check_dispatch(rep, g["dispatch"], qctx)
            if dblock:
                blocked.append((rp, dblock))
                continue
            arr = g["dispatch"] + timedelta(days=rp.otd_days)
            feasible.append((rp, arr))
        g["blocked"] = blocked
        g["cands"] = cands
        if not feasible:
            u[gid] = _p.LpVariable(f"u_{gid}", 0, g["qty"], cat="Integer")
            g["forced_unassigned"] = True
            continue
        g["forced_unassigned"] = False
        g["feasible"] = feasible
        u[gid] = _p.LpVariable(f"u_{gid}", 0, g["qty"], cat="Integer")
        for rp, arr in feasible:
            var_no += 1
            x[(gid, rp.rcd)] = _p.LpVariable(f"x_{gid}_{rp.rcd}", 0, g["qty"], cat="Integer")

    # 目标函数系数：缺省=路由成本（现行口径）；目标可选时换成 OTD/加权分数
    if objective is None:
        coef = {(gid, rcd): next(rp.cost for rp, _ in gi[gid]["feasible"] if rp.rcd == rcd)
                for (gid, rcd) in x}
    else:
        coef = {(gid, rcd): cost_fn(next(rp for rp, _ in gi[gid]["feasible"] if rp.rcd == rcd))
                for (gid, rcd) in x}
    prob += (_p.lpSum(coef[k] * v for k, v in x.items())
             + UNASSIGNED_PENALTY * _p.lpSum(u.values()))

    for gid, g in gi.items():
        prob += (_p.lpSum(v for (g2, _), v in x.items() if g2 == gid) + u[gid]
                 == g["qty"], f"assign_{gid}")

    # ── 产能约束：出发站台×段出发日 / 到达站台×段到达日 / 城市公路×段出发日 ──
    # 取键一律**按消耗段**（`_capacity_terms`，与 A2/A5 同一套）。2026-12-14 前按路由整体
    # 方式取键 ⇒ 公铁联运的首/末公路段吃不到城市公路额度（郑州 11-08 实测 2,630 台 / 600）。
    # 约束名必须纯 ASCII（站名/城市名含中文会让 PuLP/HiGHS 的 MPS 往返撞名，
    # 曾导致 大桥站+尧化门站 同日约束被合并成一条 290）。
    cap_cons: list[tuple] = []
    cc_cons: list[tuple] = []
    in_cons: list[tuple] = []
    in_caps = _station_arrival_daily_capacity(ds) if capacity else {}
    if capacity or city_caps:
        t_out: dict[tuple[str, str], list] = {}
        t_in: dict[tuple[str, str], list] = {}
        t_city: dict[tuple[str, str, str], list] = {}
        t_od: dict[tuple[str, str, str, str], list] = {}
        for (gid, rcd), v in x.items():
            rp = next(rp for rp, _ in gi[gid]["feasible"] if rp.rcd == rcd)
            for kind, key, _cap in _capacity_terms(rp, gi[gid]["dispatch"], gi[gid]["dest_wh"],
                                                   city_caps, cap_by_station, in_caps,
                                                   defaults=_dflt):
                {"station_out": t_out, "station_in": t_in,
                 "city": t_city}[kind].setdefault(key, []).append(v)
            # 城市 OD 闸：只限该 OD，仍是路由级（城市→目的地）；这批数据没有 OD 行
            cday = gi[gid]["dispatch"].strftime("%Y-%m-%d")
            src, mode = gi[gid]["src_city"], rp.trans_mode
            if _city_cap_of(city_caps, src, mode, cday, gi[gid]["dest_wh"]) is not None:
                t_od.setdefault((src, mode, cday, gi[gid]["dest_wh"]), []).append(v)
        # ⚠ 额度必须按 `_capacity_terms` 的同一口径重查（含 `default=` 缺省兜底）：
        # 出键侧对「点表没配行的城市/站台」用的是缺省 300/290，这里若不带 default 重查，
        # 城市闸会拿到 `rhs=None`，而 **PuLP 把 None 当 0** ⇒ 约束变成 `sum(台数) ≤ 0`，
        # 整池被卡死排不上（不报错、不违规，只是莫名排不上 —— 2026-12-14 实测发现）。
        for i, ((st, day), terms) in enumerate(sorted(t_out.items())):
            cap = _station_cap(cap_by_station, st, default=_dflt.get("station_out"))
            if cap is None:
                continue          # 运能表没有的站台不设限（且未给缺省额度）
            prob += _p.LpConstraint(e=_p.lpSum(terms), sense=_p.LpConstraintLE,
                                    name=f"cap_{i:04d}", rhs=cap)
            cap_cons.append((st, day, cap, None))
        for i, ((st, day), terms) in enumerate(sorted(t_in.items())):
            cap = _station_cap(in_caps, st, default=_dflt.get("station_in"))
            if cap is None:
                continue
            prob += _p.LpConstraint(e=_p.lpSum(terms), sense=_p.LpConstraintLE,
                                    name=f"arr_{i:04d}", rhs=cap)
            in_cons.append((st, day, None))
        if capacity_carryover and t_city:
            # 城市日额度结转（③ 2026-12-16 主人定，默认关）：约束形态不同
            # （当日额度 + 昨日末余量、carry 按 big-M 精确线性化），在下面统一建链。
            # 口径见 `_city_carryover_lp`；OD 闸不结转（只限该 OD，无滚存语义）。
            _day0 = min((g["dispatch"].strftime("%Y-%m-%d")
                         for g in gi.values() if g["dispatch"]), default="")
            _city_carryover_lp(prob, _p, t_city, city_caps, _dflt, _day0,
                               float(sum(g["qty"] for g in gi.values())))
        else:
            for i, ((city, mode, day), terms) in enumerate(sorted(t_city.items())):
                cap = _city_cap_of(city_caps, city, mode, day, "",
                                   default=_dflt.get("city_road"))
                if cap is None:
                    continue
                prob += _p.LpConstraint(e=_p.lpSum(terms), sense=_p.LpConstraintLE,
                                        name=f"ccap_{i:04d}", rhs=cap)
                cc_cons.append((city, mode, day, None))
        for i, ((city, mode, cday, dest), terms) in enumerate(sorted(t_od.items())):
            cap = _city_cap_of(city_caps, city, mode, cday, dest,
                               default=_dflt.get("city_road"))
            if cap is None:
                continue
            prob += _p.LpConstraint(e=_p.lpSum(terms), sense=_p.LpConstraintLE,
                                    name=f"ccod_{i:04d}", rhs=cap)
            cc_cons.append((city, mode, cday, None))

    # ── 线路闸（线表原语）：tpl 段级（段开始日=发运+Σ前序段 OTD）/ rcd 整条路由级（发运日）──
    line_cons = []
    if capacity:
        line_seg, line_route = _line_caps_of(ds)
        seg_terms: dict[tuple[str, str], list] = {}
        route_terms: dict[tuple[str, str], list] = {}
        for (gid, rcd), v in x.items():
            rp = next(rp for rp, _ in gi[gid]["feasible"] if rp.rcd == rcd)
            cday = gi[gid]["dispatch"].strftime("%Y-%m-%d")
            if _line_cap_at(line_route, rp.rcd, cday) is not None:
                route_terms.setdefault((rp.rcd, cday), []).append(v)
            cum = 0.0
            for seg in rp.segments:
                sday = (gi[gid]["dispatch"] + timedelta(days=int(cum))).strftime("%Y-%m-%d")
                if _line_cap_at(line_seg, seg.tpl, sday) is not None:
                    seg_terms.setdefault((seg.tpl, sday), []).append(v)
                cum += seg.otd_days
        for i, ((tpl, sday), terms) in enumerate(sorted(seg_terms.items())):
            con = _p.LpConstraint(e=_p.lpSum(terms), sense=_p.LpConstraintLE,
                                  name=f"lseg_{i:04d}", rhs=_line_cap_at(line_seg, tpl, sday))
            prob += con
            line_cons.append((tpl, sday, con))
        for i, ((rcd, rday), terms) in enumerate(sorted(route_terms.items())):
            con = _p.LpConstraint(e=_p.lpSum(terms), sense=_p.LpConstraintLE,
                                  name=f"lrt_{i:04d}", rhs=_line_cap_at(line_route, rcd, rday))
            prob += con
            line_cons.append((rcd, rday, con))

    # ── 全局约束（W2）：分母 = 全部需求台数常量（防甩单抬占比） ──
    active_defs: list[dict] = []
    cons_added: list[str] = []
    if cons:
        total_qty_all = float(sum(g["qty"] for g in groups.values()))
        rp_by = {(gid, rp.rcd): rp for gid, g in gi.items() for rp, _ in (g.get("feasible") or [])}
        pairs = [(v, rp_by[(gid, rcd)]) for (gid, rcd), v in x.items() if (gid, rcd) in rp_by]
        active_defs = build_constraint_defs(pairs, total_qty_all, cons)
        for i, d in enumerate(active_defs):
            if not d["terms"]:
                continue      # 无候选路由可满足该约束 → 交给回填阶段报不可行
            con = _p.LpConstraint(e=_p.lpSum(d["terms"]),
                                  sense=(_p.LpConstraintGE if d["op"] == "ge" else _p.LpConstraintLE),
                                  name=f"cons_{i:03d}", rhs=d["rhs"])
            prob += con
            cons_added.append(f"cons_{i:03d}")

    solver = None
    # 平台默认顺序：Windows 用 highspy 版 HiGHS（最快）；Linux 用 pulp 自带的 CBC。
    # 原因：Linux 上 highspy 与 ortools 自带的 libhighs.so.1 同名冲突（装 highspy 则 A5 崩溃），
    # 而 HiGHS_CMD 依赖外部 highs 命令且构造阶段不校验、求解才炸。CBC 二进制随 pulp 打包，
    # 实测与 HiGHS 在同数据上给出同一最优值（A1/A2CAP/A3CAP/A4 数值分毫一致）。
    import sys as _sys
    _default = ("PULP_CBC_CMD" if _sys.platform.startswith("linux")
                else "HiGHS,HiGHS_CMD,PULP_CBC_CMD")
    order = os.environ.get("JIUYU_SOLVER_ORDER", _default)
    for cand in order.split(","):
        name = cand.strip()
        try:
            # pulp 的 HiGHS 封装**构造时不校验 highspy、求解时才炸**；
            # Linux 精简部署可能不带 highspy（它与 ortools 自带的 libhighs 同名冲突），
            # 这里主动探测一次，不可用就顺延到下一个候选（实测 CBC 在同数据上给出同一最优值）。
            if name == "HiGHS":
                import highspy  # noqa: F401
            kw = {"msg": False,
                  "threads": int(os.environ.get("JIUYU_SOLVER_THREADS") or 3)}
            # 服务器部署约定：留 1 核给系统+uvicorn+PG；调参扫描用 JIUYU_SOLVER_THREADS 覆盖
            if time_limit_sec:
                kw["timeLimit"] = time_limit_sec
            # 相数 gap 只给 highspy API 版 HiGHS（实测签名原生支持 gapRel；其它候选引擎不传，避免签名不认）
            if gap and name == "HiGHS":
                kw["gapRel"] = float(gap)
            # Nuitka 编译后 pulp 自行推断的 CBC 路径会失效（available() 恒 False，报
            # "Not Available (check permissions ...)"，但文件其实存在且可执行）。
            # 部署时用 JIUYU_CBC_PATH 显式给可执行文件路径即可绕过推断。
            _cbc = os.environ.get("JIUYU_CBC_PATH")
            if name == "PULP_CBC_CMD" and _cbc:
                solver = _p.COIN_CMD(path=_cbc, **kw)
            elif name == "SCIP_CMD":
                # 第三引擎 SCIP（2026-12-07 探索清单第一梯队）：conda-forge scip 的 CLI。
                # SCIP_CMD 不认 threads 参数，单独组装 kw；路径显式给（PATH 里的位置 PuLP 不扫）。
                skw = {"msg": False}
                if time_limit_sec:
                    skw["timeLimit"] = time_limit_sec
                if gap:
                    skw["gapRel"] = float(gap)
                _scip = os.environ.get("JIUYU_SCIP_PATH")
                solver = _p.SCIP_CMD(path=_scip, **skw) if _scip else _p.SCIP_CMD(**skw)
            else:
                solver = getattr(_p, name)(**kw)
            break
        except Exception:
            continue
    # ── G4 铁路优先（第 11 批 2026-12-01，主人拍 C 组合）：两段字典序，不是大罚系数凑 ──
    #   第一段：最大化铁路台数（W 口径，与评估 rail_share 同源）→ R*
    #   第二段：加约束 铁路台数 ≥ R*，恢复原目标 min 成本 → 最终解
    # rail_priority={"min_share": 0~1}；min_share>0 且 R* < min_share×总需求 → INFEASIBLE
    # 如实报「最多只能到 Y%」，绝不静默降级。
    # 主人 2026-12-01 定案：rail_priority 传了=铁路优先开启（无下限也照跑两段字典序）；
    # 「铁路占比至少 X%」是独立开关，min_share=0/缺省=无占比下限，永不报不可行；
    # 开关关闭（None）走 else=原单次求解，与现行行为一行不差（回归 10/10 红线）。
    rp_share = float((rail_priority or {}).get("min_share") or 0)
    rp_applied = None
    if rail_priority:
        rp_share = min(rp_share, 1.0)
        rp_total = float(sum(g["qty"] for g in groups.values()))

        def _is_w(pair):
            gid, rcd = pair
            return next(rp for rp, _ in gi[gid]["feasible"] if rp.rcd == rcd).trans_mode == "W"

        rail_expr = _p.lpSum(v for k, v in x.items() if _is_w(k))
        orig_obj = prob.objective
        prob.setObjective(-rail_expr)          # 第一段：max 铁路台数
        prob.solve(solver)
        r_star = int(round(sum((v.value() or 0) for k, v in x.items() if _is_w(k))))
        if rp_share > 1e-9 and r_star + 1e-6 < rp_share * rp_total:
            res.solve_end = datetime.now()
            res.solve_status = "INFEASIBLE"
            res.message = (f"铁路优先不可行：铁路最多只能安排 {r_star:,} 台"
                           f"（占比 {r_star / rp_total:.1%}），达不到要求的 {rp_share:.0%}。"
                           f"请把「铁路占比至少」调低，或放开其他约束后重试。")
            return res
        prob += _p.LpConstraint(e=rail_expr, sense=_p.LpConstraintGE,
                                name="railprio", rhs=r_star)
        prob.setObjective(orig_obj)            # 第二段：锁定 R*，min 成本
        prob.solve(solver)
        rp_applied = {"min_share": rp_share, "rail_target": r_star, "total": rp_total}
    else:
        prob.solve(solver)
    cons_status, cons_notes = "SATISFIED", []
    if cons and prob.status == -1:          # INFEASIBLE
        if policy == "relax_with_flag" and cons_added:
            # 宽松策略：摘掉硬约束重解，如实标记 RELAXED（不假装满足）
            for name in cons_added:
                prob.constraints.pop(name, None)
            cons_notes.append("硬约束无解，按 relax_with_flag 摘除后重解")
            cons_status = "RELAXED"
            prob.solve(solver)
        else:
            cons_status = "INFEASIBLE"
            cons_notes.append("硬约束无解且 policy=fail（如需降级请传 relax_with_flag）")
    if cons:
        res.constraint_report = _constraint_report("guaranteed", policy, cons_status,
                                                   active_defs, cons_notes)
    status = _p.LpStatus[prob.status]

    # ── 回填订单级决策（组内多条路由分摊时按偏移顺序取，防止切片覆盖） ──
    order_dec: dict[str, tuple[RoutePlan, datetime]] = {}
    got_offset: dict[str, int] = {}
    for (gid, rcd), v in x.items():
        qty = int(round(v.value() or 0))
        if qty <= 0:
            continue
        rp = next(rp for rp, _ in gi[gid]["feasible"] if rp.rcd == rcd)
        start = got_offset.get(gid, 0)
        for o in gi[gid]["orders"][start:start + qty]:
            arr = gi[gid]["dispatch"] + timedelta(days=rp.otd_days)
            order_dec[o.order_code] = (rp, arr)
        got_offset[gid] = start + qty
    group_leftover: list[tuple[dict, str]] = []
    for gid, g in gi.items():
        got = sum(1 for o in g["orders"] if o.order_code in order_dec)
        if got < g["qty"]:
            group_leftover.append((g, f"{got}/{g['qty']}"))

    for o in ds.orders:
        hit = order_dec.get(o.order_code)
        if hit:
            rp, arr = hit
            deadline = deadline_of(o, deadline_mode)
            res.assigned.append(Decision(
                order_code=o.order_code, rcd=rp.rcd, rc=rp.rc,
                trans_mode=rp.trans_mode, split=len(rp.segments),
                kilo=rp.kilo, otd_days=rp.otd_days, cost=rp.cost,
                planned_src_out_time=o.earliest_dispatch,
                planned_dest_in_time=arr, deadline=deadline,
                vessel_slack_hours=_slack_hours(o, arr),
                note=("容量约束下全局最优" if capacity else "MILP 全局最优")))
        else:
            pin = qctx.pins.get(o.order_code) or {}
            pin_rcd = pin.get("rcd") if pin.get("pin_mode") == "PIN" else ""
            gkey = (o.src_wh, o.dest_wh,
                    o.earliest_dispatch.strftime("%Y%m%d") if o.earliest_dispatch else "",
                    deadline_of(o, deadline_mode).strftime("%Y%m%d") if deadline_of(o, deadline_mode) else "",
                    pin_rcd or "")
            g = groups[gkey]
            cands = _candidates(od_routes, o)
            if not cands:
                info = explain(o, [], [], qctx, None, None)
                res.unassigned.append(_trace_unassigned(Unassigned(
                    o.order_code, o.vesselvoyage, info["reason_code"], info["detail"],
                    0, 0, "", None, None, None, info["suggestion"]), info))
            elif o.earliest_dispatch is None or deadline_of(o, deadline_mode) is None:
                res.unassigned.append(_missing_schedule_of(o, cands))
            elif not g.get("feasible"):
                # 全部候选被资格判定拦掉：主因 + 环节 + 字段 + 值 + 人话（三档同一份）
                fastest = min(cands, key=lambda r: (r.otd_days, r.cost))
                arr = o.earliest_dispatch + timedelta(days=fastest.otd_days)
                gap = round((arr - deadline_of(o, deadline_mode)).total_seconds() / 3600, 2)
                info = explain(o, cands, g.get("blocked") or [], qctx,
                               o.earliest_dispatch, deadline_of(o, deadline_mode), gap_hours=gap)
                res.unassigned.append(_trace_unassigned(Unassigned(
                    o.order_code, o.vesselvoyage, info["reason_code"], info["detail"],
                    len(cands), 0, fastest.rcd, fastest.cost, fastest.otd_days,
                    -gap, info["suggestion"]), info))
            else:
                feas = g["feasible"][0]
                arr = o.earliest_dispatch + timedelta(days=feas[0].otd_days)
                slack = _slack_hours(o, arr)
                gate = _cap_gate_of(o, feas[0], o.earliest_dispatch, city_caps, ds, g["qty"])
                u = Unassigned(
                    o.order_code, o.vesselvoyage, "CAP_LIMIT",
                    "",   # G2：文案按真实拒因拼（_cap_desc_of），none 不冒充运力不足
                    len(cands), len(g["feasible"]), feas[0].rcd, feas[0].cost,
                    feas[0].otd_days, slack,
                    "增开铁路班列 / 部分改公路直发 / 前移就绪日期", **gate)
                u.reason_desc = _cap_desc_of(u)
                u = _apply_cap_trace(u)
                res.unassigned.append(u)

    _apply_city_caps(res, ds, city_caps,
                     [(d.order_code, usable[d.rcd]) for d in res.assigned if d.rcd in usable])
    res.solve_end = datetime.now()
    res.total_cost = round(sum(d.cost for d in res.assigned), 2)
    res.total_kilo = round(sum(d.kilo or 0 for d in res.assigned), 1)
    res.total_otd_days = round(sum(d.otd_days for d in res.assigned), 1)
    served, unserved = len(res.assigned), len(res.unassigned)
    res.solve_status = "OPTIMAL" if unserved == 0 else ("FEASIBLE" if served else "INFEASIBLE")
    if capacity or cc_cons:
        stns = sorted({st for st, _, _, _ in cap_cons})
        res.message = (f"MILP({status}) 容量场景：{len(cap_cons)} 条站台×日约束"
                       f"（实际受限站台 {len(stns)} 个：{'、'.join(stns)}）"
                       + (f"；城市运力约束 {len(cc_cons)} 条" if cc_cons else "")
                       + f"；未安排 {unserved} 条（CAP_LIMIT 为主）；"
                       f"组数 {len(gi)} / 变量 {var_no}")
    else:
        res.message = f"MILP({status}) 无容量：组数 {len(gi)} / 变量 {var_no}；应与 A1 同解互证"
    if rp_applied:
        # G4 达成人话（放 message 终值之后，防被覆盖；rail 台数与评估 rail_share 同为 W 口径）；
        # 无下限态如实注记「无占比下限」（主人 2026-12-01 要求 4）
        rail_n = sum(1 for d in res.assigned if d.trans_mode == "W")
        total_n = len(ds.orders)
        achieved = (rail_n / total_n) if total_n else 0.0
        rp_applied["rail_done"] = rail_n
        if rp_applied["min_share"] > 1e-9:
            res.message += (f"；铁路优先：占比下限 {rp_applied['min_share']:.0%}，"
                            f"实际达成 {achieved:.1%}（铁路 {rail_n:,}/{total_n:,} 台）")
        else:
            res.message += (f"；铁路优先 · 无占比下限，已最大化铁路台数"
                            f"（铁路 {rail_n:,}/{total_n:,} 台，占比 {achieved:.1%}），成本其次")
    return res
