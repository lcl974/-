"""aggregate 模块单元测试：聚合键、16:00 截单、切块、Decimal 无尾差回填与逐单时间窗复核。"""
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D

from omniroute_algo.aggregate import (
    _split_decimal,
    aggregate_order_routes,
    solve_schedule_aggregated,
)
from omniroute_algo.entities import Order, Route, Segment
from omniroute_algo.scheduler import SchedulePolicy

CST = timezone(timedelta(hours=8))


def _order(code, avail, smil, entry=None, src_wh="郑州仓", dest_wh="连云港仓",
           src_city="郑州市", dest_city="连云港市", qty=1.0):
    return Order(
        order_code=code, available_time=avail, smil_leaving_time=smil,
        requestentrytime=entry, src_wh=src_wh, dest_wh=dest_wh,
        src_city=src_city, dest_city=dest_city, quantity=qty,
    )


def _route(rcd="R1", mode="R", otd=3.0, cost="100", line="TPL1"):
    seg = Segment(seq=1, line_code=line, src_name="郑州仓", src_city="郑州市",
                  dest_name="连云港仓", dest_city="连云港市", trans_mode=mode,
                  otd_days=otd, cost=D(cost))
    return Route(rcd=rcd, rc="RC1", src_city="郑州市", dest="连云港仓",
                 trans_mode=mode, segments=(seg,))


class AggregateTest(unittest.TestCase):
    def test_split_decimal_exact_conservation(self):
        parts = _split_decimal(D("100"), [D("1"), D("1"), D("1")])
        self.assertEqual(sum(parts, D("0")), D("100"))
        self.assertEqual(len(parts), 3)
        self.assertEqual(parts[0], D("33.3333"))
        self.assertEqual(parts[2], D("33.3334"))

    def test_grouping_respects_16_cutoff_and_no_route_passthrough(self):
        r = _route()
        d_am = datetime(2026, 12, 1, 10, 0, tzinfo=CST)
        d_pm = datetime(2026, 12, 1, 17, 0, tzinfo=CST)
        sm = datetime(2026, 12, 10, 12, 0, tzinfo=CST)
        pairs = [
            (_order("A1", d_am, sm), [r]),
            (_order("A2", d_am, sm), [r]),
            (_order("P1", d_pm, sm), [r]),
            (_order("N1", d_am, sm), []),
        ]
        agg, mmap, groups = aggregate_order_routes(pairs, policy=SchedulePolicy(), chunk_size=20)
        self.assertEqual(groups, 3)  # am 组 + pm 组 + NO_ROUTE 透传
        codes = {o.order_code for o, _ in agg}
        self.assertIn("P1", codes)
        self.assertIn("N1", codes)
        proxy = [o for o, _ in agg if o.order_code.startswith("__AGG_")][0]
        self.assertEqual(proxy.quantity, 2.0)
        self.assertEqual(len(mmap[proxy.order_code]), 2)

    def test_chunk_size_splits_large_group(self):
        r = _route()
        d0 = datetime(2026, 12, 1, 9, 0, tzinfo=CST)
        sm = datetime(2026, 12, 10, 12, 0, tzinfo=CST)
        pairs = [(_order(f"O{i:03d}", d0, sm), [r]) for i in range(45)]
        agg, _, groups = aggregate_order_routes(pairs, policy=SchedulePolicy(), chunk_size=20)
        self.assertEqual(groups, 1)
        self.assertEqual(len(agg), 3)  # 20 + 20 + 5
        self.assertEqual(sorted(o.quantity for o, _ in agg), [5.0, 20.0, 20.0])

    def test_end_to_end_decimal_exact_and_recompute_late_per_order(self):
        r = _route(otd=5.0, cost="123.45")
        d0 = datetime(2026, 12, 1, 9, 0, tzinfo=CST)
        # 同一天两单：O1 离港 12-06 08:00（会迟到 1h），O2 离港 12-06 18:00（按时）
        o1 = _order("O1", d0, datetime(2026, 12, 6, 8, 0, tzinfo=CST))
        o2 = _order("O2", d0, datetime(2026, 12, 6, 18, 0, tzinfo=CST))
        pol = SchedulePolicy.fast()
        res = solve_schedule_aggregated([(o1, [r]), (o2, [r])], pol, {"line:R1:TPL1": 10}, chunk_size=20)
        by = {it.order_code: it for it in res.items}
        self.assertEqual(res.stats["orders"], 2)
        self.assertEqual(res.stats["aggregation"]["proxy_orders"], 1)
        self.assertEqual(by["O1"].status, "LATE")
        self.assertAlmostEqual(by["O1"].late_hours, 1.0, places=4)
        self.assertEqual(by["O2"].status, "ON_TIME")
        self.assertEqual(by["O2"].late_hours, 0.0)
        self.assertEqual(by["O1"].freight + by["O2"].freight, D("246.90"))
        self.assertEqual(res.stats["on_time"], 1)
        self.assertEqual(res.stats["late"], 1)

    def test_chunk_size_1_passthrough(self):
        r = _route()
        d0 = datetime(2026, 12, 1, 9, 0, tzinfo=CST)
        sm = datetime(2026, 12, 10, 12, 0, tzinfo=CST)
        res = solve_schedule_aggregated([(_order("O1", d0, sm), [r])], SchedulePolicy.fast(),
                                        {"line:R1:TPL1": 10}, chunk_size=1)
        self.assertFalse(res.stats["aggregation"]["enabled"])
        self.assertEqual(res.stats["aggregation"]["compression_ratio"], 1.0)


if __name__ == "__main__":
    unittest.main()
