"""订单自动顺延（2026-12-17 主人定「内置行为」，快速档 a1）。

场景：城市公路 400 台/天（缺省额度），11-08 就绪 700 单（发运 11-09，D+1 备车口径）。
- 船期宽松（开船 12-20）：前 400 当天排上，后 300 **自动顺延到 11-10**（空日额度充足）
  → 全排 700，顺延单的发运日=11-10、note 带顺延说明；
- 船期紧（开船 11-11 10:00，otd 2 天 → 顺延一天到达 11-12 超开船）：顺延被截单收口
  → 只排 400，300 单仍判 CAP_LIMIT。

⚠ a1 的产能闸按「单」计数（1 单 = 1 台），数据量要过额度才有意义。
"""
import os
import sys
import unittest
from datetime import datetime

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from solverbox.solvers import solve_a1_greedy          # noqa: E402
from solverbox.types import Dataset, Order, RoutePlan, TplSegment   # noqa: E402

D1 = datetime(2026, 11, 8, 0, 0)
TOTAL = 700


def _seg(tpl, src, dst, mode, otd, src_city, cost):
    return TplSegment(tpl=tpl, src_wh=src, src_city=src_city, dest_wh=dst,
                      dest_city=dst, trans_mode=mode, otd_days=otd, cost=cost,
                      kilo=100.0, src_row=1)


def _order(code, smil):
    return Order(order_code=code, available_time=D1, src_province="河南",
                 src_city="郑州市", src_wh="郑州名威二库", dest_province="上海",
                 dest_city="上海市", dest_wh="上海站", real_mode="R", vesselvoyage="V1",
                 smil_leaving_time=smil, departure_base="郑州市", arrival_base="上海市",
                 cost=0.0, src_out_time=None, dest_in_time=None)


def _dataset(smil):
    orders = [_order(f"A{i:04d}", smil) for i in range(TOTAL)]
    ds = Dataset(data_version="t", file_name="t", orders=orders,
                 routes={"R1": RoutePlan(rcd="R1", rc="RC2", src_city="郑州市",
                                         dest="上海站", trans_mode="R", declared_split="整",
                                         segments=[_seg("R1_A", "郑州名威二库", "上海站",
                                                        "R", 2.0, "郑州市", 100.0)])},
                 quarantined=set(), issues=[], station_capacity=[], node_capacity=[])
    ds.capacity_defaults = {"city_road": 400}
    return ds


class AutoPostponeTest(unittest.TestCase):
    def test_slack_deadline_defers_overflow(self):
        res = solve_a1_greedy(_dataset(datetime(2026, 12, 20, 10, 0)),
                              run_id="t", capacity=True)
        self.assertEqual(len(res.assigned), TOTAL, "船期宽松：300 单自动顺延到次日，全排")
        deferred = [d for d in res.assigned
                    if d.planned_src_out_time == datetime(2026, 11, 10, 0, 0)]
        self.assertEqual(len(deferred), 300, "顺延单落在 11-10 发运")
        self.assertTrue(all("顺延" in (d.note or "") for d in deferred),
                        "顺延单的 note 要说明自动顺延")
        self.assertEqual(len(res.unassigned), 0)

    def test_tight_deadline_stops_deferral(self):
        res = solve_a1_greedy(_dataset(datetime(2026, 11, 11, 10, 0)),
                              run_id="t", capacity=True)
        self.assertEqual(len(res.assigned), 400, "船期紧：顺延被截单收口，只排当天 400")
        self.assertEqual(len(res.unassigned), 300)
        self.assertTrue(all(u.reason_code == "CAP_LIMIT" for u in res.unassigned),
                        "顺延也装不下的单仍如实判运力不足")

    def test_aware_deadline_does_not_crash(self):
        """真实库的开船时刻带 +08:00（aware），引擎内 dispatch 是 naive——
        2026-12-17 计划2（98,330 单）实炸 `can't compare offset-naive and
        offset-aware datetimes`。入口已统一剥时区，这里用 aware 数据守护。"""
        from datetime import timedelta, timezone
        tz = timezone(timedelta(hours=8))
        res = solve_a1_greedy(
            _dataset(datetime(2026, 12, 20, 10, 0, tzinfo=tz)),
            run_id="t", capacity=True)
        self.assertEqual(len(res.assigned), TOTAL,
                         "aware 开船时刻：行为须与 naive 完全一致（宽松全排+顺延）")
        deferred = [d for d in res.assigned
                    if d.planned_src_out_time == datetime(2026, 11, 10, 0, 0)]
        self.assertEqual(len(deferred), 300, "顺延单仍落 11-10（钟面不受时区影响）")


if __name__ == "__main__":
    unittest.main()
