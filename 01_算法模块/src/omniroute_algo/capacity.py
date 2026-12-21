"""资源容量与容量修复（S4）。

Q2.1–Q2.4 / P-* 口径（2026-12-04）：

- **直接接入产能**：站台 / 线路 / 节点产能按「台」计，按**日桶**（资源 × 日期）占用；
- **产能口径**：`CAPACITY = CAPACITY_VALUE × CAPACITY_PER_UNIT`（后端在 IO 层算好，
  算法层只收「台/日」的 `limit`）；
- **查不到的**：出发城市公路日运量默认 **400**（先代码写死，后端可经策略覆盖），
  其余查不到 = **无限**；
- **违反也要运走**（Q2.2）：本模块只负责「择优 + 尽量不超」并标记 `CAPACITY_INFEASIBLE`；
  公路兜底与风险告警在 S5 / `engine` 处理。

本模块纯函数 + 可变台账（`CapacityLedger`），不 import 任何 DB / HTTP / ORM 模块。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from . import reasons
from .constraints import Candidate, Violation, first_violation
from .objective import CostFunction, Objective, rank

# 出发城市公路日运量默认值（Q2.4：其余查不到 = 无限）。
DEFAULT_ROAD_CITY_DAILY = 400.0

SCOPE_LINE = "LINE"
SCOPE_POINT = "POINT"
SCOPE_CITY_ROAD = "CITY_ROAD"
SCOPES = (SCOPE_LINE, SCOPE_POINT, SCOPE_CITY_ROAD)

CITY_ROAD_PREFIX = "city-road:"
# 后端池快照里的「出发城市公路」类别（与 `capacity.pool_snapshot` 同一套词）。
POOL_OUT_CITY = "OUT|CITY"


def pool_of(key: str) -> str:
    """资源键 → 人能看懂的池名（写 `capacity_usage` 与页面展示用）。

    ⚠ 站台只到 `POINT` 粒度：算法层的资源键不区分「出发站台 / 到达站台」两个池，
    因为后端台账行的键体系（`node_code`）还没打通（2026-12-11 已记录待办）。
    """
    if key.startswith(CITY_ROAD_PREFIX):
        return f"{POOL_OUT_CITY}|{key.split(':', 1)[1]}"
    if key.startswith("point:"):
        return f"POINT|{key.split(':', 1)[1]}"
    if key.startswith("line:"):
        return f"LINE|{key.split(':', 1)[1]}"
    return key


def from_pool_snapshot(snapshot) -> tuple[dict[str, "ResourceCapacity"], float | None]:
    """把后端**池快照**里的「出发城市公路额度」翻成算法层资源键。

    ⚠ 为什么只翻这一类：站台/线路的真实额度来自台账行（`capacities`），
    池快照里那部分是它们归一化后的**副本**，两套键各有来源，混用会重复登记。
    城市公路恰恰相反——台账里没有 CITY_ROAD 行，额度只存在于池快照，
    所以算法层不接它就只能吃 `road_daily_default`（默认 400），
    与 `audit.py` 的 H6 复算（按池快照的 600/400）**两套口径**，
    结果就是「算法按 400 排满了、审计按 600 说没超」这类对不上账。

    ⚠ 2026-12-14 修：**池键是两段前缀**（`OUT|CITY|郑州市`），此前这里写
    `str(key).partition("|")` 只切出第一段 `"OUT"`，而 `POOL_OUT_CITY == "OUT|CITY"`
    ⇒ 条件恒不成立、**一条配额都登记不上**，`caps` 恒为空字典，
    14 号那天这条修复等于没生效（计划7 实测城市公路仍按缺省 300 在排）。
    改用**完整前缀**匹配后，城市公路取到池快照同一份（郑州 600 / 南京 400…）。
    同批的站台侧是另一个问题（台账 `node_code` ↔ 段 `src_name` 两套键，见 `pool_of`）。
    """
    caps: dict[str, ResourceCapacity] = {}
    default = None
    data = snapshot or {}
    prefix = f"{POOL_OUT_CITY}|"
    for key, limit in (data.get("pools") or {}).items():
        raw = str(key)
        if not raw.startswith(prefix) or limit in (None, ""):
            continue
        name = raw[len(prefix):].strip()
        if not name:
            continue
        caps[city_road_key(name)] = ResourceCapacity(
            key=city_road_key(name), scope=SCOPE_CITY_ROAD, limit=float(limit),
            source="POOL_SNAPSHOT")
    raw = (data.get("defaults") or {}).get(POOL_OUT_CITY)
    if raw not in (None, ""):
        default = float(raw)
    return caps, default


def _day_str(day) -> str:
    """把 `date` / `datetime` / ISO 串统一成 `YYYY-MM-DD`（用于生效区间比较）。"""
    if day is None:
        return ""
    if isinstance(day, datetime):
        return day.date().isoformat()
    if isinstance(day, date):
        return day.isoformat()
    return str(day)[:10]


# ---------------------------------------------------------------- 资源键（与后端 IO 同口径）

def line_key(rcd: str, line_code: str) -> str:
    """线路资源：`line:{rcd}:{tpl}`（对应后端 `JCD_CODE + TPL_CODE`）。"""
    return f"line:{rcd}:{line_code}"


def point_key(node: str) -> str:
    """节点资源：`point:{节点名}`（对应后端 `NODE_CODE`）。"""
    return f"point:{node}"


def city_road_key(city: str) -> str:
    """出发城市公路资源：`city-road:{城市}`。"""
    return f"{CITY_ROAD_PREFIX}{city}"


# ---------------------------------------------------------------- 容量定义

@dataclass(frozen=True)
class ResourceCapacity:
    """一条资源容量：`limit` 单位为**台/日**，`None` 表示无限。"""

    key: str
    scope: str = SCOPE_LINE
    limit: float | None = None
    unit: str = "R"
    source: str = ""
    start_date: str = ""
    end_date: str = ""
    priority: float = 0.0

    @property
    def unlimited(self) -> bool:
        return self.limit is None

    def applies_on(self, day) -> bool:
        """该容量在 `day` 当天是否生效：`start_date`/`end_date` 闭区间，留空表示不限。"""
        stamp = _day_str(day)
        if not stamp:
            return True
        start = (self.start_date or "")[:10]
        end = (self.end_date or "")[:10]
        return not ((start and stamp < start) or (end and stamp > end))

    @classmethod
    def from_mapping(cls, row: dict) -> "ResourceCapacity":
        """从后端产能行构造；`limit` 优先取已算好的 `capacity`，否则 `value × per_unit`。"""
        limit = row.get("capacity")
        if limit in (None, ""):
            value, per_unit = row.get("value"), row.get("per_unit")
            limit = (float(value) * float(per_unit)
                     if value is not None and per_unit is not None else None)
        return cls(
            key=str(row.get("key") or ""),
            scope=(row.get("scope") or SCOPE_LINE).upper(),
            limit=None if limit in (None, "") else float(limit),
            unit=(row.get("unit") or "").upper(),
            source=str(row.get("source") or ""),
            start_date=str(row.get("start_date") or ""),
            end_date=str(row.get("end_date") or ""),
            priority=float(row.get("priority") or 0.0),
        )


def from_effective_items(items):
    """把后端已按版本选出的产能行翻译成算法层资源键 → `ResourceCapacity`。

    后端行：LINE 用 `(rcd, tpl)`，POINT 用 `node_code`；缺键的行直接跳过（挂不上资源）。
    """
    capacities: dict[str, ResourceCapacity] = {}
    for item in items or ():
        scope = (item.get("scope") or SCOPE_LINE).upper()
        if scope == SCOPE_LINE:
            rcd = item.get("rcd") or (item.get("key") or "").split(":")[0]
            tpl = item.get("tpl") or (item.get("key") or "").split(":")[-1]
            if not rcd or not tpl:
                continue
            key = line_key(rcd, tpl)
        elif scope == SCOPE_POINT:
            node = item.get("node_code") or item.get("key") or ""
            if not node:
                continue
            key = point_key(node)
        else:
            key = str(item.get("key") or "")
            if not key:
                continue
        capacities[key] = ResourceCapacity.from_mapping({**item, "key": key, "scope": scope})
    return capacities


# ---------------------------------------------------------------- 占用（需求）

def requirements(c: Candidate) -> tuple[tuple[str, date, float], ...]:
    """候选在各资源上的日占用：`(资源键, 日期, 台数)`。

    逐段按**该段实际占用日**：段开始日计入线路与起点节点，段结束日计入终点节点；
    公路段还按**出发城市**占用 `city-road:` 日桶。发运时刻缺失（无窗口）时返回空。
    """
    if c.window.dispatch is None:
        return ()
    qty = float(c.order.quantity or 1.0)
    offsets = c.route.offsets()
    out: list[tuple[str, date, float]] = []
    for segment, (offset_in, offset_out) in zip(c.route.segments, offsets):
        start_day = _add_days(c.window.dispatch, offset_in)
        end_day = _add_days(c.window.dispatch, offset_out)
        if segment.line_code:
            out.append((line_key(c.route.rcd, segment.line_code), start_day, qty))
        if segment.src_name:
            out.append((point_key(segment.src_name), start_day, qty))
        if segment.dest_name:
            out.append((point_key(segment.dest_name), end_day, qty))
        if (segment.trans_mode or "").upper() == "R":
            city = segment.src_city or c.order.src_city
            if city:
                out.append((city_road_key(city), start_day, qty))
    return tuple(out)


def _add_days(dt: datetime, days: float) -> date:
    return (dt + timedelta(days=float(days or 0))).date()


def usage_of(c: Candidate) -> dict[tuple[str, str], float]:
    """候选占用的 `{(资源键, ISO 日期): 台数}`，同键同日自动累加。"""
    used: dict[tuple[str, str], float] = {}
    for key, day, qty in requirements(c):
        slot = (key, day.isoformat())
        used[slot] = used.get(slot, 0.0) + qty
    return used


# ---------------------------------------------------------------- 台账

def _day_key(day: date | str) -> str:
    return day if isinstance(day, str) else day.isoformat()


@dataclass
class CapacityLedger:
    """资源 × 日 的占用台账；未登记的键按默认规则解析。"""

    capacities: dict[str, ResourceCapacity] = field(default_factory=dict)
    road_daily_default: float | None = None   # 2026-12-16 主人定：没配点线表 = 无限（原缺省 400 作废）
    used: dict[tuple[str, str], float] = field(default_factory=dict)

    def capacity_of(self, key: str, day=None) -> ResourceCapacity:
        found = self.capacities.get(key)
        if found is not None:
            if found.applies_on(day):
                return found
            # 该键有登记但不在生效区间 → 视为无限，避免过期产能把单卡死。
            return ResourceCapacity(key=key, scope=found.scope, unit=found.unit,
                                    limit=None, source="OUT_OF_RANGE")
        if key.startswith(CITY_ROAD_PREFIX):
            return ResourceCapacity(key=key, scope=SCOPE_CITY_ROAD,
                                    limit=self.road_daily_default, source="DEFAULT")
        return ResourceCapacity(key=key, limit=None, source="DEFAULT")   # 其余 = 无限

    def limit_of(self, key: str, day=None) -> float | None:
        return self.capacity_of(key, day).limit

    def load(self, key: str, day: date | str) -> float:
        return self.used.get((key, _day_key(day)), 0.0)

    def remaining(self, key: str, day: date | str) -> float | None:
        """剩余可用台数；无限资源返回 None。"""
        limit = self.limit_of(key, day)
        if limit is None:
            return None
        return limit - self.load(key, day)

    def can_fit(self, key: str, day: date | str, qty: float) -> bool:
        remaining = self.remaining(key, day)
        return remaining is None or qty <= remaining + 1e-9

    def add(self, key: str, day: date | str, qty: float) -> None:
        slot = (key, _day_key(day))
        self.used[slot] = self.used.get(slot, 0.0) + float(qty or 0.0)

    def commit(self, c: Candidate) -> None:
        for key, day, qty in requirements(c):
            self.add(key, day, qty)

    def overflows(self) -> list[dict]:
        """当前台账中超限的资源 × 日（`used > limit`）。"""
        out = []
        for (key, day), value in self.used.items():
            limit = self.limit_of(key, day)
            if limit is not None and value > limit + 1e-9:
                out.append({"key": key, "day": day, "used": value, "limit": limit})
        return sorted(out, key=lambda x: (x["key"], x["day"]))


# ---------------------------------------------------------------- 校验 / 修复

def capacity_violation(c: Candidate, ledger: CapacityLedger) -> Violation | None:
    """该候选按当前台账是否超出任一资源日容量（短路返回第一条）。"""
    for key, day, qty in requirements(c):
        if not ledger.can_fit(key, day, qty):
            remaining = ledger.remaining(key, day) or 0.0
            return Violation(reasons.CAPACITY_INFEASIBLE,
                             f"{key} 在 {day.isoformat()} 需 {qty} 台，剩余 {remaining:.2f}",
                             key)
    return None


def capacity_violations(c: Candidate, ledger: CapacityLedger) -> list[Violation]:
    """全部超限命中（用于留痕「为什么没选它」）。"""
    hits = []
    for key, day, qty in requirements(c):
        if not ledger.can_fit(key, day, qty):
            remaining = ledger.remaining(key, day) or 0.0
            hits.append(Violation(reasons.CAPACITY_INFEASIBLE,
                                  f"{key} 在 {day.isoformat()} 需 {qty} 台，剩余 {remaining:.2f}",
                                  key))
    return hits


def usage_items(c: Candidate) -> tuple[dict, ...]:
    """候选占用的明细条目（`pool` 给人看，`key` 是算法层资源键，`day`/`qty` 是占用）。

    ⚠ `day` 必须序列化成 ISO 串：这些条目要跟着决策 dict 落库（`json.dumps`），
    留 `date` 对象会在写 payload 时抛 `not JSON serializable`。
    """
    return tuple({"pool": pool_of(key), "key": key, "day": _day_str(day), "qty": qty}
                 for key, day, qty in requirements(c))


# 无截单时的兜底扫描上限（天）。正常情况下**根本用不到**：有截单时循环会被 `DEADLINE_MISS`
# 自然收口（到达晚于截单就停）。但「截单为空 + 某资源额度恒为 0」的组合会让逐日试**永远试不完**，
# 那时用这个上限兜一下，别让求解挂在单个订单上。
_SAFETY_SCAN_DAYS = 400


def scan_horizon(c: Candidate, max_shift_days: int | None) -> int:
    """逐日试探的**扫描上限**（天）：`None` = 不设限（由截单日期收口）。

    主人的口径（2026-12-11）是「**顺延不用设限制，只要能满足截单**」，所以默认 `None`：
    真实的边界是截单日期 —— 每次往后挪一天到达就更晚，命中 `DEADLINE_MISS` 即放弃。
    `max_shift_days` 只在两种场合还留着：① 显式要一个上限（请求 / `OMNIROUTE_MAX_SHIFT_DAYS`）；
    ② 没有截单（`window.deadline is None`）时兜底，避免恒 0 额度的资源把循环卡死。
    """
    if max_shift_days is None:
        return _SAFETY_SCAN_DAYS
    return max(0, int(max_shift_days))


def first_fit(c: Candidate, ledger: CapacityLedger, *, constraints=(),
              max_shift_days: int | None = None) -> Candidate | None:
    """取**最早能装下**的发运日：当天已满就往后逐日试，边界由截单日期收口。

    口径（2026-12-11 主人定）：**可发运日只是「最早可发」**，不是「必须当天发运」——
    运力是按自然日重置的，所以当天排满时应当顺延，而不是判「运力不足」弃单。
    `max_shift_days=None`（默认）= **不设上限**，能排到哪天算哪天，只要赶得上截单；
    给了数才是「最多只许顺延 N 天」。边界见 `scan_horizon`。

    - 能当天就当天（顺延是补救，不是偏好）；
    - 顺延后要重新过一遍全约束（禁运是按运输期判的，挪一天可能挪进禁运窗口）；
    - 命中 `DEADLINE_MISS` 立即放弃（越顺越晚，再试没有意义）；
    - 都不行返回 `None`，调用方按原口径判原因（运力不足 / 时效不可行）。
    """
    for days in range(0, scan_horizon(c, max_shift_days) + 1):
        attempt = c.shifted(days)
        if constraints:
            hit = first_violation(attempt, constraints)
            if hit is not None:
                if hit.code == reasons.DEADLINE_MISS:
                    return None            # 越顺越晚，再往后试没有意义
                continue
        if capacity_violation(attempt, ledger) is None:
            return attempt
    return None


@dataclass(frozen=True)
class CapacityDecision:
    """容量修复后的一单结果。`candidate=None` 表示**所有候选都超容**（含顺延到上限）。"""

    order_code: str
    candidate: Candidate | None
    reason_code: str | None = None
    violations: tuple[Violation, ...] = ()
    # 选中后实际占用的「资源 × 日 × 台数」（写进决策的 `capacity_usage`，H10 要它）。
    usage: tuple[dict, ...] = ()

    @property
    def assigned(self) -> bool:
        return self.candidate is not None


def allocate(candidate_groups, *, objective: Objective,
             cost_fn: CostFunction | None = None,
             ledger: CapacityLedger, constraints=(),
             max_shift_days: int | None = None) -> list[CapacityDecision]:
    """容量修复（贪心）：逐单按目标择优，跳过超容候选，选中即占用台账。

    - 这是**确定性**修复：组内顺序按 `objective.rank`，组间按传入顺序；
    - 候选当天装不下时先**顺延**（`max_shift_days=None` = 不设上限，边界是截单日期，见 `first_fit`），
      顺延也装不下才判超容；所有候选都超容时不硬塞（避免台账被假占用污染），
      记 `CAPACITY_INFEASIBLE` 并保留命中明细，交给 S5 / `engine` 做「必须运走」的公路兜底。
    - `violations` 里的 `target` 记的是**该条候选的 rcd**，`detail` 里带资源键与当天余量，
      页面据此回答「这条候选为什么没选」。
    """
    decisions: list[CapacityDecision] = []
    for group in candidate_groups or ():
        ranked = rank(group, objective, cost_fn)
        picked = None
        violations: list[Violation] = []
        for c in ranked:
            attempt = first_fit(c, ledger, constraints=constraints,
                                max_shift_days=max_shift_days)
            if attempt is not None:
                picked = attempt
                ledger.commit(picked)
                break
            violations.extend(Violation(v.code, v.detail, c.route.rcd)
                              for v in capacity_violations(c, ledger))
        if picked is not None:
            decisions.append(CapacityDecision(
                picked.order.order_code, picked, usage=usage_items(picked)))
        else:
            decisions.append(CapacityDecision(
                ranked[0].order.order_code if ranked else "",
                None, reasons.CAPACITY_INFEASIBLE, tuple(violations)))
    return decisions
