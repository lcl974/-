"""solverbox 数据契约：订单/路由/数据集/质检 + 段链重建与导入核查。

从 backend/jiuyu/loader.py 提包而来（P0 黑盒化，2026-11-24）：
内核只认这里的类型，数据由适配器（Excel / DB / JSON）构造后喂进来。
口径坑沿用原注释：订单表 REAL_MODE R=公路 W=铁路 S=水路；
路由表 rcd_trans_mode R=公路/S=公水联运/W=公铁联运——字母含义两表不同。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta


@dataclass
class Order:
    order_code: str
    available_time: datetime | None
    src_province: str
    src_city: str
    src_wh: str
    dest_province: str
    dest_city: str
    dest_wh: str
    real_mode: str            # 订单口径: R=公路 W=铁路 S=水路
    vesselvoyage: str
    smil_leaving_time: datetime | None
    departure_base: str
    arrival_base: str
    cost: float | None
    src_out_time: datetime | None
    dest_in_time: datetime | None

    def __post_init__(self):
        # 时间字段统一**本地钟面 naive**（2026-12-17 计划2 实炸：OMNI 库的
        # smil_leaving_time 带 +08:00，引擎内 dispatch/到达是 naive，aware 与 naive
        # 比较/相减直接 TypeError）。防线放在 Order 本身——不管数据走 adapters 通道
        # 还是测试/代码直接构造，进引擎前都归一；astimezone 先归本地再剥，跨时区机器
        # 钟面仍正确，时刻成分保留（判可行/惩罚/展示的粒度不受影响）。
        for name in ("available_time", "smil_leaving_time", "src_out_time", "dest_in_time"):
            value = getattr(self, name)
            if value is not None and value.tzinfo is not None:
                setattr(self, name, value.astimezone().replace(tzinfo=None))

    @property
    def ready(self) -> datetime | None:
        return self.available_time

    @property
    def deadline(self) -> datetime | None:
        """交付截止 = **开船时刻**（sailing_time 口径，2026-12-16 主人定；
        旧「离港日末」口径已废）。"""
        return self.smil_leaving_time

    @property
    def earliest_dispatch(self) -> datetime | None:
        """N 日就绪最早 N+1 自然日发运（上海时间）→ 次日 00:00。"""
        if self.available_time is None:
            return None
        return (self.available_time + timedelta(days=1)).replace(
            hour=0, minute=0, second=0, microsecond=0)


@dataclass
class TplSegment:
    tpl: str
    src_wh: str
    src_city: str
    dest_wh: str
    dest_city: str
    trans_mode: str
    otd_days: float
    cost: float
    kilo: float | None
    src_row: int


@dataclass
class RoutePlan:
    """一个 RCD 完整运输方案 = 若干 TPL 段。"""
    rcd: str
    rc: str
    src_city: str
    dest: str
    trans_mode: str          # 路由口径: R=公路/S=公水联运/W=公铁联运
    declared_split: str
    segments: list[TplSegment] = field(default_factory=list)
    chain_issue: str | None = None   # 段链重建失败的原因（None=成功）

    @property
    def cost(self) -> float:
        return round(sum(s.cost for s in self.segments if s.cost is not None), 2)

    @property
    def otd_days(self) -> float:
        return round(sum(s.otd_days for s in self.segments if s.otd_days is not None), 2)

    @property
    def kilo(self) -> float | None:
        vals = [s.kilo for s in self.segments if s.kilo is not None]
        return round(sum(vals), 1) if vals else None

    @property
    def src_wh(self) -> str:
        """整条路线的**起运仓** = 首段起点（与订单 `order_src_wh_name` 同一粒度）。

        2026-12-14 起求解层按「订单起运仓 + 目的地」**严格匹配**（与 REQ-20261202-001
        五版一致）：只比 `src_city` 会把「同城别的仓」的线路配给订单，等于把货配到
        别的仓库去发（计划 8084 实测 47% 的已安排单都是这种情况）。
        ⚠ 段链重建（`_chain_segments`）会重排/裁段，所以这里**每次从 segments 现取**，
        不单独存一个会漂移的字段。
        """
        return self.segments[0].src_wh if self.segments else ""


@dataclass
class QualityIssue:
    check_stage: str   # import / pre_solve / post_solve
    object_type: str   # RCD / ORDER / LINK
    object_id: str
    issue: str
    handling: str


@dataclass
class Dataset:
    data_version: str
    file_name: str
    orders: list[Order]
    routes: dict[str, RoutePlan]           # rcd -> RoutePlan（含被隔离的，quality 判定后过滤）
    quarantined: set[str]                  # 核查不通过的 rcd
    issues: list[QualityIssue]
    station_capacity: list[dict]
    node_capacity: list[dict]
    line_capacity: list[dict] = field(default_factory=list)   # 线表定位行（2026-12-05 线路闸原语）
    # 缺省额度（2026-12-14）：点表没给某城市/站台配行时的兜底台/天，形
    # {"city_road": 300, "station_out": 290, "station_in": 290}。
    # ⚠ 硬约束检查（`omniroute.capacity.snapshot()` 的 defaults）一直按这套缺省值判违规，
    # 求解器侧若不认，缺行节点就等于无限运力 ⇒ H6 永远收敛不到 0。
    capacity_defaults: dict = field(default_factory=dict)


def _chain_segments(rp: "RoutePlan") -> tuple[list["TplSegment"], str | None]:
    """按 起点→逐段链接 重排段序；返回 (有序段, 问题说明|None)。

    sheet 里同一 RCD 的段行物理顺序是乱的（TPL 编号按路由头 RC 编排），
    必须用起终点城市链接还原运输顺序。
    """
    segs = rp.segments
    if len(segs) <= 1:
        return segs, None
    starts = [s for s in segs
              if s.src_city == rp.src_city or s.src_wh == rp.src_city]
    for start in starts:
        chain = [start]
        visited = {id(start)}
        while True:
            cur = chain[-1]
            nxt = [s for s in segs
                   if id(s) not in visited and s.src_wh == cur.dest_wh]
            if not nxt:
                break
            # 多候选时优先城市也对得上的
            nxt.sort(key=lambda s: 0 if s.src_city == cur.dest_city else 1)
            chain.append(nxt[0])
            visited.add(id(nxt[0]))
        if len(chain) == len(segs):
            return chain, None
    return segs, (f"无法链接成完整路线（起点候选 {len(starts)} 个，"
                  f"段点 {[s.src_wh + '→' + s.dest_wh for s in segs]}）")


def check_import(orders: list[Order], routes: dict[str, RoutePlan]) -> list[QualityIssue]:
    """导入期核查：复刻线上「数据核查」页——RCD 结构问题聚合为一条、隔离不修复。

    订单↔路由比对只出汇总一条（逐单问题由求解的未分配订单表承载）。
    """
    issues: list[QualityIssue] = []

    for rcd, rp in routes.items():
        segs = rp.segments
        problems: list[str] = []
        if rp.chain_issue:
            problems.append(rp.chain_issue)
        if rp.declared_split and rp.declared_split.isdigit() \
                and int(rp.declared_split) != len(segs):
            problems.append(f"标注段数({rp.declared_split})与实际行数({len(segs)})不一致")
        if segs and segs[-1].dest_wh != rp.dest:
            problems.append(f"末段目的地({segs[-1].dest_wh})与路由目的地({rp.dest})不同")
        names = [s.src_wh for s in segs] + ([segs[-1].dest_wh] if segs else [])
        if len(names) != len(set(names)):
            problems.append(f"地点重复({names})，不能直接视为无环路线")
        if problems:
            issues.append(QualityIssue(
                "import", "RCD", rcd, "；".join(problems),
                "隔离该方案，保留其他可用方案；未自动修复"))

    # 订单↔路由比对（汇总口径）
    # ⚠ 2026-12-14 与求解层同键：**起运仓 + 目的地**（此前是起运城市 + 目的地）。
    # 若这里放宽到城市而求解层收紧，核查页会报「无候选 N 条」、求解却报更多 NO_ROUTE。
    bad_ids = {i.object_id for i in issues}
    od_set = {(rp.src_wh, rp.dest) for rcd, rp in routes.items()
              if rcd not in bad_ids}
    no_route = sum(1 for o in orders if (o.src_wh, o.dest_wh) not in od_set)
    if no_route:
        issues.append(QualityIssue(
            "import", "ORDER", f"SUMMARY({no_route}条)",
            f"{no_route} 条订单在可用路由集合中无候选方案",
            "求解时进入未分配订单表（NO_ROUTE）"))
    return issues


def issues_quarantined(routes: dict[str, RoutePlan]) -> set[str]:
    """结构性核查（不含订单比对）判定的隔离集合——供第 5 项检查前先剔除坏方案。"""
    bad: set[str] = set()
    for rcd, rp in routes.items():
        segs = rp.segments
        if rp.declared_split and rp.declared_split.isdigit() and int(rp.declared_split) != len(segs):
            bad.add(rcd)
        elif segs and segs[-1].dest_wh != rp.dest:
            bad.add(rcd)
        else:
            names = [s.src_wh for s in segs] + ([segs[-1].dest_wh] if segs else [])
            if len(names) != len(set(names)):
                bad.add(rcd)
            else:
                for a, b in zip(segs, segs[1:]):
                    if a.dest_wh != b.src_wh or a.dest_city != b.src_city:
                        bad.add(rcd)
                        break
    return bad
