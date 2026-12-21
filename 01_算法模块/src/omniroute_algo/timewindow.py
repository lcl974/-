"""时间窗：就绪 / 发运 / 截止的**唯一出口**（S1）。

历史上两套算法各有一个时间口径，必须收敛到一处：

| 口径 | 旧实现 | 本模块 |
|---|---|---|
| 发运时刻 | 后端 `effective_start_time`：可发运时间；**晚于 16:00 加 12 小时** | `effective_dispatch` |
| 截止时刻 | 后端 `smil_leaving_time`；solverbox 另有 `carrier_cutoff`(T-2/T-7) / `none` | `resolve_deadline` |
| 硬/软 | 后端 `enforce_deadline`；solverbox 只有硬截止 | `TimeWindow.hard` |

注意：solverbox `Order.earliest_dispatch = available_time + 1 天 @00:00` 与本仓
产品口径不一致，**以本模块为准**（发运=可发运时刻，16:00 后顺延 12 小时）。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, time as clock_time

from .entities import Order

# 集港规则 v2（启发式，待业务确认船型清单）：
# 航次名含集装箱班轮品牌词 → T-7；其余（滚装/汽车船）→ T-2。
CONTAINER_BRANDS = ("OOCL", "MSC", "COSCO", "CSCL", "APL", "CMA", "MAERSK",
                    "EVERGREEN", "HAPAG", "HMM", "YANG MING", "ZIM", "ONE V")

DEADLINE_MODES = ("sailing_time", "sailing_eod", "carrier_cutoff", "none")


def carrier_cutoff_days(vesselvoyage: str) -> int:
    v = (vesselvoyage or "").upper()
    return 7 if any(b in v for b in CONTAINER_BRANDS) else 2


def effective_dispatch(order: Order, *, cutoff_hour: int = 16,
                       shift_hours: int = 12) -> datetime | None:
    """订单实际可发运时刻：16:00 后仍在库的车按次日凌晨，+`shift_hours`。

    只改发运时刻，不改订单快照（`available_time` 保持原值）。
    """
    start = order.available_time
    if start is None:
        return None
    if start.time() > clock_time(int(cutoff_hour), 0):
        return start + timedelta(hours=int(shift_hours))
    return start


def resolve_deadline(order: Order, mode: str = "sailing_time") -> datetime | None:
    """交付截止。**`sailing_time`=开船时刻（2026-12-16 主人定默认**，晚于开船=赶不上船，
    与惩罚标注同口径）；`sailing_eod`=离港日末（旧口径，留给历史快照重放）；
    `carrier_cutoff`=集港截止；`none`=不设截止。"""
    if mode == "none":
        return None
    sailing = order.smil_leaving_time
    if sailing is None:
        return None
    if mode == "carrier_cutoff":
        cutoff = sailing - timedelta(days=carrier_cutoff_days(order.vesselvoyage))
        return cutoff.replace(hour=23, minute=59, second=59, microsecond=0)
    if mode == "sailing_eod":
        return sailing.replace(hour=23, minute=59, second=59, microsecond=0)
    return sailing                                   # sailing_time（默认）


@dataclass(frozen=True)
class TimeWindow:
    """一单的求解时间窗。

    - `dispatch`：实际发运时刻（含 16:00 顺延，见 `effective_dispatch`）；
    - `deadline`：截止时刻（None=无截止）；
    - `hard`：True=硬船期（超期即淘汰）；False=内销软窗（超期计惩罚）；
    - `mode`：采用哪种截止口径，便于留痕。
    """

    ready: datetime | None
    dispatch: datetime | None
    deadline: datetime | None
    hard: bool = True
    mode: str = "sailing_time"

    @property
    def has_schedule(self) -> bool:
        return self.dispatch is not None and self.deadline is not None

    def arrival(self, otd_days: float) -> datetime | None:
        if self.dispatch is None:
            return None
        return self.dispatch + timedelta(days=float(otd_days or 0))

    def late_hours(self, arrive: datetime | None) -> float:
        """到达相对截止的晚到小时数（<=0 表示未晚到）。无截止返回 0。"""
        if arrive is None or self.deadline is None:
            return 0.0
        return (arrive - self.deadline).total_seconds() / 3600.0

    def feasible(self, arrive: datetime | None) -> bool:
        """硬窗是否按时；软窗永远可行（超期交给惩罚）。无截止视为可行。"""
        if not self.hard or self.deadline is None or arrive is None:
            return True
        return arrive <= self.deadline


def resolve_window(order: Order, *, hard: bool = True,
                   mode: str = "sailing_time", cutoff_hour: int = 16,
                   shift_hours: int = 12) -> TimeWindow:
    """按订单 + 策略解析时间窗（S1 的唯一入口）。"""
    return TimeWindow(
        ready=order.available_time,
        dispatch=effective_dispatch(order, cutoff_hour=cutoff_hour, shift_hours=shift_hours),
        deadline=resolve_deadline(order, mode),
        hard=hard,
        mode=mode,
    )
