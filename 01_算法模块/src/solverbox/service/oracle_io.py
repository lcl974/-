"""Oracle 读写适配（P2）：v2_oracle 取数 + 三张表写库。

取数配方沿 v2 已验证链路（规范 5.1）：
· 订单 = JY_VIEW_ORDER（视图无运费列，订单 cost 恒 None——内核不依赖订单成本，无影响）
· 路由 = JY_VIEW_ROUTE（结构+LINE_ORDER 段序权威）
· 成本 = JY_BASE_ROUTE_INFO WHERE TYPE='tpl'（TPL_CODE→KILO/OTD/COST 补进段；视图无成本列）
· 容量 = JY_BASE_POINT_CAPACITY + JY_BASE_LINE_CAPACITY 原始行直递（2026-12-04 第 3 块起）：
  四桶分类、异常闸隔离与生效统计在求解进程统一做（solverbox.capacity_gate），本模块不再自己分桶

写库照 Team 版做法（database_oracle/worker/service 原口径，不自创）：
· 应用层 SELECT SEQ.NEXTVAL FROM dual 取号，再显式带 id 插入（无触发器）
· 领取 = UPDATE→RUNNING + lease_token/lease_until；提交结果前凭令牌原子抢占，
  抢不到（被取消/租约易主）就丢弃结果；失败 UPDATE FAILED 带人话 error；取消清租约
· 一次任务一个事务：RUN 插入 → DECISION executemany → TASK 置 SUCCEEDED

红线：只写 JY_BASE_TASK / JY_BASE_RUN / JY_BASE_DECISION 三张表
（plan 由调用方建、allocation/audit 由 Team 版负责）；DSN 只从环境变量读。
"""
from __future__ import annotations

import json
import os
import secrets
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

from .contracts import MODE_OUT, REASON_OUT

# ── 默认取数对象（可被请求 data_source.view 覆盖）──────────────────
ORDERS_VIEW = "OMNI.JY_VIEW_ORDER"
ROUTES_VIEW = "OMNI.JY_VIEW_ROUTE"
RATES_VIEW = "OMNI.JY_BASE_ROUTE_INFO"
POINT_CAP_VIEW = "OMNI.JY_BASE_POINT_CAPACITY"

TRAINS_TO_VEHICLES = 290   # 站台运能：1 列 = 290 台（口径与内核一致）
FETCH_TIMEOUT_MS = 120_000   # 规范 5.1：单次拉取超时 120 秒

# 业务对象 schema（表/序列的真实 owner——TMS_TEST 连接账号自己 schema 里没有这些对象）
SCHEMA = os.environ.get("SOLVERBOX_ORACLE_SCHEMA", "OMNI")


def _t(name: str) -> str:
    return f"{SCHEMA}.{name}"

# 默认 field_map：键=我们的标准字段名（types 契约），值=视图列名（规范 5.1 语义）
ORDER_FIELD_MAP = {
    "order_code": "CODE", "available_time": "AVIABLED_TIME",
    "src_province": "SRC_PROVINCE", "src_city": "SRC_CITY", "src_wh": "SRC_WH",
    "dest_province": "DEST_PROVINCE", "dest_city": "DEST_CITY", "dest_wh": "DEST_WH",
    "real_mode": "REAL_MODE", "vesselvoyage": "VESSELVOYAGE",
    "smil_leaving_time": "SMIL_LEAVING_TIME",
    "src_out_time": "VEHICLE_OUT_SRC_TIME", "dest_in_time": "VEHICLE_IN_DEST_TIME",
}
ROUTE_FIELD_MAP = {
    "rc": "RC", "rcd": "RCD",
    "src_city": "RCD_SRC_CITY", "dest": "RCD_DEST",
    "trans_mode": "RCD_TRANS_MODE", "declared_split": "RCD_SPLIT_NUMBER",
    "tpl": "TPL", "tpl_src_city": "TPL_SRC_CITY", "tpl_src_wh": "TPL_SRC_WH",
    "tpl_dest_city": "TPL_DEST_CITY", "tpl_dest_wh": "TPL_DEST_WH",
    "tpl_trans_mode": "TPL_TRANS_MODE", "line_order": "LINE_ORDER",
}
RATE_FIELD_MAP = {"tpl": "TPL_CODE", "kilo": "KILO", "otd_days": "OTD", "cost": "COST"}


class OracleError(RuntimeError):
    """Oracle 取数/写库失败 → HTTP 502 或任务 FAILED，message 给人话。"""


def _dsn_env() -> str:
    dsn = os.environ.get("SOLVERBOX_ORACLE_DSN")
    if not dsn:
        raise OracleError("环境变量 SOLVERBOX_ORACLE_DSN 未配置（格式 user:password@host:port/service）")
    return dsn


def _init_thick(oracledb) -> None:
    """11g 及以下必须 thick 模式（thin 只支持 12.1+）——lib_dir 来自
    SOLVERBOX_ORACLE_LIB_DIR；未配置时尝试 oracledb 自身的客户端发现。"""
    lib = os.environ.get("SOLVERBOX_ORACLE_LIB_DIR")
    if lib:
        oracledb.init_oracle_client(lib_dir=lib)
    else:
        try:
            oracledb.init_oracle_client()      # PATH 里有 instantclient 时可用
        except Exception:
            pass    # 已初始化过 / 无客户端：留给 connect 报明确错误


def _split_dsn(dsn: str) -> tuple[str, str, str]:
    """user:password@host:port/service → (user, password, dsn)。

    口径照 Team 版 database_oracle._split_dsn：冒号分隔密码、rpartition("@")；
    兼容 oracle:// 前缀与规范 10.1 的斜杠写法（user/password@...，取首个 / 前）。"""
    raw = dsn
    if raw.lower().startswith("oracle://"):
        raw = raw[len("oracle://"):]
    cred, _, target = raw.rpartition("@")
    if cred.count(":") >= 1 and "/" not in cred.split(":")[0]:
        user, _, password = cred.partition(":")          # Team 版：user:password
    else:
        user, _, password = cred.partition("/")          # 规范示例：user/password
    if not (user and password and target):
        raise OracleError("SOLVERBOX_ORACLE_DSN 格式应为 user:password@host:port/service")
    return user, password, target


def _connect(read_only: bool = True):
    import oracledb
    _init_thick(oracledb)
    oracledb.defaults.fetch_lobs = False           # CLOB 读回字符串（Team 版同款）
    oracledb.defaults.fetch_timestamps = True      # TIMESTAMP 读回 datetime
    user, password, target = _split_dsn(_dsn_env())
    conn = oracledb.connect(user=user, password=password, dsn=target)
    conn.call_timeout = FETCH_TIMEOUT_MS
    return conn


# ── 读连接池（2026-11-25 性能优化）────────────────────────────────────
# 实测：thick 模式下**每次建连 0.54 秒**，而一次 plan_snapshot 只读一遍库——
# 建连就占了读库阶段约四分之一。改成进程内单例连接池后 acquire 只要 0.004 秒。
# 池只用于**只读**查询；写库仍走 OracleWriter 的单条串行连接（避免锁表）。
_POOL = None
_POOL_LOCK = threading.Lock()
POOL_MAX = int(os.environ.get("SOLVERBOX_ORACLE_POOL_MAX", "5"))
# 单次抓取行数：pulp 默认 100 时，10,864 行 CLOB 要 1.38s；调到 5000 降到 0.80s
FETCH_ARRAYSIZE = int(os.environ.get("SOLVERBOX_ORACLE_ARRAYSIZE", "5000"))


def _pool():
    global _POOL
    if _POOL is None:
        with _POOL_LOCK:
            if _POOL is None:
                import oracledb
                _init_thick(oracledb)
                oracledb.defaults.fetch_lobs = False
                oracledb.defaults.fetch_timestamps = True
                user, password, target = _split_dsn(_dsn_env())
                _POOL = oracledb.create_pool(user=user, password=password, dsn=target,
                                             min=1, max=POOL_MAX, increment=1)
    return _POOL


@contextmanager
def _read_conn():
    """从池里借一条只读连接（退出时归还）。池不可用时回退到新建连接。"""
    pool = _pool()
    with pool.acquire() as conn:
        conn.call_timeout = FETCH_TIMEOUT_MS
        yield conn


def _cursor(conn):
    cur = conn.cursor()
    cur.arraysize = FETCH_ARRAYSIZE
    return cur


def _date_filter(conds: list[str], binds: dict, flt: dict, col: str) -> None:
    if not flt:
        return
    if flt.get("date_from"):
        binds["d_from"] = str(flt["date_from"])
        conds.append(f"{col} >= :d_from")
    if flt.get("date_to"):
        binds["d_to"] = str(flt["date_to"]) + " 23:59:59"
        conds.append(f"{col} <= :d_to")


def fetch_payload(data_source: dict) -> dict:
    """按 data_source 取数 → 与 json_push 同构的 body dict（复用 P1 适配/核查链）。"""
    import oracledb

    src = data_source or {}
    orders_cfg = src.get("orders") or {}
    routes_cfg = src.get("routes") or {}
    fm_o = {**(ORDER_FIELD_MAP), **(orders_cfg.get("field_map") or {})}
    fm_r = {**(ROUTE_FIELD_MAP), **(routes_cfg.get("field_map") or {})}
    orders_view = orders_cfg.get("view") or ORDERS_VIEW
    routes_view = routes_cfg.get("view") or ROUTES_VIEW

    with _read_conn() as conn:
        # ── 订单 ──
        cols = sorted(fm_o.items(), key=lambda kv: kv[1])   # 稳定列序
        sql = f"SELECT {', '.join(c for _, c in cols)} FROM {orders_view}"
        conds, binds = [], {}
        _date_filter(conds, binds, orders_cfg.get("filter") or {}, fm_o["available_time"])
        if conds:
            sql += " WHERE " + " AND ".join(conds)
        cur = _cursor(conn)
        cur.execute(sql, binds)
        raw = [dict(zip([c for _, c in cols], r)) for r in cur.fetchall()]
        orders = [{std: row[col] for std, col in cols} for row in raw]
        if not orders:
            raise OracleError(f"订单视图 {orders_view} 按条件取到 0 行——请检查 filter/视图数据")
        orders_fetch_meta = {"view": orders_view, "rows": len(orders)}

        # ── 路由（LINE_ORDER 为段序权威，排序在 SQL 侧完成）──
        rcols = sorted(fm_r.items(), key=lambda kv: kv[1])
        cur.execute(f"SELECT {', '.join(c for _, c in rcols)} FROM {routes_view} "
                    f"ORDER BY {fm_r['rcd']}, {fm_r['line_order']}")
        routes: dict[str, dict] = {}
        for r in cur.fetchall():
            row = dict(zip([c for _, c in rcols], r))
            std = {k: row.get(v) for k, v in fm_r.items()}
            rp = routes.setdefault(str(std["rcd"]), {
                "rcd": std["rcd"], "rc": std["rc"], "src_city": std["src_city"],
                "dest": std["dest"], "trans_mode": std["trans_mode"],
                "declared_split": str(std["declared_split"] or ""), "segments": []})
            rp["segments"].append({
                "tpl": std["tpl"], "src_wh": std["tpl_src_wh"], "src_city": std["tpl_src_city"],
                "dest_wh": std["tpl_dest_wh"], "dest_city": std["tpl_dest_city"],
                "trans_mode": std["tpl_trans_mode"],
                # 视图无成本/时效列，先置 0，rates（JY_BASE_ROUTE_INFO）随后按 TPL 补
                "otd_days": 0.0, "cost": 0.0, "kilo": None,
            })
        routes_fetch_meta = {"view": routes_view, "rcds": len(routes)}

        # ── 成本（rates 视图缺省 = JY_BASE_ROUTE_INFO TYPE='tpl'；请求 rates.view 可覆盖）──
        rates_cfg = src.get("rates") or {}
        cost_meta = {"view": None, "tpls": 0, "missing": 0}
        if rates_cfg.get("view", RATES_VIEW):
            rate_view = rates_cfg.get("view") or RATES_VIEW
            fm_p = {**(RATE_FIELD_MAP), **(rates_cfg.get("field_map") or {})}
            # TYPE='tpl' 过滤只对默认价格表加（注释口径与实现一致，防未来混入其他 TYPE）；
            # 请求显式覆盖的视图不加——它可能没有 TYPE 列，口径由请求方自己负责。
            type_filter = " WHERE UPPER(TYPE) = 'TPL'" if rate_view.upper() == RATES_VIEW.upper() else ""
            cur.execute(f"SELECT {fm_p['tpl']}, {fm_p['kilo']}, {fm_p['otd_days']}, {fm_p['cost']} "
                        f"FROM {rate_view}{type_filter}")
            costs = {str(r[0]): (r[1], r[2], r[3]) for r in cur.fetchall()}
            missing = 0
            for rp in routes.values():
                for seg in rp["segments"]:
                    c = costs.get(str(seg["tpl"]))
                    if c:
                        seg["kilo"] = float(c[0]) if c[0] is not None else None
                        seg["otd_days"] = float(c[1]) or 0.0
                        seg["cost"] = float(c[2]) or 0.0
                    else:
                        missing += 1
            cost_meta = {"view": rate_view, "tpls": len(costs), "missing": missing}

        # ── 容量（可选）：点/线表原始行直递，四桶分类与异常闸在求解进程统一做 ──
        # （capacity_gate.apply_capacity_block，第 3 块 2026-12-04；这里不自己分桶，
        #   避免与 8765 业务桥两套口径）
        cap_cfg = src.get("capacity") or {}
        cap_meta = {"view": None, "point_rows": 0, "line_rows": 0,
                    "note": "点/线表原始行直递，分类与隔离清单见 run 的 capacity_gate"}
        if cap_cfg.get("view", POINT_CAP_VIEW) or cap_cfg.get("include"):
            cap_view = cap_cfg.get("view") or POINT_CAP_VIEW
            cur.execute(f"SELECT ID, NODE_NAME, NODE_TYPE, CAPACITY_CATEGORY, CAPACITY_UNIT, "
                        f"CAPACITY_VALUE, CAPACITY_PER_UNIT, CAPACITY, CITY_NAME, REMARK "
                        f"FROM {cap_view} WHERE COALESCE(IS_DISABLED,0)<>1")
            cols = [d[0] for d in cur.description]
            raw_point = [dict(zip(cols, r)) for r in cur.fetchall()]
            raw_line: list[dict] = []
            try:
                cur.execute(f"SELECT ID, RC_CODE, RCD_CODE, TPL_CODE, TRANS_MODE, "
                            f"CAPACITY_VALUE, CAPACITY_PER_UNIT, CAPACITY, START_DATE, REMARK "
                            f"FROM {_t('JY_BASE_LINE_CAPACITY')} WHERE COALESCE(IS_DISABLED,0)<>1")
                lcols = [d[0] for d in cur.description]
                raw_line = [dict(zip(lcols, r)) for r in cur.fetchall()]
            except Exception as e:                     # noqa: BLE001 —— 线表缺/不可读不阻塞点表
                cap_meta["line_error"] = str(e)[:200]
            cap_meta.update({"view": cap_view, "point_rows": len(raw_point),
                             "line_rows": len(raw_line)})
            capacity_block = {"raw_point_rows": raw_point, "raw_line_rows": raw_line}

        # 容量开关关闭时给空块：solve 侧 apply_capacity_block 会如实报告「无源数据、无闸生效」
        capacity_block = locals().get("capacity_block") or {"raw_point_rows": [], "raw_line_rows": []}
        body = {
            "orders": orders,
            "routes": list(routes.values()),
            "capacity": capacity_block,
            "_fetch_meta": {"orders": orders_fetch_meta, "routes": routes_fetch_meta,
                            "costs": cost_meta, "capacity": cap_meta},
        }
        return body


# ── 计划订单快照：2026-12-17 主工程把 JY_BASE_PLAN_ORDER.SNAPSHOT(CLOB) 拆成了 20 个字段头 ──
# ⚠ 列清单 / 键名 / 时间口径必须与主工程 `omniroute-backend/src/omniroute/plan_order_cols.py`
#   的 COLUMNS 一致（两个工程是独立的包，没法互相 import，改动要两边同步）。
_SNAPSHOT_COLUMNS = (
    "VIN", "SRC_PROVINCE", "SRC_CITY", "SRC_WH",
    "DEST_PROVINCE", "DEST_CITY", "DEST_WH",
    "REAL_MODE", "VESSEL_VOYAGE",
    "AVAILABLE_TIME", "SMIL_LEAVING_TIME", "REQUEST_ENTRY_TIME",
    "REQUEST_PORT_TIME", "SRC_OUT_TIME", "DEST_IN_TIME",
    "COST", "COST_SOURCE", "ORDER_STATE", "OMNI_SOURCE",
)
_SNAPSHOT_FIELDS = ("ORDER_CODE",) + _SNAPSHOT_COLUMNS
_SNAPSHOT_SELECT = ", ".join(_SNAPSHOT_FIELDS)
_CST = timezone(timedelta(hours=8))


def _iso_cst(value):
    """TIMESTAMP 列读回是 naive datetime（库里按北京时间存），补回 +08:00。"""
    if value is None or isinstance(value, str):
        return value
    if value.tzinfo is None:
        value = value.replace(tzinfo=_CST)
    return value.astimezone(_CST).isoformat()


def _snapshot_dict(row) -> dict:
    """一行（ORDER_CODE + 20 列）→ 与原 SNAPSHOT JSON 同形的订单快照 dict。"""
    m = dict(zip(_SNAPSHOT_FIELDS, row))
    return {
        "order_code": m["ORDER_CODE"],
        "vin": m["VIN"],
        "order_src_province": m["SRC_PROVINCE"],
        "order_src_city": m["SRC_CITY"],
        "order_src_wh_name": m["SRC_WH"],
        "order_dest_province": m["DEST_PROVINCE"],
        "order_dest_city": m["DEST_CITY"],
        "order_dest_wh_name": m["DEST_WH"],
        "order_real_mode": m["REAL_MODE"],
        "vesselvoyage": m["VESSEL_VOYAGE"],
        "available_time": _iso_cst(m["AVAILABLE_TIME"]),
        "smil_leaving_time": _iso_cst(m["SMIL_LEAVING_TIME"]),
        "requestentrytime": _iso_cst(m["REQUEST_ENTRY_TIME"]),
        "requestporttime": _iso_cst(m["REQUEST_PORT_TIME"]),
        "src_out_time": _iso_cst(m["SRC_OUT_TIME"]),
        "dest_in_time": _iso_cst(m["DEST_IN_TIME"]),
        "cost": m["COST"],
        "cost_source": m["COST_SOURCE"],
        "order_state": m["ORDER_STATE"],
        "omni_source": m["OMNI_SOURCE"],
    }


def _fetch_snapshot_rows(plan_id: int, lo: str | None = None,
                         hi: str | None = None) -> list[tuple]:
    cond, binds = "PLAN_ID = :1", [plan_id]
    if lo:
        cond += " AND ORDER_CODE >= :2"
        binds.append(lo)
    if hi:
        cond += f" AND ORDER_CODE < :{len(binds) + 1}"
        binds.append(hi)
    with _read_conn() as conn:
        cur = _cursor(conn)
        cur.execute(f"SELECT {_SNAPSHOT_SELECT} FROM {_t('JY_BASE_PLAN_ORDER')} "
                    f"WHERE {cond} ORDER BY ORDER_CODE", binds)
        return [_snapshot_dict(row) for row in cur.fetchall()]


def _fetch_all_snapshots(plan_id: int) -> list[dict]:
    """取全量订单快照（单次范围查询 + 大批量抓取）。

    分片并发实验结论（2026-11-25，10,864 行 CLOB，见 docs）：
    单连接 0.95s vs 4 片并发 0.84s——看似更快，但分片要额外做 COUNT + 取分位点两次
    往返，端到端实测反而比单次查询慢（1.24s vs 1.11s）。**故不采用分片**，保持单查询。
    """
    return _fetch_snapshot_rows(plan_id)


def fetch_plan_snapshot(plan_id: int) -> dict:
    """plan_snapshot 数据源：读计划快照 + 该计划任务的候选路由。

    数据来源（2026-11-24 主人定，不新建视图）：
    · 订单 ← OMNI.JY_BASE_PLAN_ORDER（PLAN_ID / ORDER_CODE + 20 个快照字段头，
      2026-12-17 起 SNAPSHOT CLOB 已拆列，列口径同主工程 plan_order_cols.py）
    · 路由 ← 该计划最近一条 JY_BASE_TASK.PARAMETERS 里的 routes 快照
    快照与路由都在 OMNI 这个精简访问层，读它不算脏数据。
    """
    # 2026-12-17：快照已是 20 个字段头，读出来直接就是 dict（不再有 CLOB 要 json.loads）
    snapshots = _fetch_all_snapshots(plan_id)
    with _read_conn() as conn:
        cur = _cursor(conn)
        if not snapshots:
            raise OracleError(
                f"计划 {plan_id} 没有订单快照（JY_BASE_PLAN_ORDER 无记录）——"
                "请确认该计划已在对方系统中创建并纳入订单")

        # 路由：取该计划最近一次求解任务里的路由快照
        cur.execute(
            f"SELECT PARAMETERS FROM {_t('JY_BASE_TASK')} "
            "WHERE PLAN_ID = :1 AND PARAMETERS IS NOT NULL ORDER BY ID DESC", [plan_id])
        routes = []
        for (clob,) in cur.fetchall():
            raw = clob.read() if hasattr(clob, "read") else clob
            try:
                params = json.loads(raw)
            except (TypeError, json.JSONDecodeError):
                continue
            if params.get("routes"):
                routes = params["routes"]
                break
        if not routes:
            raise OracleError(
                f"计划 {plan_id} 找不到候选路由快照（该计划还没有过求解任务记录）——"
                "请先在对方系统里对该计划发起一次求解，或改用 v2_oracle 数据源")
        return {"plan_id": plan_id, "snapshots": snapshots, "routes": routes}


# ── 写库（三张表，Team 版口径）─────────────────────────────────────
def _next_id(cur, seq: str) -> int:
    cur.execute(f"SELECT {_t(seq)}.NEXTVAL FROM dual")
    return cur.fetchone()[0]


class OracleWriter:
    """三张表串行写（规范 7.2：写库单独 1 条连接，避免锁表）。线程安全靠内部锁。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._conn = None

    def _c(self):
        if self._conn is None:
            self._conn = _connect(read_only=False)
        return self._conn

    def close(self):
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception:
                    pass
                self._conn = None

    def create_task(self, plan_id: int, parameters: dict,
                    claim_token: str | None = None, lease_s: int = 3600) -> int:
        """JY_BASE_TASK 建任务行（SEQ 取号）。返回 Oracle task id。

        claim_token 不为空时**直接建为 RUNNING 并自持租约**——用于「结果覆盖法」：
        对方环境的 worker 只扫 QUEUED，若我们建 QUEUED 会被它抢走算一遍 baseline。
        插入即 RUNNING，中间没有可被抢的窗口。
        """
        with self._lock:
            conn = self._c()
            cur = conn.cursor()
            tid = _next_id(cur, "SEQ_JY_BASE_TASK")
            now = datetime.now()
            if claim_token:
                cur.execute(
                    f"INSERT INTO {_t('JY_BASE_TASK')} (ID, PLAN_ID, STATUS, PARAMETERS, ATTEMPTS, "
                    "LEASE_TOKEN, LEASE_UNTIL, CREATE_TIME, UPDATE_TIME) "
                    "VALUES (:1, :2, 'RUNNING', :3, 1, :4, :5, :6, :6)",
                    [tid, plan_id, json.dumps(parameters, ensure_ascii=False), claim_token,
                     now + timedelta(seconds=lease_s), now])
            else:
                cur.execute(
                    f"INSERT INTO {_t('JY_BASE_TASK')} (ID, PLAN_ID, STATUS, PARAMETERS, ATTEMPTS, "
                    "CREATE_TIME, UPDATE_TIME) VALUES (:1, :2, 'QUEUED', :3, 0, :4, :5)",
                    [tid, plan_id, json.dumps(parameters, ensure_ascii=False), now, now])
            conn.commit()
            return tid

    def claim(self, task_db_id: int, token: str, lease_s: int = 300) -> bool:
        """QUEUED → RUNNING + 租约（多 worker 竞争下原子：只认 QUEUED 态）。

        注意 oracledb 的 execute() 返回 None（不像 sqlite3），影响行数读 cur.rowcount。"""
        with self._lock:
            conn = self._c()
            cur = conn.cursor()
            now = datetime.now()
            cur.execute(
                f"UPDATE {_t('JY_BASE_TASK')} SET STATUS='RUNNING', ATTEMPTS=ATTEMPTS+1, "
                "LEASE_TOKEN=:1, LEASE_UNTIL=:2, UPDATE_TIME=:3 "
                "WHERE ID=:4 AND STATUS='QUEUED'",
                [token, now + timedelta(seconds=lease_s), now, task_db_id])
            changed = cur.rowcount
            conn.commit()
            return bool(changed)

    @staticmethod
    def _order_snapshots(cur, plan_id: int) -> dict[str, dict]:
        """读该计划的订单快照（order_code → snapshot dict），用于合并进 decision payload。"""
        try:
            cur.execute(
                f"SELECT {_SNAPSHOT_SELECT} FROM {_t('JY_BASE_PLAN_ORDER')} WHERE PLAN_ID = :1",
                [plan_id])
            out = {}
            for row in cur.fetchall():
                snap = _snapshot_dict(row)
                out[str(snap["order_code"])] = snap
            return out
        except Exception:
            return {}

    def cancel(self, task_db_id: int) -> bool:
        """照 Team 版：清租约置 CANCELLED，worker 凭令牌抢占不到就丢结果。"""
        with self._lock:
            conn = self._c()
            cur = conn.cursor()
            cur.execute(
                f"UPDATE {_t('JY_BASE_TASK')} SET STATUS='CANCELLED', ERROR='CANCELLED_BY_USER', "
                "LEASE_TOKEN=NULL, LEASE_UNTIL=NULL, UPDATE_TIME=:1 "
                "WHERE ID=:2 AND STATUS IN ('QUEUED','RUNNING')",
                [datetime.now(), task_db_id])
            changed = cur.rowcount
            conn.commit()
            return bool(changed)

    def write_success(self, task_db_id: int, plan_id: int, token: str,
                      summary: dict, parameters: dict,
                      decision_rows: list[tuple[int, str, str, str]],
                      point_plan: bool = False) -> int | None:
        """提交结果：凭令牌原子抢占 → RUN 插入 → DECISION 批插 → TASK SUCCEEDED。

        抢不到（被取消/租约易主）返回 None 并丢弃结果（Team 版同款语义）。
        写失败整笔回滚 + TASK 置 FAILED。

        point_plan=True 时同一事务里把 plan 指向本 run 并置 READY（结果覆盖法用）——
        否则页面仍显示对方 worker 算出来的那一版。"""
        with self._lock:
            conn = self._c()
            cur = conn.cursor()
            now = datetime.now()
            try:
                run_id = _next_id(cur, "SEQ_JY_BASE_RUN")
                cur.execute(
                    f"UPDATE {_t('JY_BASE_TASK')} SET STATUS='SUCCEEDED', RUN_ID=:1, "
                    "UPDATE_TIME=:2, LEASE_UNTIL=NULL "
                    "WHERE ID=:3 AND STATUS='RUNNING' AND LEASE_TOKEN=:4",
                    [run_id, now, task_db_id, token])
                claimed = cur.rowcount
                if not claimed:
                    conn.rollback()
                    return None      # 已被取消或租约易主 → 丢结果
                cur.execute(
                    f"INSERT INTO {_t('JY_BASE_RUN')} (ID, PLAN_ID, TASK_ID, SUMMARY, PARAMETERS, CREATE_TIME) "
                    "VALUES (:1, :2, :3, :4, :5, :6)",
                    [run_id, plan_id, task_db_id,
                     json.dumps(summary, ensure_ascii=False),
                     json.dumps(parameters, ensure_ascii=False), now])
                # Team 的 decision 结构是 {**订单快照, ...决策字段}，页面「订单 CODE / 航次 /
                # 起点城市 / 目的地」直接读订单快照里的字段。只写决策字段会整列空白
                # （2026-11-25 方案C 实测），所以这里把计划里的订单快照合并进来。
                snaps = self._order_snapshots(cur, plan_id)
                merged = []
                for (_zero, code, status, payload_json) in decision_rows:
                    try:
                        dec = json.loads(payload_json)
                    except (TypeError, json.JSONDecodeError):
                        dec = {}
                    base = snaps.get(code) or {}
                    merged.append((run_id, code, status,
                                   json.dumps({**base, **dec}, ensure_ascii=False)))
                cur.executemany(
                    f"INSERT INTO {_t('JY_BASE_DECISION')} (RUN_ID, ORDER_CODE, STATUS, PAYLOAD) "
                    "VALUES (:1, :2, :3, :4)", merged)
                if point_plan:
                    # 让计划页指向这次的 run（对方 worker 写的那版就不再被显示）
                    cur.execute(
                        f"UPDATE {_t('JY_BASE_PLAN')} SET CURRENT_RUN_ID=:1, STATUS='READY', "
                        "REVISION=REVISION+1, UPDATE_TIME=:2 WHERE ID=:3",
                        [run_id, now, plan_id])
                conn.commit()
                return run_id
            except Exception as e:
                conn.rollback()
                # 写失败整笔回滚，TASK 置 FAILED 并写人话原因（规范 6.3）
                try:
                    cur.execute(
                        f"UPDATE {_t('JY_BASE_TASK')} SET STATUS='FAILED', ERROR=:1, UPDATE_TIME=:2 "
                        "WHERE ID=:3 AND STATUS IN ('RUNNING','SUCCEEDED')",
                        [f"WRITE_FAILED: {str(e)[:400]}", datetime.now(), task_db_id])
                    conn.commit()
                except Exception:
                    pass
                raise

    def write_failure(self, task_db_id: int, message: str) -> None:
        """求解失败：TASK 置 FAILED + 人话 error（凭租约，防覆盖他人状态）。"""
        with self._lock:
            conn = self._c()
            cur = conn.cursor()
            cur.execute(
                f"UPDATE {_t('JY_BASE_TASK')} SET STATUS='FAILED', ERROR=:1, UPDATE_TIME=:2 "
                "WHERE ID=:3 AND STATUS='RUNNING'",
                [message[:900], datetime.now(), task_db_id])
            conn.commit()

    def create_test_plan(self, name: str) -> int:
        """测试辅助：SEQ_JY_BASE_PLAN 取号建一条 DRAFT plan（仅本机验证用，
        正式接入时 plan 由调用方系统创建）。返回 plan_id。"""
        with self._lock:
            conn = self._c()
            cur = conn.cursor()
            pid = _next_id(cur, "SEQ_JY_BASE_PLAN")
            now = datetime.now()
            cur.execute(
                f"INSERT INTO {_t('JY_BASE_PLAN')} (ID, NAME, STATUS, REVISION, CONSTRAINT_REVISION, "
                "IGNORE_CONSTRAINTS, ORIGIN, CREATE_TIME, UPDATE_TIME) "
                "VALUES (:1, :2, 'DRAFT', 1, 0, 0, 'LIVE', :3, :4)",
                [pid, name, now, now])
            conn.commit()
            return pid

    def health(self) -> bool:
        # 长连接自愈：写库连接是缓存的（self._conn），一旦对端断开（VPN 抖动 /
        # 服务端踢连接 / 网络切换）就永久失效 —— 读路径每次新建连接所以照常能用，
        # 只有写会一直失败，health 一直报 error。这里探测失败就丢弃重建一次。
        for attempt in (1, 2):
            try:
                with self._lock:
                    cur = self._c().cursor()
                    cur.execute("SELECT 1 FROM dual")
                    cur.fetchone()
                return True
            except Exception:
                with self._lock:
                    try:
                        if self._conn is not None:
                            self._conn.close()
                    except Exception:
                        pass
                    self._conn = None
                if attempt == 2:
                    return False
        return False


_MODE_BACK = {"road": "R", "rail": "W", "water": "S"}


def decision_payloads(resp: dict) -> list[tuple[int, str, str, str]]:
    """4.3 响应 → JY_BASE_DECISION 行（run_id 占位 0，写库前替换真 run_id）。

    **两套字段名都写**：Team 页面读 selected_rcd / route_cost / route_trans_mode /
    planned_src_out_time（它自己 BaselineSolver 的产出形态），我们内部用 route_id /
    cost / mode。只写后者会导致页面逐单明细整列空白（2026-11-25 方案C 实测）。
    segments 我们这边没有段级计划时间（plan_snapshot 只给路径集），留空数组不编造。
    """
    rows: list[tuple[int, str, str, str]] = []
    for d in resp.get("result", {}).get("decisions", []):
        mode_back = _MODE_BACK.get(d.get("mode"), "")
        payload = {
            # Team 页面口径（它读 payload["order_code"] 填「订单 CODE」列，缺了整列空白）
            "order_code": d["order_code"],
            "status": "ASSIGNED",
            "selected_rcd": d["route_id"],
            "route_trans_mode": mode_back,
            "route_cost": d["cost"],
            "planned_src_out_time": d["planned_depart"],
            "planned_dest_in_time": d["planned_arrive"],
            "segments": [],
            # 我们的口径 + 6.2 扩展
            "route_id": d["route_id"], "mode": d["mode"], "cost": d["cost"],
            "planned_depart": d["planned_depart"], "planned_arrive": d["planned_arrive"],
            "on_time": d["on_time"], "late_hours": d["late_hours"],
            "gap_hours": None, "expedite_needed_pct": None,
            "time_status": "ON_TIME" if d["on_time"] else "LATE_ACCEPTED",
            "mode_rank_used": None,
        }
        rows.append((0, d["order_code"], "ASSIGNED", json.dumps(payload, ensure_ascii=False)))
    for u in resp.get("result", {}).get("unassigned", []):
        payload = {
            # Team 页面口径
            "order_code": u["order_code"],
            "status": "UNASSIGNED", "selected_rcd": None, "segments": [],
            "reason_code": (u["reason"] or "").upper(),
            # 我们的口径
            "reason": u["reason"], "gap_hours": u.get("gap_hours"),
            "expedite_needed_pct": None, "rescuable": None,
            "suggestion": u.get("suggestion"),
        }
        rows.append((0, u["order_code"], "UNASSIGNED", json.dumps(payload, ensure_ascii=False)))
    return rows


def oracle_summary(resp: dict, fetch_meta: dict) -> dict:
    """JY_BASE_RUN.SUMMARY CLOB：**同时写 Team 认得的字段名 + 我们的 6.2 扩展字段**。

    ⚠️ 关键：Team 页面读的是它自己 summarize() 产出的字段名（total_order_count /
    assigned_order_count / unassigned_order_count / rail_ratio / route_count /
    voyage_count），我们原来只写 total_orders/assigned/unassigned，导致页面数字全空
    （2026-11-25 方案C 实测踩到）。两套都写，谁读谁的都能拿到数。
    """
    s = resp["summary"]
    r = resp["result"]
    mode_summary = r.get("mode_summary") or []
    return {
        # ── Team 版页面直接读的字段（必须与 team 的 summarize() 同名同义）──
        "total_order_count": s["total_orders"],
        "assigned_order_count": s["assigned"],
        "unassigned_order_count": s["unassigned"],
        "total_cost": s["total_cost"],
        "route_count": r.get("route_count"),
        "voyage_count": None,        # 对方口径的航次数我们无对应原语，留空不编造
        "rail_ratio": s["rail_share"],
        "solver": "solverbox",       # 不含算法名
        # ── 我们自己的字段（4.3 契约 + 6.2 扩展）──
        "total_orders": s["total_orders"],
        "assigned": s["assigned"],
        "unassigned": s["unassigned"],
        "total_units": s.get("total_units"),
        "rail_share": s["rail_share"],
        "mode_summary": mode_summary,
        "pref_report": [],           # 偏好口径未启用，空表占位（不编造）
        "infeasible_report": {
            "by_reason": _by_reason(resp),
            "expedite_list": [],     # 赶工机制未启用
        },
        "constraint_report": resp.get("meta", {}).get("constraint_report") or [],
        # 求解前异常数据闸（第 3 块 2026-12-04）：生效闸/隔离清单随 summary 落库，
        # Team 页面从 run summary 直接读（plan 详情页「容量闸」条带）。
        "capacity_gate": resp.get("meta", {}).get("capacity_gate") or None,
        # 顺延报告不落库（2026-12-14 主人定「顺延结果不回传，只给 RCD 方案」）：
        # 响应 meta 里已经不再产出该键，这里也不再写空占位——留个 None 会让读取侧
        # 误以为「顺延跑过但没数据」，与「压根不回传」是两件事。
        "data_profile": resp.get("meta", {}).get("data_profile"),
        "objective": resp.get("meta", {}).get("objective"),
        "solve_status": resp["meta"]["solve_status"],
        "engine_version": "solverbox-1.0",
        "fetch_meta": fetch_meta,    # 取数出处（视图名/行数/成本缺口）便于对账
    }


def _by_reason(resp: dict) -> dict:
    out: dict[str, int] = {}
    for u in resp.get("result", {}).get("unassigned", []):
        out[u["reason"]] = out.get(u["reason"], 0) + 1
    return out
