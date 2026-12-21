"""workspace 明细行三重筛选：decision_status × phase × forced（2026-12-17 主人定）。

背景：主人要求「未安排订单标签后面放一个已安排订单，已安排订单里面再分
正常安排的和警告订单」。警告单 = 第一遍被运力/船期拦下、第二遍放宽条件
强制安排的单（`is_forced`）。明细行的筛选参数 `forced` 只收窄 rows，
统计（summary）仍按整份方案算——徽标数字不能跟着筛选缩水。

纯函数测试：桩掉 `_run_rows`（不连库），直接调 `_workspace_view`。
需要 backend 源码在路径上（PYTHONPATH 含 team/backend/src 与算法仓 src）。
"""
import os
import sys
import unittest
from decimal import Decimal

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for path in (os.path.join(ROOT, "team", "backend", "src"), os.path.join(ROOT, "src")):
    if path not in sys.path:
        sys.path.insert(0, path)

try:
    from omniroute.service import PlanService
    _HAS_BACKEND = True
except ImportError:                                       # pragma: no cover
    _HAS_BACKEND = False


def _decisions():
    return [
        {"order_code": "A1", "status": "ASSIGNED", "vesselvoyage": "V1",
         "route_cost": "100", "route_trans_mode": "R", "selected_rcd": "R1",
         "planned_src_out_time": "2026-12-18T08:00:00"},
        {"order_code": "A2", "status": "ASSIGNED", "vesselvoyage": "V1",
         "route_cost": "120", "route_trans_mode": "W", "selected_rcd": "R2",
         "planned_src_out_time": "2026-12-18T08:00:00",
         "is_forced": True, "force_reason_code": "CAPACITY_INFEASIBLE",
         "capacity_overflow": True, "phase": "screen2"},
        {"order_code": "U1", "status": "UNASSIGNED", "vesselvoyage": "V2",
         "route_cost": "0", "phase": "prefilter", "reason_code": "NO_ROUTE"},
        {"order_code": "U2", "status": "UNASSIGNED", "vesselvoyage": "V2",
         "route_cost": "0", "phase": "solve", "reason_code": "DEADLINE_MISS"},
    ]


@unittest.skipUnless(_HAS_BACKEND, "需要 backend 源码在路径上（PYTHONPATH 含 team/backend/src）")
class WorkspaceForcedFilterTest(unittest.TestCase):
    def _view(self, **kw):
        svc = PlanService.__new__(PlanService)
        svc._run_rows = lambda run_id: _decisions()      # 桩掉真读（不连库）
        base = dict(voyage="", mode="", rcd="", date_from="", date_to="",
                    keyword="", decision_status="", phase="", forced="")
        base.update(kw)
        return svc._workspace_view({"current_run_id": "R1", "summary": None}, **base)

    def codes(self, view):
        return [d["order_code"] for d in view["rows"]]

    def test_assigned_without_forced_shows_all(self):
        view = self._view(decision_status="ASSIGNED")
        self.assertEqual(self.codes(view), ["A1", "A2"],
                         "不筛 forced 时已安排 tab 展示正常单 + 警告单全部")

    def test_forced_true_only_warnings(self):
        view = self._view(decision_status="ASSIGNED", forced="true")
        self.assertEqual(self.codes(view), ["A2"], "forced=true 只看警告单")

    def test_forced_false_only_normal(self):
        view = self._view(decision_status="ASSIGNED", forced="false")
        self.assertEqual(self.codes(view), ["A1"], "forced=false 只看正常安排")

    def test_phase_filter_still_works(self):
        view = self._view(decision_status="UNASSIGNED", phase="prefilter")
        self.assertEqual(self.codes(view), ["U1"], "原三组筛选不受影响")

    def test_summary_counts_stay_whole_plan(self):
        """统计按整份方案算：筛了 forced 也不要把徽标数字缩水。"""
        view = self._view(decision_status="ASSIGNED", forced="true")
        s = view["summary"]
        self.assertEqual(s["assigned_order_count"], 2, "统计仍按整份方案（rows 只收窄明细）")
        self.assertEqual(s["forced_order_count"], 1)
        self.assertEqual(s["unassigned_by_phase"], {"prefilter": 1, "solve": 1})
        self.assertEqual(s["unassigned_by_reason"]["NO_ROUTE"], 1)


if __name__ == "__main__":
    unittest.main()
