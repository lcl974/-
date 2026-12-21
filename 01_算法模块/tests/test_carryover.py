"""城市剩余运力结转次日（③，2026-12-16 主人定，默认关）。

行为级回归：城市公路 400 台/天（缺省额度）。11-08 就绪 300 单（发运 11-09，D+1 备车
口径），11-09 就绪 450 单（发运 11-10）。

- 关结转：11-09 用 300 余 100 **作废**，11-10 只有当日 400 → 共排 700，50 单落单；
- 开结转：11-09 余 100 滚入 11-10（可用 500）→ 全排 750。

三档引擎（a1 贪心在线台账 / a3 MILP big-M 链 / a5 CP-SAT 整数链）必须给出**同一个数**；
backend 底线闸的 H6 复算（`_replay_carryover`）按同一递推重放——求解按结转排的，
复算不能按日独立判，否则好单被退回（「对不上账」家族的又一名成员）。

⚠ a1 的产能闸按「单」计数（1 单 = 1 台），测试数据量要过额度才有意义。
"""
import os
import sys
import unittest
from datetime import datetime

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from solverbox.solvers import solve_a1_greedy, solve_a3_milp, solve_a5_cpsat   # noqa: E402
from solverbox.types import Dataset, Order, RoutePlan, TplSegment             # noqa: E402

try:      # audit 重放用例需要 backend 源码在路径上（PYTHONPATH 含 team/backend/src）
    from omniroute.audit import HardConstraintAudit   # noqa: E402
    _HAS_AUDIT = True
except ImportError:                                       # pragma: no cover
    _HAS_AUDIT = False

D1 = datetime(2026, 11, 8, 0, 0)
D2 = datetime(2026, 11, 9, 0, 0)
# 开船 11-12 10:00（otd 2 天 → 最晚 11-10 发运）：把船期收紧，让 a1 的**订单自动顺延**
# （2026-12-17 内置）在 11-11 及以后被截单收口——否则装不下的 50 单会被顺延到空日救回，
# 这个测试就测不到「结转」本身了（顺延有独立测试 test_auto_postpone.py）。
SMIL = datetime(2026, 11, 12, 10, 0)
TOTAL = 750          # 300（11-09 发运）+ 450（11-10 发运）
OFF_EXPECT = 700     # 关结转：11-10 只有当日 400，50 单落单（顺延被截单拦住）
ON_EXPECT = 750      # 开结转：11-09 余 100 结入，全排


def _seg(tpl, src, dst, mode, otd, src_city, cost):
    return TplSegment(tpl=tpl, src_wh=src, src_city=src_city, dest_wh=dst,
                      dest_city=dst, trans_mode=mode, otd_days=otd, cost=cost,
                      kilo=100.0, src_row=1)


def _order(code, avail):
    return Order(order_code=code, available_time=avail, src_province="河南",
                 src_city="郑州市", src_wh="郑州名威二库", dest_province="上海",
                 dest_city="上海市", dest_wh="上海站", real_mode="R", vesselvoyage="V1",
                 smil_leaving_time=SMIL, departure_base="郑州市", arrival_base="上海市",
                 cost=0.0, src_out_time=None, dest_in_time=None)


def _road_route(rcd, cost):
    return RoutePlan(rcd=rcd, rc="RC2", src_city="郑州市", dest="上海站", trans_mode="R",
                     declared_split="整",
                     segments=[_seg(f"{rcd}_A", "郑州名威二库", "上海站", "R", 2.0, "郑州市", cost)])


def _dataset():
    orders = ([_order(f"A{i:04d}", D1) for i in range(300)]
              + [_order(f"B{i:04d}", D2) for i in range(450)])
    ds = Dataset(data_version="t", file_name="t", orders=orders,
                 routes={"R1": _road_route("R1", 100.0)},
                 quarantined=set(), issues=[], station_capacity=[], node_capacity=[])
    ds.capacity_defaults = {"city_road": 400}
    return ds


class CarryoverTiersTest(unittest.TestCase):
    """三档同一数：关结转 700、开结转 750。改动任一引擎的结转链都会在这里现形。"""

    def test_off_defaults_to_daily_reset(self):
        for name, engine in (("a1", solve_a1_greedy), ("a3", solve_a3_milp),
                             ("a5", solve_a5_cpsat)):
            res = engine(_dataset(), run_id="t", capacity=True, capacity_carryover=False)
            self.assertEqual(len(res.assigned), OFF_EXPECT,
                             f"{name} 关结转（默认）必须按日独立重置")

    def test_on_carries_leftover_to_next_day(self):
        for name, engine in (("a1", solve_a1_greedy), ("a3", solve_a3_milp),
                             ("a5", solve_a5_cpsat)):
            res = engine(_dataset(), run_id="t", capacity=True, capacity_carryover=True)
            self.assertEqual(len(res.assigned), ON_EXPECT,
                             f"{name} 开结转必须把 11-09 的余量滚入 11-10")


@unittest.skipUnless(_HAS_AUDIT, "需要 backend 源码在路径上（PYTHONPATH 含 team/backend/src）")
class CarryoverAuditReplayTest(unittest.TestCase):
    """底线闸 H6 的结转重放：与求解侧同一递推，多日滚存、空日额度照结。"""

    def _audit(self):
        from omniroute.audit import HardConstraintAudit
        aud = HardConstraintAudit(
            routes=[],
            capacity={"pools": {"OUT|CITY|郑州市": "400"}, "defaults": {},
                      "cities": ["郑州市"]},
            carryover=True)
        aud._usage = {
            ("OUT|CITY|郑州市", "2026-11-09"): 300,
            ("OUT|CITY|郑州市", "2026-11-10"): 450,   # 450 ≤ 400+100 结转，合法
            ("OUT|CITY|郑州市", "2026-11-11"): 460,   # 460 > 400+50 结转，违规
        }
        return aud

    def test_replay_marks_only_true_overflow(self):
        v = self._audit()._replay_carryover()
        self.assertIn(("OUT|CITY|郑州市", "2026-11-11"), v)
        self.assertNotIn(("OUT|CITY|郑州市", "2026-11-10"), v)

    def test_unlimited_pool_is_never_flagged(self):
        from omniroute.audit import HardConstraintAudit
        aud = HardConstraintAudit(routes=[], capacity={"pools": {}, "defaults": {},
                                                      "cities": ["郑州市"]},
                                  carryover=True)
        aud._usage = {("OUT|CITY|郑州市", "2026-11-09"): 99_999}
        self.assertEqual(aud._replay_carryover(), set(), "没配行也没开兜底闸 = 无限，不判")


if __name__ == "__main__":
    unittest.main()
