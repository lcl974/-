"""求解结果独立验算（对排程器输出做"第二双眼睛"复核）。

用途：把 `solve_schedule()` 交出的逐单结果 / 明细 CSV 拿回来，按**业务规则独立重算**一遍，
不看求解器怎么算的，只看结果对不对。重点验三件事：

1. **铁路三运单是否头尾相连**（`verify` 的 `CHAIN_*` / `RAIL_*` 码）
   - 站点：上一段「终点名」必须等于下一段「起点名」（`CHAIN_NODE_MISMATCH`）；
   - 时间：下一段出发不得早于上一段到达（`CHAIN_TIME_OVERLAP`）；缺口只提示（`CHAIN_TIME_GAP`）；
   - **出发时间 + 各段运输时间 = 到达时间**（`ARRIVAL_CHAIN_MISMATCH`），且
     **到达时间必须 ≤ 离港时间**（未迟到时；迟到则必须标 LATE 且小时数对得上）。
   - 铁路方案（`route.trans_mode == "W"`）必须至少含一段铁路（`RAIL_ROUTE_NO_RAIL_SEG`）；
     给 `expect_rail_legs=3` 时，段数不是 3 段、或首末段不是集疏公路 / 中段不是铁路 → 告警。
2. **时间窗 / 状态 / 成本**：发运不得早于最早可发运（含 16:00 顺延 12h）、整天顺延、
   按时/迟到与到达是否晚于离港一致、迟到小时、待装天数、停车费、运费、迟到罚、总成本逐项复算。
3. **资源**：按池键规则独立累加每台·日的占用（运力 / 库容，含城市兜底与起点仓回看），
   超出额度的池日列出（软约束，WARN）；与 `stats["slot_over"]` 对账。

不依赖求解器内部路径：池键生成、成本、时间链都在本模块重新写了一遍（只用
`entities` / `timewindow` / `SchedulePolicy` 的公开口径），池键规则与 `scheduler._slots`
显式对齐（改动时两边要一起改，单测会拦住）。

层级：
- `ERROR`：结果自相矛盾或违反硬口径（必须修）；
- `WARN`：软约束/信息（例如池日超容——本算法允许超了也分理；铁路方案段数提示）。

入口：
- **自动**：`solve_schedule(..., verify=True)` 求解完自动调用本模块，报告在 `result.verify_report`；
- `verify_schedule(result_or_items, order_routes, limits=..., ...)` → `VerifyReport`
- `waybills(items, ...)` → 运单级明细（每段一张运单，带前段衔接状态与离港余量）
- `items_from_csv(path)` → 读回 `求解明细_*.csv`（对历史产出做事后验算）
"""
from __future__ import annotations

import csv
import math
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Iterable, Mapping, Sequence

from . import reasons as R
from .entities import MODE_LABELS, Order, Route, Segment
from .capacity import ResourceCapacity
from .scheduler import (
    ScheduleItem, SchedulePolicy, ScheduleResult,
    STATUS_LATE, STATUS_ON_TIME, STATUS_UNASSIGNED,
    REASON_LATE, REASON_CAP_OVER, REASON_STO_OVER,
    _ord,
)
from .timewindow import resolve_window

ERROR = "ERROR"
WARN = "WARN"

ZERO = Decimal("0")
TOL_DAYS = 0.011      # 天容差：段时效之和四舍五入到 0.01 天（约 16 分钟）
TOL_HOURS = 0.05      # 小时容差：迟到小时两位小数
TOL_MONEY = Decimal("0.01")
_DAY_S = 86400.0

CHECK_LABELS = {
    # 覆盖
    "COVERAGE_MISSING": "输入订单没有对应结果（丢单）",
    "COVERAGE_DUPLICATE": "同一订单出现多条结果（重单）",
    "EXTRA_ITEM": "结果里的订单不在输入中",
    "STATUS_UNKNOWN": "状态取值非法（应为 ON_TIME / LATE / UNASSIGNED）",
    "UNASSIGNED_NO_REASON": "未安排却没有原因码",
    "UNASSIGNED_HAS_ROUTE": "未安排却带了路线",
    # 路线
    "ASSIGNED_NO_ROUTE": "已安排却没有路线",
    "ROUTE_NOT_IN_CANDIDATES": "选中的方案不在该单的候选路线里",
    "MODE_NOT_ALLOWED": "选的运输方式不在策略允许集合内",
    "ROUTE_NO_SEGMENTS": "路线没有任何运输段",
    # 运单串联（核心）
    "SEG_SEQ_BAD": "段序号不是 1..N 连续",
    "CHAIN_NODE_MISMATCH": "运单头尾不相连：上一段终点 ≠ 下一段起点",
    "CHAIN_CITY_MISMATCH": "相邻段城市不一致（站点名相同但城市不同）",
    "CHAIN_TIME_OVERLAP": "时间倒挂：下一段出发早于上一段到达",
    "CHAIN_TIME_GAP": "衔接留空：下一段出发晚于上一段到达",
    "CHAIN_ENDPOINTS": "逐段实际时间与结果的发运/到达时间对不上",
    "SEG_OTD_NEGATIVE": "段时效为负",
    "SEG_OTD_NONPOS": "段时效为 0 天",
    "OTD_SUM_MISMATCH": "各段时效之和 ≠ 方案全程时效",
    "ARRIVAL_CHAIN_MISMATCH": "出发时间 + 各段运输时间 ≠ 结果到达时间",
    "RAIL_ROUTE_NO_RAIL_SEG": "铁路方案里没有任何铁路段",
    "RAIL_LEG_COUNT": "铁路方案段数不等于期望运单数",
    "RAIL_LEG_SHAPE": "铁路三运单结构异常（应为 公路短驳 → 铁路干线 → 公路配送）",
    # 时间窗 / 状态
    "DISPATCH_MISSING": "已安排却没有发运时间",
    "ARRIVAL_MISSING": "已安排却没有到达时间",
    "DISPATCH_BEFORE_WINDOW": "发运时间早于最早可发运时刻（含 16:00 顺延）",
    "DISPATCH_NOT_DAY_ALIGNED": "发运时间不是整天顺延（偏离 16:00 顺延口径）",
    "SHIFTED_DAYS_MISMATCH": "顺延天数与发运日不符",
    "DEADLINE_DRIFT": "结果的截止时间与订单离港时间口径不符",
    "STATUS_MISMATCH": "按时/迟到 与 到达是否晚于离港 不符",
    "LATE_HOURS_MISMATCH": "迟到小时数算错",
    "REASON_MISMATCH": "原因码与迟到/过船期/超容状态不符",
    # 成本
    "FREIGHT_MISMATCH": "运费 ≠ 路线成本（逐段成本之和）",
    "HOLDING_DAYS_MISMATCH": "到港待装天数算错",
    "HOLDING_COST_MISMATCH": "停车费 ≠ 单价 × 待装天数",
    "LATE_PENALTY_MISMATCH": "迟到罚金算错",
    "OVERFLOW_PENALTY_MISMATCH": "超容罚金算错",
    "CONGESTION_COST_NEGATIVE": "拥挤加价为负",
    "CONGESTION_COST_ODD": "拥挤加价不是档位 × 加价基数",
    "TOTAL_COST_MISMATCH": "总成本 ≠ 运费+停车+拥挤+迟到罚+超容罚+车皮废位",
    "RAIL_WASTE_MISMATCH": "车皮废位分摊算错（车皮固定价=290×单台价，按 TPL·发运日累计）",
    "RAIL_BATCH_MISMATCH": "车皮批号/车皮数与 TPL·发运日累计不符",
    "USAGE_TRACE_MISMATCH": "逐单占用明细与独立复算不一致",
    # 资源 / 汇总
    "SLOT_OVER_CAPACITY": "池日超运力（软约束，允许但需列明）",
    "SLOT_OVER_STORAGE": "池日超库容（软约束，允许但需列明）",
    "STATS_MISMATCH": "汇总指标与逐单复算不一致",
}


@dataclass(frozen=True)
class Violation:
    level: str
    code: str
    order_code: str = ""
    message: str = ""

    def as_dict(self) -> dict:
        return {"level": self.level, "code": self.code, "order_code": self.order_code,
                "label": CHECK_LABELS.get(self.code, self.code), "message": self.message}


@dataclass
class VerifyReport:
    checked_orders: int = 0
    errors: list[Violation] = field(default_factory=list)
    warnings: list[Violation] = field(default_factory=list)
    summary: dict = field(default_factory=dict)
    elapsed_s: float = 0.0
    sample_limit: int = 10

    def add(self, level: str, code: str, order_code: str = "", message: str = "") -> None:
        (self.errors if level == ERROR else self.warnings).append(
            Violation(level, code, order_code, message))

    @property
    def ok(self) -> bool:
        return not self.errors

    def _by_code(self, vs: Sequence[Violation]) -> dict:
        counts: Counter = Counter()
        samples: dict[str, list[dict]] = {}
        for v in vs:
            counts[v.code] += 1
            bucket = samples.setdefault(v.code, [])
            if len(bucket) < self.sample_limit:
                bucket.append({"order_code": v.order_code, "message": v.message})
        return {code: {"count": counts[code], "label": CHECK_LABELS.get(code, code),
                       "samples": samples[code]}
                for code in sorted(counts, key=lambda c: (-counts[c], c))}

    def as_dict(self) -> dict:
        return {
            "ok": self.ok,
            "checked_orders": self.checked_orders,
            "error_count": len(self.errors),
            "warn_count": len(self.warnings),
            "errors": self._by_code(self.errors),
            "warnings": self._by_code(self.warnings),
            "summary": self.summary,
            "elapsed_s": round(self.elapsed_s, 3),
        }

    def to_text(self) -> str:
        lines = []
        lines.append(f"验算结论：{'通过（无 ERROR）' if self.ok else '不通过'}"
                     f"——检查 {self.checked_orders} 单，ERROR {len(self.errors)} 条，"
                     f"WARN {len(self.warnings)} 条（{self.elapsed_s:.2f}s）")
        for title, vs in (("ERROR", self.errors), ("WARN", self.warnings)):
            if not vs:
                continue
            lines.append(f"[{title}]")
            for code, info in self._by_code(vs).items():
                lines.append(f"  {code} ×{info['count']}  {info['label']}")
                for s in info["samples"][:3]:
                    who = f" {s['order_code']}" if s["order_code"] else ""
                    if s["message"]:
                        lines.append(f"      -{who} {s['message']}")
        sm = self.summary or {}
        if sm:
            lines.append("[摘要]")
            for k in ("orders", "assigned", "on_time", "late", "unassigned",
                      "waybills", "rail_orders", "rail_leg_count_hist",
                      "resource", "gaps", "fallbacks"):
                if k in sm:
                    lines.append(f"  {k}: {sm[k]}")
        return "\n".join(lines)


# ---------------------------------------------------------------- 运单（逐段）视图

def segment_times(item: ScheduleItem, route: Route | None = None,
                  leg_times: Sequence[tuple[datetime, datetime]] | None = None
                  ) -> list[tuple[Segment, datetime, datetime]]:
    """把一单拆成「运单级」时间链：`[(段, 出发, 到达), ...]`。

    默认按 `发运时刻 + 逐段时效累加` 重算（段与段首尾严格相接）；
    给了 `leg_times`（外部逐段实际时间）就直接用，不再重算。
    """
    route = route or item.route
    if route is None or item.dispatch is None:
        return []
    if leg_times is not None:
        out = []
        for seg, pair in zip(route.segments, leg_times):
            out.append((seg, pair[0], pair[1]))
        return out
    t = item.dispatch
    out = []
    for seg in route.segments:
        end = t + timedelta(days=float(seg.otd_days))
        out.append((seg, t, end))
        t = end
    return out


def waybills(items: Iterable[ScheduleItem], *,
             leg_times: Mapping[str, Sequence[tuple[datetime, datetime]]] | None = None,
             routes_by_code: Mapping[str, Mapping[str, Route]] | None = None
             ) -> list[dict]:
    """逐段运单明细（每段一行）。适合导 CSV 给业务核对「三个运单头尾相连」。

    `routes_by_code`：CSV 读回的结果（route 只有 rcd 占位）用它按 rcd 补回完整路线。
    """
    rows: list[dict] = []
    leg_times = leg_times or {}
    for it in items:
        if it.route is None or it.dispatch is None or it.status == STATUS_UNASSIGNED:
            continue
        route = it.route
        if not route.segments and routes_by_code:
            route = routes_by_code.get(it.order_code, {}).get(route.rcd, route)
        chain = segment_times(it, route=route, leg_times=leg_times.get(it.order_code))
        prev_end: datetime | None = None
        for i, (seg, start, end) in enumerate(chain):
            if prev_end is None:
                link = "START"
            elif start > prev_end:
                link = "GAP"
            elif start < prev_end:
                link = "OVERLAP"
            else:
                link = "OK"
            slack_h = ((it.deadline - end).total_seconds() / 3600.0
                       if it.deadline is not None else None)
            rows.append({
                "order_code": it.order_code,
                "waybill_no": f"{it.order_code}-S{i + 1}",
                "leg_seq": i + 1,
                "leg_count": len(chain),
                "trans_mode": (seg.trans_mode or "").upper(),
                "mode_cn": MODE_LABELS.get((seg.trans_mode or "").upper(), seg.trans_mode),
                "src_name": seg.src_name,
                "dest_name": seg.dest_name,
                "line_code": seg.line_code,
                "depart": start.isoformat(),
                "arrive": end.isoformat(),
                "otd_days": seg.otd_days,
                "cost": str(seg.cost),
                "link": link,
                "gap_hours": (0.0 if prev_end is None
                              else round((start - prev_end).total_seconds() / 3600.0, 3)),
                "deadline": it.deadline.isoformat() if it.deadline is not None else "",
                "slack_hours": None if slack_h is None else round(slack_h, 2),
                "before_deadline": (it.deadline is None or end <= it.deadline),
                "order_status": it.status,
            })
            prev_end = end
    return rows


WAYBILL_CSV_COLS = ["order_code", "waybill_no", "leg_seq", "leg_count", "trans_mode",
                    "mode_cn", "src_name", "dest_name", "line_code", "depart", "arrive",
                    "otd_days", "cost", "link", "gap_hours", "deadline", "slack_hours",
                    "before_deadline", "order_status"]


def write_waybills_csv(rows: Sequence[dict], path: str | Path) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=WAYBILL_CSV_COLS)
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") for k in WAYBILL_CSV_COLS})


# ---------------------------------------------------------------- 明细 CSV 读回

def _dt(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return None


def items_from_csv(path: str | Path) -> list[ScheduleItem]:
    """读回 `求解明细_*.csv`（与 `run_v11_benchmark.write_csv` 列一致）。

    读回的 `route` 只带 rcd 占位（无段），验算时会按 rcd 去候选路线里补；
    没有的字段（usage / worst_overflow）按空处理，相应检查跳过。
    """
    out: list[ScheduleItem] = []
    with open(path, encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            rcd = (row.get("rcd") or "").strip()
            route = (Route(rcd=rcd, trans_mode=(row.get("trans_mode") or "").strip())
                     if rcd else None)
            reasons = [x for x in (row.get("reasons") or "").split("|") if x]
            out.append(ScheduleItem(
                order_code=(row.get("order_code") or "").strip(),
                status=(row.get("status") or "").strip(),
                route=route,
                dispatch=_dt(row.get("dispatch")),
                arrival=_dt(row.get("arrival")),
                deadline=_dt(row.get("deadline")),
                shifted_days=int(float(row.get("shifted_days") or 0)),
                late_hours=float(row.get("late_hours") or 0.0),
                holding_days=int(float(row.get("holding_days") or 0)),
                freight=Decimal(row.get("freight") or "0"),
                holding_cost=Decimal(row.get("holding_cost") or "0"),
                congestion_cost=Decimal(row.get("congestion_cost") or "0"),
                late_penalty=Decimal(row.get("late_penalty") or "0"),
                overflow_capacity=float(row.get("overflow_capacity") or 0.0),
                overflow_storage=float(row.get("overflow_storage") or 0.0),
                overflow_penalty=Decimal(row.get("overflow_penalty") or "0"),
                total_cost=Decimal(row.get("total_cost") or "0"),
                rail_batch=(row.get("rail_batch") or ""),
                rail_wagons=int(float(row.get("rail_wagons") or 0)),
                rail_waste_cost=Decimal(row.get("rail_waste_cost") or "0"),
                reasons=tuple(reasons),
                detail=row.get("detail") or "",
            ))
    return out


# ---------------------------------------------------------------- 资源独立复算

def _pool_map(limits: Mapping | None, book=None) -> dict[str, ResourceCapacity] | None:
    if limits is None and book is not None:
        limits = getattr(book, "pools", None)
    if limits is None:
        return None
    out: dict[str, ResourceCapacity] = {}
    for key, val in limits.items():
        if isinstance(val, ResourceCapacity):
            out[str(key)] = val
        else:
            out[str(key)] = ResourceCapacity(key=str(key), limit=None if val is None else float(val))
    return out


def _applies(pool: ResourceCapacity, day: date) -> bool:
    if pool.limit is None:
        return True
    return pool.applies_on(day)


def _resolve_pool(pools: dict[str, ResourceCapacity], key: str, fb: str | None,
                  day: date) -> tuple[str | None, float | None]:
    """仓级（有数据且当天生效）→ 城市级（有数据且当天生效）→ 未配置（缺口）。"""
    for k in (key, fb):
        if not k:
            continue
        p = pools.get(k)
        if p is not None and _applies(p, day):
            return k, p.limit
    return None, None


def _item_requirements(order: Order, route: Route, dispatch: datetime, arrival: datetime,
                       deadline: datetime | None, policy: SchedulePolicy
                       ) -> list[tuple[str, str, str | None, int, float]]:
    """一单要占的池（独立实现，口径与 scheduler._slots 对齐）：
    `(kind, key, fallback_key, day_ordinal, qty)`。
    """
    qty = float(order.quantity or 1.0)
    out: list[tuple[str, str, str | None, int, float]] = []
    for seg, (a, b) in zip(route.segments, route.offsets()):
        sday = _ord(dispatch + timedelta(days=float(a)))
        eday = _ord(dispatch + timedelta(days=float(b)))
        if seg.line_code:
            out.append(("capacity", f"line:{route.rcd}:{seg.line_code}", None, sday, qty))
        if seg.src_name:
            city = seg.src_city or order.src_city
            fb = f"city-point:{city}" if city else None
            out.append(("capacity", f"point:{seg.src_name}", fb, sday, qty))
        if seg.dest_name:
            city = seg.dest_city or order.dest_city
            fb = f"city-point:{city}" if city else None
            out.append(("capacity", f"point:{seg.dest_name}", fb, eday, qty))
        if (seg.trans_mode or "").upper() == "R":
            city = seg.src_city or order.src_city
            if city:
                out.append(("capacity", f"city-road:{city}", None, sday, qty))
    # 库容①：起点仓待发（发运日前 lookback 天，不早于可发运时刻）
    look = max(0, int(policy.storage_lookback_days))
    src_wh = order.src_wh or (route.segments[0].src_name if route.segments else "")
    if look and src_wh and order.available_time is not None:
        key = f"storage:{src_wh}"
        fb = f"city-storage:{order.src_city}" if order.src_city else None
        d_start = max(_ord(order.available_time), _ord(dispatch) - look)
        d_end = _ord(dispatch) - 1
        for d in range(d_start, d_end + 1):
            out.append(("storage", key, fb, d, qty))
    # 库容②：目的仓到港待装（到达日 → 离港前一日；迟到的区间为空）
    dest_wh = route.dest or order.dest_wh
    if dest_wh and deadline is not None:
        key = f"storage:{dest_wh}"
        fb = f"city-storage:{order.dest_city}" if order.dest_city else None
        for d in range(_ord(arrival), _ord(deadline)):
            out.append(("storage", key, fb, d, qty))
    return out


def _recompute_resources(items, orders, routes_by_code, pools, policy):
    """独立累加池日占用 → 超容池日与逐单占用回执。"""
    usage: dict[tuple[str, int], float] = defaultdict(float)
    limits: dict[tuple[str, int], float | None] = {}
    kind_of: dict[str, str] = {}
    per_item: dict[str, dict[tuple[str, int], float]] = {}
    for it in items:
        if it.status == STATUS_UNASSIGNED or it.route is None or it.dispatch is None:
            continue
        o = orders.get(it.order_code)
        if o is None:
            continue
        route = it.route
        if not route.segments:
            route = routes_by_code.get(it.order_code, {}).get(route.rcd)
            if route is None:
                continue
        arrival = it.arrival or (it.dispatch + timedelta(days=float(route.otd_days)))
        w = resolve_window(o, hard=False, mode=policy.deadline_mode,
                           cutoff_hour=policy.late_cutoff_hour,
                           shift_hours=policy.late_shift_hours)
        mine: dict[tuple[str, int], float] = defaultdict(float)
        for kind, key, fb, day_o, qty in _item_requirements(o, route, it.dispatch, arrival,
                                                             w.deadline, policy):
            pool, lim = _resolve_pool(pools, key, fb, date.fromordinal(day_o))
            if pool is None:
                continue
            usage[(pool, day_o)] += qty
            limits[(pool, day_o)] = lim
            kind_of[pool] = kind
            if kind == "capacity":
                mine[(pool, day_o)] += qty
        per_item[it.order_code] = mine

    over_cap = over_sto = 0.0
    over_rows: list[dict] = []
    for (pool, day_o), q in usage.items():
        lim = limits.get((pool, day_o))
        if lim is None:
            continue
        ex = q - lim
        if ex > 1e-9:
            if kind_of.get(pool) == "capacity":
                over_cap += ex
                code = "SLOT_OVER_CAPACITY"
            else:
                over_sto += ex
                code = "SLOT_OVER_STORAGE"
            over_rows.append({"code": code, "pool": pool, "day": date.fromordinal(day_o).isoformat(),
                              "used": round(q, 2), "limit": lim, "over": round(ex, 2)})
    return {"usage": usage, "over_cap": round(over_cap, 2), "over_sto": round(over_sto, 2),
            "over_rows": over_rows, "per_item": per_item}


# ---------------------------------------------------------------- 主验算

def verify_schedule(result, order_routes, *, limits: Mapping | None = None, book=None,
                    policy: SchedulePolicy | None = None, expect_rail_legs: int | None = None,
                    leg_times: Mapping[str, Sequence[tuple[datetime, datetime]]] | None = None,
                    tol_days: float = TOL_DAYS, sample_limit: int = 10,
                    check_resources: bool = True) -> VerifyReport:
    """对排程结果做全量复算。

    - `result`：`ScheduleResult` 或 `list[ScheduleItem]`；
    - `order_routes`：与求解输入同口径的 `[(Order, [Route, ...]), ...]`；
    - `limits` / `book`：资源额度（缺省则不查资源，summary.resource.checked = False）；
    - `expect_rail_legs`：铁路方案期望段数（业务口径=3 张运单：短驳→干线→配送）；None=不查段数；
    - `leg_times`：可选的逐单逐段实际时间 `{order_code: [(出发, 到达), ...]}`（给了就按它核衔接）；
    - `check_resources=False`：跳过资源复算（只看单证自洽时用）。
    """
    t0 = time.perf_counter()
    if isinstance(result, ScheduleResult):
        items = list(result.items)
        stats = result.stats
        policy = policy or result.policy
    elif hasattr(result, "items") and hasattr(result, "stats"):
        items = list(result.items)
        stats = result.stats
        policy = policy or getattr(result, "policy", None)
    else:
        items = list(result)
        stats = None
    policy = policy or SchedulePolicy()
    rep = VerifyReport(sample_limit=sample_limit)

    orders: dict[str, Order] = {}
    routes_by_code: dict[str, dict[str, Route]] = {}
    dup_input = 0
    for pair in order_routes or ():
        o, routes = pair
        if o.order_code in orders:
            dup_input += 1
        orders[o.order_code] = o
        routes_by_code[o.order_code] = {r.rcd: r for r in (routes or ())}

    by_code: dict[str, list[ScheduleItem]] = defaultdict(list)
    for it in items:
        by_code[it.order_code].append(it)

    # ---- 覆盖 ----
    for code in orders:
        n = len(by_code.get(code, []))
        if n == 0:
            rep.add(ERROR, "COVERAGE_MISSING", code, "输入里有这单，结果里没有")
        elif n > 1:
            rep.add(ERROR, "COVERAGE_DUPLICATE", code, f"同一单出现 {n} 条结果")
    for code in by_code:
        if code not in orders:
            rep.add(ERROR, "EXTRA_ITEM", code, "结果里的订单不在输入里")

    # ---- 逐单 ----
    assigned = on_time = late = unassigned = 0
    sum_freight = sum_hold = sum_cong = sum_late_pen = sum_over_pen = ZERO
    sum_total = ZERO
    sum_late_h = 0.0
    sum_hold_days = 0
    mode_cnt: Counter = Counter()
    leg_hist: Counter = Counter()
    over_reason = 0
    sum_cap_share = 0.0
    sum_sto_share = 0.0
    waybill_total = 0
    usage_trace_checked = 0

    for code, o in orders.items():
        its = by_code.get(code) or []
        if not its:
            continue
        rep.checked_orders += 1
        it = its[0]
        w = resolve_window(o, hard=False, mode=policy.deadline_mode,
                           cutoff_hour=policy.late_cutoff_hour,
                           shift_hours=policy.late_shift_hours)
        if it.status not in (STATUS_ON_TIME, STATUS_LATE, STATUS_UNASSIGNED):
            rep.add(ERROR, "STATUS_UNKNOWN", code, f"status={it.status!r}")
            continue

        if it.status == STATUS_UNASSIGNED:
            unassigned += 1
            if it.route is not None:
                rep.add(ERROR, "UNASSIGNED_HAS_ROUTE", code, f"未安排却带路线 {it.route.rcd}")
            if not it.reasons:
                rep.add(ERROR, "UNASSIGNED_NO_REASON", code, "未安排但 reasons 为空")
            continue

        assigned += 1
        # 截单口径：结果里的 deadline 必须与订单按策略解析的一致
        if (w.deadline is None) != (it.deadline is None):
            rep.add(ERROR, "DEADLINE_DRIFT", code,
                    f"结果 deadline={it.deadline} 与订单离港口径 {w.deadline} 不一致")
        elif (w.deadline is not None and it.deadline is not None
              and abs((it.deadline - w.deadline).total_seconds()) > 1.0):
            rep.add(ERROR, "DEADLINE_DRIFT", code,
                    f"结果 deadline={it.deadline:%Y-%m-%d %H:%M} 与订单离港 "
                    f"{w.deadline:%Y-%m-%d %H:%M} 不一致")

        # 路线：优先用结果自带的完整路线（段），CSV 读回只有 rcd 占位时按候选补
        if it.route is None:
            rep.add(ERROR, "ASSIGNED_NO_ROUTE", code, "已安排但 route 为空")
            continue
        cands = routes_by_code.get(code, {})
        rcd = it.route.rcd
        if it.route.segments:
            route = it.route
            if rcd not in cands:
                rep.add(ERROR, "ROUTE_NOT_IN_CANDIDATES", code,
                        f"选中的方案 {rcd} 不在该单候选路线里")
        else:
            route = cands.get(rcd)
            if route is None:
                rep.add(ERROR, "ROUTE_NOT_IN_CANDIDATES", code,
                        f"结果方案 {rcd} 不在该单候选路线里")
                continue
        if (route.trans_mode or "").upper() not in tuple(
                m.upper() for m in policy.allowed_modes):
            rep.add(ERROR, "MODE_NOT_ALLOWED", code, f"方式 {route.trans_mode} 不在允许集合")
        mode_cnt[(route.trans_mode or "").upper()] += 1
        waybill_total += len(route.segments)

        dispatch, arrival, deadline = it.dispatch, it.arrival, w.deadline
        # 发运时刻：不得早于最早可发运；必须整天顺延
        if dispatch is None:
            rep.add(ERROR, "DISPATCH_MISSING", code, "已安排但 dispatch 为空")
        elif w.dispatch is not None:
            delta_s = (dispatch - w.dispatch).total_seconds()
            if delta_s < -1.0:
                rep.add(ERROR, "DISPATCH_BEFORE_WINDOW", code,
                        f"发运 {dispatch:%Y-%m-%d %H:%M} 早于最早可发运 "
                        f"{w.dispatch:%Y-%m-%d %H:%M}")
            else:
                rem = delta_s % _DAY_S
                if abs(rem) > 1.0 and abs(_DAY_S - rem) > 1.0:
                    rep.add(ERROR, "DISPATCH_NOT_DAY_ALIGNED", code,
                            f"发运 {dispatch:%Y-%m-%d %H:%M} 与最早可发运 "
                            f"{w.dispatch:%Y-%m-%d %H:%M} 不是整天差（差 {delta_s / 3600:.1f} 小时）")
                shifted = int(round(delta_s / _DAY_S))
                if it.shifted_days != shifted:
                    rep.add(ERROR, "SHIFTED_DAYS_MISMATCH", code,
                            f"shifted_days={it.shifted_days}，按发运日应为 {shifted}")

        # ---- 运单链（核心）----
        segs = route.segments
        chain_end: datetime | None = None
        if not segs:
            rep.add(ERROR, "ROUTE_NO_SEGMENTS", code, "路线没有段")
        else:
            seqs = [s.seq for s in segs]
            if seqs != list(range(1, len(segs) + 1)):
                rep.add(ERROR, "SEG_SEQ_BAD", code, f"段序号 {seqs}，应为 1..{len(segs)}")
            for i in range(len(segs) - 1):
                a, b = segs[i], segs[i + 1]
                if a.dest_name and b.src_name and a.dest_name != b.src_name:
                    rep.add(ERROR, "CHAIN_NODE_MISMATCH", code,
                            f"第{i + 1}段止于「{a.dest_name}」，第{i + 2}段却从"
                            f"「{b.src_name}」出发（头尾不相连）")
                elif (a.dest_name and b.src_name and a.dest_name == b.src_name
                      and a.dest_city and b.src_city and a.dest_city != b.src_city):
                    rep.add(WARN, "CHAIN_CITY_MISMATCH", code,
                            f"第{i + 1}/{i + 2}段站点名同为「{a.dest_name}」但城市不同 "
                            f"（{a.dest_city} vs {b.src_city}）")
            offs = route.offsets()
            for i in range(len(offs) - 1):
                gap = offs[i + 1][0] - offs[i][1]
                if gap < -1e-9:
                    rep.add(ERROR, "CHAIN_TIME_OVERLAP", code,
                            f"第{i + 2}段比第{i + 1}段早出发 {-gap:g} 天（时间倒挂）")
                elif gap > 1e-9:
                    rep.add(WARN, "CHAIN_TIME_GAP", code,
                            f"第{i + 1}段到达后空等 {gap:g} 天才接第{i + 2}段")
            cum = 0.0
            for i, s in enumerate(segs):
                od = float(s.otd_days)
                if od < -1e-9:
                    rep.add(ERROR, "SEG_OTD_NEGATIVE", code,
                            f"第{i + 1}段时效 {od} 天为负")
                elif od == 0:
                    rep.add(WARN, "SEG_OTD_NONPOS", code, f"第{i + 1}段时效为 0 天")
                cum += od
            if abs(float(route.otd_days) - round(cum, 2)) > tol_days:
                rep.add(ERROR, "OTD_SUM_MISMATCH", code,
                        f"各段时效之和 {cum:g} 天 ≠ 方案 otd {route.otd_days:g} 天")

            # 铁路：必须含铁路段；段数/三运单结构提示
            rail_idx = [i for i, s in enumerate(segs) if (s.trans_mode or "").upper() == "W"]
            if (route.trans_mode or "").upper() == "W" and not rail_idx:
                rep.add(ERROR, "RAIL_ROUTE_NO_RAIL_SEG", code,
                        f"方案 {rcd} 主方式为铁路 W，但段里没有 W 段")
            if rail_idx:
                leg_hist[str(len(segs))] += 1
                if expect_rail_legs is not None and len(segs) != expect_rail_legs:
                    rep.add(WARN, "RAIL_LEG_COUNT", code,
                            f"方案 {rcd} 有 {len(segs)} 段运单，业务期望 {expect_rail_legs} 段"
                            f"（短驳公路→铁路干线→配送公路）")
                if expect_rail_legs == 3 and len(segs) == 3:
                    m0 = (segs[0].trans_mode or "").upper()
                    m1 = (segs[1].trans_mode or "").upper()
                    m2 = (segs[2].trans_mode or "").upper()
                    if m1 != "W" or m0 == "W" or m2 == "W":
                        rep.add(WARN, "RAIL_LEG_SHAPE", code,
                                f"方案 {rcd} 三段方式为 {m0}/{m1}/{m2}，"
                                f"期望 集疏(R或S) → 铁路(W) → 配送(R或S)")

            # 时间链：出发 + 各段运输时间 = 到达（可选：按外部逐段实际时间核）
            if dispatch is not None:
                lt = (leg_times or {}).get(code)
                if lt is not None:
                    if len(lt) != len(segs):
                        rep.add(ERROR, "CHAIN_ENDPOINTS", code,
                                f"逐段实际时间 {len(lt)} 段 ≠ 路线 {len(segs)} 段")
                    else:
                        if abs((lt[0][0] - dispatch).total_seconds()) > 1.0:
                            rep.add(ERROR, "CHAIN_ENDPOINTS", code,
                                    f"首段出发 {lt[0][0]:%m-%d %H:%M} ≠ 发运时间 "
                                    f"{dispatch:%m-%d %H:%M}")
                        for i, (s, e) in enumerate(lt):
                            if e < s:
                                rep.add(ERROR, "CHAIN_TIME_OVERLAP", code,
                                        f"第{i + 1}段到达 {e:%m-%d %H:%M} 早于出发 "
                                        f"{s:%m-%d %H:%M}")
                            if i:
                                prev_e = lt[i - 1][1]
                                if s < prev_e:
                                    rep.add(ERROR, "CHAIN_TIME_OVERLAP", code,
                                            f"第{i + 1}段 {s:%m-%d %H:%M} 早于第{i}段到达 "
                                            f"{prev_e:%m-%d %H:%M}（车还没到就发了）")
                                elif (s - prev_e).total_seconds() > 1.0:
                                    rep.add(WARN, "CHAIN_TIME_GAP", code,
                                            f"第{i}段到达 {prev_e:%m-%d %H:%M} 后空等 "
                                            f"{(s - prev_e).total_seconds() / 3600:.1f} 小时"
                                            f"才接第{i + 1}段")
                        chain_end = lt[-1][1]
                        if arrival is not None and abs((arrival - chain_end).total_seconds()) > 1.0:
                            rep.add(ERROR, "CHAIN_ENDPOINTS", code,
                                    f"末段到达 {chain_end:%m-%d %H:%M} ≠ 结果到达 "
                                    f"{arrival:%m-%d %H:%M}")
                else:
                    chain_end = dispatch + timedelta(days=cum)
                    if arrival is None:
                        rep.add(ERROR, "ARRIVAL_MISSING", code, "已安排但 arrival 为空")
                    elif abs((arrival - chain_end).total_seconds()) / _DAY_S > tol_days:
                        diff_d = (arrival - chain_end).total_seconds() / _DAY_S
                        rep.add(ERROR, "ARRIVAL_CHAIN_MISMATCH", code,
                                f"出发 {dispatch:%m-%d %H:%M} + 各段运输 {cum:g} 天 = "
                                f"{chain_end:%m-%d %H:%M}，但结果写到达 "
                                f"{arrival:%m-%d %H:%M}（差 {diff_d:+.2f} 天）")

        # ---- 按时/迟到 与 离港时间 ----
        end = arrival if arrival is not None else chain_end
        if deadline is None:
            if it.status == STATUS_LATE:
                rep.add(ERROR, "STATUS_MISMATCH", code, "无离港时间却标迟到")
            if it.late_hours > 1e-9:
                rep.add(ERROR, "LATE_HOURS_MISMATCH", code,
                        f"未迟到（无截单）却写了迟到 {it.late_hours:g} 小时")
        elif end is not None:
            if end <= deadline:
                if it.status == STATUS_LATE:
                    rep.add(ERROR, "STATUS_MISMATCH", code,
                            f"到达 {end:%m-%d %H:%M} ≤ 离港 {deadline:%m-%d %H:%M}，却标迟到")
                if it.late_hours > 1e-6:
                    rep.add(ERROR, "LATE_HOURS_MISMATCH", code,
                            f"到达早于/等于离港却写迟到 {it.late_hours:g} 小时")
                if R.LATE_DEADLINE in it.reasons or R.SAILING_PASSED in it.reasons:
                    rep.add(ERROR, "REASON_MISMATCH", code, "按时到达却挂了迟到/过船期原因")
            else:
                lh = (end - deadline).total_seconds() / 3600.0
                if it.status != STATUS_LATE:
                    rep.add(ERROR, "STATUS_MISMATCH", code,
                            f"到达 {end:%m-%d %H:%M} 晚于离港 {deadline:%m-%d %H:%M} "
                            f"{lh:.1f} 小时，却标按时")
                elif abs(it.late_hours - lh) > TOL_HOURS:
                    rep.add(ERROR, "LATE_HOURS_MISMATCH", code,
                            f"迟到小时写 {it.late_hours:g}，实为 {lh:.2f}")
                inverted = (w.dispatch is not None and deadline is not None
                            and w.dispatch > deadline)
                want = R.SAILING_PASSED if inverted else R.LATE_DEADLINE
                if want not in it.reasons:
                    rep.add(ERROR, "REASON_MISMATCH", code,
                            f"迟到原因码应为 {want}，实际 {list(it.reasons)}")
        if it.status == STATUS_ON_TIME:
            on_time += 1
        elif it.status == STATUS_LATE:
            late += 1
        # 超容原因码（单向：有溢出必须有原因码；有原因码而无溢出在预留扣减下属正常）
        if it.overflow_capacity > 1e-9 and REASON_CAP_OVER not in it.reasons:
            rep.add(ERROR, "REASON_MISMATCH", code, "超运力但缺 CAPACITY_OVERFLOW 原因码")
        if it.overflow_storage > 1e-9 and REASON_STO_OVER not in it.reasons:
            rep.add(ERROR, "REASON_MISMATCH", code, "超库容但缺 STORAGE_OVERFLOW 原因码")
        if it.overflow_capacity > 1e-9 or it.overflow_storage > 1e-9:
            over_reason += 1

        # ---- 成本逐项复算 ----
        exp_freight = route.cost
        if abs(it.freight - exp_freight) > TOL_MONEY:
            rep.add(ERROR, "FREIGHT_MISMATCH", code,
                    f"运费 {it.freight} ≠ 路线成本 {exp_freight}")
        # v1.5：到港早于「集港开始时刻 requestentrytime」才计停车费（holding_mode="sailing" 退回旧口径）
        hold_ref = deadline
        if getattr(policy, "holding_mode", "entry") == "entry":
            if getattr(o, "requestentrytime", None) is not None:
                hold_ref = o.requestentrytime
        if end is not None and hold_ref is not None and end < hold_ref:
            exp_hold_days = max(0, (hold_ref.date() - end.date()).days)
        else:
            exp_hold_days = 0
        if it.holding_days != exp_hold_days:
            rep.add(ERROR, "HOLDING_DAYS_MISMATCH", code,
                    f"待装天数 {it.holding_days}，应按 到港早于集港（或离港）的天数为 {exp_hold_days}")
        exp_hold_cost = policy.holding_per_day * Decimal(exp_hold_days)
        if abs(it.holding_cost - exp_hold_cost) > TOL_MONEY:
            rep.add(ERROR, "HOLDING_COST_MISMATCH", code,
                    f"停车费 {it.holding_cost} ≠ {policy.holding_per_day}×{exp_hold_days}")
        if it.late_hours > 1e-9:
            exp_late_pen = (policy.late_order_penalty
                            + Decimal(str(round(it.late_hours, 4))) * policy.late_hour_penalty)
        else:
            exp_late_pen = ZERO
        if abs(it.late_penalty - exp_late_pen) > TOL_MONEY:
            rep.add(ERROR, "LATE_PENALTY_MISMATCH", code,
                    f"迟到罚 {it.late_penalty} ≠ {exp_late_pen}")
        if it.overflow_capacity > 1e-9 or it.overflow_storage > 1e-9:
            exp_over_pen = (Decimal(str(round(it.overflow_capacity, 4)))
                            * policy.capacity_overflow_penalty
                            + Decimal(str(round(it.overflow_storage, 4)))
                            * policy.storage_overflow_penalty)
        else:
            exp_over_pen = ZERO
        if abs(it.overflow_penalty - exp_over_pen) > TOL_MONEY:
            rep.add(ERROR, "OVERFLOW_PENALTY_MISMATCH", code,
                    f"超容罚 {it.overflow_penalty} ≠ {exp_over_pen}")
        if it.congestion_cost < ZERO:
            rep.add(ERROR, "CONGESTION_COST_NEGATIVE", code,
                    f"拥挤加价 {it.congestion_cost} 为负")
        elif policy.congestion_rate == 0 and policy.congestion_surcharge > 0:
            base = policy.congestion_surcharge * Decimal(str(o.quantity or 1.0))
            if not any(abs(it.congestion_cost - base * lv) <= TOL_MONEY
                       for lv in (0, 1, 2, 3, 4)):
                rep.add(WARN, "CONGESTION_COST_ODD", code,
                        f"拥挤加价 {it.congestion_cost} 不是 {base}×档位(0~4)")
        exp_total = (it.freight + it.holding_cost + it.congestion_cost
                     + it.late_penalty + it.overflow_penalty + it.rail_waste_cost)
        if abs(it.total_cost - exp_total) > TOL_MONEY:
            rep.add(ERROR, "TOTAL_COST_MISMATCH", code,
                    f"总成本 {it.total_cost} ≠ 各项之和 {exp_total}")

        # 逐单占用回执（v1.3+ 结果自带 usage；CSV 读回没有就跳过）
        if it.usage and route.segments:
            exp_use: dict[tuple[str, int], float] = defaultdict(float)
            pools = _pool_map(limits, book)
            if pools is not None:
                for kind, key, fb, day_o, qty in _item_requirements(
                        o, route, dispatch, end or arrival, deadline, policy):
                    if kind != "capacity":
                        continue
                    pool, _lim = _resolve_pool(pools, key, fb, date.fromordinal(day_o))
                    if pool is not None:
                        exp_use[(pool, day_o)] += qty
                got_use: dict[tuple[str, int], float] = defaultdict(float)
                for u in it.usage:
                    raw_pool = u.get("pool")
                    pool_name = getattr(raw_pool, "key", None) or str(raw_pool)
                    try:
                        day_o = _ord(u["day"])
                    except Exception:  # noqa: BLE001
                        continue
                    got_use[(pool_name, day_o)] += float(u["qty"])
                keys = set(exp_use) | set(got_use)
                bad = [k for k in keys
                       if abs(exp_use.get(k, 0.0) - got_use.get(k, 0.0)) > 1e-6]
                usage_trace_checked += 1
                if bad:
                    k = bad[0]
                    rep.add(ERROR, "USAGE_TRACE_MISMATCH", code,
                            f"占用回执与独立复算不一致（共 {len(bad)} 处，例："
                            f"{k[0]}@{date.fromordinal(k[1]).isoformat()} 应 "
                            f"{exp_use.get(k, 0.0):g} 实 {got_use.get(k, 0.0):g}）")

        sum_freight += it.freight
        sum_hold += it.holding_cost
        sum_cong += it.congestion_cost
        sum_late_pen += it.late_penalty
        sum_over_pen += it.overflow_penalty
        sum_total += it.total_cost
        sum_late_h += it.late_hours if it.status == STATUS_LATE else 0.0
        sum_hold_days += it.holding_days
        sum_cap_share += it.overflow_capacity
        sum_sto_share += it.overflow_storage

    # ---- 铁路车皮计价 独立复算（v1.5）：车皮数=ceil(台数/290)、废位成本分摊 ----
    if getattr(policy, "rail_wagon_pricing", False):
        Q = int(policy.rail_wagon_capacity or 290)
        rb: dict[tuple, list] = {}
        for it in items:
            if it.status not in (STATUS_ON_TIME, STATUS_LATE):
                continue
            if it.route is None or it.dispatch is None:
                continue
            for seg, (a, _b) in zip(it.route.segments, it.route.offsets()):
                if (seg.trans_mode or "").upper() == "W" and seg.line_code:
                    rd = _ord(it.dispatch + timedelta(days=float(a)))
                    ent = rb.get((seg.line_code, rd))
                    if ent is None:
                        rb[(seg.line_code, rd)] = [float(it.quantity or 1.0), seg.cost, [it]]
                    else:
                        ent[0] += float(it.quantity or 1.0)
                        ent[2].append(it)
        for (tpl, rd), (n, c, its) in rb.items():
            wagons = max(1, int(math.ceil(n / Q - 1e-9)))
            waste = c * Q * wagons - c * Decimal(str(round(n, 6)))
            if waste < ZERO:
                waste = ZERO
            label = f"{tpl}|{date.fromordinal(rd).isoformat()}"
            for it in its:
                if it.rail_batch != label or it.rail_wagons != wagons:
                    rep.add(ERROR, "RAIL_BATCH_MISMATCH", it.order_code,
                            f"车皮批 {it.rail_batch}×{it.rail_wagons} 应为 {label}×{wagons}")
                    break
                share = waste * Decimal(str(it.quantity or 1.0)) / Decimal(str(round(n, 6)))
                if abs(it.rail_waste_cost - share) > TOL_MONEY:
                    rep.add(ERROR, "RAIL_WASTE_MISMATCH", it.order_code,
                            f"车皮废位分摊 {it.rail_waste_cost} 应为 {share}")
                    break

    # ---- 资源独立复算 ----
    pools = _pool_map(limits, book) if check_resources else None
    res_summary: dict = {"checked": pools is not None}
    if pools is not None:
        rc = _recompute_resources(items, orders, routes_by_code, pools, policy)
        res_summary.update({
            "pools_configured": len(pools),
            "pool_days_used": len(rc["usage"]),
            "over_capacity_units": rc["over_cap"],
            "over_storage_units": rc["over_sto"],
            "over_pool_days": len(rc["over_rows"]),
            "over_capacity_orders": sum(1 for it in items if it.overflow_capacity > 1e-9),
            "over_storage_orders": sum(1 for it in items if it.overflow_storage > 1e-9),
            "item_share_capacity": round(sum_cap_share, 2),
            "item_share_storage": round(sum_sto_share, 2),
            "worst": sorted(rc["over_rows"], key=lambda r: -r["over"])[:8],
        })
        for row in rc["over_rows"]:
            rep.add(WARN, row["code"], "",
                    f"{row['pool']}@{row['day']} 用 {row['used']:g} 超额度 "
                    f"{row['limit']:g}（超 {row['over']:g} 台·日）")
        # 池日超容汇总 vs 逐单分摊之和（同一池日多单各摊一份，和应等于真实超量）
        if abs(round(sum_cap_share, 2) - rc["over_cap"]) > 1.0:
            rep.add(WARN, "STATS_MISMATCH", "",
                    f"逐单超运力分摊合计 {sum_cap_share:.2f} ≠ 池日真实超量 {rc['over_cap']:.2f}")
        if abs(round(sum_sto_share, 2) - rc["over_sto"]) > 1.0:
            rep.add(WARN, "STATS_MISMATCH", "",
                    f"逐单超库容分摊合计 {sum_sto_share:.2f} ≠ 池日真实超量 {rc['over_sto']:.2f}")

    # ---- 汇总指标对账 ----
    if stats:
        diffs: list[str] = []
        expect_int = {"orders": len(items), "on_time": on_time, "late": late,
                      "unassigned": unassigned, "holding_days_total": sum_hold_days}
        for k, v in expect_int.items():
            if k in stats and int(stats[k]) != v:
                diffs.append(f"{k}: 汇总 {stats[k]} ≠ 复算 {v}")
        if "late_hours_total" in stats and abs(float(stats["late_hours_total"]) - sum_late_h) > 0.05:
            diffs.append(f"late_hours_total: 汇总 {stats['late_hours_total']} ≠ 复算 {sum_late_h:.2f}")
        expect_dec = {"freight_total": sum_freight, "holding_cost_total": sum_hold,
                      "congestion_cost_total": sum_cong, "late_penalty_total": sum_late_pen,
                      "overflow_penalty_total": sum_over_pen, "total_cost": sum_total}
        for k, v in expect_dec.items():
            if k in stats and abs(Decimal(str(stats[k])) - v) > TOL_MONEY:
                diffs.append(f"{k}: 汇总 {stats[k]} ≠ 复算 {v}")
        so = stats.get("slot_over")
        if pools is not None and isinstance(so, dict):
            for k, mine in (("capacity", res_summary["over_capacity_units"]),
                            ("storage", res_summary["over_storage_units"])):
                if k in so and abs(float(so[k]) - float(mine)) > 0.01:
                    diffs.append(f"slot_over.{k}: 汇总 {so[k]} ≠ 复算 {mine}")
        if diffs:
            rep.add(ERROR, "STATS_MISMATCH", "", "；".join(diffs[:6]))

    rep.summary = {
        "orders": len(orders),
        "items": len(items),
        "checked_orders": rep.checked_orders,
        "assigned": assigned,
        "on_time": on_time,
        "late": late,
        "unassigned": unassigned,
        "late_hours_total": round(sum_late_h, 2),
        "holding_days_total": sum_hold_days,
        "freight_total": str(sum_freight),
        "holding_cost_total": str(sum_hold),
        "congestion_cost_total": str(sum_cong),
        "late_penalty_total": str(sum_late_pen),
        "overflow_penalty_total": str(sum_over_pen),
        "total_cost": str(sum_total),
        "assigned_by_mode": dict(sorted(mode_cnt.items())),
        "waybills": waybill_total,
        "rail_orders": sum(leg_hist.values()),
        "rail_leg_count_hist": dict(sorted(leg_hist.items(), key=lambda kv: int(kv[0]))),
        "rail_expect_legs": expect_rail_legs,
        "usage_trace_checked_orders": usage_trace_checked,
        "gaps": len(result.data_gaps) if isinstance(result, ScheduleResult) else None,
        "fallbacks": len(result.fallbacks) if isinstance(result, ScheduleResult) else None,
        "resource": res_summary,
        "checks": len(CHECK_LABELS),
    }
    rep.elapsed_s = time.perf_counter() - t0
    return rep


__all__ = [
    "ERROR", "WARN", "Violation", "VerifyReport", "CHECK_LABELS",
    "verify_schedule", "waybills", "write_waybills_csv", "segment_times",
    "items_from_csv", "WAYBILL_CSV_COLS",
]
