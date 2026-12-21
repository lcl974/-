"""本地任务台账（SQLite，规范 7.4）：只记元数据，不存业务大表。

红线（规范 7.4）：不记算法编号、约束名、内部路径、入参明细——
台账是将来审计/对账/license 依据，对外语义只有档位与结果摘要。
"""
from __future__ import annotations

import sqlite3
import threading
from datetime import datetime

_DDL = """
CREATE TABLE IF NOT EXISTS task_ledger (
    task_id            TEXT PRIMARY KEY,
    client_request_id  TEXT UNIQUE,
    caller_ip          TEXT,
    caller             TEXT,
    submitted_at       TEXT,
    finished_at        TEXT,
    status             TEXT,          -- queued/running/done/failed/cancelled
    tier               TEXT,          -- fast/standard/...
    elapsed_s          REAL,
    solve_status       TEXT,          -- optimal/feasible/timeout/infeasible
    order_count        INTEGER,
    route_count        INTEGER,
    data_date_range    TEXT,
    assigned_count     INTEGER,
    unassigned_count   INTEGER,
    total_cost         REAL,
    rail_share         REAL
);
CREATE INDEX IF NOT EXISTS idx_ledger_status ON task_ledger(status);
"""


class Ledger:
    """轻量 SQLite 台账。WAL + 进程内锁：写只发生在 API/worker 线程，量小。"""

    def __init__(self, db_path: str):
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(_DDL)
        # P2 幂等迁移：Oracle 侧取号（对账关联键；不属 7.4 禁记项——是对账元数据）
        for col, ddl in (("oracle_task_id", "ALTER TABLE task_ledger ADD COLUMN oracle_task_id INTEGER"),
                         ("oracle_run_id", "ALTER TABLE task_ledger ADD COLUMN oracle_run_id INTEGER")):
            try:
                self._conn.execute(ddl)
            except sqlite3.OperationalError:
                pass        # 列已存在
        self._conn.commit()

    def _now(self) -> str:
        return datetime.now().isoformat(timespec="seconds")

    def insert(self, row: dict) -> bool:
        """新任务入账。client_request_id 冲突 → False（幂等，调用方返回既有任务）。"""
        cols = ["task_id", "client_request_id", "caller_ip", "caller",
                "submitted_at", "status", "tier"]
        with self._lock:
            try:
                self._conn.execute(
                    f"INSERT INTO task_ledger ({', '.join(c for c in cols)}) "
                    f"VALUES ({', '.join('?' for _ in cols)})",
                    [row.get(c) for c in cols])
                self._conn.commit()
                return True
            except sqlite3.IntegrityError:
                self._conn.rollback()
                return False

    def get(self, task_id: str) -> dict | None:
        with self._lock:
            r = self._conn.execute(
                "SELECT * FROM task_ledger WHERE task_id=?", (task_id,)).fetchone()
        return dict(r) if r else None

    def get_by_client_request_id(self, crid: str) -> dict | None:
        with self._lock:
            r = self._conn.execute(
                "SELECT * FROM task_ledger WHERE client_request_id=?", (crid,)).fetchone()
        return dict(r) if r else None

    def update(self, task_id: str, **fields) -> None:
        if not fields:
            return
        sets = ", ".join(f"{k}=?" for k in fields)
        with self._lock:
            self._conn.execute(
                f"UPDATE task_ledger SET {sets} WHERE task_id=?",
                [*fields.values(), task_id])
            self._conn.commit()

    def finish(self, task_id: str, status: str, solve_status: str | None = None,
               elapsed_s: float | None = None, order_count: int | None = None,
               route_count: int | None = None, data_date_range: str = "",
               assigned_count: int | None = None, unassigned_count: int | None = None,
               total_cost: float | None = None, rail_share: float | None = None) -> None:
        """收尾一次写全（完成时间 + 状态 + 输入摘要 + 结果摘要）。"""
        self.update(task_id, status=status, finished_at=self._now(),
                    solve_status=solve_status, elapsed_s=elapsed_s,
                    order_count=order_count, route_count=route_count,
                    data_date_range=data_date_range,
                    assigned_count=assigned_count,
                    unassigned_count=unassigned_count,
                    total_cost=total_cost, rail_share=rail_share)

    def count_running(self) -> int:
        with self._lock:
            r = self._conn.execute(
                "SELECT COUNT(*) FROM task_ledger WHERE status IN ('queued','running')"
            ).fetchone()
        return r[0]

    def recent(self, limit: int = 20) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM task_ledger ORDER BY submitted_at DESC LIMIT ?",
                (limit,)).fetchall()
        return [dict(r) for r in rows]
