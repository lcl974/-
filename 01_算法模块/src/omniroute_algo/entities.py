"""领域实体：订单 / 路由 / 分段（与 ORM、与 solverbox 均分离）。

Q1.3：算法输入输出实体化。这些 dataclass 只表达**业务行为与不变量**，不带库表知识，
也不依赖旧的 `solverbox` 内核。`from_mapping` 让后端把现有 dict 快照转进来即可，
不需要在算法层 import 后端模块。

口径提醒（沿用历史约定，两表字母含义不同）：

- 订单表 `real_mode`：R=公路 / W=铁路 / S=水路；
- 路由表 `trans_mode`：R=公路 / W=公铁联运 / S=公水联运（按主导方式）。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal

MODES = ("R", "W", "S")
MODE_LABELS = {"R": "公路", "W": "铁路", "S": "水路"}


def _parse_dt(value) -> datetime | None:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        try:
            parsed = datetime.fromisoformat(str(value))
        except (TypeError, ValueError):
            return None
    # 与 solverbox 同款（2026-12-17 计划2 教训）：引擎域内统一本地钟面 naive，
    # 库里带时区的字段剥 tz 后再进，防 aware/naive 混比 TypeError。
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone().replace(tzinfo=None)
    return parsed


def _parse_dec(value) -> Decimal | None:
    if value in (None, ""):
        return None
    try:
        return Decimal(str(value))
    except Exception:  # noqa: BLE001 —— 坏数按缺失处理，交由校验层报数据问题
        return None


@dataclass(frozen=True)
class Segment:
    """一个 TPL 运输段。`otd_days` 为段时效（天），`cost` 为该段成本（元）。"""

    seq: int = 0
    line_code: str = ""
    src_name: str = ""
    src_city: str = ""
    dest_name: str = ""
    dest_city: str = ""
    trans_mode: str = ""
    otd_days: float = 0.0
    cost: Decimal = Decimal("0")

    @property
    def leg_key(self) -> str:
        """与后端 `constraints.leg_key` 同口径：方式|起点|终点。"""
        return f"{self.trans_mode}|{self.src_name}|{self.dest_name}"

    @classmethod
    def from_mapping(cls, row: dict) -> "Segment":
        return cls(
            seq=int(row.get("segment_seq") or 0),
            line_code=str(row.get("line_code") or row.get("tpl_code") or ""),
            src_name=str(row.get("src_name") or ""),
            src_city=str(row.get("src_city") or ""),
            dest_name=str(row.get("dest_name") or ""),
            dest_city=str(row.get("dest_city") or ""),
            trans_mode=str(row.get("trans_mode") or "").upper(),
            otd_days=float(row.get("otd") or 0.0),
            cost=_parse_dec(row.get("cost")) or Decimal("0"),
        )


@dataclass(frozen=True)
class Route:
    """一个 RCD 完整运输方案 = 若干段。`dest` 是目的地**仓名**（不是城市）。"""

    rcd: str
    rc: str = ""
    src_city: str = ""
    dest: str = ""
    trans_mode: str = ""
    segments: tuple[Segment, ...] = field(default_factory=tuple)
    declared_split: str = ""
    # 主数据缺价（后端 `cost_source=MISSING`）：排序时放最后，不能因占位 0 元排最前。
    cost_missing: bool = False

    @property
    def cost(self) -> Decimal:
        return sum((s.cost for s in self.segments), Decimal("0"))

    @property
    def otd_days(self) -> float:
        return round(sum(s.otd_days for s in self.segments), 2)

    def offsets(self) -> list[tuple[float, float]]:
        """逐段相对发运日的 (开始偏移, 结束偏移) 天数，用于段级时间窗判定。"""
        result, cursor = [], 0.0
        for segment in self.segments:
            end = cursor + float(segment.otd_days or 0)
            result.append((cursor, end))
            cursor = end
        return result

    @classmethod
    def from_mapping(cls, row: dict) -> "Route":
        segs = tuple(Segment.from_mapping(s) for s in (row.get("segments") or []))
        split = row.get("split_number", row.get("declared_split", ""))
        return cls(
            rcd=str(row.get("rcd") or ""),
            rc=str(row.get("rc") or ""),
            src_city=str(row.get("src_city") or ""),
            dest=str(row.get("dest_name") or row.get("dest") or ""),
            trans_mode=str(row.get("trans_mode") or "").upper(),
            segments=segs,
            declared_split=str(split) if split not in (None, "") else "",
            cost_missing=str(row.get("cost_source") or "").upper() == "MISSING",
        )


@dataclass(frozen=True)
class Order:
    """求解输入订单。`deadline` 口径不在实体里写死，交给 `timewindow` 统一解析。"""

    order_code: str
    available_time: datetime | None = None
    src_city: str = ""
    dest_wh: str = ""
    smil_leaving_time: datetime | None = None
    real_mode: str = ""
    vesselvoyage: str = ""
    src_wh: str = ""
    dest_city: str = ""
    cost: Decimal | None = None
    brand: str = ""
    # v1.5：集港开始时刻（到港早于它才计停车费）；订单表字段 requestentrytime
    requestentrytime: datetime | None = None
    # 运量（台），默认 1。产能按台计，超出即 CAPACITY_INFEASIBLE。
    quantity: float = 1.0

    @property
    def ready(self) -> datetime | None:
        return self.available_time

    @classmethod
    def from_mapping(cls, row: dict) -> "Order":
        return cls(
            order_code=str(row.get("order_code") or ""),
            available_time=_parse_dt(row.get("available_time")),
            src_city=str(row.get("order_src_city") or row.get("src_city") or ""),
            dest_wh=str(row.get("order_dest_wh_name") or row.get("dest_wh") or ""),
            smil_leaving_time=_parse_dt(row.get("smil_leaving_time")),
            real_mode=str(row.get("order_real_mode") or row.get("real_mode") or "").upper(),
            vesselvoyage=str(row.get("vesselvoyage") or ""),
            src_wh=str(row.get("order_src_wh_name") or row.get("src_wh") or ""),
            dest_city=str(row.get("order_dest_city") or row.get("dest_city") or ""),
            cost=_parse_dec(row.get("cost")),
            brand=str(row.get("brand") or ""),
            requestentrytime=_parse_dt(row.get("requestentrytime")),
            quantity=float(row.get("quantity") or row.get("qty") or 1.0),
        )
