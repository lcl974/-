# -*- coding: utf-8 -*-
"""运输时效「里程→天数」公式与三档口径（2026-12-02 主人定）：

三档 time_model（主人 12:55 定稿：担心路由表天数以后缺失，页面必须明示当前档位）：
· table             只用路由表天数（=现状口径；baseline 本层默认，v1 回归红线分毫不动）
· formula           只用里程公式
· table_then_formula 表优先 + 公式兜底（**产品默认**）：表 otd_days 有值保留原值，
                     缺失/0 才按公式算——防表缺数据，又不推翻可信的表值

公式（主人原话，暂定口径，调整须主人拍板）：
· 铁路（W）：otd_days = ceil(公里数 / 300 + 2)——含短途 3 天（如 100km），主人确认正常：
  公式里的 +2 覆盖两头装卸车 + 等整批一起发运，铁路本来就比公路慢，不当异常、不修公式
· 公路（R）：otd_days = max(1, ceil((公里数 - 300) / 600 + 1))（最小 1 天）
· 水路（S）：暂无公式，沿用数据里的 otd_days，标注「水路未按公式」
· 段口径注意：路由表 trans_mode W=公铁联运/S=公水联运/R=公路（与订单 real_mode 字母含义不同，勿混）

城市名匹配（主人 11:25 定口径，一律用匹配表自带口径，**不写死后缀规则、不自建别名表**）：
  1) 原值直接命中里程表城市 → 用
  2) 查不到 → 城市字典（data/城市字典_20261202.csv，short_name↔prefecture_name 权威互查）
  3) 仍查不到 / 歧义（互查命中多个表内城市）→ 「无里程·沿用原值」
  里程来源优先级：段 kilo（路由表）→ 城市里程表 → 回退原 otd_days 并标注。
  高德 /v3/distance 可批量补缺（origins≤100 对/批，type=1 驾车）——本期不接，主力用匹配表。

用法：数据装载后、进内核前对 Dataset 各路由**逐段**处理 otd_days——RoutePlan.otd_days
是 property（各段相加），改段值即全链（内核 deadline 检查/评估/落库）一致生效。
time_model="table" 时完全不动数据（=现状口径，回归红线）。
"""
import csv
import math
import os

# 主人口述公式常量（勿擅改；调整须主人拍板）
RAIL_KM_PER_DAY = 300.0
RAIL_BASE_DAYS = 2
ROAD_FIRST_TIER_KM = 300.0    # 公路 300 公里内 1 天
ROAD_KM_PER_DAY = 600.0       # 之后每 600 公里 +1 天

_DATA_DIR = os.path.normpath(os.path.join(os.path.dirname(__file__), "data"))
KM_CSV = os.path.join(_DATA_DIR, "城市间里程_20261202.csv")
DICT_CSV = os.path.join(_DATA_DIR, "城市字典_20261202.csv")


def load_city_km(path: str | None = None) -> dict:
    """城市里程表 CSV → {(src_city, dest_city): km}（表内原样城市名；双向查询在匹配侧）。
    主人桌面 匹配.xlsx 的「城市间里程」sheet 导出（133,954 行 / 366 城 / 同城=20km）。"""
    p = path or KM_CSV
    out: dict = {}
    if not os.path.exists(p):
        return out
    with open(p, encoding="utf-8-sig", newline="") as f:
        for r in csv.DictReader(f):
            try:
                km = float(r["km"])
            except (KeyError, TypeError, ValueError):
                continue
            s, d = str(r.get("src_city") or "").strip(), str(r.get("dest_city") or "").strip()
            if s and d:
                out[(s, d)] = km
    return out


def load_city_dict(path: str | None = None) -> dict:
    """城市字典 CSV（short_name↔prefecture_name 权威互查）→ {name: set(对端名)}。
    783 行含县级市（short=万宁 pref=海南省辖县区）；同名多县聚合为集合（查询侧按里程表消歧）。"""
    p = path or DICT_CSV
    out: dict = {}
    if not os.path.exists(p):
        return out
    with open(p, encoding="utf-8-sig", newline="") as f:
        for r in csv.DictReader(f):
            s = str(r.get("short_name") or "").strip()
            d = str(r.get("prefecture_name") or "").strip()
            if s and d and s != d:
                out.setdefault(s, set()).add(d)
                out.setdefault(d, set()).add(s)
    return out


class CityMatcher:
    """城市名 → 里程表城市 归一（原值 → 字典互查 → None）；全程无后缀规则。"""

    def __init__(self, km: dict | None = None, alias: dict | None = None):
        self.km = km if km is not None else load_city_km()
        self.cities = {c for pair in self.km for c in pair}
        self.alias = alias if alias is not None else load_city_dict()
        self.ambiguous: set = set()   # 互查命中多个表内城市、放弃归一的名字（质量提示）

    def canon(self, city: str) -> str | None:
        c = str(city or "").strip()
        if not c:
            return None
        if c in self.cities:
            return c
        hits = [x for x in self.alias.get(c, ()) if x in self.cities]
        if len(hits) == 1:
            return hits[0]
        if len(hits) > 1:
            self.ambiguous.add(c)
        return None

    def km_of(self, src: str, dest: str):
        """段城市对 → 里程 km；任一侧归一失败=None（调用侧回退原 otd_days）。"""
        s, d = self.canon(src), self.canon(dest)
        if not s or not d:
            return None
        return self.km.get((s, d), self.km.get((d, s)))


def seg_days(mode: str, km, orig_days) -> tuple[float, str]:
    """一段的天数。返回 (days, tag)，tag ∈ "" | 水路未按公式 | 无里程·沿用原值。
    mode 用路由表口径：W=铁路公式；S=水路沿用原值；其余（R 等）按公路公式。"""
    m = str(mode or "").upper()
    if m == "S":
        return float(orig_days or 0), "水路未按公式"
    if km is None:
        return float(orig_days or 0), "无里程·沿用原值"
    km = float(km)
    if m == "W":
        return math.ceil(km / RAIL_KM_PER_DAY + RAIL_BASE_DAYS), ""
    return max(1, math.ceil((km - ROAD_FIRST_TIER_KM) / ROAD_KM_PER_DAY + 1)), ""


def apply_time_model(ds, time_model: str = "table", matcher: CityMatcher | None = None) -> dict:
    """按口径处理 ds.routes 各段 otd_days（原地）。三档（主人 2026-12-02 12:55 定）：
    · table：只用路由表天数，不碰数据（=现状口径）
    · formula：全部段按里程公式重算
    · table_then_formula：表优先+公式兜底（产品默认）——表 otd_days 有值（>0）保留原值；
      缺失/0 才按公式算（里程来源：段 kilo → 城市里程表（含字典互查归一）→ 回退原值）
    report 供质量提示与快照：公式段数 / 表值保留段数 / 无里程回退段数（含城市对样例）/
    水路段数 / 歧义名。"""
    if time_model not in ("formula", "table_then_formula"):
        return {"applied": False, "time_model": time_model}
    m = matcher or CityMatcher()
    rep = {"applied": True, "time_model": time_model, "routes": 0,
           "segs_formula": 0, "segs_table_keep": 0, "segs_no_km": 0, "segs_water": 0,
           "no_km_pairs": set()}
    for rp in ds.routes.values():
        rep["routes"] += 1
        for seg in rp.segments:
            if time_model == "table_then_formula":
                try:
                    has_table_val = seg.otd_days is not None and float(seg.otd_days) > 0
                except (TypeError, ValueError):
                    has_table_val = False
                if has_table_val:            # 表值优先：原样保留
                    rep["segs_table_keep"] += 1
                    continue
            km = seg.kilo
            if km is None and seg.src_city and seg.dest_city:
                km = m.km_of(seg.src_city, seg.dest_city)
            days, tag = seg_days(seg.trans_mode, km, seg.otd_days)
            seg.otd_days = float(days)
            if tag == "无里程·沿用原值":
                rep["segs_no_km"] += 1
                rep["no_km_pairs"].add(f"{seg.src_city}→{seg.dest_city}")
            elif tag == "水路未按公式":
                rep["segs_water"] += 1
            else:
                rep["segs_formula"] += 1
    rep["no_km_pairs"] = sorted(rep["no_km_pairs"])
    rep["ambiguous"] = sorted(m.ambiguous)
    return rep


def report_note(rep: dict) -> str:
    """run.message 追加用的一句话口径注记（页面明示当前档位，主人 12:55：不能藏）。"""
    tm = rep.get("time_model")
    if not rep.get("applied"):
        return "时效口径=①路由表天数（time_model=table）"
    extra = []
    if rep.get("segs_no_km"):
        extra.append(f"无里程回退 {rep['segs_no_km']} 段")
    if rep.get("segs_water"):
        extra.append(f"水路沿用原值 {rep['segs_water']} 段")
    if tm == "table_then_formula":
        return ("时效口径=③表优先+公式兜底（time_model=table_then_formula）：表值段 "
                f"{rep.get('segs_table_keep', 0)}、公式兜底段 {rep.get('segs_formula', 0)}"
                + ("；" + "、".join(extra) if extra else ""))
    return ("时效口径=②里程公式（铁路 ceil(km/300+2)、公路 max(1,ceil((km-300)/600+1))，暂定口径；"
            f"水路沿用）：公式段 {rep.get('segs_formula', 0)}"
            + ("；" + "、".join(extra) if extra else ""))
