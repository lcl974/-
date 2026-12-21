"""候选资格判定（`solverbox.eligibility`）—— 「所有约束的规则要有一个底线」的求解侧那半。

主人的原话（2026-12-15）：

> 所有约束的规则需要加一个底线，就是必须要有一条符合 H1-10 监督下计算出来的 RCD，
> 因为我们是订单分理，没有分配的订单需要在未安排理由的明细里提供更加清晰的理由，
> 由于算法的哪一个环节，输入订单的什么原因导致了分理不出订单。

这份用例钉三件事：

1. **H4 / H5 / H2 / H3 / H7 真的能拦住候选** —— 此前三档只有 `if arr <= deadline`，
   方式未勾选、超单台上限、禁运、指定路由在求解侧**恒真**（没有参数通道），
   排出来的方案事后按 `omniroute.audit` 复算会全红（H4/H5 一算就是几千处）。
2. **拦住之后要能说清原因** —— 每个阻断项必须带 rule / stage / field / value / threshold，
   并且 `explain()` 能压成一条主因 + 一句人话 + 一条处置建议。
3. **三档同结论** —— 同一个 RCD 在快速 / 标准一 / 标准二下「能不能用」必须一致，
   否则用户换个档位排出来的单不一样，且无法解释。

⚠ 与 `omniroute.audit` 的口径对照（双向）在 `tests/test_constraint_audit.py` 那一侧做，
这里只钉求解侧自己的判定边界与拒因措辞。
"""
import os
import sys
import unittest
from datetime import datetime, timedelta

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from solverbox.eligibility import (                                          # noqa: E402
    QualifyContext, check_candidate, check_dispatch, explain,
)
from solverbox.solvers import (                                              # noqa: E402
    deadline_of, solve_a1_greedy, solve_a3_milp, solve_a5_cpsat,
)
from solverbox.types import Dataset, Order, RoutePlan, TplSegment            # noqa: E402

D0 = datetime(2026, 11, 8, 9, 0)
SMIL = datetime(2026, 11, 20, 8, 0)          # 截单 = 11-20 23:59:59
SRC, DEST = "郑州名威二库", "连云港东方港务分公司"
CITY, DEST_CITY = "郑州市", "连云港市"


def seg(tpl, src, dst, mode, otd, cost, src_city=CITY, dst_city=DEST_CITY):
    return TplSegment(tpl=tpl, src_wh=src, src_city=src_city, dest_wh=dst,
                      dest_city=dst_city, trans_mode=mode, otd_days=otd, cost=cost,
                      kilo=100.0, src_row=1)


def order(code="O1", *, src_wh=SRC, available=D0, smil=SMIL):
    return Order(order_code=code, available_time=available, src_province="河南",
                 src_city=CITY, src_wh=src_wh, dest_province="江苏",
                 dest_city=DEST_CITY, dest_wh=DEST, real_mode="R", vesselvoyage="V1",
                 smil_leaving_time=smil, departure_base=CITY, arrival_base=DEST_CITY,
                 cost=0.0, src_out_time=None, dest_in_time=None)


def road(rcd="RCD_R", *, cost=1000.0, otd=2.0, src=SRC):
    return RoutePlan(rcd=rcd, rc="RC", src_city=CITY, dest=DEST, trans_mode="R",
                     declared_split="整",
                     segments=[seg(f"{rcd}_A", src, DEST, "R", otd, cost)])


def rail(rcd="RCD_W", *, cost=800.0, otd=4.0, src=SRC):
    """公铁联运：首段公路到站台，主干铁路。路由口径 trans_mode = W。"""
    return RoutePlan(rcd=rcd, rc="RC", src_city=CITY, dest=DEST, trans_mode="W",
                     declared_split="2",
                     segments=[seg(f"{rcd}_A", src, "郑州圃田站", "R", 1.0, 300.0),
                               seg(f"{rcd}_B", "郑州圃田站", DEST, "W", 3.0, cost - 300.0,
                                   src_city=CITY)])


def dataset(orders, routes):
    ds = Dataset(data_version="t", file_name="t", orders=orders, routes=routes,
                 quarantined=set(), issues=[], station_capacity=[], node_capacity=[])
    ds.capacity_defaults = {}
    return ds


def dispatch_of(o):
    return o.earliest_dispatch


class CandidateBlockTest(unittest.TestCase):
    """H1/H2/H3/H4/H5/H7 逐条：能不能拦、拦下来说的是什么。"""

    def ctx(self, **kw):
        return QualifyContext(**kw)

    def test_clean_candidate_passes(self):
        o, rp = order(), road()
        self.assertEqual(check_candidate(o, rp, self.ctx(), dispatch_of(o),
                                         deadline_of(o)), [])

    def test_h4_mode_not_allowed_is_blocked_with_field_and_value(self):
        o, rp = order(), rail()
        blocked = check_candidate(o, rp, self.ctx(allowed_modes=("R",)), dispatch_of(o),
                                  deadline_of(o))
        self.assertTrue(blocked)
        main = blocked[0]
        self.assertEqual(main["rule"], "H4")
        self.assertEqual(main["stage"], "候选期过滤")
        self.assertEqual(main["field"], "allowed_modes")
        self.assertEqual(main["value"], "W", "要说清是哪条线的方式")
        self.assertIn("公路", main["threshold"], "要说清本次勾了什么")
        self.assertEqual(main["reason"], "MODE_EXCLUDED")

    def test_h5_over_cost_is_blocked(self):
        o, rp = order(), road(cost=2500.0)
        blocked = check_candidate(o, rp, self.ctx(max_cost_per_order=2000),
                                  dispatch_of(o), deadline_of(o))
        self.assertEqual([b["rule"] for b in blocked], ["H5"])
        self.assertEqual(blocked[0]["field"], "max_cost_per_order")
        self.assertIn("2500", blocked[0]["value"].replace(",", ""))
        self.assertEqual(blocked[0]["reason"], "OVER_COST")

    def test_h3_deadline_reports_the_gap_in_hours(self):
        # 就绪 11-08 09:00 → 最早发运 11-09 00:00；OTD 20 天 → 11-29 到达，差 9 天
        o, rp = order(), road(otd=20.0)
        blocked = check_candidate(o, rp, self.ctx(), dispatch_of(o), deadline_of(o))
        self.assertEqual([b["rule"] for b in blocked], ["H3"])
        self.assertEqual(blocked[0]["field"], "smil_leaving_time")
        self.assertIn("小时", blocked[0]["detail"])
        self.assertEqual(blocked[0]["reason"], "DEADLINE_INFEASIBLE")

    def test_h2_route_block_blocks_transport_window(self):
        o, rp = order(), road(otd=4.0)
        ctx = self.ctx(blocks=({"scope": "ROUTE", "rcd": rp.rcd,
                                "from": "2026-11-10T00:00:00",
                                "to": "2026-11-30T00:00:00"},))
        blocked = check_candidate(o, rp, ctx, dispatch_of(o), deadline_of(o))
        self.assertEqual([b["rule"] for b in blocked], ["H2"])
        self.assertEqual(blocked[0]["reason"], "LINE_BLOCKED")

    def test_h2_block_of_another_rcd_does_not_apply(self):
        o, rp = order(), road()
        ctx = self.ctx(blocks=({"scope": "ROUTE", "rcd": "RCD_OTHER",
                                "from": "2026-11-10T00:00:00", "to": None},))
        self.assertEqual(check_candidate(o, rp, ctx, dispatch_of(o), deadline_of(o)), [])

    def test_h7_pin_excludes_other_rcds(self):
        o = order()
        kept, other = road("RCD_A"), road("RCD_B")
        ctx = self.ctx(pins={o.order_code: {"pin_mode": "PIN", "rcd": "RCD_A"}})
        self.assertEqual(check_candidate(o, kept, ctx, dispatch_of(o), deadline_of(o)), [])
        blocked = check_candidate(o, other, ctx, dispatch_of(o), deadline_of(o))
        self.assertEqual([b["rule"] for b in blocked], ["H7"])
        self.assertEqual(blocked[0]["reason"], "PINNED_ROUTE_EXCLUDED")

    def test_h7_prefer_does_not_exclude(self):
        o = order()
        ctx = self.ctx(pins={o.order_code: {"pin_mode": "PREFER", "rcd": "RCD_A"}})
        self.assertEqual(check_candidate(o, road("RCD_B"), ctx, dispatch_of(o),
                                         deadline_of(o)), [])

    def test_every_blocker_carries_the_five_trace_fields(self):
        """主人要的「环节+规则+字段+值」：一项都不能空。"""
        cases = [
            (road(cost=9999.0), self.ctx(max_cost_per_order=1)),
            (rail(), self.ctx(allowed_modes=("R",))),
            (road(otd=30.0), self.ctx()),
        ]
        for rp, ctx in cases:
            o = order()
            for blocked in check_candidate(o, rp, ctx, dispatch_of(o), deadline_of(o)):
                for key in ("rule", "rule_name", "stage", "field", "value",
                            "threshold", "detail", "reason"):
                    self.assertTrue(blocked[key], f"{rp.rcd} 的 {key} 不能为空")


class ExplainTest(unittest.TestCase):
    """「一堆候选被一堆规则拦掉」→ 一条主因 + 一句人话。"""

    def test_no_candidate_blames_the_lane_and_names_the_warehouse(self):
        o = order(src_wh="")
        info = explain(o, [], [], QualifyContext(), None, None)
        self.assertEqual(info["reason_code"], "NO_ROUTE")
        self.assertEqual(info["rule"], "H1")
        self.assertEqual(info["stage"], "候选匹配")
        self.assertIn("起运仓", info["detail"])
        self.assertIn("起运仓", info["suggestion"])

    def test_deadline_dominates_when_every_candidate_is_late(self):
        o = order()
        cands = [road("RCD_1", otd=30.0), road("RCD_2", otd=40.0)]
        d = dispatch_of(o)
        blocked = [(rp, check_candidate(o, rp, QualifyContext(), d, deadline_of(o)))
                   for rp in cands]
        gap = (d + timedelta(days=30.0) - deadline_of(o)).total_seconds() / 3600
        info = explain(o, cands, blocked, QualifyContext(), d, deadline_of(o), gap_hours=gap)
        self.assertEqual(info["reason_code"], "DEADLINE_INFEASIBLE")
        self.assertEqual(info["rule"], "H3")
        self.assertIn("差", info["detail"])
        self.assertIn("小时", info["suggestion"])

    def test_block_is_reported_before_deadline(self):
        """禁运比时效更具体：2 条候选 1 条禁运 + 1 条赶不上 → 主因必须说禁运。"""
        o = order()
        d = dispatch_of(o)
        ctx = QualifyContext(blocks=({"scope": "ROUTE", "rcd": "RCD_1",
                                      "from": "2026-11-10T00:00:00", "to": None},))
        cands = [road("RCD_1", otd=2.0), road("RCD_2", otd=30.0)]
        blocked = [(rp, check_candidate(o, rp, ctx, d, deadline_of(o))) for rp in cands]
        info = explain(o, cands, blocked, ctx, d, deadline_of(o), gap_hours=100.0)
        self.assertEqual(info["rule"], "H2")
        self.assertEqual(info["reason_code"], "LINE_BLOCKED")
        self.assertIn("禁运", info["detail"])
        self.assertIn("截单", info["detail"], "别的死因也要如实带上，不能只报一条")


class DispatchBaseTest(unittest.TestCase):
    """H9：发运**日期**必须 ≥ 就绪日次日、顺延按整数天。

    ⚠ 只判日期不判时分是刻意的：求解侧 `planned_depart` 恒为当日 00:00，平台侧
    `effective_start_time` 是「可发运时刻 + 整数天」，后端 `_team_start` 负责对齐时刻。
    旧实现在这里比 `dispatch - available_time` 是否整日 ⇒ 09:00 就绪的单出 00:00 被
    算成「差 15 小时」，**每一单都判 H9 违反**，三档全线 0 单（2026-12-15 修）。
    """

    def test_sixteen_oclock_rolls_to_next_date(self):
        # 17:00 就绪 → 平台可发运 11-09 05:00 ⇒ 下界日期 11-09
        o = order(available=datetime(2026, 11, 8, 17, 0))
        ctx = QualifyContext()
        self.assertEqual(check_dispatch(o, datetime(2026, 11, 9, 0, 0), ctx), [],
                         "11-09 00:00 就是引擎给的 earliest_dispatch，必须放行")
        self.assertTrue(check_dispatch(o, datetime(2026, 11, 8, 0, 0), ctx),
                        "早于可发运日 11-09 的日期要拦")

    def test_whole_day_shift_is_allowed(self):
        o = order(available=D0)                       # 就绪 11-08 09:00 ⇒ 下界 11-09
        ctx = QualifyContext()
        self.assertEqual(check_dispatch(o, datetime(2026, 11, 9, 0, 0), ctx), [])
        self.assertEqual(check_dispatch(o, datetime(2026, 11, 11, 0, 0), ctx), [],
                         "往后整日顺延不设上限（由截单收口）")
        self.assertTrue(check_dispatch(o, datetime(2026, 11, 8, 0, 0), ctx),
                        "就绪当日不许发运（N 日就绪最早 N+1 自然日）")

    def test_max_shift_days_caps_the_upper_bound(self):
        o = order(available=D0)                       # 平台可发运日 11-08 ⇒ +1 天 = 11-09
        self.assertEqual(check_dispatch(o, datetime(2026, 11, 9, 0, 0),
                                        QualifyContext(max_shift_days=1)), [])
        self.assertTrue(check_dispatch(o, datetime(2026, 11, 10, 0, 0),
                                       QualifyContext(max_shift_days=1)),
                        "顺延 2 天超过上限 1 天，要拦")


class TiersAgreeTest(unittest.TestCase):
    """三档同结论：同一个 RCD 在快速 / 标准一 / 标准二下「能不能用」必须一致。"""

    TIERS = (("fast", solve_a1_greedy), ("standard", solve_a3_milp),
             ("optimal", solve_a5_cpsat))

    def _run(self, fn, **kw):
        o = order()
        ds = dataset([o], {"RCD_R": road(), "RCD_W": rail()})
        return fn(ds, run_id="t", **kw)

    def test_mode_filter_applies_to_all_three_tiers(self):
        for name, fn in self.TIERS:
            with self.subTest(tier=name):
                res = self._run(fn, allowed_modes=["W"])
                self.assertEqual(len(res.assigned), 1, f"{name} 应该排上 1 单")
                self.assertEqual(res.assigned[0].trans_mode, "W",
                                 f"{name} 排上的必须是铁路线（allowed_modes=[W]）")

    def test_cost_cap_applies_to_all_three_tiers(self):
        for name, fn in self.TIERS:
            with self.subTest(tier=name):
                # 公路 1000 / 铁路 800，上限 900 ⇒ 三档都必须选铁路
                res = self._run(fn, max_cost_per_order=900)
                self.assertEqual(len(res.assigned), 1)
                self.assertEqual(res.assigned[0].rcd, "RCD_W",
                                 f"{name} 在 900 元上限下必须选 800 的铁路线")

    def test_all_candidates_blocked_gives_mod_excluded_reason(self):
        for name, fn in self.TIERS:
            with self.subTest(tier=name):
                res = self._run(fn, allowed_modes=["S"])       # 只允许水路，但没水路
                self.assertEqual(res.assigned, [], f"{name} 不该排出任何单")
                self.assertEqual(len(res.unassigned), 1)
                u = res.unassigned[0]
                self.assertEqual(u.reason_code, "MODE_EXCLUDED")
                self.assertEqual(u.rule, "H4")
                self.assertEqual(u.stage, "候选期过滤")
                self.assertEqual(u.field, "allowed_modes")
                self.assertTrue(u.trace_detail, "拒因说明不能为空")

    def test_eligibility_report_is_recorded(self):
        for name, fn in self.TIERS:
            with self.subTest(tier=name):
                res = self._run(fn, allowed_modes=["R", "W"], max_cost_per_order=5000)
                rep = res.eligibility_report
                self.assertEqual(rep["allowed_modes"], ["R", "W"])
                self.assertEqual(rep["max_cost_per_order"], 5000.0)


if __name__ == "__main__":
    unittest.main()
