"""policy_advisor 单元测试：中文 schema、层级校验、场景预设、数据缺口告警与自动推荐。"""
import json
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D

from omniroute_algo.entities import Order, Route, Segment
from omniroute_algo.policy_advisor import (
    POLICY_SCHEMA,
    PRESETS,
    get_policy_schema,
    recommend_policy,
    translate_hierarchy,
    validate_policy,
)
from omniroute_algo.scheduler import SchedulePolicy

CST = timezone(timedelta(hours=8))


def _order(code, avail, smil, src_wh="郑州仓", dest_wh="连云港仓",
           src_city="郑州市", dest_city="连云港市", qty=1.0):
    return Order(
        order_code=code, available_time=avail, smil_leaving_time=smil,
        src_wh=src_wh, dest_wh=dest_wh, src_city=src_city, dest_city=dest_city,
        quantity=qty,
    )


def _route(rcd="R1", otd=3.0, cost="500", mode="R"):
    seg = Segment(seq=1, line_code="TPL1", src_name="郑州仓", src_city="郑州市",
                  dest_name="连云港仓", dest_city="连云港市", trans_mode=mode,
                  otd_days=otd, cost=D(cost))
    return Route(rcd=rcd, rc="RC1", src_city="郑州市", dest="连云港仓",
                 trans_mode=mode, segments=(seg,))


class PolicyAdvisorTest(unittest.TestCase):
    def test_schema_is_json_serializable_and_complete(self):
        schema = get_policy_schema()
        raw = json.dumps(schema, ensure_ascii=False)
        self.assertIn("late_order_penalty", raw)
        self.assertIn("爆仓抗拥堵", raw)
        self.assertEqual(len(schema["fields"]), len(POLICY_SCHEMA))
        self.assertEqual(len(schema["presets"]), len(PRESETS))
        for f in schema["fields"]:
            for k in ("key", "label", "group", "type", "default", "description"):
                self.assertIn(k, f)

    def test_translate_hierarchy_plain_chinese(self):
        txt = translate_hierarchy(SchedulePolicy())
        self.assertIn("20,000", txt)   # 1e8 / 5000 = 20,000
        self.assertIn("33,333", txt)   # 1e8 / 3000 ≈ 33,333
        self.assertIn("100 元", txt)   # 10h * 10 元

    def test_validate_catches_errors_and_hierarchy_warnings(self):
        bad = SchedulePolicy(late_order_penalty=D("-1"), congestion_threshold=1.5)
        res = validate_policy(bad, chunk_size=0)
        self.assertFalse(res.ok)
        self.assertGreaterEqual(len(res.errors), 3)

        weird = SchedulePolicy(
            late_order_penalty=D("1000"),
            capacity_overflow_penalty=D("5000"),
            late_hour_penalty=D("0"),
            holding_per_day=D("200"),
        )
        res2 = validate_policy(weird, avg_freight=500.0)
        self.assertTrue(res2.ok)
        self.assertTrue(any("超运力惩罚 ≥ 迟到单罚" in w for w in res2.warnings))
        self.assertTrue(any("迟到小时罚为 0" in w for w in res2.warnings))
        self.assertTrue(any("停车费过高" in w for w in res2.warnings))

    def test_recommend_congested_and_data_warnings(self):
        d0 = datetime(2026, 12, 1, 9, 0, tzinfo=CST)
        sm = datetime(2026, 12, 15, 12, 0, tzinfo=CST)
        r = _route()
        pairs = [(_order(f"O{i}", d0, sm), [r]) for i in range(15)]
        pairs.append((_order("NO1", d0, sm), []))
        limits = {"city-road:郑州市": 10.0, "storage:SMPV经南库": 0.0}
        rec = recommend_policy(pairs, limits)
        self.assertEqual(rec.preset, "congested")
        self.assertEqual(rec.policy.capacity_overflow_penalty, D("8000"))
        self.assertEqual(rec.chunk_size, 1)  # < 5,000 单推荐精确逐单
        self.assertTrue(any("SMPV经南库" in w for w in rec.data_warnings))
        self.assertTrue(any("无可用路线" in w for w in rec.data_warnings))
        # JSON 可直接输出给后端 API
        payload = json.dumps(rec.as_dict(), ensure_ascii=False)
        self.assertIn("congested", payload)

    def test_recommend_urgent_sailing(self):
        d0 = datetime(2026, 12, 1, 9, 0, tzinfo=CST)
        sm = datetime(2026, 12, 5, 12, 0, tzinfo=CST)  # otd=3 → buffer ≈ 1.1d <= 3
        r = _route(otd=3.0)
        pairs = [(_order(f"U{i}", d0, sm), [r]) for i in range(10)]
        rec = recommend_policy(pairs, {"city-road:郑州市": 100.0})
        self.assertEqual(rec.preset, "urgent_sailing")
        self.assertEqual(rec.policy.late_hour_penalty, D("100"))
        self.assertEqual(rec.policy.priority_mode, "deadline")

    def test_manual_override_and_scene_hint(self):
        d0 = datetime(2026, 12, 1, 9, 0, tzinfo=CST)
        sm = datetime(2026, 12, 20, 12, 0, tzinfo=CST)
        r = _route()
        pairs = [(_order("O1", d0, sm), [r])]
        rec = recommend_policy(
            pairs,
            {"city-road:郑州市": 100.0},
            scene_hint="final_lock",
            manual_overrides={"capacity_overflow_penalty": "6500", "chunk_size": 15},
        )
        self.assertEqual(rec.preset, "final_lock")
        self.assertEqual(rec.policy.capacity_overflow_penalty, D("6500"))
        self.assertEqual(rec.chunk_size, 15)
        self.assertTrue(rec.verify)
        self.assertTrue(rec.validation.ok)


if __name__ == "__main__":
    unittest.main()
