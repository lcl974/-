"""②两阶段求解的第二遍编排（2026-12-16 主人定，backend `worker._second_pass`）。

行为契约：
- 只捞「有路由但被船期/运力闸拦」的落单（DEADLINE_INFEASIBLE / CAP_LIMIT / DEADLINE_MISS）；
  NO_ROUTE（无路由）与 MISSING_SCHEDULE（缺时间）不进——无排可强；
  规则类不进——主人定的是「船期、运力都松」，业务规则不松。
- 松弛参数：enforce_deadline=False + relax_capacity=True + two_phase=False（防递归）。
- 排上的标 is_forced + force_reason_code（第一遍原因），仍落单的替换成第二遍行。
- 合并保持原顺序；返回强制数。

需要 backend 源码在路径上（PYTHONPATH 含 team/backend/src）；纯函数、不连库。
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

try:
    from omniroute.worker import FORCE_RETRY_CODES, _second_pass
    from omniroute.schemas import SolveParameters
    _HAS_BACKEND = True
except ImportError:                                       # pragma: no cover
    _HAS_BACKEND = False


def _unassigned(code, reason):
    return {"order_code": code, "status": "UNASSIGNED", "reason_code": reason}


def _assigned(code):
    return {"order_code": code, "status": "ASSIGNED"}


class FakeSolver:
    """记录调用参数、按预设返回第二遍结果。"""

    def __init__(self, assigned_codes):
        self.assigned_codes = assigned_codes
        self.calls = []

    def solve(self, orders, routes, parameters, context):
        self.calls.append({"codes": [o["order_code"] for o in orders],
                           "params": parameters})
        return [_assigned(o["order_code"]) if o["order_code"] in self.assigned_codes
                else _unassigned(o["order_code"], "CAP_LIMIT")
                for o in orders]


@unittest.skipUnless(_HAS_BACKEND, "需要 backend 源码在路径上（PYTHONPATH 含 team/backend/src）")
class SecondPassTest(unittest.TestCase):
    PARAMS = SolveParameters(tier="fast", two_phase=True)

    def test_force_retry_codes(self):
        self.assertEqual(FORCE_RETRY_CODES,
                         frozenset({"DEADLINE_INFEASIBLE", "CAP_LIMIT", "DEADLINE_MISS",
                                    "CAPACITY_INFEASIBLE"}),
                         "运力码两个形态都收：引擎内部 CAP_LIMIT + 映射后 CAPACITY_INFEASIBLE"
                         "（2026-12-17 计划5：只认 CAP_LIMIT 时 6,551 张运力落单没进第二遍）")

    def test_capacity_infeasible_enters_second_pass(self):
        """映射后的运力码（CAPACITY_INFEASIBLE）必须进第二遍——计划5 实测的反例。"""
        solver = FakeSolver({"C1"})
        decisions = [_unassigned("C1", "CAPACITY_INFEASIBLE"),
                     _unassigned("C2", "CAP_LIMIT")]
        out, forced = _second_pass(solver, [{"order_code": "C1"}, {"order_code": "C2"}],
                                   [], self.PARAMS, {}, decisions)
        self.assertEqual(forced, 1)
        self.assertEqual(solver.calls[0]["codes"], ["C1", "C2"])
        by = {d["order_code"]: d for d in out}
        self.assertTrue(by["C1"]["is_forced"])
        self.assertTrue(by["C1"].get("capacity_overflow"),
                        "映射后运力码也要打超运力标（超运力罚的落点）")

    def test_no_retry_candidates_skips_second_solve(self):
        solver = FakeSolver(set())
        decisions = [_assigned("A1"),
                     _unassigned("A2", "NO_ROUTE"),
                     _unassigned("A3", "MISSING_SCHEDULE"),
                     _unassigned("A4", "MODE_EXCLUDED"),
                     _unassigned("A5", "OVER_COST")]
        out, forced = _second_pass(solver, [], [], self.PARAMS, {}, decisions)
        self.assertIs(out, decisions, "无可强排单时不复制不改写")
        self.assertEqual(forced, 0)
        self.assertEqual(solver.calls, [], "NO_ROUTE/缺时间/规则拦的单不进第二遍")

    def test_relaxed_params_and_forced_marks(self):
        solver = FakeSolver({"B1"})            # B1 第二遍排上，B2 仍落单
        decisions = [_assigned("A1"),
                     _unassigned("B1", "DEADLINE_INFEASIBLE"),
                     _unassigned("B2", "CAP_LIMIT"),
                     _unassigned("B3", "NO_ROUTE")]
        out, forced = _second_pass(solver, [{"order_code": "A1"}, {"order_code": "B1"},
                                            {"order_code": "B2"}, {"order_code": "B3"}],
                                   [], self.PARAMS, {}, decisions)
        self.assertEqual(forced, 1)
        self.assertEqual(len(solver.calls), 1)
        self.assertEqual(solver.calls[0]["codes"], ["B1", "B2"], "只喂可强排的落单")
        relax = solver.calls[0]["params"]
        self.assertFalse(relax.enforce_deadline)
        self.assertTrue(relax.relax_capacity)
        self.assertFalse(relax.two_phase, "第二遍不许再递归")
        by = {d["order_code"]: d for d in out}
        self.assertEqual([d["order_code"] for d in out],
                         ["A1", "B1", "B2", "B3"], "合并保持原顺序")
        self.assertTrue(by["B1"]["is_forced"])
        self.assertEqual(by["B1"]["force_reason_code"], "DEADLINE_INFEASIBLE")
        self.assertEqual(by["B1"]["status"], "ASSIGNED")
        self.assertNotIn("is_forced", by["B2"], "第二遍仍排不上的不带强制标")
        self.assertEqual(by["B2"]["reason_code"], "CAP_LIMIT", "用第二遍的原因行替换")
        self.assertNotIn("is_forced", by["A1"])


@unittest.skipUnless(_HAS_BACKEND, "需要 backend 源码在路径上（PYTHONPATH 含 team/backend/src）")
class RelaxDropsCityFallbackTest(unittest.TestCase):
    """松弛遍**不许带城市兜底闸**（2026-12-17 计划5 主人实测发现的 bug）。

    病：`_json_push_body` 只用 relax_capacity 跳过点线表读数，城市兜底闸的
    `defaults.city_road` 无条件 setdefault——兜底闸 100/天在第二遍照样生效，
    强制排被同一道闸拦回去，警告单只救回 14 张、6,551 单仍「运力不足」。
    契约：relax_capacity=True 的请求体里不许出现 capacity.defaults。"""

    PARAMS = SolveParameters(tier="fast", two_phase=True, city_fallback_capacity=100)

    def _body(self, params):
        from omniroute.remote_solver import RemoteSolver
        solver = RemoteSolver.__new__(RemoteSolver)   # 不起真实连接，只测 body 构造
        solver.timeout_s = 30
        return solver._json_push_body(
            orders=[{"order_code": "A1"}], routes=[], parameters=params,
            capacity_block=None, context={})

    def test_relaxed_body_has_no_capacity_defaults(self):
        body = self._body(self.PARAMS.model_copy(update={"relax_capacity": True}))
        self.assertIsNone(body.get("capacity"),
                          "松弛遍不许带城市兜底闸（运力不设限才是松弛的语义）")

    def test_normal_body_keeps_city_fallback(self):
        body = self._body(self.PARAMS)
        self.assertEqual(body["capacity"]["defaults"], {"city_road": 100.0},
                         "第一遍照常带闸（点线行优先，闸兜没配的城市）")


@unittest.skipUnless(_HAS_BACKEND, "需要 backend 源码在路径上（PYTHONPATH 含 team/backend/src）")
class ForcedExemptFromCapacityAuditTest(unittest.TestCase):
    """底线闸 H6 对警告单豁免（2026-12-17 计划5 实测）：

    第二遍是「运力不设限」的强制排，警告单本来就故意超额——计入用量账后复算
    必然全池爆红，底线闸把 6,606 张警告单整批退回（计划5 run 6572 实况），
    二次兜底白做。契约：警告单不占额度账、也不被 surplus 退回；
    复算语义 = 「正常单守额度，警告单额外放行」。"""

    def _audit(self):
        from omniroute.audit import HardConstraintAudit
        return HardConstraintAudit(
            routes=[],
            capacity={"pools": {"OUT|CITY|郑州市": "100"}, "defaults": {},
                      "cities": ["郑州市"]},
            carryover=False)

    def test_forced_orders_not_in_usage(self):
        aud = self._audit()
        aud.prepare_usage([
            {"order_code": "A1", "status": "ASSIGNED", "is_forced": True,
             "selected_rcd": None, "effective_start_time": None},
        ])
        self.assertEqual(dict(aud._usage), {}, "警告单不占额度账（prepare_usage 跳过）")

    def test_surplus_never_drops_forced(self):
        # 额度 100、正常单 100 张占满 + 警告单 2 张（若参与准入必被退）→ 警告单必须留下
        route = {"rcd": "R1", "segments": [{"segment_seq": 1, "line_code": "R1_A",
                 "src_name": "郑州名威二库", "src_city": "郑州市",
                 "dest_name": "上海站", "dest_city": "上海市",
                 "trans_mode": "R", "otd": 2.0, "cost": 100}],
                 "trans_mode": "R", "src_city": "郑州市"}
        by_rcd = {"R1": route}
        decisions = []
        for i in range(100):
            decisions.append({"order_code": f"N{i:03d}", "status": "ASSIGNED",
                              "selected_rcd": "R1", "effective_start_time": "2026-11-09T08:00:00"})
        for i in range(2):
            decisions.append({"order_code": f"F{i}", "status": "ASSIGNED", "is_forced": True,
                              "selected_rcd": "R1", "effective_start_time": "2026-11-09T08:00:00"})
        aud = self._audit()
        aud.by_rcd = by_rcd
        surplus = aud.surplus_codes(decisions)
        self.assertEqual([c for c in surplus if c.startswith("F")], [],
                         "警告单不被 H6 退回（额外放行）")
        self.assertEqual(len(surplus), 0, "正常单 100 张恰好装满，无超额可退")


if __name__ == "__main__":
    unittest.main()
