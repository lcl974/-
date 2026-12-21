"""资源容量与容量修复（S4）。

- `CAPACITY = VALUE × PER_UNIT`（算法层只收台/日 limit）；
- 没配点线表 = 无限（2026-12-16 主人定口径，原缺省 400 作废）；
- 占用按「资源 × 日」日桶；缺价/无限资源不拦截；
- 容量修复贪心：择优 → 跳过超容候选 → 选中即占用；全超容记 `CAPACITY_INFEASIBLE`。
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import unittest

from omniroute_algo import capacity, reasons
from omniroute_algo import constraints as constraints_mod
from omniroute_algo.constraints import candidate
from omniroute_algo.entities import Order, Route, Segment
from omniroute_algo.objective import CostFunction, Objective
from omniroute_algo.timewindow import resolve_window

CST = timezone(timedelta(hours=8))
D0 = datetime(2026, 12, 1, 9, 0, tzinfo=CST)


def order(code="O1", *, available=D0, qty=1.0, src_city="郑州") -> Order:
    return Order(order_code=code, available_time=available, src_city=src_city,
                 dest_wh="上海", smil_leaving_time=datetime(2026, 12, 20, 10, 0, tzinfo=CST),
                 quantity=qty)


def seg(line_code="", *, src="圃田", dst="上海", mode="W", otd=1.0, cost=100, city="") -> Segment:
    return Segment(seq=1, line_code=line_code, src_name=src, dest_name=dst,
                   src_city=city, trans_mode=mode, otd_days=otd, cost=Decimal(str(cost)))


def route(rcd, segments) -> Route:
    return Route(rcd=rcd, trans_mode=segments[0].trans_mode if segments else "R",
                 segments=tuple(segments))


def cand(o, r):
    return candidate(o, r, resolve_window(o))


class ResourceKeyTest(unittest.TestCase):
    def test_key_formats(self):
        self.assertEqual(capacity.line_key("RCD1", "TPL1"), "line:RCD1:TPL1")
        self.assertEqual(capacity.point_key("圃田"), "point:圃田")
        self.assertEqual(capacity.city_road_key("郑州"), "city-road:郑州")

    def test_from_mapping_computes_limit(self):
        rc = capacity.ResourceCapacity.from_mapping({"key": "x", "value": 290, "per_unit": 1.5})
        self.assertEqual(rc.limit, 435.0)
        self.assertEqual(capacity.ResourceCapacity.from_mapping({"key": "x", "capacity": 100}).limit, 100.0)
        self.assertTrue(capacity.ResourceCapacity.from_mapping({"key": "x"}).unlimited)

    def test_from_effective_items(self):
        items = [
            {"scope": "LINE", "rcd": "RCD1", "tpl": "TPL1", "capacity": 100},
            {"scope": "POINT", "node_code": "圃田", "capacity": 50},
            {"scope": "LINE", "rcd": "", "tpl": "", "capacity": 10},   # 缺键跳过
        ]
        caps = capacity.from_effective_items(items)
        self.assertEqual(caps["line:RCD1:TPL1"].limit, 100.0)
        self.assertEqual(caps["point:圃田"].limit, 50.0)
        self.assertEqual(len(caps), 2)


class RequirementsTest(unittest.TestCase):
    def test_line_point_city_road_usage(self):
        o = order(qty=3.0)
        r = route("R1", [seg("TPL1", src="圃田", dst="墟沟北", mode="W", otd=2.0),
                         seg("TPL2", src="墟沟北", dst="上海", mode="R", otd=1.0, city="墟沟")])
        used = capacity.usage_of(cand(o, r))
        self.assertEqual(used[("line:R1:TPL1", "2026-12-01")], 3.0)
        self.assertEqual(used[("line:R1:TPL2", "2026-12-03")], 3.0)
        self.assertEqual(used[("point:圃田", "2026-12-01")], 3.0)
        # 墟沟北同时是第 1 段终点与第 2 段起点 → 同日累加
        self.assertEqual(used[("point:墟沟北", "2026-12-03")], 6.0)
        self.assertEqual(used[("point:上海", "2026-12-04")], 3.0)
        self.assertEqual(used[("city-road:墟沟", "2026-12-03")], 3.0)

    def test_no_window_has_no_usage(self):
        o = Order(order_code="X", available_time=None)
        r = route("R1", [seg("TPL1")])
        self.assertEqual(capacity.requirements(candidate(o, r, resolve_window(o))), ())


class LedgerTest(unittest.TestCase):
    def test_unconfigured_is_unlimited(self):
        # 2026-12-16 主人定口径：点线表没配 = 运力无限（原缺省 400 作废）。
        ledger = capacity.CapacityLedger()
        self.assertIsNone(ledger.limit_of("city-road:郑州"))
        self.assertIsNone(ledger.limit_of("line:R1:TPL1"))
        self.assertIsNone(ledger.remaining("city-road:郑州", "2026-12-01"))
        self.assertTrue(ledger.can_fit("city-road:郑州", "2026-12-01", 10_000))

    def test_add_and_remaining(self):
        # 占用/余量算术与缺省无关：用显式登记行测（没配 = 无限，见 test_unconfigured_is_unlimited）。
        caps = {"city-road:郑州": capacity.ResourceCapacity(key="city-road:郑州", limit=400)}
        ledger = capacity.CapacityLedger(capacities=caps)
        ledger.add("city-road:郑州", "2026-12-01", 300)
        self.assertEqual(ledger.load("city-road:郑州", "2026-12-01"), 300.0)
        self.assertEqual(ledger.remaining("city-road:郑州", "2026-12-01"), 100.0)
        self.assertFalse(ledger.can_fit("city-road:郑州", "2026-12-01", 200))
        self.assertTrue(ledger.can_fit("city-road:郑州", "2026-12-01", 100))

    def test_overflows(self):
        caps = {"city-road:郑州": capacity.ResourceCapacity(key="city-road:郑州", limit=400)}
        ledger = capacity.CapacityLedger(capacities=caps)
        ledger.add("city-road:郑州", "2026-12-01", 500)
        over = ledger.overflows()
        self.assertEqual(len(over), 1)
        self.assertEqual(over[0]["key"], "city-road:郑州")

    def test_capacity_can_be_overridden_by_explicit_row(self):
        caps = {"city-road:郑州": capacity.ResourceCapacity(key="city-road:郑州", limit=10)}
        ledger = capacity.CapacityLedger(capacities=caps)
        self.assertEqual(ledger.limit_of("city-road:郑州"), 10.0)

    def test_date_range_out_of_window_is_unlimited(self):
        # 产能行的生效区间闭区间 [start, end]；区间外视为无限，避免过期/未来产能把单卡死。
        key = capacity.line_key("R1", "TPL1")
        caps = {key: capacity.ResourceCapacity(
            key=key, limit=5, start_date="2026-12-01", end_date="2026-12-31")}
        ledger = capacity.CapacityLedger(capacities=caps)
        self.assertEqual(ledger.limit_of(key, "2026-12-15"), 5.0)
        self.assertEqual(ledger.limit_of(key, "2026-12-01"), 5.0)   # 边界含
        self.assertEqual(ledger.limit_of(key, "2026-12-31"), 5.0)   # 边界含
        self.assertIsNone(ledger.limit_of(key, "2026-11-30"))       # 区间外
        self.assertIsNone(ledger.limit_of(key, "2027-01-01"))
        self.assertEqual(ledger.limit_of(key), 5.0)                 # 不给日期 → 只看登记

    def test_date_range_open_ended(self):
        key = capacity.point_key("圃田")
        caps = {key: capacity.ResourceCapacity(key=key, limit=3, start_date="2026-12-01")}
        ledger = capacity.CapacityLedger(capacities=caps)
        self.assertEqual(ledger.limit_of(key, "2030-01-01"), 3.0)   # 无 end = 一直生效
        self.assertIsNone(ledger.limit_of(key, "2026-11-01"))


def _greedy(candidate_groups, ledger, *, max_shift_days=0, constraints=()):
    return capacity.allocate(candidate_groups, objective=Objective(mode="min_real_cost"),
                             cost_fn=CostFunction(), ledger=ledger,
                             constraints=constraints, max_shift_days=max_shift_days)


class FirstFitTest(unittest.TestCase):
    """顺延出发（2026-12-11 主人定）：可发运日只是**最早可发**，不是「必须当天发运」。"""

    def _city_ledger(self, limit=1):
        key = capacity.city_road_key("郑州")
        return capacity.CapacityLedger(
            capacities={key: capacity.ResourceCapacity(key=key, limit=limit)})

    def _road_cand(self, code="O1", *, available=D0, smil=None, qty=1.0):
        o = Order(order_code=code, available_time=available, src_city="郑州",
                  dest_wh="上海",
                  smil_leaving_time=smil or datetime(2026, 12, 20, 10, 0, tzinfo=CST),
                  quantity=qty)
        return cand(o, route("R1", [seg(mode="R", city="郑州")]))

    def test_shifted_property_moves_dispatch_and_arrival(self):
        c = self._road_cand()
        later = c.shifted(2)
        self.assertEqual(c.shifted_days, 0)
        self.assertEqual(later.shifted_days, 2)
        self.assertEqual(later.window.dispatch, c.window.dispatch + timedelta(days=2))
        self.assertEqual(later.arrival, c.arrival + timedelta(days=2))
        self.assertEqual(c.shifted(2).shifted(1).shifted_days, 3)   # 可叠加
        self.assertIs(c.shifted(0), c)                               # 0 天不动
        self.assertIs(c.shifted(-3), c)                              # 负值不动

    def test_first_fit_keeps_today_when_it_fits(self):
        ledger = self._city_ledger(limit=5)
        got = capacity.first_fit(self._road_cand(), ledger, max_shift_days=3)
        self.assertEqual(got.shifted_days, 0)

    def test_first_fit_shifts_to_next_day_when_today_full(self):
        ledger = self._city_ledger(limit=1)
        ledger.add("city-road:郑州", "2026-12-01", 1)
        got = capacity.first_fit(self._road_cand(), ledger, max_shift_days=3)
        self.assertIsNotNone(got)
        self.assertEqual(got.shifted_days, 1)
        self.assertEqual(got.window.dispatch.date().isoformat(), "2026-12-02")
        # 到达日同步推后（不许「发运挪了、到达没挪」）
        self.assertEqual(got.arrival.date().isoformat(), "2026-12-03")

    def test_first_fit_disabled_by_zero(self):
        ledger = self._city_ledger(limit=1)
        ledger.add("city-road:郑州", "2026-12-01", 1)
        self.assertIsNone(capacity.first_fit(self._road_cand(), ledger, max_shift_days=0))

    def test_first_fit_gives_up_when_scan_window_exhausted(self):
        ledger = self._city_ledger(limit=1)
        for day in ("2026-12-01", "2026-12-02"):
            ledger.add("city-road:郑州", day, 1)
        self.assertIsNone(capacity.first_fit(self._road_cand(), ledger, max_shift_days=1))
        self.assertIsNotNone(capacity.first_fit(self._road_cand(), ledger, max_shift_days=2))

    def test_deadline_miss_stops_scan_immediately(self):
        # 当天就已经赶不上截单 ⇒ 顺延只会更晚，必须立刻放弃（不浪费扫描）。
        c = self._road_cand(smil=datetime(2026, 12, 1, 10, 0, tzinfo=CST))
        ledger = self._city_ledger(limit=1)
        got = capacity.first_fit(c, ledger, constraints=[constraints_mod.HardDeadline()],
                                 max_shift_days=30)
        self.assertIsNone(got)

    def test_shift_rechecks_other_constraints(self):
        # 顺延不是「跳过约束」：次日禁运 ⇒ 继续往后挪到第三日。
        blocked = constraints_mod.RouteBlock(
            rcd="R1", block_from=datetime(2026, 12, 2, 0, 0, tzinfo=CST),
            block_to=datetime(2026, 12, 2, 23, 59, tzinfo=CST))
        ledger = self._city_ledger(limit=1)
        ledger.add("city-road:郑州", "2026-12-01", 1)
        got = capacity.first_fit(self._road_cand(), ledger, constraints=[blocked],
                                 max_shift_days=5)
        self.assertIsNotNone(got)
        self.assertEqual(got.window.dispatch.date().isoformat(), "2026-12-03")

    def test_no_cap_shifts_as_far_as_deadline(self):
        # 主人 2026-12-11 二次确认：**顺延不设上限，能满足截单都可以**。
        # 把前 10 天的城市公路额度全部占满 ⇒ 默认（`max_shift_days=None`）应当顺延到第 11 天，
        # 而不是停在某个「7 天上限」。
        ledger = self._city_ledger(limit=1)
        for day in range(1, 11):
            ledger.add("city-road:郑州", f"2026-12-{day:02d}", 1)
        got = capacity.first_fit(self._road_cand(), ledger)
        self.assertIsNotNone(got)
        self.assertEqual(got.shifted_days, 10)
        self.assertEqual(got.window.dispatch.date().isoformat(), "2026-12-11")

    def test_no_cap_still_stops_at_deadline(self):
        # 不设上限也**不等于无限顺延**：截单就是硬边界（smil 2026-12-05，到达已 12-06 ⇒ 放弃）。
        c = self._road_cand(smil=datetime(2026, 12, 5, 10, 0, tzinfo=CST))
        ledger = self._city_ledger(limit=1)
        for day in range(1, 6):
            ledger.add("city-road:郑州", f"2026-12-{day:02d}", 1)
        self.assertIsNone(capacity.first_fit(c, ledger, constraints=[constraints_mod.HardDeadline()]))

    def test_no_deadline_does_not_hang_on_zero_quota(self):
        # 没有截单 + 额度恒为 0（资源永远不会放开）⇒ 必须靠兜底上限收口，不能死循环。
        key = capacity.city_road_key("郑州")
        ledger = capacity.CapacityLedger(
            capacities={key: capacity.ResourceCapacity(key=key, limit=0)})
        o = Order(order_code="O1", available_time=D0, src_city="郑州", dest_wh="上海",
                  smil_leaving_time=None, quantity=1.0)
        c = cand(o, route("R1", [seg(mode="R", city="郑州")]))
        self.assertIsNone(capacity.first_fit(c, ledger))

    def test_allocate_records_shift_and_usage(self):
        ledger = self._city_ledger(limit=1)
        groups = [[self._road_cand("O1")], [self._road_cand("O2")]]
        decisions = _greedy(groups, ledger, max_shift_days=7)
        self.assertTrue(all(d.assigned for d in decisions))
        self.assertEqual(decisions[0].candidate.shifted_days, 0)
        self.assertEqual(decisions[1].candidate.shifted_days, 1)
        # 留痕：pool 可读、day 是 ISO 串（要跟决策一起 JSON 落库）
        usage = decisions[1].usage
        self.assertTrue(usage)
        city = [u for u in usage if u["pool"] == "OUT|CITY|郑州"][0]
        self.assertEqual(city["day"], "2026-12-02")
        self.assertEqual(city["qty"], 1.0)

    def test_allocate_falls_back_when_shift_cannot_help(self):
        ledger = self._city_ledger(limit=1)
        ledger.add("city-road:郑州", "2026-12-01", 1)
        groups = [[self._road_cand("O1")]]
        decisions = _greedy(groups, ledger, max_shift_days=0)
        self.assertFalse(decisions[0].assigned)
        self.assertEqual(decisions[0].reason_code, reasons.CAPACITY_INFEASIBLE)


class AllocateTest(unittest.TestCase):
    def test_second_order_over_explicit_limit_blocked(self):
        # 显式登记了额度（点线表行）才拦：两单各 300、额度 400 → 第二单装不下。
        groups = [[cand(order("O1", qty=300), route("R1", [seg(mode="R", city="郑州")]))],
                  [cand(order("O2", qty=300), route("R1", [seg(mode="R", city="郑州")]))]]
        caps = {"city-road:郑州": capacity.ResourceCapacity(
            key="city-road:郑州", limit=400)}
        ledger = capacity.CapacityLedger(capacities=caps)
        decisions = _greedy(groups, ledger)
        self.assertTrue(decisions[0].assigned)
        self.assertIsNone(decisions[1].candidate)
        self.assertEqual(decisions[1].reason_code, reasons.CAPACITY_INFEASIBLE)
        self.assertTrue(decisions[1].violations)

    def test_second_order_passes_when_unconfigured(self):
        # 没配点线表 = 无限：同样的两单都放行（2026-12-16 主人定口径）。
        groups = [[cand(order("O1", qty=300), route("R1", [seg(mode="R", city="郑州")]))],
                  [cand(order("O2", qty=300), route("R1", [seg(mode="R", city="郑州")]))]]
        ledger = capacity.CapacityLedger()
        decisions = _greedy(groups, ledger)
        self.assertTrue(decisions[0].assigned)
        self.assertTrue(decisions[1].assigned)

    def test_picks_alternative_when_primary_over_capacity(self):
        caps = {capacity.line_key("R1", "TPL1"): capacity.ResourceCapacity(
            key=capacity.line_key("R1", "TPL1"), limit=1)}
        ledger = capacity.CapacityLedger(capacities=caps)
        o = order("O1", qty=2)
        primary = cand(o, route("R1", [seg("TPL1", mode="W", cost=100)]))       # 线路超容
        alt = cand(o, route("R2", [seg(mode="R", cost=200, city="郑州")]))      # 无限，可走
        decisions = _greedy([[primary, alt]], ledger)
        self.assertTrue(decisions[0].assigned)
        self.assertEqual(decisions[0].candidate.route.rcd, "R2")

    def test_all_blocked_records_reason(self):
        caps = {capacity.line_key("R1", "TPL1"): capacity.ResourceCapacity(
            key=capacity.line_key("R1", "TPL1"), limit=0)}
        ledger = capacity.CapacityLedger(capacities=caps)
        decisions = _greedy([[cand(order("O1", qty=1), route("R1", [seg("TPL1")]))]], ledger)
        self.assertFalse(decisions[0].assigned)
        self.assertEqual(decisions[0].reason_code, reasons.CAPACITY_INFEASIBLE)

    def test_different_days_do_not_collide(self):
        caps = {"city-road:郑州": capacity.ResourceCapacity(key="city-road:郑州", limit=1)}
        ledger = capacity.CapacityLedger(capacities=caps)
        day1 = datetime(2026, 12, 1, 9, 0, tzinfo=CST)
        day2 = datetime(2026, 12, 2, 9, 0, tzinfo=CST)
        groups = [[cand(order("O1", available=day1), route("R1", [seg(mode="R", city="郑州")]))],
                  [cand(order("O2", available=day2), route("R1", [seg(mode="R", city="郑州")]))]]
        decisions = _greedy(groups, ledger)
        self.assertTrue(all(d.assigned for d in decisions))

    def test_capacity_violations_lists_all_hits(self):
        caps = {
            capacity.line_key("R1", "TPL1"): capacity.ResourceCapacity(
                key=capacity.line_key("R1", "TPL1"), limit=0),
            capacity.point_key("圃田"): capacity.ResourceCapacity(key=capacity.point_key("圃田"), limit=0),
        }
        ledger = capacity.CapacityLedger(capacities=caps)
        hits = capacity.capacity_violations(cand(order("O1"), route("R1", [seg("TPL1")])), ledger)
        self.assertEqual(len(hits), 2)
        self.assertTrue(all(h.code == reasons.CAPACITY_INFEASIBLE for h in hits))


if __name__ == "__main__":
    unittest.main()
