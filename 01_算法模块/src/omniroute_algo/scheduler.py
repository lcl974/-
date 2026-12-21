"""v1.1 排程器：软罚全量分理 + 紧张度排序 + 城市兜底 + 库容 + 停车费（2026-12-21）。

和 `engine.solve`（v1.0）的差别，逐条对应 2026-12-21 业务评审口径：

1. **不再「赶不上就淘汰」**：到港晚于离港时刻（`sailing_time`）不再直接踢掉，
   改为**迟到分理**（记 `LATE_DEADLINE` 原因、算迟到小时与大罚），目标改「字典序」：
   迟到单数/迟到小时 → 超运力/超库容 → 运费 + 停车费 + 拥挤加价 → 确定性 tie-break。
2. **公路不是兜底**：R/W/S 同场竞争，公平比价；「兜底=公路」这条特殊逻辑取消。
3. **库容（在库/在港台数 ≤ 上限）**：新增 `storage:{仓}` / `city-storage:{城市}` 池，
   按天展开：起点仓「待发在库」（回看 `storage_lookback_days` 天）+ 目的仓「到港待装」
   （到达日 → 开船前一日）。
4. **城市级兜底 + 数据缺口清单**：`point:{仓}` 没配 → 回落 `city-point:{城市}`（同城仓库
   共享运力）；`storage:{仓}` 没配 → 回落 `city-storage:{城市}`；两级都没配 → 记缺口，
   求解完在 `data_gaps` 里列出来，**不默认「无限运力」静默放行**。
5. **先紧张后弹性**：预扫每单在「最便宜路线 × 最早发运日」的占用，算每个池 需求÷容量
   的紧张度；按（紧张度↓、弹性↑、截止早↑、单号↑）排序逐单占位，不再按输入顺序先到先得。
6. **用到一半就加价**：`capacity` 池用量率 ≥ `congestion_threshold`（默认 50%）时，
   该候选项按台加价（50%/85%/100% 三档 + 超 100% 再一档），后到的单会主动绕开热点池/日。
7. **候选保留「1+1+1」**：`retain_routes` —— 最便宜 / 最快 / 每种方式各留 1 条，其余按
   成本升序补到 `candidate_limit` 条；日期不预裁剪，求解时每条路线 × 可发运日都会评估，
   保证「每条路线每个日期至少有一个方案」。
8. **停车费（小罚）**：到港后到开船前的待装天数 × `holding_per_day`（很小），把订单
   「往装船窗推」（JIT），与迟到大罚方向相反，二者夹出「踩点发运」。

纯函数 + 可变台账，不 import 数据库/HTTP；只接收 dataclass / dict。
"""
from __future__ import annotations

import time as _time
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Mapping

from . import reasons
from .capacity import CITY_ROAD_PREFIX, ResourceCapacity, _day_str
from .constraints import Candidate, LegBlock, RouteBlock, first_violation
from .entities import Order, Route
from .timewindow import TimeWindow, resolve_window

ZERO = Decimal("0")

STATUS_ON_TIME = "ON_TIME"
STATUS_LATE = "LATE"
STATUS_UNASSIGNED = "UNASSIGNED"

ST_POINT = "point:"
ST_CITY_POINT = "city-point:"
ST_LINE = "line:"
ST_CITY_ROAD = CITY_ROAD_PREFIX
ST_STORAGE = "storage:"
ST_CITY_STORAGE = "city-storage:"

# v1.1 新增原因码（与旧 reasons 同表，见 reasons.LABELS）
REASON_LATE = "LATE_DEADLINE"
REASON_CAP_OVER = "CAPACITY_OVERFLOW"
REASON_STO_OVER = "STORAGE_OVERFLOW"


def _scope_of(key: str) -> str:
    if key.startswith(ST_CITY_POINT):
        return "CITY_POINT"
    if key.startswith(ST_POINT):
        return "POINT"
    if key.startswith(ST_LINE):
        return "LINE"
    if key.startswith(ST_CITY_STORAGE):
        return "CITY_STORAGE"
    if key.startswith(ST_STORAGE):
        return "STORAGE"
    if key.startswith(ST_CITY_ROAD):
        return "CITY_ROAD"
    return "OTHER"


def _level_of(key: str) -> str:
    """池键 → 业务层级（给缺口清单/结果展示用）。"""
    if key.startswith(ST_CITY_POINT) or key.startswith(ST_CITY_STORAGE):
        return "city"
    if key.startswith(ST_POINT) or key.startswith(ST_STORAGE):
        return "warehouse"
    if key.startswith(ST_LINE):
        return "line"
    if key.startswith(ST_CITY_ROAD):
        return "city_road"
    return "other"


# ---------------------------------------------------------------- 策略

@dataclass(frozen=True)
class SchedulePolicy:
    """v1.1 排程策略（金额单位：元）。字典序层级：迟到 > 溢出 > 正常成本。"""

    # 时间口径（与 v1.0 timewindow 同口径；默认按业务确认的「船离港时间」）
    deadline_mode: str = "sailing_time"
    late_cutoff_hour: int = 16
    late_shift_hours: int = 12
    allowed_modes: tuple[str, ...] = ("R", "W", "S")
    max_cost_per_order: Decimal | None = None

    # 罚价（用于报表与排序内的金额口径；字典序层级在 key 里硬定，不靠数字大小）
    late_order_penalty: Decimal = Decimal("1000000")    # 每单迟到（赶不上本班船）
    late_hour_penalty: Decimal = Decimal("100")         # 每迟到 1 小时
    capacity_overflow_penalty: Decimal = Decimal("5000")  # 每超 1 台·日（运力）
    storage_overflow_penalty: Decimal = Decimal("5000")   # 每超 1 台·日（库容）
    holding_per_day: Decimal = Decimal("5")             # 到港待装「停车费」元/台·日（很小）
    congestion_threshold: float = 0.5                   # 池用量率 ≥ 该值开始加价
    congestion_surcharge: Decimal = Decimal("50")       # 每台·次 加价基数（档位 1~4 倍）

    # 扫描 / 裁剪参数
    candidate_limit: int = 6            # 候选保留上限（0 = 不裁）
    storage_lookback_days: int = 14     # 起点仓「待发在库」只回看发运日前 N 天
    sample_window_days: int = 7         # 可发运日窗口 ≤ N 天则全扫；否则「船期前 N 天」全扫 + 更早稀疏采样
    priority_mode: str = "tightness"    # tightness（紧张度优先）| input（沿用输入顺序）


# ---------------------------------------------------------------- 资源台账

@dataclass
class ResourceBook:
    """v1.1 资源台账：运力池 + 库容池 + 用量 + 缺口/兜底记录。

    池键约定（均按「台/日」）：
      point:{仓/站台}        仓级发运运力      → 缺省回落 city-point:{城市}
      city-point:{城市}      城市共享运力池
      line:{rcd}:{tpl}       线路/段运力
      city-road:{城市}       出发城市公路日运量
      storage:{仓}           仓级库容（在库台数）→ 缺省回落 city-storage:{城市}
      city-storage:{城市}    城市共享库容池
    """

    pools: dict[str, ResourceCapacity] = field(default_factory=dict)
    used: dict[tuple[str, str], float] = field(default_factory=dict)
    gaps: dict[tuple[str, str], dict] = field(default_factory=dict)
    fallbacks: dict[tuple[str, str], dict] = field(default_factory=dict)
    _cache: dict = field(default_factory=dict, repr=False)

    @classmethod
    def from_limits(cls, limits: Mapping | None = None) -> "ResourceBook":
        pools: dict[str, ResourceCapacity] = {}
        for key, item in (limits or {}).items():
            if isinstance(item, ResourceCapacity):
                pools[key] = item
            else:
                pools[key] = ResourceCapacity(
                    key=str(key), scope=_scope_of(str(key)),
                    limit=None if item is None else float(item))
        return cls(pools=pools)

    @staticmethod
    def _static(pool) -> bool:
        """无生效区间、有额度 → 可按池直接缓存（不必逐日判 applies_on）。"""
        return (pool is not None and pool.limit is not None
                and not pool.start_date and not pool.end_date)

    def active(self, kind: str, key: str, fallback_key: str | None) -> bool:
        """该池（含城市回落）是否配了数据（任一日期生效即可）。"""
        for k in (key, fallback_key):
            if k:
                p = self.pools.get(k)
                if p is not None and p.limit is not None:
                    return True
        return False

    def resolve(self, kind: str, key: str, fallback_key: str | None, day):
        """解析生效池：仓级（有数据）→ 城市级（有数据）→ (None, None) 并记缺口。"""
        ck = (kind, key, fallback_key)
        hit = self._cache.get(ck)
        if hit is not None:
            pool_key, limit = hit
            if pool_key is not None:
                return pool_key, limit
            g = self.gaps.get((kind, key))
            if g is not None:
                g["hits"] += 1
            return None, None
        pool = self.pools.get(key)
        if self._static(pool):
            pair = (key, float(pool.limit))
            self._cache[ck] = pair
            return pair
        fb = self.pools.get(fallback_key) if fallback_key else None
        if self._static(fb):
            rec = self.fallbacks.setdefault(
                (kind, key), {"kind": kind, "key": key, "fallback": fallback_key, "hits": 0})
            rec["hits"] += 1
            pair = (fallback_key, float(fb.limit))
            self._cache[ck] = pair
            return pair
        # 带生效区间的池 / 完全没数据：逐日慢路径
        if pool is not None and pool.limit is not None and pool.applies_on(day):
            return key, float(pool.limit)
        if fb is not None and fb.limit is not None and fb.applies_on(day):
            rec = self.fallbacks.setdefault(
                (kind, key), {"kind": kind, "key": key, "fallback": fallback_key, "hits": 0})
            rec["hits"] += 1
            return fallback_key, float(fb.limit)
        rec = self.gaps.setdefault(
            (kind, key), {"kind": kind, "key": key, "fallback": fallback_key or "", "hits": 0})
        rec["hits"] += 1
        return None, None

    def load(self, pool: str, day) -> float:
        return self.used.get((pool, _day_str(day)), 0.0)

    def add(self, pool: str, day, qty: float) -> None:
        slot = (pool, _day_str(day))
        self.used[slot] = self.used.get(slot, 0.0) + float(qty)

    def gap_report(self) -> list[dict]:
        rows = [{"kind": g["kind"], "level": _level_of(g["key"]), "key": g["key"],
                 "fallback": g["fallback"], "hits": g["hits"]} for g in self.gaps.values()]
        return sorted(rows, key=lambda r: (r["kind"], r["key"]))

    def fallback_report(self) -> list[dict]:
        rows = [{"kind": f["kind"], "key": f["key"], "fallback": f["fallback"], "hits": f["hits"]}
                for f in self.fallbacks.values()]
        return sorted(rows, key=lambda r: (r["kind"], r["key"]))


# ---------------------------------------------------------------- 候选保留

def retain_routes(routes, limit: int = 6) -> list[Route]:
    """候选保留「1+1+1」：最便宜 1 + 最快 1 + 每种方式最便宜各 1，其余按成本补到上限。

    `limit <= 0` 不裁。**只按路线裁，不按日期裁**——发运日由求解评估，每条路线 × 每个
    可发运日都会参与比较（保证「每条路线每个日期至少留一个方案」）。
    """
    rs = [r for r in routes or () if r is not None]
    if limit <= 0 or len(rs) <= limit:
        return list(rs)
    keep: list[Route] = []
    seen: set[str] = set()

    def add(r):
        if r is not None and r.rcd not in seen:
            seen.add(r.rcd)
            keep.append(r)

    priced = [r for r in rs if not r.cost_missing] or rs
    add(min(priced, key=lambda r: (r.cost, r.otd_days, r.rcd)))      # 最便宜
    add(min(rs, key=lambda r: (r.otd_days, r.cost, r.rcd)))          # 最快
    for m in ("R", "W", "S"):                                         # 每种方式最便宜
        group = [r for r in rs if (r.trans_mode or "").upper() == m]
        if group:
            add(min(group, key=lambda r: (r.cost_missing, r.cost, r.otd_days, r.rcd)))
    for r in sorted(rs, key=lambda r: (r.cost_missing, r.cost, r.otd_days, r.rcd)):
        if len(keep) >= limit:
            break
        add(r)
    return keep[:limit]


# ---------------------------------------------------------------- 占用槽位

def _n_max(dispatch: datetime | None, otd_days: float, deadline: datetime | None) -> int:
    """最晚还能「按时到港」的整天顺延数；-1 表示最早发运也赶不上。"""
    if dispatch is None or deadline is None:
        return 0
    arrival0 = dispatch + timedelta(days=float(otd_days))
    return int((deadline - arrival0).total_seconds() // 86400)


def _offsets(n_max: int, policy: SchedulePolicy) -> tuple[int, ...]:
    """可发运日的试探偏移（相对最早可发运日）。

    `n_max` = 最晚还能按时到达的整天顺延数。
    - 赶不上（<0）：只试最早一天（再往后只会更晚）；
    - 窗口小（≤ `sample_window_days`）：全扫；
    - 窗口大（长提前期库存车，n_max 可达数百上千天）：**船期前 N 天逐日全扫**（JIT 侧
      才是真正会被选的区域），更早的日子按 7/14/28… 天稀疏回看 + 最早一天。
      不这么改的话，长提前期单只能选到「最早」或「船期前三天」，全挤到最后三天超容。
    """
    if n_max < 0:
        return (0,)
    if n_max <= policy.sample_window_days:
        return tuple(range(n_max + 1))
    w = policy.sample_window_days
    s = set(range(n_max - w, n_max + 1))
    step, x = 7, n_max - w - 7
    while x > 0:
        s.add(x)
        step *= 2
        x -= step
    s.add(0)
    return tuple(sorted(s))


def _slots(order: Order, route: Route, dispatch: datetime, arrival: datetime,
           window: TimeWindow, policy: SchedulePolicy, *, capacity_only: bool = False,
           book: ResourceBook | None = None):
    """该 (订单, 路线, 发运日) 要占的全部池：`(kind, key, fallback_key, day, qty)`。

    `book` 给了就顺手跳过「两级都没配数据」的库容池（缺口由 solve_schedule 的预算
    扫一次登记），避免对没配库容的仓逐日空转。
    """
    qty = float(order.quantity or 1.0)
    out = []
    for seg, (a, b) in zip(route.segments, route.offsets()):
        sday = (dispatch + timedelta(days=float(a))).date()
        eday = (dispatch + timedelta(days=float(b))).date()
        if seg.line_code:
            out.append(("capacity", f"{ST_LINE}{route.rcd}:{seg.line_code}", None, sday, qty))
        if seg.src_name:
            city = seg.src_city or order.src_city
            fb = f"{ST_CITY_POINT}{city}" if city else None
            out.append(("capacity", f"{ST_POINT}{seg.src_name}", fb, sday, qty))
        if seg.dest_name:
            city = seg.dest_city or order.dest_city
            fb = f"{ST_CITY_POINT}{city}" if city else None
            out.append(("capacity", f"{ST_POINT}{seg.dest_name}", fb, eday, qty))
        if (seg.trans_mode or "").upper() == "R":
            city = seg.src_city or order.src_city
            if city:
                out.append(("capacity", f"{ST_CITY_ROAD}{city}", None, sday, qty))
    if capacity_only:
        return out
    # 库容 ①：起点仓待发（发运日前 lookback 天，且不早于可发运日）
    look = max(0, int(policy.storage_lookback_days))
    src_wh = order.src_wh or (route.segments[0].src_name if route.segments else "")
    if look and src_wh and window.ready is not None:
        fb = f"{ST_CITY_STORAGE}{order.src_city}" if order.src_city else None
        if book is None or book.active("storage", f"{ST_STORAGE}{src_wh}", fb):
            d_end = dispatch.date() - timedelta(days=1)
            d_start = max(window.ready.date(), dispatch.date() - timedelta(days=look))
            d = d_start
            while d <= d_end:
                out.append(("storage", f"{ST_STORAGE}{src_wh}", fb, d, qty))
                d += timedelta(days=1)
    # 库容 ②：目的仓到港待装（到达日 → 开船前一日；迟到的不占）
    dest_wh = route.dest or order.dest_wh
    if dest_wh and window.deadline is not None:
        fb = f"{ST_CITY_STORAGE}{order.dest_city}" if order.dest_city else None
        if book is None or book.active("storage", f"{ST_STORAGE}{dest_wh}", fb):
            d_end = window.deadline.date() - timedelta(days=1)
            d = arrival.date()
            while d <= d_end:
                out.append(("storage", f"{ST_STORAGE}{dest_wh}", fb, d, qty))
                d += timedelta(days=1)
    return out


def _congestion_level(ratio: float, threshold: float) -> int:
    """用量率 → 加价档位（0 = 不加价）。"""
    if ratio < threshold:
        return 0
    if ratio >= 1.0:
        return 4
    span = max(1e-9, 1.0 - threshold)
    return min(3, 1 + int((ratio - threshold) / span * 3))


# ---------------------------------------------------------------- 选项评估

@dataclass(frozen=True)
class _Option:
    route: Route
    dispatch: datetime
    arrival: datetime
    offset: int
    late_hours: float
    holding_days: int
    freight: Decimal
    holding: Decimal
    congestion: Decimal
    late_penalty: Decimal
    overflow_penalty: Decimal
    over_cap: float
    over_storage: float
    key: tuple
    commit: tuple
    usage: tuple
    worst: tuple | None


def _evaluate(order: Order, route: Route, dispatch: datetime, window: TimeWindow,
              book: ResourceBook, policy: SchedulePolicy, block_cons,
              offset: int = 0) -> _Option | None:
    arrival = dispatch + timedelta(days=float(route.otd_days))
    if block_cons:
        cand = Candidate(order=order, route=route, window=replace(window, dispatch=dispatch),
                         arrival=arrival)
        if first_violation(cand, block_cons) is not None:
            return None
    deadline = window.deadline
    late_hours = 0.0
    if deadline is not None and arrival > deadline:
        late_hours = (arrival - deadline).total_seconds() / 3600.0

    over_cap = over_sto = 0.0
    congestion = ZERO
    commit, usage = [], []
    worst = None
    for kind, key, fb, day, qty in _slots(order, route, dispatch, arrival, window, policy,
                                          book=book):
        pool, limit = book.resolve(kind, key, fb, day)
        if pool is None:
            continue
        used = book.load(pool, day)
        if kind == "capacity" and limit is not None and limit > 0:
            lvl = _congestion_level(used / limit, policy.congestion_threshold)
            if lvl:
                congestion += policy.congestion_surcharge * Decimal(str(qty)) * lvl
            usage.append({"pool": pool, "day": _day_str(day), "qty": qty})
        if limit is not None:
            over = used + qty - limit
            if over > 0:
                if kind == "capacity":
                    over_cap += over
                else:
                    over_sto += over
                if worst is None or over > worst[0]:
                    worst = (round(over, 4), pool, _day_str(day))
        commit.append((pool, day, qty))

    holding_days = 0
    if deadline is not None and arrival < deadline:
        holding_days = max(0, (deadline.date() - arrival.date()).days)
    holding = policy.holding_per_day * Decimal(holding_days)
    freight = route.cost
    if late_hours > 1e-9:
        late_pen = (policy.late_order_penalty
                    + Decimal(str(round(late_hours, 4))) * policy.late_hour_penalty)
    else:
        late_pen = ZERO
    over_units = over_cap + over_sto
    overflow_pen = (Decimal(str(round(over_cap, 4))) * policy.capacity_overflow_penalty
                    + Decimal(str(round(over_sto, 4))) * policy.storage_overflow_penalty)
    # 字典序：① 是否迟到 ② 迟到小时 ③ 是否溢出 ④ 溢出量 ⑤ 运费+停车+拥挤价 ⑥ OTD ⑦ 确定性
    key = (1 if late_hours > 1e-9 else 0, round(late_hours, 6),
           1 if over_units > 1e-9 else 0, round(over_units, 6),
           float(freight + holding + congestion),
           float(route.otd_days), str(route.rcd), int(offset))
    return _Option(route=route, dispatch=dispatch, arrival=arrival, offset=int(offset),
                   late_hours=late_hours, holding_days=holding_days, freight=freight,
                   holding=holding, congestion=congestion, late_penalty=late_pen,
                   overflow_penalty=overflow_pen, over_cap=over_cap, over_storage=over_sto,
                   key=key, commit=tuple(commit), usage=tuple(usage), worst=worst)


# ---------------------------------------------------------------- 结果模型

@dataclass(frozen=True)
class ScheduleItem:
    order_code: str
    status: str
    route: Route | None = None
    dispatch: datetime | None = None
    arrival: datetime | None = None
    deadline: datetime | None = None
    shifted_days: int = 0
    late_hours: float = 0.0
    holding_days: int = 0
    freight: Decimal = ZERO
    holding_cost: Decimal = ZERO
    congestion_cost: Decimal = ZERO
    late_penalty: Decimal = ZERO
    overflow_capacity: float = 0.0
    overflow_storage: float = 0.0
    overflow_penalty: Decimal = ZERO
    total_cost: Decimal = ZERO
    reasons: tuple[str, ...] = ()
    detail: str = ""
    worst_overflow: tuple | None = None
    usage: tuple = ()

    def as_dict(self) -> dict:
        return {
            "order_code": self.order_code, "status": self.status,
            "rcd": self.route.rcd if self.route else None,
            "trans_mode": self.route.trans_mode if self.route else None,
            "dispatch": self.dispatch.isoformat() if self.dispatch else None,
            "arrival": self.arrival.isoformat() if self.arrival else None,
            "deadline": self.deadline.isoformat() if self.deadline else None,
            "shifted_days": self.shifted_days,
            "late_hours": round(self.late_hours, 2),
            "holding_days": self.holding_days,
            "freight": str(self.freight), "holding_cost": str(self.holding_cost),
            "congestion_cost": str(self.congestion_cost),
            "late_penalty": str(self.late_penalty),
            "overflow_capacity": round(self.overflow_capacity, 4),
            "overflow_storage": round(self.overflow_storage, 4),
            "overflow_penalty": str(self.overflow_penalty),
            "total_cost": str(self.total_cost),
            "reasons": list(self.reasons), "detail": self.detail,
            "worst_overflow": list(self.worst_overflow) if self.worst_overflow else None,
        }


@dataclass(frozen=True)
class ScheduleResult:
    items: list[ScheduleItem]
    data_gaps: list[dict]
    fallbacks: list[dict]
    stats: dict
    policy: SchedulePolicy
    elapsed_s: float

    def as_dict(self, include_items: bool = False) -> dict:
        out = {"stats": self.stats, "data_gaps": self.data_gaps,
               "fallbacks": self.fallbacks, "elapsed_s": round(self.elapsed_s, 3)}
        if include_items:
            out["items"] = [it.as_dict() for it in self.items]
        return out


# ---------------------------------------------------------------- 主流程

def _block_constraints(blocks) -> list:
    """禁运快照 → 约束（与 v1.0 同口径：ROUTE / LEG 两种）。"""
    out = []
    for b in blocks or ():
        frm = b.get("from")
        if not frm:
            continue
        try:
            start = datetime.fromisoformat(str(frm))
        except ValueError:
            continue
        end = None
        if b.get("to"):
            try:
                end = datetime.fromisoformat(str(b["to"]))
            except ValueError:
                end = None
        if (b.get("scope") or "ROUTE").upper() == "LEG":
            key = b.get("leg_key") or ""
            if key:
                out.append(LegBlock(key, start, end))
        elif b.get("rcd"):
            out.append(RouteBlock(b["rcd"], start, end))
    return out


def _prepare(order: Order, routes: list[Route], window: TimeWindow,
             policy: SchedulePolicy) -> dict:
    """按硬口径（方式/单台上限/时间齐全）预筛路线；被筛的记原因。"""
    rejected: list[str] = []
    kept: list[Route] = []
    if not routes:
        rejected.append(reasons.NO_ROUTE)
    for r in routes:
        if policy.allowed_modes and (r.trans_mode or "").upper() not in policy.allowed_modes:
            if reasons.MODE_EXCLUDED not in rejected:
                rejected.append(reasons.MODE_EXCLUDED)
            continue
        if policy.max_cost_per_order is not None and r.cost > policy.max_cost_per_order:
            if reasons.OVER_COST not in rejected:
                rejected.append(reasons.OVER_COST)
            continue
        kept.append(r)
    if window.dispatch is None:
        rejected.append(reasons.MISSING_START_TIME)
        kept = []
    elif window.deadline is None:
        rejected.append(reasons.MISSING_SCHEDULE)
        kept = []
    return {"order": order, "window": window, "routes": kept, "rejected": rejected}


def _priority_order(prepared: list[dict], policy: SchedulePolicy,
                    book: ResourceBook) -> list[int]:
    """按「紧张度优先」排顺序：紧的池所覆盖的单先排，刚性单（弹性小）先排。"""
    if policy.priority_mode != "tightness":
        return list(range(len(prepared)))
    demand: dict = {}
    order_pools: list[list] = []
    for info in prepared:
        order, window, routes = info["order"], info["window"], info["routes"]
        plist = []
        if routes and window.dispatch is not None:
            r = min(routes, key=lambda x: (x.cost_missing, x.cost, x.otd_days, x.rcd))
            # 需求估算按「最晚按时发运日（JIT 日）」——有停车费偏好时，这才是单子真正会去的日子
            nm = _n_max(window.dispatch, r.otd_days, window.deadline)
            d0 = window.dispatch + timedelta(days=max(0, nm))
            arrival = d0 + timedelta(days=float(r.otd_days))
            for kind, key, fb, day, qty in _slots(order, r, d0, arrival,
                                                   window, policy, capacity_only=True):
                pool, limit = book.resolve(kind, key, fb, day)
                if pool is not None and limit and limit > 0:
                    k = (pool, _day_str(day))
                    demand[k] = demand.get(k, 0.0) + qty
                    if (k, limit) not in plist:
                        plist.append((k, limit))
        order_pools.append(plist)
    tight = {k: demand[k] / limit for k, limit in
             ((p, lim) for plist in order_pools for p, lim in plist) if limit}
    rows = []
    for i, info in enumerate(prepared):
        order, window, routes = info["order"], info["window"], info["routes"]
        t = max((tight.get(k, 0.0) for k, _ in order_pools[i]), default=0.0)
        flex = 0
        if routes and window.dispatch is not None:
            for r in routes:
                nm = _n_max(window.dispatch, r.otd_days, window.deadline)
                flex += (nm + 1) if nm >= 0 else 1
        dl = window.deadline.timestamp() if window.deadline else float("inf")
        rows.append((i, round(t, 6), flex, dl, order.order_code))
    rows.sort(key=lambda x: (-x[1], x[2], x[3], x[4]))
    return [x[0] for x in rows]


def _unassigned(order: Order, window: TimeWindow, rejected: list[str], detail: str = "") -> ScheduleItem:
    codes = tuple(dict.fromkeys(rejected or [reasons.NO_FEASIBLE_ROUTE]))
    return ScheduleItem(order_code=order.order_code, status=STATUS_UNASSIGNED,
                        deadline=window.deadline, reasons=codes,
                        detail=detail or "；".join(reasons.label(c) for c in codes))


def _item_from_option(order: Order, opt: _Option, window: TimeWindow) -> ScheduleItem:
    reasons_list: list[str] = []
    if opt.late_hours > 1e-9:
        reasons_list.append(REASON_LATE)
    if opt.over_cap > 1e-9:
        reasons_list.append(REASON_CAP_OVER)
    if opt.over_storage > 1e-9:
        reasons_list.append(REASON_STO_OVER)
    status = STATUS_LATE if opt.late_hours > 1e-9 else STATUS_ON_TIME
    bits = []
    if opt.late_hours > 1e-9:
        bits.append(f"晚于离港 {opt.late_hours:.1f} 小时（分理时间不足，应改配下一班）")
    if opt.over_cap > 1e-9:
        bits.append(f"超运力 {opt.over_cap:.0f} 台·日")
    if opt.over_storage > 1e-9:
        bits.append(f"超库容 {opt.over_storage:.0f} 台·日")
    if opt.worst:
        bits.append(f"最紧池 {opt.worst[1]}@{opt.worst[2]} 超 {opt.worst[0]:g}")
    if opt.holding_days:
        bits.append(f"到港待装 {opt.holding_days} 天")
    shifted = 0
    if window.dispatch is not None:
        shifted = max(0, (opt.dispatch.date() - window.dispatch.date()).days)
    return ScheduleItem(
        order_code=order.order_code, status=status, route=opt.route,
        dispatch=opt.dispatch, arrival=opt.arrival, deadline=window.deadline,
        shifted_days=shifted, late_hours=opt.late_hours, holding_days=opt.holding_days,
        freight=opt.freight, holding_cost=opt.holding, congestion_cost=opt.congestion,
        late_penalty=opt.late_penalty, overflow_capacity=opt.over_cap,
        overflow_storage=opt.over_storage, overflow_penalty=opt.overflow_penalty,
        total_cost=opt.freight + opt.holding + opt.congestion + opt.late_penalty + opt.overflow_penalty,
        reasons=tuple(reasons_list), detail="；".join(bits), worst_overflow=opt.worst,
        usage=opt.usage)


def _stats(items: list[ScheduleItem], elapsed: float) -> dict:
    on_time = sum(1 for it in items if it.status == STATUS_ON_TIME)
    late = sum(1 for it in items if it.status == STATUS_LATE)
    unassigned = sum(1 for it in items if it.status == STATUS_UNASSIGNED)
    cap_over = sum(1 for it in items if it.overflow_capacity > 1e-9)
    sto_over = sum(1 for it in items if it.overflow_storage > 1e-9)
    reason_counts: dict[str, int] = {}
    for it in items:
        for code in it.reasons:
            reason_counts[code] = reason_counts.get(code, 0) + 1
    return {
        "orders": len(items),
        "on_time": on_time, "late": late, "unassigned": unassigned,
        "on_time_pct": round(100.0 * on_time / len(items), 3) if items else 0.0,
        "late_pct": round(100.0 * late / len(items), 3) if items else 0.0,
        "unassigned_pct": round(100.0 * unassigned / len(items), 3) if items else 0.0,
        "with_overflow_capacity": cap_over,
        "with_overflow_storage": sto_over,
        "late_hours_total": round(sum(it.late_hours for it in items), 2),
        "holding_days_total": sum(it.holding_days for it in items),
        "freight_total": str(sum((it.freight for it in items), ZERO)),
        "holding_cost_total": str(sum((it.holding_cost for it in items), ZERO)),
        "congestion_cost_total": str(sum((it.congestion_cost for it in items), ZERO)),
        "late_penalty_total": str(sum((it.late_penalty for it in items), ZERO)),
        "overflow_penalty_total": str(sum((it.overflow_penalty for it in items), ZERO)),
        "total_cost": str(sum((it.total_cost for it in items), ZERO)),
        "reasons": dict(sorted(reason_counts.items(), key=lambda kv: -kv[1])),
        "elapsed_s": round(elapsed, 3),
    }


def solve_schedule(order_routes, policy: SchedulePolicy | None = None,
                   limits: Mapping | None = None, *, blocks=None,
                   book: ResourceBook | None = None) -> ScheduleResult:
    """v1.1 主入口：`order_routes = [(Order, [Route, ...]), ...]`。

    `limits` 是 `{池键: 台/日}`（或 `ResourceCapacity`）；也可直接传 `book` 复用台账/看缺口。
    """
    t0 = _time.perf_counter()
    policy = policy or SchedulePolicy()
    book = book or ResourceBook.from_limits(limits)
    block_cons = _block_constraints(blocks)

    prepared = []
    for pair in order_routes or ():
        order, routes = pair
        window = resolve_window(order, hard=False, mode=policy.deadline_mode,
                                cutoff_hour=policy.late_cutoff_hour,
                                shift_hours=policy.late_shift_hours)
        kept = retain_routes(routes, policy.candidate_limit)
        prepared.append(_prepare(order, kept, window, policy))

    order_idx = _priority_order(prepared, policy, book)

    # 缺口预登记：每单用代表候选（第 1 条路线 × 最早发运日）把容量+库容池都解析一次，
    # 保证「没配数据的池」即使后面被短路跳过、也能进缺口清单。
    for info in prepared:
        window, routes = info["window"], info["routes"]
        if not routes or window.dispatch is None:
            continue
        r = routes[0]
        arrival0 = window.dispatch + timedelta(days=float(r.otd_days))
        for kind, key, fb, day, qty in _slots(info["order"], r, window.dispatch,
                                              arrival0, window, policy):
            book.resolve(kind, key, fb, day)

    items: list[ScheduleItem | None] = [None] * len(prepared)

    for i in order_idx:
        info = prepared[i]
        order, window, routes = info["order"], info["window"], info["routes"]
        if not routes:
            items[i] = _unassigned(order, window, info["rejected"])
            continue
        best: _Option | None = None
        blocked_any = False
        for r in routes:
            nm = _n_max(window.dispatch, r.otd_days, window.deadline)
            for off in _offsets(nm, policy):
                d = window.dispatch + timedelta(days=off)
                opt = _evaluate(order, r, d, window, book, policy, block_cons, off)
                if opt is None:
                    blocked_any = True
                    continue
                if best is None or opt.key < best.key:
                    best = opt
        if best is None:
            codes = [reasons.LINE_BLOCKED] if blocked_any else [reasons.NO_FEASIBLE_ROUTE]
            items[i] = _unassigned(order, window, info["rejected"] + codes)
            continue
        for pool, day, qty in best.commit:
            book.add(pool, day, qty)
        items[i] = _item_from_option(order, best, window)

    elapsed = _time.perf_counter() - t0
    final_items = [it for it in items if it is not None]
    return ScheduleResult(items=final_items, data_gaps=book.gap_report(),
                          fallbacks=book.fallback_report(),
                          stats=_stats(final_items, elapsed),
                          policy=policy, elapsed_s=elapsed)
