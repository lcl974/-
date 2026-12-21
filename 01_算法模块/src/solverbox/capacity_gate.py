"""求解前异常数据闸：OMNI 点表/线表 → 四桶分类 + 隔离清单（2026-12-04 主人定稿口径）。

一句话：读表之后、进算法之前，把坏行隔离、好行放行，隔离清单随结果透出——
不许静默忽略，也不许静默兜底（任何跳过/降级都写进报告）。

口径（主人 2026-12-04 22:39–22:46 原话，逐条硬约束，勿擅改）：
· CAPACITY_CATEGORY 三类不许串用：OUTBOUND=发运 / INBOUND=收车 / STORAGE=库容；
· 数值只按类型解释：站台/线路 VALUE=班数、PER_UNIT=每班台数、CAPACITY=台数总量；
  不做「CAPACITY 是否等于 班×每班台数」一致性判定（那只是随手填的输入，1.6）；
· 多行=多档位不是重复：芦潮港 1 班/290 + 1.5 班/435 累加=725 台/天；
  只有同班次/同档位重复才算错，无法区分档位时报错让人确认，不许猜；
· 城市上限只管公路（CITY 行 CAPACITY_UNIT=R；铁路站台不计入城市合计）；
· 站台 CITY_NAME 现在为空 → 不隔离，只计数「N 行未参与城市校验」；
· 类型与节点的合法配对（其余组合=不匹配，隔离）：
    CITY×OUTBOUND → 城市公路发运上限      STATION×OUTBOUND → 站台发运闸
    STATION×INBOUND → 站台收车闸（到达侧）  WAREHOUSE×STORAGE → 库容（只展示）
· 线表 RC/RCD/TPL 三列全空 → 整行隔离（定位不到线路）；
· 线路级/到达侧内核本期无消费原语 → 报告里如实标注「已接入未生效」，不假装有闸。
"""
from __future__ import annotations

# 合法配对 → 桶名（任务书 §D 的 cap_kind 口径：city_road/station_out/station_in/line/none）
_VALID_PAIRS = {
    ("CITY", "OUTBOUND_CAPACITY"): "city_road",
    ("STATION", "OUTBOUND_CAPACITY"): "station_out",
    ("STATION", "INBOUND_CAPACITY"): "station_in",
    ("WAREHOUSE", "STORAGE_CAPACITY"): "storage",
}
_LEGAL_CATEGORIES = set(_VALID_PAIRS.values()) | {"OUTBOUND_CAPACITY", "INBOUND_CAPACITY",
                                                  "STORAGE_CAPACITY"}


def _num(v):
    try:
        if v is None or str(v).strip() == "":
            return None
        return float(v)
    except (TypeError, ValueError):
        return None


def _units_of(row: dict) -> float | None:
    """行能力（台/天）：班×每班台数优先，直填 CAPACITY 兜底；都缺 = None（由规则判隔离）。"""
    value, per_unit = _num(row.get("CAPACITY_VALUE")), _num(row.get("CAPACITY_PER_UNIT"))
    if value is not None and per_unit is not None:
        return value * per_unit
    return _num(row.get("CAPACITY"))


def _qrow(source: str, row: dict, reason: str, suggestion: str) -> dict:
    return {"source": source, "row_id": row.get("ID"),
            "node": row.get("NODE_NAME") or "",
            "reason": reason, "suggestion": suggestion}


def classify_point_rows(rows: list[dict]) -> dict:
    """点表原始行 → 四桶 + 隔离清单。坏行隔离、好行照常算，不停整个测算。

    返回 {"city_road": [...], "station_out": [...], "station_in": [...], "storage": [...],
          "quarantined": [...], "disabled_skipped": N, "station_city_missing": N}
    桶内行是归一化 dict（node_name/unit/value/per_unit/units/city_name）。"""
    out = {k: [] for k in ("city_road", "station_out", "station_in", "storage")}
    quarantined: list[dict] = []
    disabled = 0
    city_missing = 0
    for row in rows or []:
        if str(row.get("IS_DISABLED") or 0) == "1":
            disabled += 1
            continue
        node_type = str(row.get("NODE_TYPE") or "").upper()
        category = str(row.get("CAPACITY_CATEGORY") or "").upper().strip()
        # 规则 1：类型缺失/非法 → 隔离
        if not category or category not in _LEGAL_CATEGORIES:
            quarantined.append(_qrow(
                "point", row,
                f"能力类型缺失或非法（CAPACITY_CATEGORY={category or '空'}）",
                "按口径填 OUTBOUND_CAPACITY / INBOUND_CAPACITY / STORAGE_CAPACITY（发运/收车/库容）"))
            continue
        pair = (node_type, category)
        if pair not in _VALID_PAIRS:
            # 规则 3：节点类型与能力类型不匹配（WAREHOUSE 标 OUTBOUND、CITY 标 INBOUND 等）
            quarantined.append(_qrow(
                "point", row,
                f"节点类型与能力类型不匹配（{node_type or '空'} × {category}）",
                "对照四桶改正：城市=OUTBOUND、站台=OUTBOUND/INBOUND、仓库=STORAGE"))
            continue
        units = _units_of(row)
        # 规则 2：OUTBOUND/INBOUND 但 CAPACITY 空/≤0 → 隔离（STORAGE 0 库容合法，只展示）
        if category in ("OUTBOUND_CAPACITY", "INBOUND_CAPACITY") and not (units and units > 0):
            quarantined.append(_qrow(
                "point", row,
                f"类型为 {category} 但能力值为空或 ≤0",
                "补台数；确实没有能力就不要建这一行"))
            continue
        item = {"node_name": str(row.get("NODE_NAME") or ""),
                "unit": str(row.get("CAPACITY_UNIT") or "").upper(),
                "value": _num(row.get("CAPACITY_VALUE")),
                "per_unit": _num(row.get("CAPACITY_PER_UNIT")),
                "units": units,
                "city_name": str(row.get("CITY_NAME") or "")}
        bucket = _VALID_PAIRS[pair]
        if bucket == "station_out" and not item["city_name"]:
            city_missing += 1                      # 规则 5：只计数，不隔离
        out[bucket].append(item)
    return {"quarantined": quarantined, "disabled_skipped": disabled,
            "station_city_missing": city_missing, **out}


def _tier_of(row: dict) -> str:
    """档位标识：REMARK 优先；没有则按每班台数分档（290=专列 / 100–289=大列 / <100=散列）。
    两样都没有 → 空串（与同键其它行比对后决定是否可区分）。"""
    remark = str(row.get("REMARK") or "").strip()
    if remark:
        return remark
    per_unit = _num(row.get("CAPACITY_PER_UNIT"))
    if per_unit is None:
        return ""
    if per_unit >= 290:
        return "专列"
    if per_unit >= 100:
        return "大列"
    return "散列"


def classify_line_rows(rows: list[dict]) -> dict:
    """线表原始行 → 定位行 + 隔离清单（规范⑧：多行=分档累加；同班次重复/无法区分档位=错）。

    返回 {"located": [{rc,rcd,tpl,mode,date,units,tier}...], "quarantined": [...],
          "keys": {(rc,rcd,tpl,mode,date): 台/天合计}}
    键内多行：档位标识不同 → 累加；标识相同且为空 → 无法区分档位，整键隔离（不猜）。"""
    located: list[dict] = []
    quarantined: list[dict] = []
    groups: dict[tuple, list[dict]] = {}
    for row in rows or []:
        if str(row.get("IS_DISABLED") or 0) == "1":
            continue
        rc = str(row.get("RC_CODE") or "").strip()
        rcd = str(row.get("RCD_CODE") or "").strip()
        tpl = str(row.get("TPL_CODE") or "").strip()
        # 规则 4：编码三列全空 → 隔离（本期实测 4 行全中，任务书已预期「4 行无法定位线路」）
        if not (rc or rcd or tpl):
            quarantined.append(_qrow(
                "line", row,
                "线路编码 RC/RCD/TPL 三列全空，无法定位线路",
                "补编码三列之一（与路由主数据对齐），或确认作废删除"))
            continue
        key = (rc, rcd, tpl, str(row.get("TRANS_MODE") or "").upper().strip(),
               str(row.get("START_DATE") or ""))
        groups.setdefault(key, []).append(row)
    for key, grp in groups.items():
        tiers = {_tier_of(r) for r in grp}
        if len(grp) > 1 and ("" in tiers or len(tiers) != len(grp)):
            q0 = _qrow("line", grp[0],
                       f"同一线路 {len(grp)} 行无法区分班次/档位（标识相同或为空）",
                       "补 REMARK 班次号，或按每班台数分档（290=专列/100–289=大列/<100=散列）")
            q0["row_id"] = [r.get("ID") for r in grp]
            quarantined.append(q0)
            continue
        units = sum((_units_of(r) or 0.0) for r in grp)
        if units <= 0:
            q0 = _qrow("line", grp[0], "线路行能力值为空或 ≤0", "补台数；没有能力不要建行")
            q0["row_id"] = [r.get("ID") for r in grp]
            quarantined.append(q0)
            continue
        for r in grp:
            located.append({"rc": key[0], "rcd": key[1], "tpl": key[2], "mode": key[3],
                            "date": key[4], "units": _units_of(r) or 0.0,
                            "tier": _tier_of(r)})
    keys: dict[tuple, float] = {}
    for it in located:
        k = (it["rc"], it["rcd"], it["tpl"], it["mode"], it["date"])
        keys[k] = keys.get(k, 0.0) + it["units"]
    return {"located": located, "quarantined": quarantined, "keys": keys}


def node_capacity_rows(city_bucket: list[dict]) -> list[dict]:
    """城市公路闸行（内核 _city_cap_of 键形）。UNIT=R → trans_mode='R'（只拦公路，主人 1.4）；
    UNIT 为空的行保持空串（内核有 mode-less 兜底级，防御历史数据；实测 CITY 行都带 R）。"""
    out = []
    for it in city_bucket:
        out.append({"src_city": it["node_name"], "trans_mode": it["unit"] or "",
                    "date": "", "dest_wh": "", "capacity_units": it["units"]})
    return out


def station_capacity_rows(station_out: list[dict], station_in: list[dict]) -> list[dict]:
    """站台行（内核 _station_daily_capacity 键形）：班数进 capacity_trains，台/天直填
    capacity_units（内核优先用直填值，无则按 1 列=290 折算）。多行同名=多档位，内核累加。"""
    rows = []
    for it in station_out:
        rows.append({"side": "departure", "station_name": it["node_name"],
                     "capacity_trains": it["value"], "capacity_units": it["units"], "note": ""})
    for it in station_in:
        rows.append({"side": "arrival", "station_name": it["node_name"],
                     "capacity_trains": it["value"], "capacity_units": it["units"], "note": ""})
    return rows


def gate_report(point: dict, line: dict) -> dict:
    """闸报告：生效/未生效/隔离，全部如实（不许假装有闸，B.3/处理原则）。

    生效口径（2026-12-05 主人要求点/线表全部参与计算后）：
    city_road=城市闸行数、station_out=发运站台数、station_in=收车站台数（到达侧原语已上线）、
    line=定位行数（段/路由日承载原语已上线）；storage=库容仍无原语（时间展开模型待做，如实）。"""
    stations_out = sorted({it["node_name"] for it in point.get("station_out", [])})
    stations_in = sorted({it["node_name"] for it in point.get("station_in", [])})
    quarantined = list(point.get("quarantined") or []) + list(line.get("quarantined") or [])
    report = {
        "buckets": {k: len(point.get(k, [])) for k in ("city_road", "station_out", "station_in", "storage")},
        "capacity_units": {it["node_name"]: it["units"] for it in point.get("city_road", [])},
        "station_out_capacity": {n: sum(it["units"] for it in point.get("station_out", [])
                                        if it["node_name"] == n) for n in stations_out},
        "station_in_capacity": {n: sum(it["units"] for it in point.get("station_in", [])
                                       if it["node_name"] == n) for n in stations_in},
        "line_located": len(line.get("located", [])),
        "station_city_missing": point.get("station_city_missing", 0),
        "disabled_skipped": point.get("disabled_skipped", 0),
        "quarantined": quarantined,
        "effective": {"city_road": len(point.get("city_road", [])),
                      "station_out": len(stations_out),
                      "station_in": len(stations_in),
                      "line": len(line.get("located", []))},
        "not_effective": [],
    }
    if point.get("storage"):
        report["not_effective"].append({
            "kind": "storage",
            "reason": f"库容行 {len(point['storage'])} 条已识别：库存约束需要按天展开的在库模型，本期未生效（可见但不约束）"})
    if not point.get("city_road") and not point.get("station_out") and not line.get("located"):
        report["not_effective"].append({
            "kind": "source",
            "reason": "点/线表没有可用能力行（源表为空或全部隔离），本次无任何容量闸生效"})
    if point.get("station_city_missing"):
        report["not_effective"].append({
            "kind": "city_sum_check",
            "reason": f"站台城市字段未填，{point['station_city_missing']} 行未参与「Σ站台发运≤城市发运」校验（该规则本期未启用）"})
    return report


def line_capacity_rows(line_bucket: dict) -> list[dict]:
    """线表定位行（内核线路闸原语键形，2026-12-05）：tpl 非空=段级；仅 rcd=整条路由级。
    同键多档已是多行（内核累加）；date 空=每日通用上限。"""
    return [{"rc": it["rc"], "rcd": it["rcd"], "tpl": it["tpl"], "mode": it["mode"],
             "date": it["date"], "units": it["units"]}
            for it in line_bucket.get("located", [])]


def apply_capacity_block(cap: dict | None) -> dict:
    """请求体 capacity 块归一：有原始行就分类（四桶+报告+最终行），没有就诚实报告无闸。

    输出形 {"node_capacity": [...], "station_capacity": [...], "line_capacity": [...],
    "gate": {...}}，供 parse_json_push 直读（gate 随块透传到 meta）。"""
    cap = dict(cap or {})
    raw_p, raw_l = cap.get("raw_point_rows"), cap.get("raw_line_rows")
    if raw_p is None and raw_l is None:
        # 兼容旧形（调用方已自己分好桶）：原样放行 + 无源说明
        cap.setdefault("node_capacity", [])
        cap.setdefault("station_capacity", [])
        cap.setdefault("line_capacity", [])
        cap.setdefault("gate", {"buckets": {"city_road": 0, "station_out": 0, "station_in": 0,
                                            "storage": 0},
                                "quarantined": [], "effective": {"city_road": 0, "station_out": 0,
                                                                 "station_in": 0, "line": 0},
                                "not_effective": [{"kind": "source",
                                                   "reason": "点/线表未随请求提供，本次无任何容量闸生效"}]})
        return cap
    point = classify_point_rows(raw_p or [])
    line = classify_line_rows(raw_l or [])
    cap["node_capacity"] = node_capacity_rows(point["city_road"])
    cap["station_capacity"] = station_capacity_rows(point["station_out"], point["station_in"])
    cap["line_capacity"] = line_capacity_rows(line)
    cap["gate"] = gate_report(point, line)
    return cap
