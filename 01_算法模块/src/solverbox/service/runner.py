"""任务执行器（P2 任务控制器，规范第七节）。

· 并发池：SOLVERBOX_CONCURRENCY（默认 3），每个任务在独立子进程求解
  （CPU 密集型，规范 7.2 口径；主进程只做状态机/写库/快照）
· 队列：FIFO + 优先级（high 插队）；排队上限 30 分钟，超时标 timeout_expired
· 租约：oracle 模式下 QUEUED→RUNNING 领取 + 提交前凭令牌抢占（Team 版口径）
· 幂等键 client_request_id 在 API 层查台账实现；取消 = 清台账 + 清 Oracle 租约

本模块是与内核函数名唯一接触的网关位置；日志/台账只出现档位名。
子进程函数 _solve_in_process 不 import 任何 fastapi（spawn 安全）。
"""
from __future__ import annotations

import json
import logging
import os
import queue
import secrets
import threading
import time
from concurrent.futures import ProcessPoolExecutor
from collections import deque
from datetime import datetime, timedelta
from pathlib import Path

from . import callback
from .contracts import TIER_ENGINES
from .ledger import Ledger
from .serialize import build_response, snapshot_payload

log = logging.getLogger("solverbox.service")

QUEUE_MAX_SECONDS = 30 * 60     # 排队上限（任务书：超时标 timeout_expired）

# 档位 → 内核引擎（集中注册；对外任何地方不出现这些内核名）
_ENGINES = {
    "greedy_separable": "solve_a1_greedy",
    "milp_capacity": "solve_a3_milp",
    "cpsat_capacity": "solve_a5_cpsat",
}


def _solve_in_process(body: dict, tier: str, objective: dict,
                      constraints: list | None, time_limit_s: int | None,
                      gap: float | None, time_mode: str = "table",
                      postpone_mode: str = "", rail_whole_train: bool = False,
                      rail_priority: dict | None = None,
                      rail_train_units: int | None = None,
                      capacity_carryover: bool = False):
    """子进程入口：适配 → 时效口径 → 引擎 → 顺延 → (SolveResult, 数据摘要)。

    进程池 spawn 下按模块名 re-import 本文件；本模块不 import fastapi。"""
    import inspect

    import solverbox.solvers as kernels
    from solverbox.capacity_gate import apply_capacity_block
    from .adapters import parse_json_push

    # 求解前异常数据闸（第 3 块 2026-12-04）：capacity 块里的原始点/线表行在这里分类——
    # 四桶 + 隔离清单 + 最终闸行；坏行隔离、好行照常算，报告随 meta 透出。
    body = dict(body)
    body["capacity"] = apply_capacity_block(body.get("capacity"))

    # 上限校验已在 API 层按数据通道做过；子进程直接构造（v2_oracle 通道不限 1 万）
    ds = parse_json_push(body, limit=0)
    # 缺省额度（2026-12-14）：点表没给某城市/站台配行时的兜底台/天。硬约束检查
    # （`omniroute.capacity.snapshot` 的 defaults）一直按这套值判违规，求解器不认就等于
    # 「缺行节点无限运力」⇒ H6 产能日额度永远收敛不到 0。
    ds.capacity_defaults = dict((body.get("capacity") or {}).get("defaults") or {})

    # 时效口径三档（2026-12-04 与 V2 对齐）：formula/table_then_formula 在适配后
    # 按主人公式重算段级 otd_days（table=保持路由表天数，现行行为）。
    tm_note = ""
    if time_mode and time_mode != "table":
        from solverbox.time_model import apply_time_model
        tm_rep = apply_time_model(ds, time_mode)
        tm_note = f" 时效口径 {time_mode}（重算 {tm_rep.get('segs_recalc', 0)} 段）"

    engine = getattr(kernels, _ENGINES[TIER_ENGINES[tier][0]])
    _, kwargs = TIER_ENGINES[tier]
    params = inspect.signature(engine).parameters
    call = {k: v for k, v in kwargs.items() if k in params}
    if "time_limit_sec" in params and time_limit_s:
        call["time_limit_sec"] = time_limit_s
    if gap is not None and "gap" in params:
        call["gap"] = gap
    # 城市公路闸（第 3 块 2026-12-04）：点表 CITY×OUTBOUND 行 → city_caps → 引擎真约束
    # （A2/A3/A5 有约束点；fast 档引擎无此参数，闸不生效——报告里如实区分）。
    # 标记直接写进 gate 对象（meta 稍后引用同一对象，不能拷贝副本）。
    city_caps = _caps_from_node_rows(body["capacity"].get("node_capacity"))
    gate = body["capacity"].get("gate")
    if city_caps and "city_caps" in params:
        call["city_caps"] = city_caps
        if isinstance(gate, dict):
            gate["city_gate_applied_to_engine"] = True
    elif isinstance(gate, dict) and city_caps:
        gate["city_gate_applied_to_engine"] = False   # 有闸行但该档引擎不吃（fast）→ 如实
    # 铁路两参（2026-12-05 对齐 V2）：整列上界 + 每列台数覆盖 + 铁路优先
    # （引擎签名过滤兜底，fast 档无此参数）
    if rail_whole_train and "rail_whole_train" in params:
        call["rail_whole_train"] = True
    if rail_priority and "rail_priority" in params:
        call["rail_priority"] = rail_priority
    if rail_whole_train and rail_train_units and "rail_train_units" in params:
        call["rail_train_units"] = int(rail_train_units)
    # 城市日额度结转（③ 2026-12-16 主人定，默认关）：三档引擎都实现了这个参数，
    # 按签名过滤兜底（认不出的旧引擎如实不带）。
    if capacity_carryover and "capacity_carryover" in params:
        call["capacity_carryover"] = True
    # ── 候选资格口径（2026-12-15 主人定「所有约束的规则需要加一个底线」）──
    # 允许方式（H4）/ 单台上限（H5）/ 禁运（H2）/ 指定路由（H7）/ 遵守船期 一并进引擎，
    # 由 `solverbox.eligibility` 做候选期过滤。**只有签名里有这个参数才塞**，
    # 塞不进去的就如实记进 gate，绝不把「没接上」记成「已生效」。
    pol = body.get("parameters") or {}
    if isinstance(pol, dict):
        for key in ("allowed_modes", "max_cost_per_order", "blocks", "pins", "enforce_deadline"):
            if key in params and pol.get(key) not in (None, ""):
                call[key] = pol[key]
        # 「遵守船期」关闭 → 不卡截单：时效口径整个放开（与 audit 的 enforce_deadline 同解）。
        if pol.get("enforce_deadline") is False and "deadline_mode" in params:
            call["deadline_mode"] = "none"
        if isinstance(gate, dict):
            gate["eligibility_applied_to_engine"] = any(
                key in call for key in ("allowed_modes", "max_cost_per_order", "blocks", "pins"))
    res = engine(ds, run_id=f"sbx_{int(time.time())}", objective=objective,
                 constraints=constraints or None, **call)
    if tm_note:
        res.message = (res.message or "") + tm_note

    # 容量顺延（2026-12-04 与 V2 对齐）：optimal=时间展开最优·两阶段 / greedy=按日排队。
    # 城市运力行来自 body.capacity.node_capacity（顺延口径：每天台数）；
    # 没给 = 无城市闸可排队 → 照常求解，report.note 如实说明不排队原因。
    #
    # ⚠ 2026-12-14 主人定「顺延结果不回传，只给 RCD 方案」：这份报告**只进服务端日志**，
    #    不进响应 meta、不落库、不上面板。它的口径是「把已排上的单按城市×方式×日重新排期」
    #    的台数级 what-if，既不含逐单 RCD 也不回写决策——回传等于给页面一份方案里不存在的排期。
    if postpone_mode:
        caps = _caps_from_node_rows((body.get("capacity") or {}).get("node_capacity"))
        try:
            if postpone_mode == "optimal":
                from solverbox.postpone_optimal import optimal_postpone, postpone_optimal_note
                rep = optimal_postpone(ds, res.assigned, caps)
                if rep.get("applied"):
                    res.message = (res.message or "") + postpone_optimal_note(rep)
            else:
                from solverbox.postpone import greedy_postpone, postpone_note
                rep = greedy_postpone(ds, res.assigned, caps)
                if rep.get("applied"):
                    res.message = (res.message or "") + postpone_note(rep)
        except ValueError as e:      # 规模超限等人话异常：如实上抛为任务失败，不静默换算法
            raise RuntimeError(f"顺延失败：{e}") from e
        res.postpone_report = rep
        log.info("顺延参考（不回传）：mode=%s %s", postpone_mode, rep.get("note"))
    dates = [o.available_time for o in ds.orders if o.available_time]
    meta = {"order_count": len(ds.orders), "route_count": len(ds.routes),
            "quarantined": len(ds.quarantined),
            "date_range": f"{min(dates):%Y-%m-%d}~{max(dates):%Y-%m-%d}" if dates else "",
            "capacity_gate": body["capacity"].get("gate")}
    return res, meta


def _caps_from_node_rows(rows) -> dict:
    """json_push capacity.node_capacity 行 → 顺延用的城市运力 dict（四元组键，台/天）。

    行结构（与内核 _city_cap_of 回退对齐；date/dest 可选=默认维；trans_mode 可空串
    =不分方式的城市日出运总量行，由内核 (city,) 兜底级消费）：
      {"src_city": "郑州市", "trans_mode": "R"|"", "date": "2026-12-05"|null,
       "dest_wh": "厦门现代码头有限公司"|null, "capacity_units": 400}
    行缺失/字段不全/额度 ≤0 的跳过（不猜）。"""
    caps: dict = {}
    for r in rows or []:
        try:
            city = str(r.get("src_city") or "").strip()
            mode = str(r.get("trans_mode") or "").strip()
            qty = float(r.get("capacity_units") or 0)
            if not city or qty <= 0:
                continue
            date = str(r.get("date") or "").strip()
            dest = str(r.get("dest_wh") or "").strip()
            caps[(city, mode, date, dest)] = qty
        except (TypeError, ValueError, AttributeError):
            continue
    return caps


class Runner:
    def __init__(self, ledger: Ledger, snapshot_dir: Path,
                 writer=None, concurrency: int | None = None):
        self.ledger = ledger
        self.snapshot_dir = snapshot_dir
        snapshot_dir.mkdir(parents=True, exist_ok=True)
        self.writer = writer                    # oracle 模式的三张表写手（可 None）
        self.concurrency = concurrency or int(os.environ.get("SOLVERBOX_CONCURRENCY", 3))
        self._queues: dict[str, deque] = {"high": deque(), "normal": deque()}
        self._qlock = threading.Lock()
        self._cancel_running: set[str] = set()
        self._cancel_lock = threading.Lock()
        # 回调地址（task_id → url）：只在内存里，任务终态时 pop 一次即弃。
        # 不落台账——它是运行时联系信息，不进审计；重启后丢失无妨（调用方仍可轮询）。
        self._callbacks: dict[str, str] = {}
        self._cb_lock = threading.Lock()
        self._pool = ProcessPoolExecutor(max_workers=self.concurrency)
        self._workers = [threading.Thread(target=self._work, daemon=True,
                                          name=f"solverbox-worker-{i}")
                         for i in range(self.concurrency)]
        for w in self._workers:
            w.start()

    # ── 提交 / 取消 / 排队视图 ───────────────────────────────────
    def submit(self, task: dict) -> int:
        """入队。返回排队位置（1 = 下一个就跑）。"""
        prio = task.get("priority") or "normal"
        with self._qlock:
            q = self._queues[prio if prio in self._queues else "normal"]
            q.append(task)
            ahead = sum(len(d) for d in self._queues.values())
        return ahead      # 同刻并入队的都算「前面有它」

    def queue_position(self, task_id: str) -> int | None:
        with self._qlock:
            pos = 0
            found = False
            for prio in ("high", "normal"):
                for t in self._queues[prio]:
                    pos += 1
                    if t["task_id"] == task_id:
                        found = True
                        break
                if found:
                    break
        return pos if found else None

    def avg_solve_seconds(self) -> float:
        rows = self.ledger.recent(8)
        done = [r["elapsed_s"] for r in rows
                if r["status"] == "done" and r["elapsed_s"]]
        return (sum(done) / len(done)) if done else 5.0

    def estimated_wait_s(self, position: int) -> float:
        return round(position / max(1, self.concurrency) * self.avg_solve_seconds(), 1)

    def request_cancel(self, task_id: str, status: str) -> bool:
        if status == "queued":
            return True       # worker 出队时按台账状态跳过
        if status == "running":
            with self._cancel_lock:
                self._cancel_running.add(task_id)
            return True
        return False

    # ── 终态回调（2026-11-25 契约：算完主动通知，替代高频轮询）──────
    def register_callback(self, task_id: str, url: str | None) -> None:
        """登记任务的回调地址；没给 url 就什么都不做（老路径行为不变）。"""
        if not callback.is_valid_url(url):
            return
        with self._cb_lock:
            self._callbacks[task_id] = url

    def fire_callback(self, task_id: str, status: str) -> None:
        """任务到达终态时调用。地址只取一次（重复终态不会重复回调）。

        全程吞异常：回调是锦上添花，绝不能影响求解与查询。"""
        try:
            with self._cb_lock:
                url = self._callbacks.pop(task_id, None)
            if url:
                callback.notify(url, task_id, status)
        except Exception as e:                      # noqa: BLE001
            log.warning("register/fire callback failed task=%s: %s", task_id, str(e)[:160])

    def snapshot_path(self, task_id: str) -> Path:
        return self.snapshot_dir / f"{task_id}.json"

    def load_snapshot(self, task_id: str) -> dict | None:
        p = self.snapshot_path(task_id)
        if not p.exists():
            return None
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None

    # ── 工作循环 ────────────────────────────────────────────────
    def _next_task(self) -> dict | None:
        with self._qlock:
            for prio in ("high", "normal"):          # high 插队
                if self._queues[prio]:
                    return self._queues[prio].popleft()
        return None

    def _work(self) -> None:
        while True:
            task = self._next_task()
            if task is None:
                time.sleep(0.15)
                continue
            try:
                self._run_one(task)
            except Exception as e:                  # 保险丝：worker 永不死亡
                log.error("task %s crashed: %s", task.get("task_id"), e)
                self.ledger.update(task.get("task_id", "?"), status="failed")
                self.fire_callback(task.get("task_id", "?"), "failed")

    def _fail_expired(self, task: dict) -> bool:
        """排队超 30 分钟 → timeout_expired，明确报错（规范第七节）。"""
        row = self.ledger.get(task["task_id"])
        if row is None or row["status"] == "cancelled":
            return True
        enq = row.get("submitted_at")
        if enq:
            try:
                age = datetime.now() - datetime.fromisoformat(enq)
                if age > timedelta(seconds=QUEUE_MAX_SECONDS):
                    self.ledger.finish(task["task_id"], status="failed",
                                       solve_status="timeout_expired")
                    self._write_snapshot_error(task["task_id"], "queue_timeout_expired",
                                               "排队超过 30 分钟未被调度，已按超时处理；请错峰提交或提高优先级")
                    if self.writer and task.get("oracle_task_id"):
                        self.writer.write_failure(task["oracle_task_id"], "QUEUE_TIMEOUT_EXPIRED")
                    self.fire_callback(task["task_id"], "failed")
                    return True
            except ValueError:
                pass
        return False

    def _run_one(self, task: dict) -> None:
        task_id = task["task_id"]
        row = self.ledger.get(task_id)
        if row is None or row["status"] == "cancelled":
            return                                  # 队列中被取消 → 跳过
        if self._fail_expired(task):
            return
        # 结果覆盖法下 main.py 建任务时已直接置 RUNNING 并自持租约（token 由它给），
        # 这里就不再 claim（claim 只认 QUEUED，会失败）；普通 oracle 模式仍走 claim。
        token = task.get("oracle_token") or secrets.token_hex(16)
        if self.writer and task.get("oracle_task_id") and not task.get("oracle_token"):
            if not self.writer.claim(task["oracle_task_id"], token):
                log.info("task %s oracle claim failed (cancelled elsewhere?)", task_id)
                self.ledger.update(task_id, status="cancelled",
                                   finished_at=datetime.now().isoformat(timespec="seconds"))
                self.fire_callback(task_id, "cancelled")
                return
        self.ledger.update(task_id, status="running")
        t0 = time.monotonic()
        tier = task["tier"]
        try:
            fut = self._pool.submit(
                _solve_in_process, task["body"], tier, task.get("objective") or {},
                task.get("constraints"), task.get("time_limit_s"), task.get("gap"),
                task.get("time_mode") or "table", task.get("postpone_mode") or "",
                bool(task.get("rail_whole_train")), task.get("rail_priority"),
                task.get("rail_train_units"), bool(task.get("capacity_carryover")))
            res, meta = fut.result()
            elapsed = time.monotonic() - t0

            with self._cancel_lock:
                cancelled = task_id in self._cancel_running
                self._cancel_running.discard(task_id)
            if cancelled:
                log.info("task %s cancelled while running", task_id)
                self.ledger.finish(task_id, status="cancelled",
                                   elapsed_s=round(elapsed, 2))
                if self.writer and task.get("oracle_task_id"):
                    self.writer.cancel(task["oracle_task_id"])
                self.fire_callback(task_id, "cancelled")
                return

            resp = build_response(res, _ShimDataset(meta), tier, elapsed)
            # 闸报告（第 3 块）：分类在子进程做，这里随 meta 透出给调用方/页面。
            gate = meta.get("capacity_gate")
            if isinstance(gate, dict):
                resp["meta"]["capacity_gate"] = gate
            self.snapshot_path(task_id).write_text(
                json.dumps(snapshot_payload(resp), ensure_ascii=False, indent=1),
                encoding="utf-8")
            s = resp["summary"]
            self.ledger.finish(
                task_id, status="done",
                solve_status=resp["meta"]["solve_status"],
                elapsed_s=resp["meta"]["elapsed_s"],
                order_count=meta["order_count"], route_count=meta["route_count"],
                data_date_range=meta["date_range"],
                assigned_count=s["assigned"], unassigned_count=s["unassigned"],
                total_cost=s["total_cost"], rail_share=s["rail_share"])
            oracle_run_id = None
            if self.writer and task.get("oracle_task_id"):
                from .oracle_io import decision_payloads, oracle_summary
                rows = decision_payloads(resp)      # run_id 占位 0，write_success 内统一替换
                params = task.get("parameters_for_oracle") or {}
                summary = oracle_summary(resp, task.get("fetch_meta") or {})
                summary["constraint_report"] = resp["meta"].get("constraint_report") or {}
                summary["data_profile"] = task.get("data_profile")
                summary["objective"] = task.get("objective") or {"type": "min_total_cost"}
                # 对齐 V2（2026-12-05）：档位/时效口径/铁路两参也随 summary 落库，
                # 页面「本次口径」徽标从 plan.summary 读，不用再翻参数 jsonb。
                summary["tier"] = tier
                summary["time_mode"] = task.get("time_mode") or "table"
                if task.get("rail_whole_train"):
                    summary["rail_whole_train"] = True
                    if task.get("rail_train_units"):
                        summary["rail_train_units"] = int(task["rail_train_units"])
                if task.get("rail_priority"):
                    summary["rail_priority"] = task["rail_priority"]
                oracle_run_id = self.writer.write_success(
                    task["oracle_task_id"], task["plan_id"], token,
                    summary, params, rows,
                    point_plan=bool(task.get("point_plan")))
                if oracle_run_id is None:
                    log.info("task %s oracle result dropped (lease lost)", task_id)
                else:
                    self.ledger.update(task_id, oracle_run_id=oracle_run_id)
            log.info("task %s done tier=%s status=%s cost=%.0f elapsed=%.1fs oracle_run=%s",
                     task_id, tier, resp["meta"]["solve_status"], s["total_cost"],
                     elapsed, oracle_run_id)
            # 放在最后：此时快照已落盘、oracle 结果已写完，调用方收到回调后
            # 立刻查询也能拿到完整结果（否则可能读到半截状态）。
            self.fire_callback(task_id, "done")
        except Exception as e:
            elapsed = time.monotonic() - t0
            log.exception("task %s failed", task_id)
            self.ledger.finish(task_id, status="failed",
                               elapsed_s=round(elapsed, 2),
                               data_date_range=task.get("date_range", ""))
            self._write_snapshot_error(task_id, "solve_failed", str(e)[:500])
            if self.writer and task.get("oracle_task_id"):
                self.writer.write_failure(task["oracle_task_id"],
                                          f"SOLVER_FAILED: {str(e)[:300]}")
            self.fire_callback(task_id, "failed")

    def _write_snapshot_error(self, task_id: str, code: str, message: str) -> None:
        self.snapshot_path(task_id).write_text(
            json.dumps({"task_id": task_id, "status": "failed",
                        "error": {"code": code, "message": message}},
                       ensure_ascii=False), encoding="utf-8")


class _ShimDataset:
    """build_response 只需要 len(ds.orders)/len(ds.routes)/len(ds.quarantined)——
    子进程返回摘要后用轻量壳替代全量对象，避免把 10,864 单 pickle 回主进程。"""

    def __init__(self, meta: dict):
        self._n = meta["order_count"]
        self._nr = meta["route_count"]
        self._nq = meta.get("quarantined", 0)

    @property
    def orders(self):
        return [None] * self._n

    @property
    def routes(self):
        return [None] * self._nr

    @property
    def quarantined(self):
        return [None] * self._nq
