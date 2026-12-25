# -*- coding: utf-8 -*-
"""v1.5 单测：单目标惩罚权重 / 集港停车费 / 全日期候选按需展开 / 可运输与不可运输输出 /
无线路 OD 聚合 / 线路资源占用率 / 铁路车皮计价（结算层）与验算复算。"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import unittest

from omniroute_algo.entities import Order, Route, Segment
from omniroute_algo.reasons import NO_ROUTE
from omniroute_algo.scheduler import (
    ScheduleItem, SchedulePolicy, _holding_days, _iter_all_cands, _iter_rest, _offsets,
    _prepare, _n_max, solve_schedule,
)
from omniroute_algo.timewindow import resolve_window


def _solve(order_routes, policy=None, limits=None, **kw):
    """测试专用：固定逐单口径（chunk_size=1），避免聚合近似影响机制断言。"""
    return solve_schedule(order_routes, policy, limits, chunk_size=1, **kw)

CST = timezone(timedelta(hours=8))
D = Decimal


def order(code, *, avail=datetime(2026, 12, 1, 9, 0, tzinfo=CST),
          smil=datetime(2026, 12, 20, 10, 0, tzinfo=CST), city="郑州", dcity="上海",
          src_wh=None, dest_wh=None, entry=None, qty=1.0):
    return Order(order_code=code, available_time=avail, real_mode="R", src_city=city,
                 dest_city=dcity, src_wh=src_wh if src_wh is not None else city + "仓",
                 dest_wh=dest_wh if dest_wh is not None else dcity + "港",
                 smil_leaving_time=smil, requestentrytime=entry, quantity=qty)


def route(rcd, mode="R", otd=2.0, cost=100, line=None, src="郑州仓", dst="上海港",
          city="郑州", dcity="上海", segs=None):
    if segs is not None:
        return Route(rcd=rcd, trans_mode=mode, src_city=city, dest=dst, segments=tuple(segs))
    return Route(rcd=rcd, trans_mode=mode, src_city=city, dest=dst, segments=(
        Segment(seq=1, line_code=line if line is not None else "TPL-" + rcd, src_name=src,
                src_city=city, dest_name=dst, dest_city=dcity, trans_mode=mode,
                otd_days=otd, cost=D(str(cost))),
    ))


def single(**kw):
    """单起点、不改进的确定性口径（专测机制本身）。"""
    base = dict(priority_mode="input", priority_trials=(), improve_passes=0,
                aggregate_chunk_size=1)
    base.update(kw)
    return SchedulePolicy(**base)


class PolicyAndWeightsTest(unittest.TestCase):
    def test_v15_defaults(self):
        p = SchedulePolicy()
        self.assertEqual(p.late_order_penalty, D("100000000"))
        self.assertEqual(p.late_hour_penalty, D("10"))      # 温和小时罚，压制迟到时长
        self.assertEqual(p.capacity_overflow_penalty, D("5000"))
        self.assertEqual(p.storage_overflow_penalty, D("3000"))
        self.assertEqual(p.holding_per_day, D("0.1"))
        self.assertEqual(p.holding_mode, "entry")
        self.assertEqual(p.date_window, "full")
        self.assertEqual(p.congestion_surcharge, D("50"))

    def test_hierarchy_capacity_overflow_beats_late(self):
        """默认权重：超运力(5000/台·日) << 迟到(1e8/单) → 宁肯超运力也不迟到。"""
        # R_cap: otd=19 天，最早发运日到达 12-20 09:00，离港 12-20 10:00 → 只有 1 个按时发运日
        r_cap = route("R_CAP", "R", otd=19.0, cost=100, line="TPL-CAP")
        r_late = route("R_LATE", "R", otd=20.0, cost=100, line="TPL-LATE")
        pairs = [(order("O1"), [r_cap, r_late]), (order("O2"), [r_cap, r_late])]
        limits = {"line:R_CAP:TPL-CAP": 1}
        res = _solve(pairs, single(), limits)
        by = {it.order_code: it for it in res.items}
        self.assertEqual(by["O1"].status, "ON_TIME")
        self.assertEqual(by["O2"].status, "ON_TIME")        # 不迟到 → 选超运力
        self.assertEqual(by["O1"].route.rcd, "R_CAP")
        self.assertEqual(by["O2"].route.rcd, "R_CAP")
        # 超量按占用分摊：2 单各 0.5 台·日，逐单相加 = 真实超量 1 台·日 = 5000 元
        self.assertAlmostEqual(by["O1"].overflow_capacity, 0.5, places=6)
        self.assertAlmostEqual(by["O2"].overflow_capacity, 0.5, places=6)
        self.assertEqual(by["O1"].overflow_penalty, D("2500"))
        self.assertEqual(by["O2"].overflow_penalty, D("2500"))
        self.assertEqual(D(res.stats["overflow_penalty_total"]), D("5000"))
        self.assertEqual(res.stats["on_time"], 2)

    def test_weight_is_tunable_late_cheaper_than_overflow(self):
        """把迟到罚调到 1000 < 超运力分摊 2500 → 算法改为选迟到（权重可调即优先级可调）。"""
        r_cap = route("R_CAP", "R", otd=19.0, cost=100, line="TPL-CAP")
        r_late = route("R_LATE", "R", otd=20.0, cost=100, line="TPL-LATE")
        pairs = [(order("O1"), [r_cap, r_late]), (order("O2"), [r_cap, r_late])]
        limits = {"line:R_CAP:TPL-CAP": 1}
        res = _solve(pairs, single(late_order_penalty=D("1000")), limits)
        by = {it.order_code: it for it in res.items}
        self.assertEqual(by["O1"].route.rcd, "R_CAP")
        late = [it for it in res.items if it.route.rcd == "R_LATE"]
        self.assertEqual(len(late), 1)
        self.assertEqual(late[0].status, "LATE")
        self.assertEqual(late[0].late_penalty, D("1000") + D(str(round(late[0].late_hours, 4))) * D("10"))
        clean = [it for it in res.items if it.route.rcd == "R_CAP"][0]
        self.assertEqual(clean.overflow_capacity, 0.0)
        self.assertEqual(clean.overflow_penalty, D("0"))
        self.assertEqual(D(res.stats["overflow_penalty_total"]), D("0"))

    def test_late_penalty_has_mild_hour_component_by_default(self):
        """默认恢复温和小时罚（10 元/小时），远小于 1e8 单罚，避免迟到时长失控。"""
        r_late = route("R_L", "R", otd=5.0, cost=100, line="TPL-L")
        o = order("OL", smil=datetime(2026, 12, 5, 10, 0, tzinfo=CST))
        res = _solve([(o, [r_late])], single(), {"line:R_L:TPL-L": 10})
        it = res.items[0]
        self.assertEqual(it.status, "LATE")
        self.assertGreater(it.late_hours, 20.0)
        self.assertEqual(it.late_penalty,
                         D("100000000") + D(str(round(it.late_hours, 4))) * D("10"))
        self.assertEqual(res.stats["weights"]["late_hour_penalty"], "10")
        # 显式调高/关闭小时罚均生效
        res0 = _solve([(o, [r_late])], single(late_hour_penalty=D("0")),
                              {"line:R_L:TPL-L": 10})
        self.assertEqual(res0.items[0].late_penalty, D("100000000"))

    def test_weights_snapshot_in_stats(self):
        res = _solve([(order("O1"), [route("R1", line="TPL-R1")])], single(),
                             {"line:R1:TPL-R1": 10})
        w = res.stats["weights"]
        self.assertEqual(res.stats["solver"], "v1.5")
        self.assertEqual(w["late_order_penalty"], "100000000")
        self.assertEqual(w["late_hour_penalty"], "10")
        self.assertEqual(w["capacity_overflow_penalty"], "5000")
        self.assertEqual(w["storage_overflow_penalty"], "3000")
        self.assertEqual(w["holding_per_day"], "0.1")
        self.assertEqual(w["holding_mode"], "entry")
        self.assertEqual(w["date_window"], "full")


class HoldingEntryModeTest(unittest.TestCase):
    def test_holding_days_helper_entry_vs_sailing(self):
        arrival = datetime(2026, 12, 16, 9, 0, tzinfo=CST)
        deadline = datetime(2026, 12, 20, 10, 0, tzinfo=CST)
        entry = datetime(2026, 12, 18, 0, 0, tzinfo=CST)
        o = order("OH", entry=entry)
        self.assertEqual(_holding_days(o, arrival, deadline, SchedulePolicy()), 2)     # 只算到集港开始
        self.assertEqual(_holding_days(o, arrival, deadline,
                                       SchedulePolicy(holding_mode="sailing")), 4)  # 旧口径到离港
        # 到港晚于集港时刻 → 不收
        self.assertEqual(_holding_days(o, datetime(2026, 12, 18, 12, 0, tzinfo=CST),
                                       deadline, SchedulePolicy()), 0)
        # 订单没有 requestentrytime → 退回离港口径
        self.assertEqual(_holding_days(order("ON"), arrival, deadline, SchedulePolicy()), 4)

    def test_forced_early_arrival_charges_holding_not_overflow(self):
        """运力紧（线路 1 台/日）逼着 8 单往前排：停车 0.1 元/天 vs 超运力 5000 → 选往前推；
        停车天数只算到 requestentrytime（集港开始），比旧「到离港」口径小。"""
        avail = datetime(2026, 12, 1, 9, 0, tzinfo=CST)
        smil = datetime(2026, 12, 20, 10, 0, tzinfo=CST)
        entry = datetime(2026, 12, 18, 0, 0, tzinfo=CST)
        pairs = [(order(f"O{i}", avail=avail, smil=smil, entry=entry), [route("R1", otd=2.0)])
                 for i in range(8)]
        limits = {"line:R1:TPL-R1": 1}
        res = _solve(pairs, single(), limits)
        entry_res = _solve(pairs, single(holding_mode="entry"), limits)
        sailing_res = _solve(pairs, single(holding_mode="sailing"), limits)
        for it in res.items:
            self.assertEqual(it.status, "ON_TIME")
            self.assertEqual(it.overflow_capacity, 0.0)       # 没有为了省停车费去超运力
            self.assertEqual(it.overflow_penalty, D("0"))
            exp = ((entry.date() - it.arrival.date()).days if it.arrival < entry else 0)
            self.assertEqual(it.holding_days, exp)
            self.assertEqual(it.holding_cost, D("0.1") * D(exp))
        self.assertEqual(res.stats["holding_days_total"], entry_res.stats["holding_days_total"])
        self.assertGreater(res.stats["holding_days_total"], 0)
        self.assertLess(res.stats["holding_days_total"], sailing_res.stats["holding_days_total"])
        self.assertEqual(D(res.stats["holding_cost_total"]),
                         D("0.1") * D(res.stats["holding_days_total"]))
        # 发运日从 JIT 往前往下铺满 8 天（8 单各占 1 天）
        days = sorted(it.dispatch.date().isoformat() for it in res.items)
        self.assertEqual(len(set(days)), 8)


class FullDateWindowTest(unittest.TestCase):
    def test_offsets_full_is_range_and_sample_is_sparse(self):
        self.assertEqual(list(_offsets(47, SchedulePolicy(date_window="full"))),
                         list(range(0, 48)))
        samp = list(_offsets(47, SchedulePolicy(date_window="sample")))
        self.assertLess(len(samp), 48)
        self.assertIn(47, samp)
        self.assertIn(0, samp)
        self.assertEqual(list(_offsets(-1, SchedulePolicy())), [0])

    def test_iter_rest_descends_from_jit_and_compact(self):
        o = order("O1", avail=datetime(2026, 11, 1, 9, 0, tzinfo=CST))
        r = route("R1", otd=2.0)
        win = resolve_window(o, hard=False, mode="sailing_time", cutoff_hour=16, shift_hours=12)
        pol = SchedulePolicy(date_window="full")
        info = _prepare(o, [r], win, pol)
        self.assertEqual(info["cands"], [])                      # 不物化 (路线×日期)
        self.assertEqual(len(info["cand_groups"]), 1)
        _r, _prim, nm, primary_off = info["cand_groups"][0]
        self.assertEqual(primary_off, nm)
        self.assertGreater(nm, 30)
        rest = list(_iter_rest(info, r, nm, primary_off, pol))
        self.assertEqual([x[2] for x in rest], list(range(nm - 1, -1, -1)))
        for _rt, disp, off, nm2 in rest:
            self.assertEqual(disp, win.dispatch + timedelta(days=off))
            self.assertEqual(nm2, nm)
        allc = list(_iter_all_cands(info, pol))
        self.assertEqual(len(allc), nm + 1)
        self.assertEqual(allc[0][2], nm)                         # 主方案 = JIT 日
        self.assertEqual(len({x[2] for x in allc}), nm + 1)      # 无重复

        pol_s = SchedulePolicy(date_window="sample")
        rest_s = list(_iter_rest(info, r, nm, primary_off, pol_s))
        self.assertLess(len(rest_s), len(rest))
        self.assertNotIn(primary_off, [x[2] for x in rest_s])
        self.assertTrue(set(x[2] for x in rest_s) <= set(range(0, nm + 1)))

    def test_full_window_finds_clean_days_that_sample_misses(self):
        """日期很多但船期前稀疏采样天数不够：sample 溢出，full 全区间找到干净日。"""
        avail = datetime(2026, 11, 1, 9, 0, tzinfo=CST)
        smil = datetime(2026, 12, 20, 10, 0, tzinfo=CST)
        r = route("R1", otd=2.0, cost=100)
        o0 = order("O0", avail=avail, smil=smil)
        win = resolve_window(o0, hard=False, mode="sailing_time", cutoff_hour=16, shift_hours=12)
        nm = _n_max(win.dispatch, 2.0, win.deadline)
        n_samp = len(_offsets(nm, SchedulePolicy(date_window="sample")))
        n_orders = n_samp + 2
        pairs = [(order(f"O{i:02d}", avail=avail, smil=smil), [r]) for i in range(n_orders)]
        limits = {"line:R1:TPL-R1": 1}
        full = _solve(pairs, single(date_window="full"), limits)
        samp = _solve(pairs, single(date_window="sample"), limits)
        self.assertEqual(full.stats["with_overflow_capacity"], 0)
        self.assertEqual(full.stats["on_time"], n_orders)
        self.assertEqual(len({it.dispatch.date() for it in full.items}), n_orders)
        self.assertGreater(samp.stats["with_overflow_capacity"], 0)
        self.assertLess(D(full.stats["total_cost"]), D(samp.stats["total_cost"]))


class OutputClassAndShortageTest(unittest.TestCase):
    def test_categories_reasons_no_route_od_and_usage(self):
        avail = datetime(2026, 12, 1, 9, 0, tzinfo=CST)
        smil = datetime(2026, 12, 14, 10, 0, tzinfo=CST)
        pairs = [
            (order("OK", avail=avail, smil=smil), [route("R_OK", otd=2.0, line="TPL-OK")]),
            (order("LATE", avail=avail, smil=smil), [route("R_LATE", otd=30.0, line="TPL-L")]),
            (order("NR1", avail=avail, smil=smil, dcity="青岛", dest_wh="青岛港"), []),
            (order("NR2", avail=avail, smil=smil, dcity="青岛", dest_wh="青岛港"), []),
            (order("NR3", avail=avail, smil=smil, dcity="宁波", dest_wh="宁波港"), []),
        ]
        limits = {"line:R_OK:TPL-OK": 100, "line:R_LATE:TPL-L": 100}
        res = _solve(pairs, single(), limits)
        by = {it.order_code: it for it in res.items}
        # 可运输
        ok = by["OK"]
        self.assertEqual(ok.category, "TRANSPORTABLE")
        self.assertEqual(ok.class_reasons, ())
        self.assertEqual(ok.status, "ON_TIME")
        self.assertGreater(ok.util_max, 0.0)                     # 线路占用率 1/100
        self.assertAlmostEqual(ok.util_max, 0.01, places=4)
        self.assertTrue(any(u["pool"] == "line:R_OK:TPL-OK" and u["limit"] == 100
                            for u in ok.usage))
        # 不可运输（时效不足）
        late = by["LATE"]
        self.assertEqual(late.category, "NON_TRANSPORTABLE")
        self.assertEqual(late.class_reasons, ("LATE",))
        self.assertEqual(late.status, "LATE")
        self.assertIn("LATE_DEADLINE", late.reasons)
        # 无线路
        for c in ("NR1", "NR2", "NR3"):
            it = by[c]
            self.assertEqual(it.status, "UNASSIGNED")
            self.assertEqual(it.category, "UNASSIGNED")
            self.assertEqual(it.class_reasons, ("NO_ROUTE",))
            self.assertIn(NO_ROUTE, it.reasons)
            self.assertEqual(it.src_wh, "郑州仓")
        # 统计
        st = res.stats
        self.assertEqual(st["orders"], 5)
        self.assertEqual(st["transportable"], 1)
        self.assertEqual(st["non_transportable"], 1)
        self.assertEqual(st["unassigned"], 3)
        self.assertEqual(st["transportable"] + st["non_transportable"] + st["unassigned"], 5)
        self.assertEqual(st["class_reasons"], {"NO_ROUTE": 3, "LATE": 1})
        # 无线路清单按（订单源仓, 目的仓）聚合，列单数与城市
        self.assertEqual(st["no_route_orders"], 3)
        self.assertEqual(st["no_route_od_count"], 2)
        od = st["no_route_od"]
        self.assertEqual(od[0], {"src_wh": "郑州仓", "dest_wh": "青岛港", "src_city": "郑州",
                                 "dest_city": "青岛", "orders": 2,
                                 "order_codes": ["NR1", "NR2"]})
        self.assertEqual(od[1], {"src_wh": "郑州仓", "dest_wh": "宁波港", "src_city": "郑州",
                                 "dest_city": "宁波", "orders": 1,
                                 "order_codes": ["NR3"]})
        # 公路保底核查：有订单但没有任何公路(R)线路的 OD（青岛、宁波两条）
        rf = st["road_fallback"]
        self.assertEqual(rf["od_total"], 3)        # 郑州→上海港（有公路）+ 青岛 + 宁波
        self.assertEqual(rf["od_with_road"], 1)
        self.assertEqual(rf["od_no_road"], 2)
        self.assertEqual(rf["od_no_road_no_route"], 2)
        self.assertEqual(rf["od_no_road_rail_only"], 0)
        self.assertEqual(rf["orders_missing_road"], 3)
        self.assertEqual(rf["no_route_orders"], 3)
        self.assertEqual({x["kind"] for x in rf["od"]}, {"NO_ROUTE"})
        self.assertEqual(sorted(c for x in rf["od"] for c in x["order_codes"]),
                         ["NR1", "NR2", "NR3"])
        # 占用率汇总
        pu = st["pool_usage"]
        self.assertGreater(pu["pool_days"], 0)
        self.assertEqual(pu["over_pool_days"], 0)
        self.assertTrue(all(0.0 < p["ratio"] <= 1.0 for p in pu["peak"]))

    def test_road_fallback_splits_rail_only_and_no_route(self):
        avail = datetime(2026, 12, 1, 9, 0, tzinfo=CST)
        smil = datetime(2026, 12, 14, 10, 0, tzinfo=CST)
        rail = route("W_ONLY", mode="W", otd=2.0, cost=50, line="TPL-WONLY",
                     src="郑州仓", dst="宁波港", city="郑州", dcity="宁波")
        pairs = [
            (order("R1", avail=avail, smil=smil), [route("R_OK", otd=2.0, line="TPL-OK")]),
            (order("W1", avail=avail, smil=smil, dcity="宁波", dest_wh="宁波港"), [rail]),
            (order("W2", avail=avail, smil=smil, dcity="宁波", dest_wh="宁波港"), [rail]),
            (order("N1", avail=avail, smil=smil, dcity="青岛", dest_wh="青岛港"), []),
        ]
        limits = {"line:R_OK:TPL-OK": 100, "line:W_ONLY:TPL-WONLY": 100}
        res = _solve(pairs, single(), limits)
        rf = res.stats["road_fallback"]
        self.assertEqual(rf["od_total"], 3)
        self.assertEqual(rf["od_with_road"], 1)
        self.assertEqual(rf["od_no_road"], 2)
        self.assertEqual(rf["od_no_road_rail_only"], 1)
        self.assertEqual(rf["od_no_road_no_route"], 1)
        self.assertEqual(rf["orders_missing_road"], 3)
        self.assertEqual(rf["rail_only_orders"], 2)
        self.assertEqual(rf["no_route_orders"], 1)
        kinds = {x["dest_wh"]: x for x in rf["od"]}
        only_rail = kinds["宁波港"]
        self.assertEqual(only_rail["kind"], "RAIL_ONLY")
        self.assertEqual(only_rail["orders"], 2)
        self.assertEqual(only_rail["rail_only_orders"], 2)
        self.assertEqual(only_rail["order_codes"], ["W1", "W2"])
        nr = kinds["青岛港"]
        self.assertEqual(nr["kind"], "NO_ROUTE")
        self.assertEqual(nr["order_codes"], ["N1"])
        # 无铁路无公路的单 == NO_ROUTE 未分理单，两条口径一致
        self.assertEqual(rf["no_route_orders"], res.stats["no_route_orders"])
        # 仅有铁路的 OD 订单位仍在求解器里正常排进（W 线路）
        by = {it.order_code: it for it in res.items}
        self.assertEqual(by["W1"].category, "TRANSPORTABLE")

    def test_capacity_overflow_shortage_breakdown(self):
        """两单抢 1 台/日线路：不可运输=超运力；缺口明细逐日列出缺在哪天/池/缺多少，
        各单分摊之和 = 池日真实超量。"""
        r_cap = route("R_CAP", "R", otd=19.0, cost=100, line="TPL-CAP")
        r_late = route("R_LATE", "R", otd=20.0, cost=100, line="TPL-LATE")
        pairs = [(order("O1"), [r_cap, r_late]), (order("O2"), [r_cap, r_late])]
        limits = {"line:R_CAP:TPL-CAP": 1}
        res = _solve(pairs, single(), limits)
        ov = [it for it in res.items if it.overflow_capacity > 1e-9]
        self.assertEqual(len(ov), 2)
        group: dict[tuple, list] = {}
        for it in ov:
            self.assertEqual(it.category, "NON_TRANSPORTABLE")
            self.assertIn("CAP_OVER", it.class_reasons)
            self.assertIn("CAPACITY_OVERFLOW", it.reasons)
            for pool, day, excess, share, kind in it.shortages:
                self.assertEqual(kind, "cap")
                self.assertEqual(getattr(pool, "key", pool), "line:R_CAP:TPL-CAP")
                group.setdefault((getattr(pool, "key", pool), day), []).append((excess, share))
        self.assertTrue(group)
        for (pool, _day), rows in group.items():
            self.assertEqual(pool, "line:R_CAP:TPL-CAP")
            excess = rows[0][0]
            self.assertAlmostEqual(excess, 1.0, places=6)        # 池日真实超量 1 台
            self.assertAlmostEqual(sum(s for _e, s in rows), excess, places=6)
            self.assertAlmostEqual(sum(s for _e, s in rows), 1.0, places=6)
        self.assertAlmostEqual(sum(it.overflow_capacity for it in ov), 1.0, places=6)
        self.assertEqual(res.stats["with_overflow_capacity"], 2)
        self.assertEqual(res.stats["class_reasons"].get("CAP_OVER"), 2)
        self.assertEqual(res.stats["pool_usage"]["over_pool_days"], 1)

    def test_storage_overflow_shortage_and_weight(self):
        """库容 1 台/日 × 5 单：超库容分摊逐日可对账，超库罚 = 超量×3000（与超运力 5000 区分）。"""
        avail = datetime(2026, 12, 1, 9, 0, tzinfo=CST)
        smil = datetime(2026, 12, 14, 10, 0, tzinfo=CST)
        r = route("R1", otd=2.0, cost=100)
        # 起点仓/目的仓各只配 1 台·日；5 单抢库容（发运日可平移但库容日总量守恒）→ 必有超库容
        pairs = [(order(f"O{i}", avail=avail, smil=smil), [r]) for i in range(5)]
        limits = {"line:R1:TPL-R1": 100, "storage:郑州仓": 1, "storage:上海港": 1}
        res = _solve(pairs, single(storage_lookback_days=1), limits, verify=True)
        st = res.stats
        n = 5
        self.assertGreater(st["with_overflow_storage"], 0)
        self.assertEqual(st["with_overflow_capacity"], 0)
        self.assertGreater(st["over_storage_units_total"], 0.0)
        self.assertEqual(st["class_reasons"].get("STO_OVER"), st["with_overflow_storage"])
        for it in res.items:
            self.assertEqual(it.category, "NON_TRANSPORTABLE")
            self.assertIn("STO_OVER", it.class_reasons)
            self.assertIn("STORAGE_OVERFLOW", it.reasons)
            self.assertEqual(it.overflow_capacity, 0.0)
            self.assertTrue(it.shortages)
            for pool, _day, _e, _s, kind in it.shortages:
                self.assertEqual(kind, "storage")
                self.assertTrue(getattr(pool, "key", str(pool)).startswith("storage:"))
        # 逐日对账：同池同日的分摊之和 = 真实超量
        group: dict[tuple, list] = {}
        for it in res.items:
            for pool, day, excess, share, _kind in it.shortages:
                group.setdefault((getattr(pool, "key", str(pool)), day), []).append((excess, share))
        for rows in group.values():
            self.assertAlmostEqual(sum(s for _e, s in rows), rows[0][0], places=3)
        # 罚金 = 超运力×5000 + 超库容×3000（权重口径）
        exp = D(str(round(st["over_cap_units_total"], 4))) * D("5000") \
            + D(str(round(st["over_storage_units_total"], 4))) * D("3000")
        got = D(st["overflow_penalty_total"])
        self.assertLess(abs(got - exp), D("1"))
        self.assertTrue(res.verify_ok, "超库容方案验算应 0 错")


if __name__ == "__main__":
    unittest.main()
