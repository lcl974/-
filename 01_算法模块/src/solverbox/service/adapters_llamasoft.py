"""LlamaSoft / LLM Guru 导出表 → 内部 Dataset（data_profile="llamasoft"）。

## 为什么需要这一层

LlamaSoft 的数据模型与我们是**两种范式**：

| | LlamaSoft / LLM Guru | 本内核 |
|---|---|---|
| 网络 | 节点 + 货流 + 运价规则，路径由求解器自己 combinatorial 搜索 | 给定**完整路径集**（RCD→TPL 段链），求解器在路径间分配 |
| 成本 | 按 Asset 的 Per Distance / Per Unit Cost（费率×距离） | 每段**每单固定成本** |
| 时间 | 连续时间 + Service Level | 船期驱动（就绪日、离港截单日） |

所以本适配器做的是「把 LlamaSoft 的**货流 + 节点**翻译成我们能解的形态」：
**每个 (来源节点, 目的地节点) 对生成一条单段路由**（等价于直发 lane），
成本取该单的 Direct Shipping Cost；容量取 Sites 的 Maximum Capacity。

## 覆盖范围（明确边界）

· ✅ 支持：单段直发网络（Source 直接到 Destination），含多期/多产品
· ❌ 不支持：LlamaSoft 自动生成的**多段中转路径**（输入模型里没有路径集，
  只能从它的输出反推，那属于「结果对比」而不是「重新测算」，不在本适配器范围）

## 待确认（不猜，如实标出）

见文件末 _PENDING_CONFIRMATIONS；运行时会以 warnings 形式返回给调用方。
"""
from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path

from solverbox.types import (Dataset, Order, QualityIssue, RoutePlan,
                             TplSegment, _chain_segments, check_import)

from .adapters import DataError

# LlamaSoft 标准导出命名：{prefix}_Shipments_{lang}.xlsx
DEFAULT_FILE_PATTERNS = {
    "shipments": ["_Shipments_zh.xlsx", "_Shipments_en.xlsx"],
    "sites": ["_Sites_zh.xlsx", "_Sites_en.xlsx"],
    "customers": ["_Customers_zh.xlsx", "_Customers_en.xlsx"],
    "rates": ["_Rate_zh.xlsx", "_Rate_en.xlsx"],
}

# 列名中英双语（LlamaSoft 导出语言随项目设置）
COLS = {
    "ship_name": ["Name", "名称"],
    "ship_source": ["Source", "来源地"],
    "ship_dest": ["Destination", "目的地"],
    "ship_product": ["Product", "产品"],
    "ship_mode": ["Mode", "运输方式"],
    "ship_qty": ["Quantity", "数量"],
    "ship_order_date": ["Order Date", "到货时间"],
    "ship_due_date": ["Due Date", "截止时间"],
    "ship_direct_cost": ["Direct Shipping Cost", "直接运输成本"],
    "ship_status": ["Status", "状态"],
    "site_name": ["Name", "名称"],
    "site_city": ["City", "城市"],
    "site_type": ["Type", "类型"],
    "site_max_cap": ["Maximum Capacity", "最大容量"],
    "site_status": ["Status", "状态"],
    "cust_name": ["Name", "名称"],
    "cust_city": ["City", "城市"],
    "cust_status": ["Status", "状态"],
}

_PENDING_CONFIRMATIONS = [
    "航次（vesselvoyage）：LlamaSoft 无此概念，本适配器用 Due Date 充当离港截止时间，"
    "vesselvoyage 留空——口径是否等价需业务确认",
    "数量（Quantity）：本适配器按「1 行 = 1 单」处理，Quantity 未展开成多台/多箱，"
    "若业务要求按台数计数需确认换算规则",
    "成本：仅采用 Direct Shipping Cost；为空的行成本记 0 并计入告警。"
    "若需用 Rate 表（Per Distance Cost × 里程）推算，需先确认里程来源与 Asset 选择规则",
    "多段中转：LlamaSoft 求解器生成的多段路径不在输入模型里，本适配器只支持单段直发",
    "Status=Exclude 的行默认跳过（与 LlamaSoft 自身口径一致），如需纳入请说明",
]


def _pick(row_idx: dict, names: list[str]):
    for n in names:
        if n in row_idx:
            return row_idx[n]
    return None


def _cell(row, idx):
    return None if idx is None or idx >= len(row) else row[idx]


def _dt(v):
    return v if isinstance(v, datetime) else None


def _find_file(base: Path, prefix: str, kind: str) -> Path | None:
    for pat in DEFAULT_FILE_PATTERNS[kind]:
        p = base / f"{prefix}{pat}"
        if p.exists():
            return p
    return None


def _read_table(path: Path, sheet_names: list[str] | None = None) -> list[dict]:
    """读一张 LlamaSoft 导出表 → 行字典列表（表头做 strip）。"""
    import openpyxl
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        ws = wb[wb.sheetnames[0]] if not sheet_names else wb[sheet_names[0]]
        it = ws.iter_rows(values_only=True)
        header = next(it, None)
        if not header:
            return []
        header = [str(h).strip() if h is not None else "" for h in header]
        out = []
        for r in it:
            if r is None or all(v is None for v in r):
                continue
            out.append(dict(zip(header, r)))
        return out
    finally:
        wb.close()


def load_llamasoft(src: dict) -> tuple[dict, dict]:
    """读 LlamaSoft 导出目录 → (与 json_push 同构的 body, meta)。

    src: {"base_dir": 目录, "prefix": 文件名前缀,
          "files": {"shipments": 路径, ...}(可选，覆盖自动探测)}
    """
    base_dir = src.get("base_dir")
    if not base_dir:
        raise DataError("llamasoft 数据源必须给 data_source.base_dir（导出表所在目录）")
    base = Path(base_dir)
    if not base.is_dir():
        raise DataError(f"data_source.base_dir 不存在：{base_dir}")
    prefix = src.get("prefix") or ""

    files = dict(src.get("files") or {})
    for kind, pats in DEFAULT_FILE_PATTERNS.items():
        if files.get(kind):
            continue
        found = _find_file(base, prefix, kind) if prefix else None
        if found is None and prefix == "":
            # 无前缀时按目录里唯一匹配的文件猜
            cands = [p for pat in pats for p in base.glob(f"*{pat}")]
            found = cands[0] if len(cands) == 1 else None
        if found:
            files[kind] = str(found)

    if not files.get("shipments"):
        raise DataError(
            f"在 {base_dir} 找不到 Shipments 表（期望 {prefix}_Shipments_zh.xlsx 或 _en.xlsx）；"
            "请用 data_source.files.shipments 显式指定")

    ship_rows = _read_table(Path(files["shipments"]))
    if not ship_rows:
        raise DataError("Shipments 表为空")

    # 节点 → 城市（Sites 与 Customers 合并；两者同名不同类，按名字建索引）
    city_of: dict[str, str] = {}
    node_meta: dict[str, dict] = {}
    # COLS 的键前缀：sites → site_*，customers → cust_*
    for kind, key_prefix in (("sites", "site"), ("customers", "cust")):
        path = files.get(kind)
        if not path:
            continue
        for row in _read_table(Path(path)):
            nm_col = next((c for c in COLS[f"{key_prefix}_name"] if c in row), None)
            if not nm_col:
                continue
            name = str(row.get(nm_col) or "").strip()
            if not name:
                continue
            city_col = next((c for c in COLS[f"{key_prefix}_city"] if c in row), None)
            if city_col and row.get(city_col):
                city_of[name] = str(row[city_col]).strip()
            if kind == "sites":
                cap_col = next((c for c in COLS["site_max_cap"] if c in row), None)
                typ_col = next((c for c in COLS["site_type"] if c in row), None)
                node_meta[name] = {
                    "type": str(row.get(typ_col) or "") if typ_col else "",
                    "max_capacity": row.get(cap_col) if cap_col else None,
                }

    # Order Date（就绪日）在我们的内核里是必需项：没有它无法排程。
    # LlamaSoft 项目常有整列留空（实测无锡大同 163 行全空），所以不猜、不外推，
    # 由调用方通过 data_source.default_order_date 显式指定；没指定就明确报错。
    default_order_date = src.get("default_order_date")
    default_dt = None
    if default_order_date:
        try:
            default_dt = datetime.fromisoformat(str(default_order_date))
        except ValueError:
            raise DataError(
                f"data_source.default_order_date={default_order_date!r} 不是合法日期"
                "（要求 YYYY-MM-DD 或 ISO 8601）") from None

    warnings: list[str] = []
    orders: list[dict] = []
    lanes: dict[tuple[str, str], dict] = {}
    skipped_excluded = 0
    missing_city = 0
    missing_due = 0
    zero_cost = 0
    filled_order_date = 0
    missing_order_date = 0

    for i, row in enumerate(ship_rows, start=2):
        def col(key):
            return next((c for c in COLS[key] if c in row), None)

        status_col = col("ship_status")
        if status_col and str(row.get(status_col) or "").strip().lower() == "exclude":
            skipped_excluded += 1
            continue
        name_col = col("ship_name")
        code = str(row.get(name_col) or "").strip() if name_col else ""
        if not code:
            raise DataError(f"Shipments 第 {i} 行没有 Name（订单标识），无法建订单")
        src_col, dst_col = col("ship_source"), col("ship_dest")
        src = str(row.get(src_col) or "").strip() if src_col else ""
        dst = str(row.get(dst_col) or "").strip() if dst_col else ""
        if not src or not dst:
            raise DataError(f"Shipments 第 {i} 行（{code}）Source/Destination 为空")

        order_dt = _dt(row.get(col("ship_order_date"))) if col("ship_order_date") else None
        if order_dt is None and default_dt is not None:
            order_dt = default_dt
            filled_order_date += 1
        elif order_dt is None:
            missing_order_date += 1
        due_dt = _dt(row.get(col("ship_due_date"))) if col("ship_due_date") else None
        if due_dt is None:
            missing_due += 1
        cost_raw = row.get(col("ship_direct_cost")) if col("ship_direct_cost") else None
        try:
            direct_cost = float(cost_raw) if cost_raw not in (None, "") else None
        except (TypeError, ValueError):
            direct_cost = None
        if direct_cost is None:
            zero_cost += 1

        src_city = city_of.get(src, "")
        dst_city = city_of.get(dst, "")
        if not src_city or not dst_city:
            missing_city += 1

        orders.append({
            "order_code": code,
            "available_time": _iso(order_dt),
            "src_province": "", "src_city": src_city, "src_wh": src,
            "dest_province": "", "dest_city": dst_city, "dest_wh": dst,
            "real_mode": str(row.get(col("ship_mode")) or "") if col("ship_mode") else "",
            # LlamaSoft 无航次概念：留空，deadline 由 due date 承担（待确认）
            "vesselvoyage": "",
            "smil_leaving_time": _iso(due_dt),
            "departure_base": "", "arrival_base": "",
            "cost": direct_cost,
            "src_out_time": None, "dest_in_time": None,
        })
        key = (src, dst)
        if key not in lanes:
            lanes[key] = {"cost": direct_cost, "codes": 0}
        else:
            # 同一 lane 内取出现过的最大成本（保守：不让估算偏低），并计数
            if direct_cost is not None and (lanes[key]["cost"] is None or direct_cost > lanes[key]["cost"]):
                lanes[key]["cost"] = direct_cost
        lanes[key]["codes"] += 1

    if not orders:
        raise DataError("Shipments 全部被过滤（Status=Exclude）或为空，没有可求解订单")
    if missing_order_date:
        raise DataError(
            f"{missing_order_date} 条订单缺 Order Date（就绪日），内核无法排程。"
            "LlamaSoft 的 Order Date 常整列留空——请用 data_source.default_order_date "
            "显式指定一个就绪日（不猜、不外推），或先补齐源数据")
    if filled_order_date:
        warnings.append(
            f"{filled_order_date} 条订单无 Order Date，已按 data_source.default_order_date "
            f"={default_order_date} 填充（此为调用方指定值，非推算）")
    if missing_due:
        warnings.append(f"{missing_due} 条订单缺 Due Date（将成为无截止时间的订单）")
    if zero_cost:
        warnings.append(f"{zero_cost} 条订单无 Direct Shipping Cost，lane 成本按 0 计（不猜费率）")
    if missing_city:
        warnings.append(f"{missing_city} 条订单的起讫节点在 Sites/Customers 里找不到城市，"
                        "已留空（这类订单通常会被判「无可用路线」）")
    if skipped_excluded:
        warnings.append(f"跳过 Status=Exclude 的 {skipped_excluded} 行（与 LlamaSoft 口径一致）")

    # 每个 (source, dest) 生成一条单段路由
    routes = []
    for (src, dst), info in lanes.items():
        src_city = city_of.get(src, "")
        dst_city = city_of.get(dst, "")
        if not src_city or not dst_city:
            continue          # 无城市无法建可用路线，跳过（已在 warnings 说明）
        rcd = f"LS_{src}__{dst}"
        routes.append({
            "rcd": rcd, "rc": rcd, "src_city": src_city, "dest": dst,
            "trans_mode": "", "declared_split": "1",
            "segments": [{
                "tpl": f"{rcd}_SEG1", "src_wh": src, "src_city": src_city,
                "dest_wh": dst, "dest_city": dst_city, "trans_mode": "",
                "otd_days": 0.0, "cost": info["cost"] or 0.0, "kilo": None,
            }],
        })
    if not routes:
        raise DataError(
            "没有任何可用路线：所有订单的起讫节点都缺城市信息。"
            "请确认 Sites/Customers 表已提供并含 City 列")

    # 容量：Sites 的 Maximum Capacity（有值才带）
    node_capacity = []
    for name, meta in node_meta.items():
        cap = meta.get("max_capacity")
        if cap in (None, "", 0):
            continue
        try:
            node_capacity.append({"base": "", "node_class": meta.get("type") or "",
                                  "node_name": name, "capacity": float(cap)})
        except (TypeError, ValueError):
            continue

    body = {"orders": orders, "routes": routes,
            "capacity": {"station_capacity": [], "node_capacity": node_capacity}}
    meta_out = {
        "profile": "llamasoft",
        "files": {k: os.path.basename(v) for k, v in files.items() if v},
        "orders": len(orders), "lanes": len(lanes), "routes": len(routes),
        "node_capacity": len(node_capacity),
        "skipped_excluded": skipped_excluded,
        "warnings": warnings,
        "pending_confirmations": _PENDING_CONFIRMATIONS,
    }
    return body, meta_out


def _iso(v: datetime | None) -> str | None:
    return v.isoformat(sep=" ") if isinstance(v, datetime) else None
