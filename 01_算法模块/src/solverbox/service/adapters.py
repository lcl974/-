"""数据适配层：json_push 请求体 → solverbox.types.Dataset。

字段标准名 = types.Order / TplSegment / RoutePlan 的字段名（P0 契约），
调用方按标准名直传；v2_oracle 的 field_map 在 P2 把对方列名翻译到同一套标准名。
校验风格（规范 5.2）：缺列/主键重复/时间非法 → 直接报错并指出行号，不做猜字段。
"""
from __future__ import annotations

import os
from datetime import datetime

from solverbox.types import (Dataset, Order, QualityIssue, RoutePlan,
                             TplSegment, _chain_segments, check_import)
from .contracts import (SNAPSHOT_NON_EMPTY_FIELDS, SNAPSHOT_REQUIRED_FIELDS,
                        SNAPSHOT_SCHEMA_VERSION, SnapshotFormatError)

# json_push 上限（规范 5.3：仅测试/小数据 <1 万单）。
# 可用环境变量调高（本机验证 10,864 单用）；默认值忠于规范。
DEFAULT_MAX_ORDERS = 10_000


class DataError(ValueError):
    """请求数据不合法 → HTTP 400，message 给行号与人话。"""


def max_orders() -> int:
    return int(os.environ.get("SOLVERBOX_JSON_PUSH_MAX_ORDERS", DEFAULT_MAX_ORDERS))


def _parse_dt(v, where: str) -> datetime | None:
    if v in (None, ""):
        return None
    if isinstance(v, datetime):
        parsed = v
    else:
        try:
            # fromisoformat(3.11+) 同时吃 ISO T 格式与 'YYYY-MM-DD HH:MM:SS'
            parsed = datetime.fromisoformat(str(v))
        except ValueError:
            raise DataError(f"{where}: 时间字段 {v!r} 无法解析（要 ISO 8601 或 YYYY-MM-DD HH:MM:SS）") from None
    # 2026-12-17 计划2 实炸（98,330 单 FAILED）：OMNI 库的 smil_leaving_time 带 +08:00
    # （aware），引擎内 dispatch/到达运算是 00:00 粒度（naive）——aware 与 naive 比较/相减
    # 直接 TypeError。引擎域内统一**本地钟面 naive**（astimezone 先归本地再剥，跨时区
    # 机器上钟面仍正确）；时刻成分保留，判可行/惩罚/展示的粒度不受影响。
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone().replace(tzinfo=None)
    return parsed


def _req_str(d: dict, key: str, where: str) -> str:
    v = d.get(key)
    if v is None or str(v).strip() == "":
        raise DataError(f"{where}: 缺必填字段 {key}")
    return str(v).strip()


def parse_json_push(body: dict, limit: int | None = None) -> Dataset:
    """请求体 {"orders": [...], "routes": [...], "capacity": {...}} → Dataset。

    limit：订单数上限。None = json_push 默认上限（规范 5.3，1 万单）；
    v2_oracle 链路构造同构 body 时传 0 表示不设限（数据已经走对了通道）。"""
    orders_raw = body.get("orders")
    routes_raw = body.get("routes")
    if not isinstance(orders_raw, list) or not orders_raw:
        raise DataError("orders 必须是非空数组（json_push 模式请求体直接带数据）")
    if not isinstance(routes_raw, list) or not routes_raw:
        raise DataError("routes 必须是非空数组")
    cap = max_orders() if limit is None else limit
    if cap and len(orders_raw) > cap:
        raise DataError(
            f"orders 共 {len(orders_raw)} 单，超过 json_push 上限 {cap}；"
            "更大数据请走 v2_oracle 数据源")

    orders: list[Order] = []
    seen_codes: set[str] = set()
    for i, o in enumerate(orders_raw, start=2):   # 行号从 2 起（1 = 表头惯例）
        where = f"orders 第 {i} 行"
        if not isinstance(o, dict):
            raise DataError(f"{where}: 必须是对象")
        code = _req_str(o, "order_code", where)
        if code in seen_codes:
            raise DataError(f"{where}: order_code {code!r} 重复（主键冲突）")
        seen_codes.add(code)
        orders.append(Order(
            order_code=code,
            available_time=_parse_dt(o.get("available_time"), where),
            src_province=str(o.get("src_province") or ""),
            src_city=str(o.get("src_city") or ""),
            src_wh=str(o.get("src_wh") or ""),
            dest_province=str(o.get("dest_province") or ""),
            dest_city=str(o.get("dest_city") or ""),
            dest_wh=str(o.get("dest_wh") or ""),
            real_mode=str(o.get("real_mode") or ""),
            vesselvoyage=str(o.get("vesselvoyage") or ""),
            smil_leaving_time=_parse_dt(o.get("smil_leaving_time"), where),
            departure_base=str(o.get("departure_base") or ""),
            arrival_base=str(o.get("arrival_base") or ""),
            cost=None if o.get("cost") in (None, "") else float(o["cost"]),
            src_out_time=_parse_dt(o.get("src_out_time"), where),
            dest_in_time=_parse_dt(o.get("dest_in_time"), where),
        ))

    routes: dict[str, RoutePlan] = {}
    for i, r in enumerate(routes_raw, start=2):
        where = f"routes 第 {i} 行"
        if not isinstance(r, dict):
            raise DataError(f"{where}: 必须是对象")
        rcd = _req_str(r, "rcd", where)
        if rcd in routes:
            raise DataError(f"{where}: rcd {rcd!r} 重复（主键冲突）")
        segs_raw = r.get("segments")
        if not isinstance(segs_raw, list) or not segs_raw:
            raise DataError(f"{where}: segments 必须是非空数组")
        rp = RoutePlan(
            rcd=rcd, rc=_req_str(r, "rc", where),
            # dest/src_city/trans_mode 对齐内核宽松口径：允许空（空值由导入期核查判定隔离，不在适配层硬拒）
            src_city=str(r.get("src_city") or ""), dest=str(r.get("dest") or ""),
            trans_mode=str(r.get("trans_mode") or ""),
            declared_split=str(r.get("declared_split") or ""))
        for j, s in enumerate(segs_raw, start=1):
            swhere = f"{where} segments[{j}]"
            if not isinstance(s, dict):
                raise DataError(f"{swhere}: 必须是对象")
            rp.segments.append(TplSegment(
                tpl=str(s.get("tpl") or f"{rcd}-{j}"),
                # 段级字段全宽松（内核 loader 同口径）：空值交导入期核查判定隔离
                src_wh=str(s.get("src_wh") or ""),
                src_city=str(s.get("src_city") or ""),
                dest_wh=str(s.get("dest_wh") or ""),
                dest_city=str(s.get("dest_city") or ""),
                trans_mode=str(s.get("trans_mode") or ""),
                otd_days=float(s.get("otd_days") or 0.0),
                cost=float(s.get("cost") or 0.0),
                kilo=None if s.get("kilo") in (None, "") else float(s["kilo"]),
                src_row=j,
            ))
        routes[rcd] = rp

    cap = body.get("capacity") or {}
    station_capacity = list(cap.get("station_capacity") or [])
    node_capacity = list(cap.get("node_capacity") or [])
    line_capacity = list(cap.get("line_capacity") or [])   # 线表定位行（线路闸原语 2026-12-05）

    # 段链重建 + 导入期核查（与 Excel/DB 路径同一口径，内核行为一致）
    for rp in routes.values():
        rp.segments, chain_issue = _chain_segments(rp)
        rp.chain_issue = chain_issue
    issues: list[QualityIssue] = check_import(orders, routes)
    quarantined = {i.object_id for i in issues
                   if i.object_type == "RCD" and "隔离" in i.handling}

    dates = [o.available_time for o in orders if o.available_time]
    file_name = f"json_push {min(dates):%Y-%m-%d}~{max(dates):%Y-%m-%d}" if dates else "json_push"
    return Dataset(
        data_version=f"push_{datetime.now():%Y%m%d%H%M%S}", file_name=file_name,
        orders=orders, routes=routes, quarantined=quarantined,
        issues=issues, station_capacity=station_capacity,
        node_capacity=node_capacity, line_capacity=line_capacity)


# ── plan_snapshot 数据源（读对方计划的订单快照 + 路由快照）────────────
def _num(v, default=0.0) -> float:
    """快照里成本/时效有字符串也有数字（"1165.88"），统一转 float。"""
    if v in (None, ""):
        return default
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _snapshot_version(snap: dict, index: int) -> int:
    """校验单个快照的 schema_version：缺失按 v1 处理并警告；不认识则报错。"""
    if "schema_version" not in snap:
        return SNAPSHOT_SCHEMA_VERSION
    raw = snap["schema_version"]
    try:
        ver = int(raw)
    except (TypeError, ValueError):
        raise SnapshotFormatError(
            f"计划快照第 {index} 条（{snap.get('order_code', '?')}）的 schema_version={raw!r} "
            f"不是有效版本号；当前服务支持版本 {SNAPSHOT_SCHEMA_VERSION}") from None
    if ver != SNAPSHOT_SCHEMA_VERSION:
        raise SnapshotFormatError(
            f"计划快照格式版本不支持：第 {index} 条（{snap.get('order_code', '?')}）"
            f"为 v{ver}，当前服务支持 v{SNAPSHOT_SCHEMA_VERSION}；"
            "请联系算法服务升级后再试，不会按旧格式强行计算")
    return ver


def _team_order_to_std(snap: dict, index: int) -> dict:
    """对方计划快照（order_src_city 那套前缀字段）→ 我们的标准订单字段。

    两级校验，故意区分：
    · 键不存在 → 格式问题，报错（字段被改名/丢失时不能静默算）
    · 键存在但值为空 → 业务口径，放行（如 src_city 为空的订单，求解时判无可用路线）
    """
    missing = [f for f in SNAPSHOT_REQUIRED_FIELDS if f not in snap]
    if missing:
        raise SnapshotFormatError(
            f"计划快照第 {index} 条缺少必需字段：{', '.join(missing)}；"
            "字段缺失不会被当作空值计算，请检查快照来源或快照版本")
    empty = [f for f in SNAPSHOT_NON_EMPTY_FIELDS if snap.get(f) in (None, "")]
    if empty:
        raise SnapshotFormatError(
            f"计划快照第 {index} 条的 {'/'.join(empty)} 为空，无法生成决策记录")
    return {
        "order_code": str(snap["order_code"]),
        "available_time": str(snap["available_time"]),
        "src_province": snap.get("order_src_province") or "",
        "src_city": snap.get("order_src_city") or "",
        "src_wh": snap.get("order_src_wh_name") or "",
        "dest_province": snap.get("order_dest_province") or "",
        "dest_city": snap.get("order_dest_city") or "",
        "dest_wh": snap.get("order_dest_wh_name") or "",
        "real_mode": snap.get("order_real_mode") or "",
        "vesselvoyage": snap.get("vesselvoyage") or "",
        "smil_leaving_time": str(snap["smil_leaving_time"]),
        "departure_base": "",
        "arrival_base": "",
        "cost": None if snap.get("cost") in (None, "") else _num(snap.get("cost"), None),
        "src_out_time": snap.get("src_out_time"),
        "dest_in_time": snap.get("dest_in_time"),
    }


def _team_routes_to_std(routes_raw: list[dict]) -> list[dict]:
    """对方路由快照 → 我们的标准路由字段。

    关键映射：对方用 dest_name（目的地仓名）表示整条路线目的地，dest_city 是城市，
    与订单 dest_wh 匹配的必须是 dest_name；混用会导致全部订单匹配不到路线。
    """
    out = []
    for r in routes_raw or []:
        if not r.get("rcd"):
            continue
        segs = []
        for s in (r.get("segments") or []):
            segs.append({
                "tpl": s.get("tpl_code") or s.get("line_code") or "",
                "src_wh": s.get("src_name") or "",
                "src_city": s.get("src_city") or "",
                "dest_wh": s.get("dest_name") or "",
                "dest_city": s.get("dest_city") or "",
                "trans_mode": s.get("trans_mode") or "",
                "otd_days": _num(s.get("otd")),
                "cost": _num(s.get("cost")),
                "kilo": None if s.get("kilo") in (None, "") else _num(s.get("kilo")),
            })
        out.append({
            "rcd": r.get("rcd"), "rc": r.get("rc") or "",
            "src_city": r.get("src_city") or "",
            "dest": r.get("dest_name") or "",
            "trans_mode": r.get("trans_mode") or "",
            "declared_split": "",
            "segments": segs,
        })
    return out


def build_body_from_plan_snapshot(data: dict) -> dict:
    """plan_snapshot 数据源 → 与 json_push 同构的 body（交给执行器统一建模）。

    校验顺序刻意「先版本、再字段、最后才转字段」：任何格式问题都必须在计算前明确报错，
    绝不允许静默跳过字段算出一堆「未安排」——那样调用方会以为是运力问题。
    """
    snapshots = data.get("snapshots") or []
    if not snapshots:
        raise SnapshotFormatError(
            f"计划 {data.get('plan_id')} 的订单快照为空，无法求解")
    versions = {_snapshot_version(s, i + 1) for i, s in enumerate(snapshots)}
    if len(versions) > 1:
        raise SnapshotFormatError(
            f"计划内订单快照版本不一致：{sorted(versions)}，请检查快照来源")

    orders_std = [_team_order_to_std(s, i + 1) for i, s in enumerate(snapshots)]
    routes_std = _team_routes_to_std(data.get("routes") or [])
    if not routes_std:
        raise SnapshotFormatError("该计划的候选路由快照为空，无法求解")
    return {"orders": orders_std, "routes": routes_std, "capacity": {}}


def data_date_range(ds: Dataset | dict) -> str:
    """台账用的数据日期范围摘要。接受 Dataset（P1 调用方）或同构 body dict。"""
    orders = ds.orders if isinstance(ds, Dataset) else ds.get("orders", [])
    dates = []
    for o in orders:
        v = o.available_time if isinstance(ds, Dataset) else o.get("available_time")
        if v is not None:
            dates.append(str(v)[:10])
    return f"{min(dates)}~{max(dates)}" if dates else ""
