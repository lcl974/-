"""`from_pool_snapshot` 把池快照翻成算法层城市公路额度（2026-12-14 加）。

为什么单独钉：城市公路额度**只存在于池快照**（台账里没有 CITY_ROAD 行），
这条通路断了，语算层就退回 `road_daily_default`，与 `audit.py` 的 H6 复算
变成两套基准 —— 页面「产能超限」而求解器认为自己没超。

⚠ 2026-12-14 实测事故：池键是**两段前缀**（`OUT|CITY|郑州市`），旧实现用
`str(key).partition("|")` 只切出第一段 `"OUT"`，与 `POOL_OUT_CITY = "OUT|CITY"`
永不相等 ⇒ `caps` 恒为空，郑州该按 600 排却按缺省 300 排。
`test_two_segment_prefix_is_not_mis_split` 就是钉这个。
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from omniroute_algo.capacity import (POOL_OUT_CITY, SCOPE_CITY_ROAD,
                                     from_pool_snapshot)


def snapshot(pools, defaults=None):
    return {"pools": pools, "defaults": defaults or {}, "version": "auto"}


class FromPoolSnapshotTest(unittest.TestCase):
    def test_two_segment_prefix_is_not_mis_split(self):
        """`OUT|CITY|郑州市` 必须翻成 `city-road:郑州市`，不能被切成 `OUT` 后丢掉。"""
        caps, _ = from_pool_snapshot(snapshot({f"{POOL_OUT_CITY}|郑州市": "600.00"}))
        self.assertEqual(list(caps), ["city-road:郑州市"])
        self.assertEqual(caps["city-road:郑州市"].limit, 600.0)
        self.assertEqual(caps["city-road:郑州市"].scope, SCOPE_CITY_ROAD)

    def test_reads_every_city(self):
        caps, default = from_pool_snapshot(snapshot({
            f"{POOL_OUT_CITY}|郑州市": "600.00",
            f"{POOL_OUT_CITY}|南京市": "400.00",
            f"{POOL_OUT_CITY}|上海市": "400.00",
        }, {POOL_OUT_CITY: 300}))
        self.assertEqual({k: v.limit for k, v in caps.items()},
                         {"city-road:郑州市": 600.0, "city-road:南京市": 400.0,
                          "city-road:上海市": 400.0})
        self.assertEqual(default, 300.0)

    def test_station_pools_are_not_translated(self):
        """站台/入库额度来自台账行，池快照里那份是副本 —— 翻了就重复登记。"""
        caps, _ = from_pool_snapshot(snapshot({
            "OUT|STATION|大桥站": "290.00",
            "IN|STATION|墟沟北站": "1305.00",
            "STORE|WAREHOUSE|大桥站": "500.00",
        }))
        self.assertEqual(caps, {})

    def test_skips_empty_and_broken(self):
        caps, _ = from_pool_snapshot(snapshot({
            f"{POOL_OUT_CITY}|郑州市": "",          # 空额度
            f"{POOL_OUT_CITY}|": "999.00",         # 缺城市名
            "OUT": "888.00",                       # 不是池键
        }))
        self.assertEqual(caps, {})

    def test_empty_snapshot_is_safe(self):
        self.assertEqual(from_pool_snapshot(None), ({}, None))
        self.assertEqual(from_pool_snapshot({}), ({}, None))


if __name__ == "__main__":
    unittest.main()
