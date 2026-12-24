"""v1.5.2 排程器：软罚全量分理 + 刚性预留 + 紧张度排序 + 城市兜底 + 库容 + 停车费 + 1-opt 改进 + 全区间按需候选 + 集港停车。

v1.5.2（2026-12-22）相对 v1.5：**铁路成本回到 v1.4 原口径（无车皮计价/无废位）**，
其余 v1.5 相对 v1.4 的改动原样保留（单目标成本、三类输出与缺口明细、无线路 OD、
全区间按需候选、集港停车、验算同步）；相对 v1.4 的全部改动见
`07_v1.5修改说明与结果/v1.5.2修改说明与真数据对比_20261222.md`。
- `rail_wagon_pricing` 默认 `False` → `_settle_rail` 直接返回（`stats.rail.enabled=False`、
  `rail_batch / rail_wagons / rail_waste_cost` 全 0，`total_cost` 不含废位）；
- 选路阶段始终按线性单台价（`route.cost`），v1.5.1 的选路车皮边际不计入（未启用）。

v1.5（2026-12-22，评审第三轮）：单目标成本 = 运费 + 停车 + 拥挤 + 迟到罚(1e8/单) +
超运力(5000/台·日) + 超库容(3000/台·日)；三类输出 `category`/`class_reasons`/`shortages`；
无线路 OD 聚合 `no_route_od`；候选全量紧凑存 + `date_window="full"` 区间不预展、从 JIT 往前
按需展开（lean 干净跳过 + 理论下界剪枝）；`holding_mode="entry"` 集港停车（到港早于
`requestentrytime` 才计）；铁路车皮计价（结算层：按 TPL×铁路段发运日累计、`wagons=ceil(n/290)`、
废位按台数分摊 `rail_waste_cost`，评估仍线性，**v1.5.2 已关**）；验算同步。

v1.4（2026-12-21，纯提速原型，**逐单结果与 v1.3 完全一致**）：
- `lean_options`：贪心/1-opt 每条路线先只评「JIT 主方案」（最晚按时发运日；赶不上则最早日）；
  主方案干净（按时、零超占、零拥挤加价）⇒ 该路线其余日期必不更优（停车费单调 + 超占/加价更差），
  只对脏主方案的路线展开其余日期（展开按由晚到早，零拥挤零超占成本下界超当前最优即停）；
- `fast_path`：槽位模板（按参考发运日预解析 pid/limit/相对日偏移；容量 + 起点库容 + 目的库容
  三段整数日序循环内联进 `_evaluate_tmpl`），tightness 需求估算直接读模板，缺口在模板构建时登记；
- `parallel_trials`：多起点按进程并行（Windows spawn；模板以 Route 为键随 prepared pickle，
  子进程台账 clone 继承 pid 映射与解析缓存/缺口兜底登记）；
- 三个开关默认全开，设 `lean_options=False, fast_path=False` 即精确回到 v1.3 行为（对照用）。

v1.3（2026-12-21 评审第二轮）：
- 刚性单优先 + 预留席位：只有 1 条按时路线或 1 个按时发运日的单先占坑；弹性单看到的
  有效额度 = 池上限 - 尚未落位的刚性单预留量（`reserve_rigid`）；
- 紧张度按「池 × 日」且需求按每单**按时可行的全部路线 ×（最早日+JIT 日）**估算；
- 拥挤加价按剩余容量阶梯：用量 <50% 不加、50%~80% 一档、80%~100% 三档、≥100% 四档；
- 候选 1+1+1 保底 + (成本×时效) Pareto 前沿 + 成本补足，裁剪留记录（`trims`）；
- `widen_on_late`：迟到/未分理且候选被裁过的单 → 全量路线重试一次；
- 「已过船期」原因码：可发运时刻已晚于本班船离港的迟到单记 `SAILING_PASSED`（非普通迟到）。

业务口径（2026-12-21 评审，v1.1 落地、v1.2 深化）：

1. **不「赶不上就淘汰」**：到港晚于离港时刻（`sailing_time`）→ 迟到分理（`LATE_DEADLINE`
   + 迟到小时 + 大罚），目标**字典序**：迟到单数/迟到小时 → 超运力/超库容台·日 →
   运费+停车费+拥挤价 → OTD → RCD → 偏移（确定性 tie-break）。
2. **公路不是兜底**：R/W/S 同场竞争，公平比价；没有 `road_fallback` 特殊分支。
3. **库容（在库/在港台数 ≤ 上限）**：`storage:{仓}` / `city-storage:{城市}` 池，按天展开：
   起点仓「待发在库」（回看 `storage_lookback_days` 天）+ 目的仓「到港待装」
   （到达日 → 开船前一日）。
4. **城市级兜底 + 数据缺口清单**：`point:{仓}` 没配 → 回落 `city-point:{城市}`（同城共享），
   命中记 `fallbacks`；`storage:{仓}` 没配 → 回落 `city-storage:{城市}`；两级都没配记
   `gaps`，求解完在 `data_gaps` 列出，**不默认「无限运力」静默放行**。
5. **先紧张后弹性**：按池「需求 ÷ 额度」紧张度排序逐单占位（也可切 `input` / `slack` /
   `deadline`）。
6. **用到一半就加价**：`capacity` 池用量率 ≥ `congestion_threshold`（默认 50%）按台加价
   （50%~100% 三等分 1/2/3 档，≥100% 4 档）；可叠加 `congestion_rate`（按运费比例加价）。
7. **候选保留「1+1+1」**：最便宜 / 最快 / 每种方式各 1 条，其余按成本补到 6 条；日期不预裁。
8. **停车费（小罚）**：到港后到开船前待装天数 × `holding_per_day`（很小），把订单
   「往装船窗推」（JIT）。
9. **v1.2 新增——改进阶段（1-opt 重排）**：贪心占位后，逐单把自己的占位撤掉、对**当前**
   台账重新评估全部候选，键更小就换（换路线/换发运日/换池）；只重排「有问题」或
   「周围环境变了」的单，未变化的不搜；多轮直到收敛或 `improve_passes` 用尽。
   贪心阶段台账只增不减 ⇒ 已排干净的单环境不变时不可能变好，剪枝是安全的。
10. **v1.2 新增——多起点择优**：`priority_trials` 给多个排序口径各跑一遍（贪心+改进），
    按全局目标 `(未安排, 迟到单数, 迟到小时, 池日超容台·日, 运费+停车+拥挤)` 取最优。
    默认 `("tightness", "code")`；`SchedulePolicy.fast()/standard()/precise()` 三档预设。
11. **v1.2 结算与报表**：改进结束后按**最终**台账重估每单（`_settle`）——单内超容按占用
    分摊（同槽各单之和 = 池日真实超量），拥挤价按最终利用率计；`stats["slot_over"]` 给
    池日级真实超量（运力/库容分开）。

性能（v1.2）：台账占用键用 `pid*1_000_000 + 日序数` 整数（不再逐槽 `date.isoformat`）；
解析结果带缓存（含缺口池，不再每次重算）；`resolve` 返回 `(pool, pid, limit)`；
评价热路径内联；候选 `(路线, 发运日)` 每单只展开一次。

纯函数 + 可变台账，不 import 数据库/HTTP；只接收 dataclass / dict。
"""
from __future__ import annotations

import math as _math
import os as _os
import time as _time
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Mapping

from . import reasons
from .capacity import CITY_ROAD_PREFIX, ResourceCapacity
from .constraints import Candidate, LegBlock, RouteBlock, first_violation
from .entities import Order, Route
from .timewindow import TimeWindow, resolve_window

ZERO = Decimal("0")


def _num_str(x: Decimal) -> str:
    """金额/数量转短字符串：去掉多余尾零（0.0 → 0，10.0 → 10），避免报表口径不一致。"""
    s = format(x, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s or "0"


_DS = 1_000_000          # 日序数编码基数（date.toordinal() < 1e6）

STATUS_ON_TIME = "ON_TIME"
STATUS_LATE = "LATE"
STATUS_UNASSIGNED = "UNASSIGNED"

ST_POINT = "point:"
ST_CITY_POINT = "city-point:"
ST_LINE = "line:"
ST_CITY_ROAD = CITY_ROAD_PREFIX
ST_STORAGE = "storage:"
ST_CITY_STORAGE = "city-storage:"

# 新增原因码（与旧 reasons 同表，见 reasons.LABELS）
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


def _ord(day) -> int:
    """date / datetime / ISO 串 / int → 日序数（整数）。"""
    if type(day) is int:
        return day
    if isinstance(day, datetime):
        return day.date().toordinal()
    if isinstance(day, date):
        return day.toordinal()
    if isinstance(day, int):
        return int(day)
    return date.fromisoformat(str(day)[:10]).toordinal()


def _ord_iso(o: int) -> str:
    return date.fromordinal(int(o)).isoformat()


# ---------------------------------------------------------------- 策略

@dataclass(frozen=True)
class SchedulePolicy:
    """v1.2 排程策略（金额单位：元）。字典序层级：迟到 > 溢出 > 正常成本。"""

    # 时间口径（与 v1.0 timewindow 同口径；默认按业务确认的「船离港时间」）
    deadline_mode: str = "sailing_time"
    late_cutoff_hour: int = 16
    late_shift_hours: int = 12
    allowed_modes: tuple[str, ...] = ("R", "W", "S")
    max_cost_per_order: Decimal | None = None

    # 罚价（v1.5：单目标 = 运费 + 惩罚；层级靠权重：迟到 >> 超运力 > 超库容 > 拥挤 > 停车）
    late_order_penalty: Decimal = Decimal("100000000")    # v1.5：每单迟到 1e8（> 全量超运力+超库容+运费差）
    late_hour_penalty: Decimal = Decimal("0")             # v1.5：去掉小时罚（迟到只记单数）
    capacity_overflow_penalty: Decimal = Decimal("5000")  # 每超 1 台·日（运力）
    storage_overflow_penalty: Decimal = Decimal("3000")   # 每超 1 台·日（库容）
    holding_per_day: Decimal = Decimal("0.1")             # v1.5：停车费 0.1 元/台·日（只算到港早于集港）
    holding_mode: str = "entry"                           # v1.5："entry"=早于 requestentrytime 才计；"sailing"=旧口径
    congestion_threshold: float = 0.5                     # 池用量率 ≥ 该值开始加价（ladder 为空时用三等分）
    # 拥挤加价阶梯（按用量率分档；v1.3 按评审口径改为「按剩余容量」）：
    # 用量 <0.5（剩 >50%）不加；0.5~0.8（剩 20%~50%）1 档；0.8~1.0（剩 ≤20%）3 档；≥1.0 超容 4 档。
    # 上限 4×surcharge 必须远小于迟到罚（默认 200 ≪ 100 万）。
    congestion_ladder: tuple[tuple[float, int], ...] = ((0.5, 1), (0.8, 3), (1.0, 4))
    congestion_surcharge: Decimal = Decimal("50")         # 每台·次 加价基数（× 档位）
    congestion_rate: Decimal = Decimal("0")               # >0 时按「运费 × rate × 最高档位」叠加

    # v1.3 口径（2026-12-21 评审）
    reserve_rigid: bool = True            # 刚性单（只 1 条路线或 1 个日期能赶上船）优先占位＝预留席位
    widen_on_late: bool = True            # 迟到/未分理且候选被裁过的单 → 放宽召回用全量候选重试一次

    # 扫描 / 裁剪参数
    candidate_limit: int = 0            # v1.5：默认不裁路线（0 = 不裁；真数据每单 1~5 条）
    storage_lookback_days: int = 14     # 起点仓「待发在库」只回看发运日前 N 天
    sample_window_days: int = 7         # 仅 date_window="sample" 时用
    date_window: str = "full"           # v1.5："full"=可发运日 [0, n_max] 全区间（按需展开，不预展）；"sample"=旧稀疏
    # v1.5：铁路车皮计价（结算层：每车皮固定价=290×单台价、满载 290、按 TPL×铁路发运日累计）
    # v1.5.2：默认关闭 → 铁路成本回到 v1.4 原口径（无车皮计价/无废位，`_settle_rail` 直接返回）
    rail_wagon_pricing: bool = False
    rail_wagon_capacity: int = 290
    priority_mode: str = "tightness"    # tightness | slack | deadline | code | urgency | input
    priority_trials: tuple[str, ...] = ("tightness", "code")  # 多起点取全局最优；空=只用 priority_mode
    # 紧急度四档（priority_mode="urgency"）：某方式的 n_max（还能拖几天仍按时）≤ 该值算「紧急」
    urgency_threshold_days: float = 5.0

    # 改进阶段（v1.2）
    improve_passes: int = 2             # 0 = 只贪心（等价 v1.1 一跳口径）

    # v1.4 提速（2026-12-21，均为精确等价改写，不改变结果）
    lean_options: bool = True           # 贪心：每条路线先只评「JIT 主方案」，主方案不干净（迟到/超占/加价）才展开该路线其余日期
    fast_path: bool = True              # 槽位模板 + 整数日序算术（跳过逐槽 _slots/resolve 字符串键开销）
    parallel_trials: bool = False       # 多起点多进程并行（仅 len(trials)>1 时生效；Windows 需在 __main__ 保护内调用）

    # ---- 预设档位（2026-12-21 实测选型，见 04_v1.2对比试验结果） ----
    @classmethod
    def fast(cls) -> "SchedulePolicy":
        """极速档：只贪心（单起点 tightness）。v1.4 实测 A+L 14,469 单约 7s（v1.3 口径约 29s）。"""
        return cls(improve_passes=0, priority_trials=("tightness",))

    @classmethod
    def standard(cls) -> "SchedulePolicy":
        """标准档：FIFO(单号) 排序 + 1 轮改进。v1.4 实测 A+L 约 17s（v1.3 口径约 36s）。"""
        return cls(improve_passes=1, priority_mode="code", priority_trials=())

    @classmethod
    def precise(cls) -> "SchedulePolicy":
        """精排档（默认）：tightness+FIFO 多起点各 2 轮改进取全局最优。

        v1.4 实测 A+L 串行约 71s / 多起点并行 44s（v1.3 口径约 117s）；并行需设 `parallel_trials=True`。
        """
        return cls()


# ---------------------------------------------------------------- 资源台账

@dataclass
class ResourceBook:
    """v1.2 资源台账：运力池 + 库容池 + 用量 + 缺口/兜底记录。

    池键约定（均按「台/日」）：
      point:{仓/站台}        仓级发运运力      → 缺省回落 city-point:{城市}
      city-point:{城市}      城市共享运力池
      line:{rcd}:{tpl}       线路/段运力
      city-road:{城市}       出发城市公路日运量
      storage:{仓}           仓级库容（在库台数）→ 缺省回落 city-storage:{城市}
      city-storage:{城市}    城市共享库容池

    用量 `used` 以整数键 `pid * 1_000_000 + 日序数` 存储（快路径）。
    """

    pools: dict[str, ResourceCapacity] = field(default_factory=dict)
    used: dict[int, float] = field(default_factory=dict)
    gaps: dict[tuple[str, str], dict] = field(default_factory=dict)
    fallbacks: dict[tuple[str, str], dict] = field(default_factory=dict)
    _cache: dict = field(default_factory=dict, repr=False)
    _active_cache: dict = field(default_factory=dict, repr=False)
    _pids: dict[str, int] = field(default_factory=dict, repr=False)
    _names: list[str] = field(default_factory=list, repr=False)
    slot_meta: dict[int, tuple] = field(default_factory=dict, repr=False)  # uk -> (limit, is_cap)
    reserve: dict[int, float] = field(default_factory=dict, repr=False)    # uk -> 刚性单预留台数
    used_rigid: dict[int, float] = field(default_factory=dict, repr=False)  # uk -> 刚性单已占台数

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

    def clone(self) -> "ResourceBook":
        """同配置的新台账（多起点/重跑用）。

        继承池键→pid 编号与解析缓存/缺口/兜底登记（v1.4：槽位模板按 pid 编号引用，clone 必须
        沿用同一编号；缺口/兜底命中数按「首次解析登记」口径随 clone 带入，各起点互不污染计数）。
        """
        return ResourceBook(
            pools=dict(self.pools),
            gaps={k: dict(v) for k, v in self.gaps.items()},
            fallbacks={k: dict(v) for k, v in self.fallbacks.items()},
            _cache=dict(self._cache),
            _active_cache=dict(self._active_cache),
            _pids=dict(self._pids),
            _names=list(self._names),
        )

    # -- 池 id / 用量 ------------------------------------------------------
    def pid(self, pool: str) -> int:
        i = self._pids.get(pool)
        if i is None:
            i = len(self._names)
            self._pids[pool] = i
            self._names.append(pool)
        return i

    def load(self, pool: str, day) -> float:
        return self.used.get(self.pid(pool) * _DS + _ord(day), 0.0)

    def add(self, pool: str, day, qty: float) -> None:
        k = self.pid(pool) * _DS + _ord(day)
        v = self.used.get(k, 0.0) + float(qty)
        if v != 0.0:
            self.used[k] = v
        else:
            self.used.pop(k, None)

    # -- 解析 / 缺口 / 兜底 ------------------------------------------------
    @staticmethod
    def _static(pool) -> bool:
        """无生效区间 → 可按池直接缓存。"""
        return pool is not None and not pool.start_date and not pool.end_date

    def active(self, kind: str, key: str, fallback_key: str | None) -> bool:
        """该池（含城市回落）是否配了数据（任一日期生效即可）。"""
        ck = (kind, key, fallback_key)
        hit = self._active_cache.get(ck)
        if hit is not None:
            return hit
        val = False
        for k in (key, fallback_key):
            if k and self.pools.get(k) is not None:
                val = True
                break
        self._active_cache[ck] = val
        return val

    def resolve(self, kind: str, key: str, fallback_key: str | None, day_o: int):
        """解析生效池 → `(pool, pid, limit)`；未配置 → `(None, -1, None)` 并记缺口。

        `day_o` 为日序数。仓级（有数据）→ 城市级（有数据）→ 缺口。
        """
        ck = (kind, key, fallback_key)
        hit = self._cache.get(ck)
        if hit is not None:
            if hit[0] is None:
                g = self.gaps.get((kind, key))
                if g is not None:
                    g["hits"] += 1
            return hit
        pool = self.pools.get(key)
        if self._static(pool):
            pair = (pool, self.pid(key), None if pool.limit is None else float(pool.limit))
            self._cache[ck] = pair
            return pair
        fb = self.pools.get(fallback_key) if fallback_key else None
        if self._static(fb):
            rec = self.fallbacks.setdefault(
                (kind, key), {"kind": kind, "key": key, "fallback": fallback_key, "hits": 0})
            rec["hits"] += 1
            pair = (fb, self.pid(fallback_key), None if fb.limit is None else float(fb.limit))
            self._cache[ck] = pair
            return pair
        # 带生效区间的池 / 完全没数据：逐日慢路径
        day = date.fromordinal(int(day_o))
        if pool is not None and (pool.limit is None or pool.applies_on(day)):
            return (pool, self.pid(key), None if pool.limit is None else float(pool.limit))
        if fb is not None and (fb.limit is None or fb.applies_on(day)):
            rec = self.fallbacks.setdefault(
                (kind, key), {"kind": kind, "key": key, "fallback": fallback_key, "hits": 0})
            rec["hits"] += 1
            return (fb, self.pid(fallback_key), None if fb.limit is None else float(fb.limit))
        rec = self.gaps.setdefault(
            (kind, key), {"kind": kind, "key": key, "fallback": fallback_key or "", "hits": 0})
        rec["hits"] += 1
        if pool is None and fb is None:
            self._cache[ck] = (None, -1, None)
        return None, -1, None

    def slot_over_total(self) -> dict:
        """按池日级真实占用统计超容量（台·日）：运力 / 库容分开。"""
        cap = sto = 0.0
        meta = self.slot_meta
        for k, q in self.used.items():
            m = meta.get(k)
            if m is None:
                continue
            over = q - m[0]
            if over > 0.0:
                if m[1]:
                    cap += over
                else:
                    sto += over
        return {"capacity": round(cap, 2), "storage": round(sto, 2)}

    def gap_report(self) -> list[dict]:
        rows = [{"kind": g["kind"], "level": _level_of(g["key"]), "key": g["key"],
                 "fallback": g["fallback"], "hits": g["hits"]} for g in self.gaps.values()]
        return sorted(rows, key=lambda r: (r["kind"], r["key"]))

    def fallback_report(self) -> list[dict]:
        rows = [{"kind": f["kind"], "key": f["key"], "fallback": f["fallback"], "hits": f["hits"]}
                for f in self.fallbacks.values()]
        return sorted(rows, key=lambda r: (r["kind"], r["key"]))


# ---------------------------------------------------------------- 候选保留

def retain_routes(routes, limit: int = 6, report: dict | None = None) -> list[Route]:
    """候选保留：1+1+1 保底 + (成本 × 时效) Pareto 前沿 + 成本补足到上限。

    - 保底：最便宜 1 条、最快 1 条、每种运输方式最便宜各 1 条；
    - 前沿：`(cost, otd_days)` 非支配解（不存在更便宜且不更慢 / 不更贵且更快的别条）；
    - 不足 `limit` 时按成本补齐；`limit` 默认 6（建议 5~8）；`limit <= 0` 不裁。
    只按路线裁、**不按日期裁**（发运日由求解展开评估）。
    `report` 给出时填 `kept` 与 `dropped`（rcd / 原因 / 成本 / OTD），做到「谁被砍、为什么」可查。
    """
    rs = [r for r in routes or () if r is not None]
    if report is not None:
        report.clear()
        report["kept"] = []
        report["dropped"] = []
    if not rs:
        return []
    if limit <= 0 or len(rs) <= limit:
        if report is not None:
            report["kept"] = [r.rcd for r in rs]
        return list(rs)

    keep: list[Route] = []
    seen: set[str] = set()
    picked: dict[str, str] = {}

    def add(r, reason: str) -> None:
        if r is not None and r.rcd not in seen:
            seen.add(r.rcd)
            keep.append(r)
            picked[r.rcd] = reason

    priced = [r for r in rs if not r.cost_missing] or rs
    add(min(priced, key=lambda r: (r.cost, r.otd_days, r.rcd)), "cheapest")      # 最便宜
    add(min(rs, key=lambda r: (r.otd_days, r.cost, r.rcd)), "fastest")          # 最快
    for m in ("R", "W", "S"):                                                    # 每种方式最便宜
        group = [r for r in rs if (r.trans_mode or "").upper() == m]
        if group:
            add(min(group, key=lambda r: (r.cost_missing, r.cost, r.otd_days, r.rcd)),
                f"mode:{m}")

    def _dominated(a: Route, b: Route) -> bool:
        """a 支配 b：a 不更贵且不更慢，且至少一项严格更好。"""
        return ((a.cost <= b.cost and a.otd_days <= b.otd_days)
                and (a.cost < b.cost or a.otd_days < b.otd_days))

    front = [r for r in rs if not any(o is not r and _dominated(o, r) for o in rs)]
    for r in sorted(front, key=lambda r: (r.cost_missing, r.cost, r.otd_days, r.rcd)):
        if len(keep) >= limit:
            break
        add(r, "pareto")
    for r in sorted(rs, key=lambda r: (r.cost_missing, r.cost, r.otd_days, r.rcd)):
        if len(keep) >= limit:
            break
        add(r, "cost_fill")

    kept = keep[:limit]
    kept_set = {r.rcd for r in kept}
    if report is not None:
        report["kept"] = [r.rcd for r in kept]
        for r in rs:
            if r.rcd in kept_set:
                continue
            if r.rcd in seen:                      # 保底/前沿/补足选中但超上限被截
                reason = "over_limit"
            elif r in front:
                reason = "over_limit"
            elif any(_dominated(o, r) for o in rs):
                reason = "dominated"
            else:
                reason = "not_selected"
            report["dropped"].append({
                "rcd": r.rcd, "trans_mode": r.trans_mode,
                "cost": str(r.cost), "otd_days": r.otd_days, "reason": reason,
            })
    return kept


# ---------------------------------------------------------------- 占用槽位

def _n_max(dispatch: datetime | None, otd_days: float, deadline: datetime | None) -> int:
    """最晚还能「按时到港」的整天顺延数；-1 表示最早发运也赶不上。"""
    if dispatch is None or deadline is None:
        return 0
    arrival0 = dispatch + timedelta(days=float(otd_days))
    return int((deadline - arrival0).total_seconds() // 86400)


def _offsets_sample(n_max: int, policy: SchedulePolicy) -> tuple[int, ...]:
    """v1.3/v1.4 稀疏采样（仅 `date_window="sample"` 用）：船期前 N 天逐日 + 更早 7/14/28… 稀疏。"""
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


def _offsets(n_max: int, policy: SchedulePolicy):
    """可发运日的试探偏移（相对最早可发运日）。

    `n_max` = 最晚还能按时到达的整天顺延数。
    - 赶不上（<0）：只试最早一天（再往后只会更晚）；
    - v1.5 `date_window="full"`（默认）：返回 `range(0, n_max+1)` 全区间——**不物化、不裁剪**，
      由求解时按需展开（`_iter_rest` 从 JIT 往前生成）；
    - `date_window="sample"`：退回 v1.4 稀疏采样。
    """
    if n_max < 0:
        return (0,)
    if getattr(policy, "date_window", "full") == "full":
        return range(0, n_max + 1)
    return _offsets_sample(n_max, policy)


def _holding_days(order: Order, arrival: datetime, deadline: datetime | None,
                  policy: SchedulePolicy) -> int:
    """v1.5 停车（待装）天数：到港早于「集港开始时刻 requestentrytime」才计费（元/台·日）。

    `holding_mode="sailing"` 或订单没有 requestentrytime 时退回旧口径（离港日 − 到达日）。
    """
    ref = None
    if getattr(policy, "holding_mode", "entry") == "entry":
        ref = getattr(order, "requestentrytime", None)
    if ref is None:
        ref = deadline
    if ref is not None and arrival < ref:
        return max(0, (ref.date() - arrival.date()).days)
    return 0


def _opt_clean(opt: "_Option | None") -> bool:
    """干净解：按时、零超运力、零超库容、零拥挤加价（v1.5 单目标下 = 只剩运费+可能的停车费）。"""
    return (opt is not None and opt.late_hours <= 1e-9 and opt.over_cap <= 1e-9
            and opt.over_storage <= 1e-9 and opt.congestion <= ZERO)


def _slots(order: Order, route: Route, dispatch: datetime, arrival: datetime,
           window: TimeWindow, policy: SchedulePolicy, *, capacity_only: bool = False,
           book: ResourceBook | None = None):
    """该 (订单, 路线, 发运日) 要占的全部池：`(kind, key, fallback_key, day_ord, qty)`。

    日期一律用**日序数 int**（快路径）；`book` 给了就顺手跳过「两级都没配数据」的库容池
    （缺口由 solve_schedule 的预算扫一次登记），避免对没配库容的仓逐日空转。
    """
    qty = float(order.quantity or 1.0)
    out = []
    for seg, (a, b) in zip(route.segments, route.offsets()):
        sday = _ord(dispatch + timedelta(days=float(a)))
        eday = _ord(dispatch + timedelta(days=float(b)))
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
    d_dispatch = _ord(dispatch)
    look = max(0, int(policy.storage_lookback_days))
    # 库容 ①：起点仓待发（发运日前 lookback 天，且不早于可发运日）
    src_wh = order.src_wh or (route.segments[0].src_name if route.segments else "")
    if look and src_wh and window.ready is not None:
        key = f"{ST_STORAGE}{src_wh}"
        fb = f"{ST_CITY_STORAGE}{order.src_city}" if order.src_city else None
        if book is None or book.active("storage", key, fb):
            d_end = d_dispatch - 1
            d_start = max(_ord(window.ready), d_dispatch - look)
            for d in range(d_start, d_end + 1):
                out.append(("storage", key, fb, d, qty))
    # 库容 ②：目的仓到港待装（到达日 → 开船前一日；迟到的不占）
    dest_wh = route.dest or order.dest_wh
    if dest_wh and window.deadline is not None:
        key = f"{ST_STORAGE}{dest_wh}"
        fb = f"{ST_CITY_STORAGE}{order.dest_city}" if order.dest_city else None
        if book is None or book.active("storage", key, fb):
            d_end = _ord(window.deadline) - 1
            d_start = _ord(arrival)
            for d in range(d_start, d_end + 1):
                out.append(("storage", key, fb, d, qty))
    return out


def _congestion_level(ratio: float, threshold: float = 0.5,
                      ladder: tuple[tuple[float, int], ...] | None = None) -> int:
    """用量率 → 加价档位（0 = 不加价）。

    `ladder` 给了就按阶梯查（取 ≤ ratio 的最高一档）；没给沿用三等分旧口径。
    """
    if ladder:
        lvl = 0
        for thr, l in ladder:
            if ratio >= thr and l > lvl:
                lvl = l
        return lvl
    if ratio < threshold:
        return 0
    if ratio >= 1.0:
        return 4
    span = max(1e-9, 1.0 - threshold)
    return min(3, 1 + int((ratio - threshold) / span * 3))


# ---------------------------------------------------------------- 选项评估

@dataclass(frozen=True, slots=True)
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
    commit: tuple     # ((pool, pid, day_ord, qty, is_cap, limit), ...)
    worst: tuple | None
    rigid: bool = False   # 刚性单（预留席位受益者，评估时不扣预留）
    shortages: tuple = ()   # v1.5 超容缺口明细：((pool, day_iso, excess, share, "cap"|"storage"), ...)


def _eval_core(order: Order, route: Route, dispatch: datetime, arrival: datetime,
               window: TimeWindow, book: ResourceBook, policy: SchedulePolicy, block_cons,
               offset: int, exempt_reserve: bool, slots, cost_d=None, otd=None) -> _Option | None:
    """公共评估体：`slots` 给出 `(pool, pid, limit, is_cap, day_o, qty)` 序列。"""
    if block_cons:
        cand = Candidate(order=order, route=route, window=replace(window, dispatch=dispatch),
                         arrival=arrival)
        if first_violation(cand, block_cons) is not None:
            return None
    deadline = window.deadline
    late_hours = 0.0
    if deadline is not None and arrival > deadline:
        late_hours = (arrival - deadline).total_seconds() / 3600.0

    # ---- 热路径：内联解析 + 整数用量键 ----
    used = book.used
    reserve = book.reserve
    used_rigid = book.used_rigid
    surcharge_d = policy.congestion_surcharge
    flat = surcharge_d > 0
    thr = policy.congestion_threshold
    ladder = policy.congestion_ladder
    over_cap = over_sto = 0.0        # 本单分摊的超容量（excess×qty/load，同槽各单之和=真实超量）
    excess_cap = excess_sto = 0.0    # 槽位超量（v1.1 口径，仅用于排序键）
    cong = ZERO
    max_lvl = 0
    commit = []
    worst = None
    shortages = []
    for pool, pid, limit, is_cap, day_o, qty in slots:
        uk = pid * _DS + day_o
        u = used.get(uk, 0.0)
        # 「预留席位」：刚性单的预留量从弹性单看到的额度里扣掉（刚性单自己不受扣）
        eff = limit
        if limit is not None and reserve and not exempt_reserve:
            rv = reserve.get(uk, 0.0)
            if rv:
                pending = rv - used_rigid.get(uk, 0.0)   # 尚未落位的刚性单预留量
                if pending > 0.0:
                    eff = limit - pending
                    if eff < 0.0:
                        eff = 0.0
        if eff is not None:
            excess = u + qty - eff          # 决策口径（含预留扣减）
            if excess > 0.0:
                if is_cap:
                    excess_cap += excess
                else:
                    excess_sto += excess
                if worst is None or excess > worst[0]:
                    worst = (round(excess, 4), pool, _ord_iso(day_o))
                # 报表口径：只认真实池上限（同槽各单 share 之和 = 真实超量）
                true_excess = u + qty - limit
                if true_excess > 0.0:
                    load_after = u + qty
                    share = true_excess * qty / load_after if load_after > 0.0 else true_excess
                    if is_cap:
                        over_cap += share
                    else:
                        over_sto += share
                    shortages.append((pool, _ord_iso(day_o), round(true_excess, 4),
                                      round(share, 4), "cap" if is_cap else "storage"))
            if is_cap:
                ratio = (u / eff) if eff > 0.0 else 1.0
                lvl = 0
                if ladder:
                    if ratio >= ladder[0][0]:
                        for _t, _l in ladder:
                            if ratio >= _t and _l > lvl:
                                lvl = _l
                elif ratio >= thr:
                    lvl = 4 if ratio >= 1.0 else min(
                        3, 1 + int((ratio - thr) / max(1e-9, 1.0 - thr) * 3))
                if lvl:
                    if lvl > max_lvl:
                        max_lvl = lvl
                    if flat:
                        cong += surcharge_d * Decimal(str(qty)) * lvl
        commit.append((pool, pid, day_o, qty, is_cap, limit))

    if max_lvl and policy.congestion_rate > 0:
        cong += (cost_d if cost_d is not None else route.cost) * policy.congestion_rate * max_lvl

    holding_days = _holding_days(order, arrival, deadline, policy)
    holding = policy.holding_per_day * Decimal(holding_days)
    freight = cost_d if cost_d is not None else route.cost
    if late_hours > 1e-9:
        late_pen = (policy.late_order_penalty
                    + Decimal(str(round(late_hours, 4))) * policy.late_hour_penalty)
    else:
        late_pen = ZERO
    excess_units = excess_cap + excess_sto
    if over_cap > 1e-9 or over_sto > 1e-9:
        overflow_pen = (Decimal(str(round(over_cap, 4))) * policy.capacity_overflow_penalty
                        + Decimal(str(round(over_sto, 4))) * policy.storage_overflow_penalty)
    else:
        overflow_pen = ZERO
    # v1.5 单目标：score = 运费 + 停车 + 拥挤 + 迟到罚 + 超容罚（越小越好）；后面只做确定性 tie-break
    score = freight + holding + cong + late_pen + overflow_pen
    key = (round(float(score), 6),
           float(otd if otd is not None else route.otd_days), str(route.rcd), int(offset))
    return _Option(route=route, dispatch=dispatch, arrival=arrival, offset=int(offset),
                   late_hours=late_hours, holding_days=holding_days, freight=freight,
                   holding=holding, congestion=cong, late_penalty=late_pen,
                   overflow_penalty=overflow_pen, over_cap=over_cap, over_storage=over_sto,
                   key=key, commit=tuple(commit), worst=worst, rigid=exempt_reserve,
                   shortages=tuple(shortages))


def _evaluate(order: Order, route: Route, dispatch: datetime, window: TimeWindow,
              book: ResourceBook, policy: SchedulePolicy, block_cons,
              offset: int = 0, exempt_reserve: bool = False) -> _Option | None:
    """慢路径（兼容/缺口计数）：逐槽 `_slots` + resolve。"""
    arrival = dispatch + timedelta(days=float(route.otd_days))

    def _legacy_slots():
        cache = book._cache
        for kind, key, fb, day_o, qty in _slots(order, route, dispatch, arrival, window,
                                                policy, book=book):
            hit = cache.get((kind, key, fb))
            if hit is None:
                hit = book.resolve(kind, key, fb, day_o)
            pool, pid, limit = hit
            if pool is None:
                continue
            yield pool, pid, limit, kind == "capacity", day_o, qty

    return _eval_core(order, route, dispatch, arrival, window, book, policy, block_cons,
                      offset, exempt_reserve, _legacy_slots())


# ---------------------------------------------------------------- v1.4 快路径（槽位模板）

def _route_tmpl(order: Order, route: Route, window: TimeWindow,
                policy: SchedulePolicy, book: ResourceBook, d0: int):
    """预解析一条路线在参考发运日（窗口最早可发运日）的槽位模板（全部按日序整数相对偏移）。

    只在该路线涉及的所有有效池都是**静态池**（无生效区间）且无缺口时可用；否则返回 None
    走慢路径（保证缺口/兜底计数与原口径一致）。
    """
    static = ResourceBook._static
    disp = window.dispatch
    otd = float(route.otd_days)
    arr0 = _ord(disp + timedelta(days=otd))
    qty = float(order.quantity or 1.0)
    cap = []
    cap_gap = []
    for seg, (a, b) in zip(route.segments, route.offsets()):
        srel = _ord(disp + timedelta(days=float(a))) - d0
        erel = _ord(disp + timedelta(days=float(b))) - d0
        items = []
        if seg.line_code:
            items.append((f"{ST_LINE}{route.rcd}:{seg.line_code}", None, srel))
        if seg.src_name:
            city = seg.src_city or order.src_city
            fb = f"{ST_CITY_POINT}{city}" if city else None
            items.append((f"{ST_POINT}{seg.src_name}", fb, srel))
        if seg.dest_name:
            city = seg.dest_city or order.dest_city
            fb = f"{ST_CITY_POINT}{city}" if city else None
            items.append((f"{ST_POINT}{seg.dest_name}", fb, erel))
        if (seg.trans_mode or "").upper() == "R":
            city = seg.src_city or order.src_city
            if city:
                items.append((f"{ST_CITY_ROAD}{city}", None, srel))
        for key, fb, rel in items:
            pool, pid, limit = book.resolve("capacity", key, fb, d0 + rel)
            if pool is None:
                cap_gap.append(("capacity", key))     # 缺口：逐次评估仍计入缺口命中数
                continue
            if not static(pool):
                return None
            cap.append((pool, pid, pid * _DS, limit, rel))
    # 库容 ①：起点仓待发（发运日前 lookback 天，不早于最早可发运日）
    src_sto = None
    look = max(0, int(policy.storage_lookback_days))
    src_wh = order.src_wh or (route.segments[0].src_name if route.segments else "")
    if look and src_wh and window.ready is not None:
        key = f"{ST_STORAGE}{src_wh}"
        fb = f"{ST_CITY_STORAGE}{order.src_city}" if order.src_city else None
        # 即使该仓没配库容也解析一次 → 登记缺口清单（等价原「缺口预登记」）
        pool, pid, limit = book.resolve("storage", key, fb, d0 - 1)
        if pool is not None:
            if not static(pool):
                return None
            src_sto = (pool, pid, pid * _DS, limit, look, _ord(window.ready))
    # 库容 ②：目的仓到港待装（到达日 → 开船前一日）
    dst_sto = None
    dest_wh = route.dest or order.dest_wh
    if dest_wh and window.deadline is not None:
        key = f"{ST_STORAGE}{dest_wh}"
        fb = f"{ST_CITY_STORAGE}{order.dest_city}" if order.dest_city else None
        pool, pid, limit = book.resolve("storage", key, fb, _ord(window.deadline) - 1)
        if pool is not None:
            if not static(pool):
                return None
            dst_sto = (pool, pid, pid * _DS, limit, arr0 - d0, _ord(window.deadline))
    hold_ref = window.deadline
    if (getattr(policy, "holding_mode", "entry") == "entry"
            and getattr(order, "requestentrytime", None) is not None):
        hold_ref = order.requestentrytime
    return {"d0": d0, "otd": otd, "qty": qty, "qty_dec": Decimal(str(qty)),
            "cost_d": route.cost, "cost_f": float(route.cost),
            "hold_base": (_ord(hold_ref) - arr0) if hold_ref is not None else None,
            "cap": cap, "cap_gap": cap_gap, "src_sto": src_sto, "dst_sto": dst_sto}


def _build_rmeta(prepared: list[dict], book: ResourceBook, policy: SchedulePolicy) -> int:
    """为每单每条候选路线建槽位模板（以 Route 对象为键，可随 prepared 一起 pickle 给子进程）。"""
    n_ok = 0
    for info in prepared:
        order, window = info["order"], info["window"]
        meta: dict = {}
        disp = window.dispatch
        if disp is not None:
            d0 = _ord(disp)
            for r in info["routes"]:
                tm = _route_tmpl(order, r, window, policy, book, d0)
                if tm is not None:
                    meta[r] = tm
                    n_ok += 1
        info["rmeta"] = meta
    return n_ok


def _evaluate_tmpl(order: Order, route: Route, tm: dict, dispatch: datetime,
                   window: TimeWindow, book: ResourceBook, policy: SchedulePolicy,
                   block_cons, offset: int, exempt_reserve: bool) -> _Option | None:
    """快路径评估：槽位按整数日序模板展开（与 `_evaluate` 逐项等价，内联三段循环）。"""
    arrival = dispatch + timedelta(days=tm["otd"])
    if block_cons:
        cand = Candidate(order=order, route=route, window=replace(window, dispatch=dispatch),
                         arrival=arrival)
        if first_violation(cand, block_cons) is not None:
            return None
    deadline = window.deadline
    late_hours = 0.0
    if deadline is not None and arrival > deadline:
        late_hours = (arrival - deadline).total_seconds() / 3600.0

    used = book.used
    used_get = used.get
    reserve = book.reserve
    has_res = bool(reserve) and not exempt_reserve
    used_rigid = book.used_rigid
    surcharge_d = policy.congestion_surcharge
    flat = surcharge_d > 0
    thr = policy.congestion_threshold
    ladder = policy.congestion_ladder
    qty = tm["qty"]
    qty_dec = tm["qty_dec"]
    dd = tm["d0"] + offset
    over_cap = over_sto = 0.0
    excess_cap = excess_sto = 0.0
    cong = ZERO
    max_lvl = 0
    commit = []
    commit_ap = commit.append
    worst = None
    shortages = []
    short_ap = shortages.append

    # ① 运力槽位
    for pool, pid, pidb, limit, rel in tm["cap"]:
        day_o = dd + rel
        uk = pidb + day_o
        u = used_get(uk, 0.0)
        eff = limit
        if has_res and limit is not None:
            rv = reserve.get(uk, 0.0)
            if rv:
                pending = rv - used_rigid.get(uk, 0.0)
                if pending > 0.0:
                    eff = limit - pending
                    if eff < 0.0:
                        eff = 0.0
        if eff is not None:
            excess = u + qty - eff
            if excess > 0.0:
                excess_cap += excess
                if worst is None or excess > worst[0]:
                    worst = (round(excess, 4), pool, _ord_iso(day_o))
                true_excess = u + qty - limit
                if true_excess > 0.0:
                    load_after = u + qty
                    share = (true_excess * qty / load_after) if load_after > 0.0 else true_excess
                    over_cap += share
                    short_ap((pool, _ord_iso(day_o), round(true_excess, 4),
                              round(share, 4), "cap"))
            ratio = (u / eff) if eff > 0.0 else 1.0
            lvl = 0
            if ladder:
                if ratio >= ladder[0][0]:
                    for _t, _l in ladder:
                        if ratio >= _t and _l > lvl:
                            lvl = _l
            elif ratio >= thr:
                lvl = 4 if ratio >= 1.0 else min(
                    3, 1 + int((ratio - thr) / max(1e-9, 1.0 - thr) * 3))
            if lvl:
                if lvl > max_lvl:
                    max_lvl = lvl
                if flat:
                    cong += surcharge_d * qty_dec * lvl
        commit_ap((pool, pid, day_o, qty, True, limit))

    # ② 库容槽位（起点仓待发 + 目的仓到港待装）
    sto = []
    ss = tm["src_sto"]
    if ss is not None:
        pool, pid, pidb, limit, look, ready_o = ss
        start = ready_o - dd
        if start < -look:
            start = -look
        sto.append((pool, pid, pidb, limit, start, 0))
    ds = tm["dst_sto"]
    if ds is not None:
        pool, pid, pidb, limit, arr_rel, dl_o = ds
        sto.append((pool, pid, pidb, limit, arr_rel, dl_o - dd))
    for pool, pid, pidb, limit, r0, r1 in sto:
        for delta in range(r0, r1):
            day_o = dd + delta
            uk = pidb + day_o
            u = used_get(uk, 0.0)
            eff = limit
            if has_res and limit is not None:
                rv = reserve.get(uk, 0.0)
                if rv:
                    pending = rv - used_rigid.get(uk, 0.0)
                    if pending > 0.0:
                        eff = limit - pending
                        if eff < 0.0:
                            eff = 0.0
            if eff is not None:
                excess = u + qty - eff
                if excess > 0.0:
                    excess_sto += excess
                    if worst is None or excess > worst[0]:
                        worst = (round(excess, 4), pool, _ord_iso(day_o))
                    true_excess = u + qty - limit
                    if true_excess > 0.0:
                        load_after = u + qty
                        share = ((true_excess * qty / load_after)
                                 if load_after > 0.0 else true_excess)
                        over_sto += share
                        short_ap((pool, _ord_iso(day_o), round(true_excess, 4),
                                  round(share, 4), "storage"))
            commit_ap((pool, pid, day_o, qty, False, limit))

    cost_d = tm["cost_d"]
    if max_lvl and policy.congestion_rate > 0:
        cong += cost_d * policy.congestion_rate * max_lvl

    holding_days = _holding_days(order, arrival, deadline, policy)
    holding = policy.holding_per_day * Decimal(holding_days)
    freight = cost_d
    if late_hours > 1e-9:
        late_pen = (policy.late_order_penalty
                    + Decimal(str(round(late_hours, 4))) * policy.late_hour_penalty)
    else:
        late_pen = ZERO
    excess_units = excess_cap + excess_sto
    if over_cap > 1e-9 or over_sto > 1e-9:
        overflow_pen = (Decimal(str(round(over_cap, 4))) * policy.capacity_overflow_penalty
                        + Decimal(str(round(over_sto, 4))) * policy.storage_overflow_penalty)
    else:
        overflow_pen = ZERO
    # v1.5 单目标：score = 运费 + 停车 + 拥挤 + 迟到罚 + 超容罚
    score = freight + holding + cong + late_pen + overflow_pen
    key = (round(float(score), 6), tm["otd"], str(route.rcd), int(offset))
    return _Option(route=route, dispatch=dispatch, arrival=arrival, offset=int(offset),
                   late_hours=late_hours, holding_days=holding_days, freight=freight,
                   holding=holding, congestion=cong, late_penalty=late_pen,
                   overflow_penalty=overflow_pen, over_cap=over_cap, over_storage=over_sto,
                   key=key, commit=tuple(commit), worst=worst, rigid=exempt_reserve,
                   shortages=tuple(shortages))


def _eval_cand(info: dict, route: Route, dispatch: datetime, off: int, book: ResourceBook,
               policy: SchedulePolicy, block_cons, exempt: bool) -> _Option | None:
    """按策略选快/慢路径评估一个候选 (路线, 发运日)。"""
    rmeta = info.get("rmeta")
    if rmeta:
        tm = rmeta.get(route)
        if tm is not None:
            return _evaluate_tmpl(info["order"], route, tm, dispatch, info["window"],
                                  book, policy, block_cons, off, exempt)
    return _evaluate(info["order"], route, dispatch, info["window"], book, policy,
                     block_cons, off, exempt_reserve=exempt)


def _apply(book: ResourceBook, opt: _Option) -> None:
    used = book.used
    meta = book.slot_meta
    rig = book.used_rigid if opt.rigid else None
    for _pool, pid, day_o, qty, _cap, _lim in opt.commit:
        k = pid * _DS + day_o
        used[k] = used.get(k, 0.0) + qty
        if _lim is not None:
            meta[k] = (_lim, _cap)
        if rig is not None:
            rig[k] = rig.get(k, 0.0) + qty


def _unapply(book: ResourceBook, opt: _Option) -> None:
    used = book.used
    rig = book.used_rigid if opt.rigid else None
    for _pool, pid, day_o, qty, _cap, _lim in opt.commit:
        k = pid * _DS + day_o
        v = used.get(k, 0.0) - qty
        if v > 1e-12:
            used[k] = v
        else:
            used.pop(k, None)
        if rig is not None:
            rv = rig.get(k, 0.0) - qty
            if rv > 1e-12:
                rig[k] = rv
            else:
                rig.pop(k, None)


def _d_over(book: ResourceBook, old: _Option, new: _Option,
            cap_pen: Decimal | None = None, sto_pen: Decimal | None = None) -> float:
    """old → new 引起的**池·日超容惩罚金额**变化（book 当前不含该单）。

    v1.5：返回金额差（正 = 更差，负 = 更好）；运力按 `cap_pen`（台·日）、库容按 `sto_pen`（台·日）。
    用于改进阶段防外部性：只认「总目标（含别人被挤超容的罚金变化）不变差」的移动。
    """
    if cap_pen is None:
        cap_pen = Decimal("5000")
    if sto_pen is None:
        sto_pen = Decimal("3000")
    used = book.used
    old_map: dict[int, list] = {}
    for _p, pid, d, q, is_cap, lim in old.commit:
        k = pid * _DS + d
        ent = old_map.get(k)
        if ent is None:
            old_map[k] = [q, lim, bool(is_cap)]
        else:
            ent[0] += q
            if ent[1] is None:
                ent[1] = lim
            ent[2] = ent[2] or bool(is_cap)
    new_map: dict[int, list] = {}
    for _p, pid, d, q, is_cap, lim in new.commit:
        k = pid * _DS + d
        ent = new_map.get(k)
        if ent is None:
            new_map[k] = [q, lim, bool(is_cap)]
        else:
            ent[0] += q
            if ent[1] is None:
                ent[1] = lim
            ent[2] = ent[2] or bool(is_cap)
    delta = ZERO
    for k in set(old_map) | set(new_map):
        oq, lim, is_cap = old_map.get(k, (0.0, None, True))
        nq, lim2, is_cap2 = new_map.get(k, (0.0, None, True))
        l = lim if lim is not None else lim2
        if l is None:
            continue
        base = used.get(k, 0.0)
        before = base + oq - l
        after = base + nq - l
        pen = cap_pen if (is_cap if k in old_map else is_cap2) else sto_pen
        if before > 0.0:
            delta -= pen * Decimal(str(round(before, 6)))
        if after > 0.0:
            delta += pen * Decimal(str(round(after, 6)))
    return float(delta)


def _is_bad(opt: _Option) -> bool:
    """需要重点改进的单：迟到 / 有溢出 / 付了拥挤加价。"""
    return (opt.late_hours > 1e-9 or opt.over_cap > 1e-9 or opt.over_storage > 1e-9
            or opt.congestion > ZERO)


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
    # ---- v1.5 输出 ----
    category: str = ""                 # TRANSPORTABLE / NON_TRANSPORTABLE / UNASSIGNED
    class_reasons: tuple[str, ...] = ()   # 不可运输标签：LATE / CAP_OVER / STO_OVER；无线路：NO_ROUTE
    src_wh: str = ""
    dest_wh: str = ""
    src_city: str = ""
    dest_city: str = ""
    quantity: float = 1.0
    util_max: float = 0.0              # 本单对所占线路/运力池的最大占用率（qty/limit，>1=超）
    rail_batch: str = ""               # 铁路车皮批："{tpl}|{yyyy-mm-dd}"
    rail_wagons: int = 0               # 该批车皮数（ceil(台数/290)）
    rail_waste_cost: Decimal = ZERO    # 分摊到的车皮废位成本
    shortages: tuple = ()              # 超容缺口明细：((pool, day_iso, excess, share, kind), ...)

    def as_dict(self) -> dict:
        return {
            "order_code": self.order_code, "status": self.status,
            "category": self.category, "class_reasons": list(self.class_reasons),
            "src_wh": self.src_wh, "dest_wh": self.dest_wh,
            "src_city": self.src_city, "dest_city": self.dest_city,
            "quantity": self.quantity, "util_max": round(self.util_max, 4),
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
            "rail_batch": self.rail_batch, "rail_wagons": self.rail_wagons,
            "rail_waste_cost": str(self.rail_waste_cost),
            "total_cost": str(self.total_cost),
            "reasons": list(self.reasons), "detail": self.detail,
            "shortages": [{"pool": getattr(p, "key", str(p)), "day": d,
                           "excess": e, "share": s, "kind": k}
                          for p, d, e, s, k in self.shortages],
            "worst_overflow": ([self.worst_overflow[0],
                                getattr(self.worst_overflow[1], "key", str(self.worst_overflow[1])),
                                self.worst_overflow[2]] if self.worst_overflow else None),
        }


@dataclass(frozen=True)
class ScheduleResult:
    items: list[ScheduleItem]
    data_gaps: list[dict]
    fallbacks: list[dict]
    stats: dict
    policy: SchedulePolicy
    elapsed_s: float
    trims: list[dict] = field(default_factory=list)   # 候选裁剪记录（谁被砍、为什么）
    verify_report: object | None = None                # solve_schedule(verify=True) 自动验收报告

    @property
    def verify_ok(self) -> bool | None:
        """自动验算结论：None=未验算；True=无 ERROR；False=有 ERROR（看 verify_report）。"""
        return None if self.verify_report is None else bool(self.verify_report.ok)

    def as_dict(self, include_items: bool = False) -> dict:
        out = {"stats": self.stats, "data_gaps": self.data_gaps,
               "fallbacks": self.fallbacks, "elapsed_s": round(self.elapsed_s, 3)}
        if self.verify_report is not None:
            out["verify"] = self.verify_report.as_dict()
        if include_items:
            out["items"] = [it.as_dict() for it in self.items]
            out["candidate_trims"] = self.trims
        return out

    def objective_key(self) -> tuple:
        return _objective(self.items)


def _objective(items: list[ScheduleItem], slot_over: float | None = None) -> tuple:
    """v1.5 全局单目标（越小越好）：**总成本** = 运费 + 停车 + 拥挤 + 迟到罚 + 超容罚 + 车皮废位。

    优先级靠权重调控（迟到 1e8/单 > 超运力 5000/台日 > 超库容 3000/台日 > 拥挤 > 停车 0.1/台日）。
    `slot_over` 仅为兼容旧调用保留（不再参与目标）。返回单元素元组，便于 `[0]` / 比较。
    """
    total = sum((it.total_cost for it in items), ZERO)
    return (round(float(total), 4),)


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
             policy: SchedulePolicy, *, all_routes=None) -> dict:
    """按硬口径（方式/单台上限/时间齐全）预筛路线，并展开候选 `(路线, 发运日, 偏移, n_max)`。

    同时打标：`rigid`（只有 1 条路线或只有 1 个发运日能按时到港）、`hopeless`
    （所有路线最早发运也赶不上），并保留 `all_routes` 供放宽召回用。
    """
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
    # v1.5 紧凑候选（不预展日期）：每路线 (路线, 主方案=JIT日/赶不上则最早日, n_max, primary_off)
    # 其余发运日由 `_iter_rest` 按需生成（从 JIT 前一天往最早日倒序），不物化 (路线×日期) 清单。
    cands: list[tuple[Route, datetime, int, int]] = []
    cand_groups: list[tuple] = []
    if kept and window.dispatch is not None:
        for r in kept:
            nm = _n_max(window.dispatch, r.otd_days, window.deadline)
            primary_off = nm if nm >= 0 else 0
            prim = (r, window.dispatch + timedelta(days=primary_off), primary_off, nm)
            cand_groups.append((r, prim, nm, primary_off))
    # 刚性/无望按「全部硬口径合规路线」判定（不是按裁剪后的候选），否则裁到 1 条时
    # 每单都会被误判成刚性、预留表爆炸。
    check = kept
    if all_routes is not None:
        check = [r for r in all_routes if r is not None
                 and (not policy.allowed_modes
                      or (r.trans_mode or "").upper() in policy.allowed_modes)
                 and (policy.max_cost_per_order is None
                      or r.cost <= policy.max_cost_per_order)]
    nms_all = ([(r, _n_max(window.dispatch, r.otd_days, window.deadline)) for r in check]
               if window.dispatch is not None else [])
    on_routes = [r for r, nm in nms_all if nm >= 0]
    max_nm = max((nm for _r, nm in nms_all), default=-1)
    if window.deadline is None or not nms_all:
        rigid = False
        hopeless = False
    else:
        hopeless = bool(nms_all) and not on_routes
        rigid = bool(on_routes) and (len(on_routes) == 1 or max_nm == 0)
    return {"order": order, "window": window, "routes": kept, "rejected": rejected,
            "cands": cands, "cand_groups": cand_groups,
            "all_routes": list(all_routes) if all_routes is not None else kept,
            "rigid": rigid, "hopeless": hopeless}


def _mode_slack(info: dict, mode: str) -> int | None:
    """该单在某运输方式下「最宽松路线」的 n_max（还能拖几天仍按时到港）；无该方式候选 → None。"""
    window = info["window"]
    if window.dispatch is None or window.deadline is None:
        return None
    best = None
    for r in info["routes"]:
        if (r.trans_mode or "").upper() != mode:
            continue
        nm = _n_max(window.dispatch, r.otd_days, window.deadline)
        if best is None or nm > best:
            best = nm
    return best


def _urgency_tier(info: dict, threshold: float) -> int:
    """紧急度四档（业务口径，越小越先分理）：

    1. 走公路都紧急（公路最宽松路线 n_max ≤ 阈值；含公路已赶不上但铁路还能走）
    2. 走铁路紧急（0 ≤ 铁路 n_max ≤ 阈值）而公路宽松（n_max > 阈值）
    3. 不能走铁路（无铁路候选 / 铁路 n_max < 0）而公路宽松
    4. 铁路、公路都宽松
    5. 铁路、公路都赶不上（含时间窗倒挂）→ 最后排，别挤占按时单
    """
    road = _mode_slack(info, "R")
    rail = _mode_slack(info, "W")
    if (road is None or road < 0) and (rail is None or rail < 0):
        return 5
    if road is not None and road <= threshold:
        return 1
    if rail is not None and 0 <= rail <= threshold and (road is None or road > threshold):
        return 2
    if (rail is None or rail < 0) and road is not None and road > threshold:
        return 3
    return 4


def _priority_order(prepared: list[dict], policy: SchedulePolicy,
                    book: ResourceBook, mode: str | None = None) -> list[int]:
    """排序口径（越靠前越先占坑）：

    先分组：**刚性单**（只有 1 条路线或只有 1 个发运日能按时到港）→ 普通单 →
    **无按时希望单**（时间窗倒挂/最快也赶不上，反正迟到，最后排别挤按时单）。
    组内：
    - `tightness`：按「池 × 日」紧张度（需求 ÷ 容量）降序，同档按可发运时刻早（车龄 FIFO）、
      单号。需求按每单**按时可行的全部路线 × 候选发运日（最早日 + JIT 日）**占用估算；
    - `slack`：按时可用天数少先；`deadline`：早截止先；`code`：按单号 FIFO（确定性）；
    - `input`：严格按输入顺序（不重排，仅对照用）。
    """
    n = len(prepared)
    if mode == "input":
        return list(range(n))

    def _group(info: dict) -> int:
        if info.get("hopeless"):
            return 2
        if info.get("rigid"):
            return 0
        return 1

    if mode == "tightness":
        demand: dict = {}
        order_slots: list[list] = []
        for info in prepared:
            order, window, routes = info["order"], info["window"], info["routes"]
            sl = []
            seen_slots: set = set()
            if routes and window.dispatch is not None and window.deadline is not None:
                rmeta = info.get("rmeta") or {}
                d0 = _ord(window.dispatch)
                for r in routes:
                    nm = _n_max(window.dispatch, r.otd_days, window.deadline)
                    if nm < 0:
                        continue
                    tm = rmeta.get(r)
                    if tm is not None:
                        # v1.4 快路径：直接读槽位模板的运力条目（pid/limit/相对日偏移）
                        qty = tm["qty"]
                        for off in ((0,) if nm == 0 else (0, nm)):
                            dd = d0 + off
                            for _pool, pid, _pidb, limit, rel in tm["cap"]:
                                if not limit or limit <= 0:
                                    continue
                                sk = (pid, dd + rel)
                                if sk in seen_slots:
                                    continue
                                seen_slots.add(sk)
                                sl.append((sk, limit))
                                demand[sk] = demand.get(sk, 0.0) + qty
                        continue
                    for off in ((0,) if nm == 0 else (0, nm)):
                        d0x = window.dispatch + timedelta(days=off)
                        arr = d0x + timedelta(days=float(r.otd_days))
                        for kind, key, fb, day_o, qty in _slots(
                                order, r, d0x, arr, window, policy,
                                capacity_only=True, book=book):
                            pool, pid, limit = book.resolve(kind, key, fb, day_o)
                            if pool is None or not limit or limit <= 0:
                                continue
                            sk = (pid, day_o)
                            if sk in seen_slots:
                                continue
                            seen_slots.add(sk)
                            sl.append((sk, limit))
                            demand[sk] = demand.get(sk, 0.0) + qty
            order_slots.append(sl)
        rows = []
        for i, info in enumerate(prepared):
            t = max((demand.get(sk, 0.0) / lim for sk, lim in order_slots[i] if lim),
                    default=0.0)
            w = info["window"]
            disp = w.dispatch.timestamp() if w.dispatch else float("inf")
            rows.append((_group(info), -round(t, 6), disp, info["order"].order_code, i))
        rows.sort()
        return [x[4] for x in rows]

    if mode == "urgency":
        thr = float(policy.urgency_threshold_days)
        rows = []
        for i, info in enumerate(prepared):
            window = info["window"]
            dl = window.deadline.timestamp() if window.deadline else float("inf")
            rows.append((_urgency_tier(info, thr), dl, info["order"].order_code, i))
        rows.sort()
        return [x[3] for x in rows]

    rows = []
    for i, info in enumerate(prepared):
        order, window, routes = info["order"], info["window"], info["routes"]
        flex = 0
        if routes and window.dispatch is not None:
            for r in routes:
                nm = _n_max(window.dispatch, r.otd_days, window.deadline)
                flex += (nm + 1) if nm >= 0 else 1
        dl = window.deadline.timestamp() if window.deadline else float("inf")
        rows.append([_group(info), flex, dl, order.order_code, i])
    if mode == "code":
        rows.sort(key=lambda x: (x[0], x[3], x[4]))
    elif mode == "slack":
        rows.sort(key=lambda x: (x[0], x[1], x[2], x[3], x[4]))
    else:  # deadline（EDF）
        rows.sort(key=lambda x: (x[0], x[2], x[1], x[3], x[4]))
    return [x[4] for x in rows]


def _build_reserve(prepared: list[dict], policy: SchedulePolicy, book: ResourceBook) -> int:
    """预留席位：把刚性单在其按时可能用到的「池 × 日」上的需求先预留出来。

    弹性单评估时看到的有效额度 = 池上限 - 尚未落位的刚性预留量；刚性单自己不受扣减。
    只在 `policy.reserve_rigid=True` 时生效；返回预留池日槽数（统计用）。
    """
    if not policy.reserve_rigid:
        return 0
    n_slots = 0
    for info in prepared:
        if not info.get("rigid"):
            continue
        order, window = info["order"], info["window"]
        seen: set[int] = set()
        routes = info.get("all_routes") or info["routes"]
        if window.dispatch is None:
            continue
        for route in routes:
            if route is None:
                continue
            if policy.allowed_modes and (route.trans_mode or "").upper() not in policy.allowed_modes:
                continue
            if policy.max_cost_per_order is not None and route.cost > policy.max_cost_per_order:
                continue
            nm = _n_max(window.dispatch, route.otd_days, window.deadline)
            if nm < 0:
                continue
            # v1.5：预留席位只按近端窗口估（全区间会有 1600+ 天的长提前期单，预留按近端保守即可）
            for off in _offsets_sample(nm, policy):
                dispatch = window.dispatch + timedelta(days=off)
                arrival = dispatch + timedelta(days=float(route.otd_days))
                for kind, key, fb, day_o, qty in _slots(order, route, dispatch, arrival,
                                                         window, policy, book=book):
                    pool, pid, limit = book.resolve(kind, key, fb, day_o)
                    if pool is None or not limit or limit <= 0:
                        continue
                    uk = pid * _DS + day_o
                    if uk in seen:
                        continue
                    seen.add(uk)
                    book.reserve[uk] = book.reserve.get(uk, 0.0) + qty
        n_slots += len(seen)
    return n_slots


def _unassigned(order: Order, window: TimeWindow, rejected: list[str], detail: str = "") -> ScheduleItem:
    codes = tuple(dict.fromkeys(rejected or [reasons.NO_FEASIBLE_ROUTE]))
    return ScheduleItem(order_code=order.order_code, status=STATUS_UNASSIGNED,
                        deadline=window.deadline, reasons=codes,
                        detail=detail or "；".join(reasons.label(c) for c in codes),
                        category="UNASSIGNED",
                        class_reasons=tuple("NO_ROUTE" for c in codes if c == reasons.NO_ROUTE),
                        src_wh=order.src_wh, dest_wh=order.dest_wh,
                        src_city=order.src_city, dest_city=order.dest_city,
                        quantity=float(order.quantity or 1.0))


def _item_from_option(order: Order, opt: _Option, window: TimeWindow) -> ScheduleItem:
    reasons_list: list[str] = []
    # 时间窗倒挂：最早可发运时刻已晚于本班船离港 → 记「已过船期」，不是普通迟到
    inverted = bool(window.dispatch is not None and window.deadline is not None
                    and window.dispatch > window.deadline)
    if opt.late_hours > 1e-9:
        reasons_list.append(reasons.SAILING_PASSED if inverted else REASON_LATE)
    if opt.over_cap > 1e-9:
        reasons_list.append(REASON_CAP_OVER)
    if opt.over_storage > 1e-9:
        reasons_list.append(REASON_STO_OVER)
    status = STATUS_LATE if opt.late_hours > 1e-9 else STATUS_ON_TIME
    # v1.5 可运输 / 不可运输：不可运输 = 迟到 或 超运力 或 超库容（多标签，主因按此顺序）
    cls: list[str] = []
    if opt.late_hours > 1e-9:
        cls.append("LATE")
    if opt.over_cap > 1e-9:
        cls.append("CAP_OVER")
    if opt.over_storage > 1e-9:
        cls.append("STO_OVER")
    category = "NON_TRANSPORTABLE" if cls else "TRANSPORTABLE"
    bits = []
    if opt.late_hours > 1e-9:
        if inverted:
            bits.append(f"已过船期：最早可发运 {window.dispatch:%m-%d %H:%M} 晚于本班离港 "
                        f"{window.deadline:%m-%d %H:%M}（晚 {opt.late_hours:.1f} 小时，应改配下一班）")
        else:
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
    usage = []
    util_max = 0.0
    for p, _pid, d, q, cap, lim in opt.commit:
        if not cap:
            continue
        ratio = (q / lim) if lim else None
        if ratio is not None and ratio > util_max:
            util_max = ratio
        usage.append({"pool": getattr(p, "key", str(p)), "day": _ord_iso(d), "qty": q,
                      "limit": lim,
                      "ratio": (round(ratio, 4) if ratio is not None else None)})
    return ScheduleItem(
        order_code=order.order_code, status=status, route=opt.route,
        dispatch=opt.dispatch, arrival=opt.arrival, deadline=window.deadline,
        shifted_days=shifted, late_hours=opt.late_hours, holding_days=opt.holding_days,
        freight=opt.freight, holding_cost=opt.holding, congestion_cost=opt.congestion,
        late_penalty=opt.late_penalty, overflow_capacity=opt.over_cap,
        overflow_storage=opt.over_storage, overflow_penalty=opt.overflow_penalty,
        total_cost=opt.freight + opt.holding + opt.congestion + opt.late_penalty + opt.overflow_penalty,
        reasons=tuple(reasons_list), detail="；".join(bits), worst_overflow=opt.worst,
        usage=tuple(usage), category=category, class_reasons=tuple(cls),
        src_wh=order.src_wh, dest_wh=order.dest_wh,
        src_city=order.src_city, dest_city=order.dest_city,
        quantity=float(order.quantity or 1.0), util_max=round(util_max, 4),
        shortages=opt.shortages)


def _stats(items: list[ScheduleItem], elapsed: float, extra: dict | None = None) -> dict:
    on_time = sum(1 for it in items if it.status == STATUS_ON_TIME)
    late = sum(1 for it in items if it.status == STATUS_LATE)
    unassigned = sum(1 for it in items if it.status == STATUS_UNASSIGNED)
    cap_over = sum(1 for it in items if it.overflow_capacity > 1e-9)
    sto_over = sum(1 for it in items if it.overflow_storage > 1e-9)
    transportable = sum(1 for it in items if it.category == "TRANSPORTABLE")
    non_transportable = sum(1 for it in items if it.category == "NON_TRANSPORTABLE")
    reason_counts: dict[str, int] = {}
    class_counts: dict[str, int] = {}
    for it in items:
        for code in it.reasons:
            reason_counts[code] = reason_counts.get(code, 0) + 1
        for c in it.class_reasons:
            class_counts[c] = class_counts.get(c, 0) + 1
    # 线路/运力池·日占用率（从逐单 usage 汇总）：peak 与超容池日数
    pool_day: dict[tuple, list] = {}
    for it in items:
        for u in it.usage:
            pn = getattr(u.get("pool"), "key", None) or str(u.get("pool"))
            k = (pn, u.get("day"))
            ent = pool_day.get(k)
            q = u.get("qty") or 0.0
            lim = u.get("limit")
            if ent is None:
                pool_day[k] = [q, lim]
            else:
                ent[0] += q
                if ent[1] is None:
                    ent[1] = lim
    peak = []
    over_days = 0
    for (pn, day), (q, lim) in pool_day.items():
        if lim:
            r = q / lim
            if r > 1.0 + 1e-9:
                over_days += 1
            peak.append((round(r, 4), pn, day, round(q, 4), lim))
    peak.sort(reverse=True)
    out = {
        "orders": len(items),
        "on_time": on_time, "late": late, "unassigned": unassigned,
        "on_time_pct": round(100.0 * on_time / len(items), 3) if items else 0.0,
        "late_pct": round(100.0 * late / len(items), 3) if items else 0.0,
        "unassigned_pct": round(100.0 * unassigned / len(items), 3) if items else 0.0,
        "transportable": transportable, "non_transportable": non_transportable,
        "transportable_pct": round(100.0 * transportable / len(items), 3) if items else 0.0,
        "class_reasons": dict(sorted(class_counts.items(), key=lambda kv: -kv[1])),
        "with_overflow_capacity": cap_over,
        "with_overflow_storage": sto_over,
        "over_cap_units_total": round(sum(it.overflow_capacity for it in items), 2),
        "over_storage_units_total": round(sum(it.overflow_storage for it in items), 2),
        "late_hours_total": round(sum(it.late_hours for it in items), 2),
        "holding_days_total": sum(it.holding_days for it in items),
        "freight_total": str(sum((it.freight for it in items), ZERO)),
        "holding_cost_total": str(sum((it.holding_cost for it in items), ZERO)),
        "congestion_cost_total": str(sum((it.congestion_cost for it in items), ZERO)),
        "late_penalty_total": str(sum((it.late_penalty for it in items), ZERO)),
        "overflow_penalty_total": str(sum((it.overflow_penalty for it in items), ZERO)),
        "rail_waste_cost_total": str(sum((it.rail_waste_cost for it in items), ZERO)),
        "pool_usage": {
            "pool_days": len(pool_day), "over_pool_days": over_days,
            "peak": [{"ratio": r, "pool": pn, "day": day, "qty": q, "limit": lim}
                     for r, pn, day, q, lim in peak[:15]],
        },
        "total_cost": str(sum((it.total_cost for it in items), ZERO)),
        "reasons": dict(sorted(reason_counts.items(), key=lambda kv: -kv[1])),
    }
    if extra:
        out.update(extra)
    out["elapsed_s"] = round(elapsed, 3)
    return out


def _iter_rest(info: dict, route: Route, nm: int, primary_off: int, policy: SchedulePolicy):
    """同路线其余发运日（不含主方案）：v1.5 默认从 JIT 前一天往最早日**降序**按需生成。

    全区间（date_window="full"）：`nm-1 → 0` 每天；`date_window="sample"`：旧稀疏采样倒序。
    `nm <= 0`（最早发运也赶不上 / 只有一天）时无其余日期。
    """
    if nm <= 0:
        return
    disp = info["window"].dispatch
    if getattr(policy, "date_window", "full") == "full":
        offs = range(nm - 1, -1, -1)
    else:
        offs = [o for o in reversed(_offsets_sample(nm, policy)) if o != primary_off and o <= nm]
    for off in offs:
        if off == primary_off:
            continue
        yield (route, disp + timedelta(days=off), off, nm)


def _iter_all_cands(info: dict, policy: SchedulePolicy):
    """全候选（主方案 + 其余日期，惰性生成）：`(route, dispatch, off, nm)`。"""
    for route, prim, nm, primary_off in info.get("cand_groups") or ():
        yield prim
        yield from _iter_rest(info, route, nm, primary_off, policy)


def _lean_cands(info: dict, book: ResourceBook, policy: SchedulePolicy, block_cons, exempt: bool):
    """改进阶段的精简候选遍历：每路线先评 JIT 主方案，主方案干净则跳过该路线其余日期。

    与 `_best_option` 的引理相同（主方案按时、零超占、零拥挤加价 → 同路线其它日期停车费更高、
    超占/加价只会更差，不可能严格更优）；仅在 `holding_per_day > 0` 时启用（不同日停车费严格递增）。
    产出 `(route, dispatch, off, 已算好的 _Option 或 None=需调用方评估)`。
    """
    for route, prim, nm, primary_off in info.get("cand_groups") or ():
        o0 = _eval_cand(info, route, prim[1], prim[2], book, policy, block_cons, exempt)
        yield prim[0], prim[1], prim[2], o0
        if o0 is None or not _opt_clean(o0):
            for c in _iter_rest(info, route, nm, primary_off, policy):
                yield c[0], c[1], c[2], None


def _best_option(info: dict, book: ResourceBook, policy: SchedulePolicy, block_cons):
    """在当前台账上对一条单的候选（路线 × 发运日）求最优；返回 `(best, blocked_any)`。

    v1.5：候选日期为 [0, n_max] 全区间（不预展）；每条路线先评 JIT 主方案，主方案干净
    （按时、零超占、零拥挤加价）则其余日期必不更优、直接跳过；主方案脏才从 JIT 前一天
    往最早日倒序按需展开，并用「该日理论最低分（运费+停车）已不低于当前最优 ⇒ 更早只会更贵」剪枝。
    """
    best: _Option | None = None
    blocked = False
    exempt = bool(info.get("rigid"))
    groups = info.get("cand_groups") or ()
    rmeta = info.get("rmeta") or {}
    hpd = policy.holding_per_day
    for route, prim, nm, primary_off in groups:
        opt = _eval_cand(info, route, prim[1], prim[2], book, policy, block_cons, exempt)
        if opt is None:
            blocked = True
        elif best is None or opt.key < best.key:
            best = opt
        if policy.lean_options and opt is not None and _opt_clean(opt):
            continue
        tm = rmeta.get(route)
        for route2, dispatch, off, _nm in _iter_rest(info, route, nm, primary_off, policy):
            if policy.lean_options and best is not None and tm is not None:
                hb = tm.get("hold_base")
                if hb is not None:
                    hold = hb - off
                    if hold < 0:
                        hold = 0
                    # 同路线该日理论最低分（零罚、仅运费+停车）严格高于当前最优 ⇒ 更早的日只会更贵
                    if float(tm["cost_d"] + hpd * Decimal(int(hold))) > best.key[0]:
                        break
            cand = _eval_cand(info, route2, dispatch, off, book, policy, block_cons, exempt)
            if cand is None:
                blocked = True
                continue
            if best is None or cand.key < best.key:
                best = cand
    return best, blocked


def _greedy(prepared: list[dict], book: ResourceBook, policy: SchedulePolicy, block_cons,
            order_idx: list[int]):
    """贪心占位：按 `order_idx` 顺序逐单占当前台账下 key 最小的候选。"""
    items: list[ScheduleItem | None] = [None] * len(prepared)
    chosen: list[_Option | None] = [None] * len(prepared)
    for i in order_idx:
        info = prepared[i]
        order, window, routes = info["order"], info["window"], info["routes"]
        if not routes:
            items[i] = _unassigned(order, window, info["rejected"])
            continue
        best, blocked = _best_option(info, book, policy, block_cons)
        if best is None:
            codes = [reasons.LINE_BLOCKED] if blocked else [reasons.NO_FEASIBLE_ROUTE]
            items[i] = _unassigned(order, window, info["rejected"] + codes)
            continue
        _apply(book, best)
        chosen[i] = best
    return chosen, items


def _move_metric(opt: _Option, d_pen: float) -> tuple:
    """v1.5 改进阶段移动评价（越小越好）：单目标分 + 外部超容罚变化 → OTD / RCD / 偏移。"""
    return (round(float(opt.key[0]) + d_pen, 6),
            float(opt.route.otd_days), str(opt.route.rcd), int(opt.offset))


def _improve(prepared: list[dict], book: ResourceBook, policy: SchedulePolicy, block_cons,
             chosen: list[_Option | None]) -> int:
    """1-opt 改进：逐单撤下占位 → 在当前台账上重估当前选择与候选 → 单目标更优就换。

    接受规则（v1.5 单目标一致，防外部性）：
      移动后 `(本单得分 + 外部超容罚变化, OTD, RCD, 偏移)` 严格小于「保持原位」才接受；
      外部超容罚变化 `_d_over` 用池日级真实超量按运力/库容罚价分别计金额。

    剪枝：原本不「坏」（不迟到/不溢出/不付拥挤价）且重估后 key 未变
    ⇒ 没有可挖的改进，跳过全候选搜索（只花 1 次重估）。
    多轮直到一轮无任何接受或 `improve_passes` 用尽。返回累计接受的调整次数。
    """
    passes = max(0, int(policy.improve_passes))
    if passes <= 0:
        return 0
    cap_pen = policy.capacity_overflow_penalty
    sto_pen = policy.storage_overflow_penalty
    total = 0
    for _p in range(passes):
        seq = [i for i, c in enumerate(chosen) if c is not None]
        # 最「坏」的单排前面先改：迟到 → 溢出 → 拥挤加价 → 运费 高
        seq.sort(key=lambda i: (
            -int(chosen[i].late_hours > 1e-9),
            -round(chosen[i].over_cap + chosen[i].over_storage, 4),
            -float(chosen[i].congestion),
            -float(chosen[i].freight),
            prepared[i]["order"].order_code))
        accepted = 0
        for i in seq:
            cur = chosen[i]
            info = prepared[i]
            order, window = info["order"], info["window"]
            _unapply(book, cur)
            exempt = bool(info.get("rigid"))
            cur2 = _eval_cand(info, cur.route, cur.dispatch, cur.offset, book, policy,
                              block_cons, exempt)
            if cur2 is None:
                _apply(book, cur)
                continue
            best = cur2
            base_metric = _move_metric(cur2, 0.0)
            if _is_bad(cur) or cur2.key != cur.key:
                best_metric = base_metric
                cur_rcd_off = (cur2.route.rcd, cur2.offset)
                if (policy.lean_options and info.get("cand_groups")
                        and policy.holding_per_day > ZERO):
                    cand_iter = _lean_cands(info, book, policy, block_cons, exempt)
                else:
                    cand_iter = ((c[0], c[1], c[2], None)
                                 for c in _iter_all_cands(info, policy))
                for route, dispatch, off, pre in cand_iter:
                    if (route.rcd, off) == cur_rcd_off:
                        continue
                    cand = pre if pre is not None else _eval_cand(
                        info, route, dispatch, off, book, policy, block_cons, exempt)
                    if cand is None:
                        continue
                    metric = _move_metric(
                        cand, _d_over(book, cur2, cand, cap_pen, sto_pen))
                    if metric < best_metric:
                        best_metric = metric
                        best = cand
            if best is not cur2:
                chosen[i] = best
                _apply(book, best)
                accepted += 1
            elif cur2.key == cur.key:
                chosen[i] = cur          # 未变，保留原对象
                _apply(book, cur)
            else:
                chosen[i] = cur2
                _apply(book, cur2)
        total += accepted
        if accepted == 0:
            break
    return total


def _widen(prepared: list[dict], book: ResourceBook, policy: SchedulePolicy, block_cons,
           chosen: list[_Option | None]) -> int:
    """放宽召回（`widen_on_late`）：迟到 / 未分理 且候选被裁过的单 → 用全量路线重试一次。

    接受规则与改进阶段一致：`(是否迟到, 迟到小时, 槽位超容变化, 本单成本, OTD, RCD, 偏移)`
    严格更小才换（防外部性）；未分理单只要找到任一可行方案就接（未分理优先级最高）。
    返回被修好的单数。
    """
    if not policy.widen_on_late:
        return 0
    cap_pen = policy.capacity_overflow_penalty
    sto_pen = policy.storage_overflow_penalty
    fixed = 0
    for i, info in enumerate(prepared):
        if not info.get("dropped"):
            continue
        cur = chosen[i]
        if cur is not None and cur.late_hours <= 1e-9:
            continue
        order, window = info["order"], info["window"]
        all_routes = info.get("all_routes") or info["routes"]
        if not all_routes or window.dispatch is None:
            continue
        exempt = bool(info.get("rigid"))
        cur2 = None
        if cur is not None:
            _unapply(book, cur)
            cur2 = _eval_cand(info, cur.route, cur.dispatch, cur.offset, book, policy,
                              block_cons, exempt)
        best = cur2
        best_metric = _move_metric(cur2, 0.0) if cur2 is not None else None
        for r in all_routes:
            nm = _n_max(window.dispatch, r.otd_days, window.deadline) if window.deadline else 0
            for off in _offsets(nm, policy):
                dispatch = window.dispatch + timedelta(days=off)
                cand = _eval_cand(info, r, dispatch, off, book, policy, block_cons, exempt)
                if cand is None:
                    continue
                if cur2 is not None:
                    metric = _move_metric(cand, _d_over(book, cur2, cand, cap_pen, sto_pen))
                else:
                    metric = cand.key          # 未分理单：直接按评估键挑最优
                if best_metric is None or metric < best_metric:
                    best_metric = metric
                    best = cand
        if best is None:
            if cur is not None:
                _apply(book, cur)
            continue
        if cur is not None and best is cur2:
            chosen[i] = cur if (cur2 is not None and cur2.key == cur.key) else cur2
            _apply(book, chosen[i])
            continue
        chosen[i] = best
        _apply(book, best)
        fixed += 1
    return fixed


def _settle(prepared: list[dict], book: ResourceBook, policy: SchedulePolicy, block_cons,
            chosen: list[_Option | None]) -> None:
    """结算：按**最终**台账把每单当前选择重估一遍（拥挤价/超容以最终占位为准，报表自洽）。"""
    for i, opt in enumerate(chosen):
        if opt is None:
            continue
        info = prepared[i]
        _unapply(book, opt)
        new = _eval_cand(info, opt.route, opt.dispatch, opt.offset, book, policy, block_cons,
                         bool(info.get("rigid")))
        if new is None:
            _apply(book, opt)
        else:
            chosen[i] = new
            _apply(book, new)


def _settle_rail(items: list[ScheduleItem], policy: SchedulePolicy) -> tuple[list[ScheduleItem], dict]:
    """v1.5 铁路车皮计价（**结算层**）：每车皮固定价 = 290 × 铁路段单台价；按 (TPL, 铁路段发运日)
    累计台数，车皮数 = ceil(台数/290)，批成本 = 车皮数 × 固定价；空位成本 = 批成本 − 台数×单台价，
    按台数分摊到该批每单（`rail_waste_cost`，计入 `total_cost`）。

    说明：选路评估阶段仍按路线单台价线性（`route.cost`）；满载 290 的边际影响与「满载降时」留待
    v1.5.1（会打破 `lean_options` 同路线日期单调前提）。本函数只做结算 + 报表，逐单可独立复算。
    """
    info = {"enabled": bool(policy.rail_wagon_pricing),
            "capacity": int(policy.rail_wagon_capacity or 290),
            "batches": 0, "orders": 0, "units": 0.0, "wagons": 0,
            "full_batches": 0, "waste_units_total": 0.0, "waste_cost_total": "0"}
    if not policy.rail_wagon_pricing:
        return items, info
    Q = int(policy.rail_wagon_capacity or 290)
    batch: dict[tuple, list] = {}
    for idx, it in enumerate(items):
        if it.status not in (STATUS_ON_TIME, STATUS_LATE):
            continue
        if it.route is None or it.dispatch is None:
            continue
        q = float(it.quantity or 1.0)
        for seg, (a, _b) in zip(it.route.segments, it.route.offsets()):
            if (seg.trans_mode or "").upper() == "W" and seg.line_code:
                rd = _ord(it.dispatch + timedelta(days=float(a)))
                ent = batch.get((seg.line_code, rd))
                if ent is None:
                    batch[(seg.line_code, rd)] = [q, seg.cost, [idx]]
                else:
                    ent[0] += q
                    ent[2].append(idx)
    if not batch:
        return items, info
    new_items = list(items)
    waste_total = ZERO
    wagons_total = 0
    units_total = 0.0
    full = 0
    orders_n = 0
    waste_units = 0.0
    for (tpl, rd), (n, c, idxs) in batch.items():
        wagons = int(_math.ceil(n / Q - 1e-9))
        if wagons < 1:
            wagons = 1
        wagon_price = c * Q
        batch_cost = wagon_price * wagons
        linear = c * Decimal(str(round(n, 6)))
        waste = batch_cost - linear
        if waste < ZERO:
            waste = ZERO
        wagons_total += wagons
        units_total += n
        orders_n += len(idxs)
        waste_total += waste
        if abs(n - wagons * Q) < 1e-6:
            full += 1
        wu = wagons * Q - n
        if wu > 0:
            waste_units += wu
        label = f"{tpl}|{_ord_iso(rd)}"
        for i in idxs:
            iti = new_items[i]
            share = (waste * Decimal(str(iti.quantity or 1.0)) / Decimal(str(round(n, 6)))
                     if n > 0 else ZERO)
            new_items[i] = replace(iti, rail_batch=label, rail_wagons=wagons,
                                   rail_waste_cost=share, total_cost=iti.total_cost + share)
    info.update({"batches": len(batch), "orders": orders_n, "units": round(units_total, 2),
                 "wagons": wagons_total, "full_batches": full,
                 "waste_units_total": round(waste_units, 2),
                 "waste_cost_total": _num_str(waste_total)})
    return new_items, info


def _run_trial(prepared: list[dict], base_book: ResourceBook, policy: SchedulePolicy,
               block_cons, mode: str) -> dict:
    """跑一个排序起点：预留 → 缺口预登记 → 贪心 → 改进 → 放宽 → 结算，返回结果与留痕。"""
    tb = _time.perf_counter()
    run_book = base_book.clone()
    n_reserved = _build_reserve(prepared, policy, run_book)
    # 缺口预登记：每单用代表候选（第 1 条路线 × 最早发运日）解析一次，保证
    # 「没配数据的池」即使被短路跳过也能进缺口清单。
    # v1.4 快路径：模板构建时已对全部候选路线的运力/库容池各解析一次并登记缺口，无需再预登记。
    if not policy.fast_path:
        for info in prepared:
            window, routes = info["window"], info["routes"]
            if not routes or window.dispatch is None:
                continue
            r = routes[0]
            arrival0 = window.dispatch + timedelta(days=float(r.otd_days))
            for kind, key, fb, day_o, _qty in _slots(info["order"], r, window.dispatch,
                                                     arrival0, window, policy):
                run_book.resolve(kind, key, fb, day_o)
    order_idx = _priority_order(prepared, policy, run_book, mode)
    chosen, items = _greedy(prepared, run_book, policy, block_cons, order_idx)
    accepted = _improve(prepared, run_book, policy, block_cons, chosen)
    widened = _widen(prepared, run_book, policy, block_cons, chosen)
    _settle(prepared, run_book, policy, block_cons, chosen)

    final_items: list[ScheduleItem] = []
    for i, info in enumerate(prepared):
        if chosen[i] is None:
            final_items.append(items[i])
        else:
            final_items.append(_item_from_option(info["order"], chosen[i], info["window"]))
    final_items, rail_info = _settle_rail(final_items, policy)
    so = run_book.slot_over_total()
    obj = _objective(final_items, so["capacity"] + so["storage"])
    log = {"mode": mode, "objective": [obj[0]],
           "slot_over": so, "elapsed_s": round(_time.perf_counter() - tb, 3),
           "improve_accepted": accepted, "widen_fixed": widened,
           "reserve_slots": n_reserved}
    return {"objective": obj, "items": final_items, "log": log,
            "gaps": run_book.gap_report(), "fallbacks": run_book.fallback_report(),
            "slot_over": so, "accepted": accepted, "widened": widened, "rail": rail_info}


def _trial_worker(args):
    """多进程入口（picklable 顶层函数）。"""
    return _run_trial(*args)


def solve_schedule(order_routes, policy: SchedulePolicy | None = None,
                   limits: Mapping | None = None, *, blocks=None,
                   book: ResourceBook | None = None, workers: int | None = None,
                   verify: bool = True,
                   verify_expect_rail_legs: int | None = None) -> ScheduleResult:
    """主入口：`order_routes = [(Order, [Route, ...]), ...]`。

    `limits` 是 `{池键: 台/日}`（或 `ResourceCapacity`）；也可直接传 `book` 复用配置。
    `workers`：`parallel_trials=True` 时多进程数量（默认 = min(起点数, CPU 核数)）。
    `verify`：求解完在算法内部自动做一遍独立验算（默认 True），报告挂在
    `result.verify_report`（`result.verify_ok` / `result.as_dict()["verify"]`）；
    高速压测/只要解不要验算时传 `verify=False`（不计入 `elapsed_s`，单独记在报告里）。
    `verify_expect_rail_legs`：验算时对铁路方案期望的运单段数（业务三运单传 3；None 不查段数）。
    """
    t0 = _time.perf_counter()
    policy = policy or SchedulePolicy()
    base_book = book or ResourceBook.from_limits(limits)
    block_cons = _block_constraints(blocks)

    prepared = []
    trim_records: list[dict] = []
    trim_by_reason: dict[str, int] = {}
    for pair in order_routes or ():
        order, routes = pair
        window = resolve_window(order, hard=False, mode=policy.deadline_mode,
                                cutoff_hour=policy.late_cutoff_hour,
                                shift_hours=policy.late_shift_hours)
        rep: dict = {}
        kept = retain_routes(routes, policy.candidate_limit, report=rep)
        info = _prepare(order, kept, window, policy, all_routes=list(routes or ()))
        dropped = rep.get("dropped") or []
        info["dropped"] = dropped
        if dropped:
            trim_records.append({"order_code": order.order_code,
                                 "kept": rep.get("kept") or [], "dropped": dropped})
            for d in dropped:
                rsn = d.get("reason") or ""
                trim_by_reason[rsn] = trim_by_reason.get(rsn, 0) + 1
        prepared.append(info)
    trim_summary = {"orders_trimmed": len(trim_records),
                    "dropped_routes": sum(len(r["dropped"]) for r in trim_records),
                    "by_reason": trim_by_reason}
    # v1.4 快路径：在基准台账上建一次槽位模板（pid 编号随 clone 继承，各起点/子进程共用）
    if policy.fast_path:
        _build_rmeta(prepared, base_book, policy)

    trials = tuple(policy.priority_trials) or (policy.priority_mode,)
    if policy.parallel_trials and len(trials) > 1:
        from concurrent.futures import ProcessPoolExecutor
        n_workers = max(1, min(int(workers or _os.cpu_count() or 1), len(trials)))
        with ProcessPoolExecutor(max_workers=n_workers) as ex:
            results = list(ex.map(
                _trial_worker,
                [(prepared, base_book, policy, block_cons, m) for m in trials]))
    else:
        results = [_run_trial(prepared, base_book, policy, block_cons, m) for m in trials]

    trial_log = [r["log"] for r in results]
    best = results[0]
    for r in results[1:]:
        if r["objective"] < best["objective"]:
            best = r
    total_accepted = sum(r["accepted"] for r in results)
    total_widened = sum(r["widened"] for r in results)

    elapsed = _time.perf_counter() - t0
    # v1.5：无线路不可分理订单按（订单源仓, 目的仓）聚合 → 缺线路清单（带订单号）
    no_route_od: dict[tuple, dict] = {}
    for it in best["items"]:
        if it.status == STATUS_UNASSIGNED and reasons.NO_ROUTE in it.reasons:
            k = (it.src_wh, it.dest_wh, it.src_city, it.dest_city)
            ent = no_route_od.get(k)
            if ent is None:
                no_route_od[k] = {"src_wh": it.src_wh, "dest_wh": it.dest_wh,
                                  "src_city": it.src_city, "dest_city": it.dest_city,
                                  "orders": 1, "order_codes": [it.order_code]}
            else:
                ent["orders"] += 1
                ent["order_codes"].append(it.order_code)
    for ent in no_route_od.values():
        ent["order_codes"].sort()
    no_route_od_list = sorted(no_route_od.values(),
                              key=lambda x: (-x["orders"], x["src_wh"], x["dest_wh"]))
    # v1.5.1：公路保底核查 —— 每个（源仓, 目的仓）应有公路(R)线路；
    # 没有任何 R 线路的 OD 单独列出：只有铁路(RAIL_ONLY) / 铁路公路都没有(NO_ROUTE) / 混合(MIXED)
    od_all: dict[tuple, dict] = {}
    for order, routes in order_routes or ():
        k = (order.src_wh, order.dest_wh, order.src_city, order.dest_city)
        ent = od_all.get(k)
        if ent is None:
            ent = od_all[k] = {"src_wh": order.src_wh, "dest_wh": order.dest_wh,
                               "src_city": order.src_city, "dest_city": order.dest_city,
                               "orders": 0, "road_orders": 0, "rail_orders": 0,
                               "no_route_orders": 0, "order_codes": []}
        ent["orders"] += 1
        has_r = has_w = False
        for r in routes or ():
            m = (r.trans_mode or "").upper()
            if m == "R":
                has_r = True
            elif m == "W":
                has_w = True
        if has_r:
            ent["road_orders"] += 1
        else:
            ent["order_codes"].append(order.order_code)
            if has_w:
                ent["rail_orders"] += 1
            else:
                ent["no_route_orders"] += 1
    no_road_od_list: list[dict] = []
    for ent in od_all.values():
        if ent["road_orders"] > 0:
            continue
        if ent["no_route_orders"] == ent["orders"]:
            kind = "NO_ROUTE"
        elif ent["rail_orders"] == ent["orders"]:
            kind = "RAIL_ONLY"
        else:
            kind = "MIXED"
        no_road_od_list.append({
            "src_wh": ent["src_wh"], "dest_wh": ent["dest_wh"],
            "src_city": ent["src_city"], "dest_city": ent["dest_city"],
            "orders": ent["orders"], "rail_only_orders": ent["rail_orders"],
            "no_route_orders": ent["no_route_orders"], "kind": kind,
            "order_codes": sorted(ent["order_codes"]),
        })
    no_road_od_list.sort(key=lambda x: (-x["orders"], x["src_wh"], x["dest_wh"]))
    road_fallback = {
        "od_total": len(od_all),
        "od_with_road": len(od_all) - len(no_road_od_list),
        "od_no_road": len(no_road_od_list),
        "od_no_road_rail_only": sum(1 for x in no_road_od_list if x["kind"] == "RAIL_ONLY"),
        "od_no_road_no_route": sum(1 for x in no_road_od_list if x["kind"] == "NO_ROUTE"),
        "od_no_road_mixed": sum(1 for x in no_road_od_list if x["kind"] == "MIXED"),
        "orders_missing_road": sum(x["orders"] for x in no_road_od_list),
        "rail_only_orders": sum(x["rail_only_orders"] for x in no_road_od_list),
        "no_route_orders": sum(x["no_route_orders"] for x in no_road_od_list),
        "od": no_road_od_list,
    }
    stats = _stats(best["items"], elapsed, {
        "solver": "v1.5", "trial": trials[0] if len(trials) == 1 else "",
        "trials": trial_log, "improve_accepted": total_accepted,
        "widen_fixed": total_widened,
        "slot_over": best["slot_over"],
        "reserve_rigid": bool(policy.reserve_rigid),
        "reserve_slots": max((t.get("reserve_slots", 0) for t in trial_log), default=0),
        "candidate_trim": trim_summary,
        "lean_options": bool(policy.lean_options),
        "fast_path": bool(policy.fast_path),
        "parallel_trials": bool(policy.parallel_trials and len(trials) > 1),
        "weights": {
            "late_order_penalty": str(policy.late_order_penalty),
            "late_hour_penalty": str(policy.late_hour_penalty),
            "capacity_overflow_penalty": str(policy.capacity_overflow_penalty),
            "storage_overflow_penalty": str(policy.storage_overflow_penalty),
            "holding_per_day": str(policy.holding_per_day),
            "congestion_surcharge": str(policy.congestion_surcharge),
            "holding_mode": policy.holding_mode,
            "date_window": policy.date_window,
            "candidate_limit": policy.candidate_limit,
        },
        "rail": best.get("rail") or {},
        "no_route_orders": sum(1 for it in best["items"]
                               if it.status == STATUS_UNASSIGNED
                               and reasons.NO_ROUTE in it.reasons),
        "no_route_od_count": len(no_route_od_list),
        "no_route_od": no_route_od_list,
        "road_fallback": road_fallback,
    })
    result = ScheduleResult(items=best["items"], data_gaps=best["gaps"],
                            fallbacks=best["fallbacks"],
                            stats=stats, policy=policy, elapsed_s=elapsed,
                            trims=trim_records)
    if verify:
        from .verify import verify_schedule   # 延迟导入：verify 依赖本模块，避免循环导入
        rep = verify_schedule(
            result, order_routes, limits=limits,
            book=base_book if (limits is not None or book is not None) else None,
            policy=policy, expect_rail_legs=verify_expect_rail_legs)
        result = replace(result, verify_report=rep)   # ScheduleResult 是 frozen，用 replace 挂报告
        stats["verify"] = {"ok": rep.ok, "error_count": len(rep.errors),
                           "warn_count": len(rep.warnings),
                           "elapsed_s": round(rep.elapsed_s, 3)}
    return result
