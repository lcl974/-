"""黑盒算法服务 HTTP 壳（规范第四节，v1 共 5 接口）。

启动：
    python -m solverbox.service.main          # SOLVERBOX_PORT 默认 8801
或
    uvicorn solverbox.service.main:app --port 8801

配置一律环境变量（规范 10.1）：
· SOLVERBOX_PORT（默认 8801）/ SOLVERBOX_HOME（台账与快照目录）
· SOLVERBOX_CONCURRENCY（默认 3）
· SOLVERBOX_ORACLE_DSN（user/password@host:port/service；P2 写库+取数）
· SOLVERBOX_JSON_PUSH_MAX_ORDERS（默认 10000）

P2 支持数据源 json_push + v2_oracle；结果模式 api + oracle（写三张表）。
"""
from __future__ import annotations

import logging
import os
import secrets
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .adapters import DataError, data_date_range, max_orders, parse_json_push
from .callback import is_valid_url as is_valid_callback
from .contracts import (ContractError, DATA_PROFILES, OPEN_TIERS, OBJECTIVES,
                        SUPPORTED_CONSTRAINTS, SnapshotFormatError, _EXPECTED_S,
                        _PRECISION, resolve_postpone, resolve_rail_options,
                        resolve_tier, translate_constraints, translate_objective,
                        translate_time_policy)
from .ledger import Ledger
from .runner import Runner
from .serialize import iso8601_cn

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(name)s %(levelname)s %(message)s")
log = logging.getLogger("solverbox.service")

VERSION = "1.0"


def _home() -> Path:
    return Path(os.environ.get("SOLVERBOX_HOME",
                               Path(__file__).resolve().parents[2] / "runtime" / "solverbox"))


_ledger: Ledger | None = None
_runner: Runner | None = None
_writer = None        # oracle_io.OracleWriter（配了 DSN 才建）


@asynccontextmanager
async def _lifespan(app: FastAPI):
    global _ledger, _runner, _writer
    home = _home()
    _ledger = Ledger(str(home / "ledger.db"))
    _writer = None
    if os.environ.get("SOLVERBOX_ORACLE_DSN"):
        from .oracle_io import OracleWriter, _pool
        _writer = OracleWriter()
        # 预热读连接池：thick 模式建池本身要 0.9 秒，放在启动时做，
        # 免得第一个任务把这笔开销算进「读库阶段」（实测首个任务会因此多花 ~0.9s）。
        try:
            _pool()
            log.info("oracle writer enabled (result_target.mode=oracle / data_profile=v2_oracle)")
        except Exception as e:
            log.warning("oracle pool warmup failed: %s", str(e)[:120])
    _runner = Runner(_ledger, home / "snapshots", writer=_writer)
    # 脱敏红线：日志不打内部路径（任务书 P3）
    log.info("solverbox service ready (concurrency=%d ledger=%s snapshots=%s)",
             _runner.concurrency, "ok", "ok")
    yield
    if _writer is not None:
        _writer.close()
    _ledger = _runner = _writer = None


app = FastAPI(title="SolverBox Service", version=VERSION,
              lifespan=_lifespan, docs_url="/v1/docs", redoc_url=None)


def _err(code: str, message: str, status_code: int = 400) -> JSONResponse:
    """统一错误结构：错误码 + 人话，无堆栈（规范 4.3 硬性约束）。"""
    return JSONResponse({"error": {"code": code, "message": message}},
                        status_code=status_code)


def _new_task_id() -> str:
    return f"run_{datetime.now():%Y%m%d}_{secrets.token_hex(2)}"


# ── 1. 提交任务 POST /v1/runs ───────────────────────────────────────
@app.post("/v1/runs")
async def submit_run(request: Request):
    try:
        body = await request.json()
    except Exception:
        return _err("invalid_json", "请求体不是合法 JSON")

    if not isinstance(body, dict):
        return _err("invalid_request", "请求体必须是 JSON 对象")

    # 幂等（规范 4.2）：同一 client_request_id 返回第一次的 task_id
    crid = body.get("client_request_id")
    if crid:
        exist = _ledger.get_by_client_request_id(str(crid))
        if exist:
            snap = _runner.load_snapshot(exist["task_id"]) or {}
            return {"task_id": exist["task_id"], "status": exist["status"],
                    "queued_at": exist["submitted_at"],
                    "idempotent": True, **({"summary": snap["summary"]} if snap.get("summary") else {})}

    profile = body.get("data_profile") or "json_push"

    # ── 数据来源：json_push（请求体直带）或 v2_oracle（我们按取数说明自己拉）──
    fetch_meta = {}
    if profile == "json_push":
        try:
            parse_json_push(body)          # 同步校验（缺列/主键重复/超限 → 400 带行号）
        except DataError as e:
            return _err("invalid_data", str(e))
        # 执行器收同构 dict（子进程侧统一走适配链），json_push 与 v2_oracle 一条路
        ds_body = {"orders": body.get("orders"), "routes": body.get("routes"),
                   "capacity": body.get("capacity") or {}}
    elif profile == "v2_oracle":
        if _writer is None:
            return _err("oracle_not_configured",
                        "服务端未配置 SOLVERBOX_ORACLE_DSN，暂不能使用 v2_oracle 数据源")
        from .oracle_io import OracleError, fetch_payload
        try:
            ds_body = fetch_payload(body.get("data_source") or {})
            fetch_meta = ds_body.pop("_fetch_meta", {})
        except OracleError as e:
            return _err("data_fetch_failed", str(e), 502)
    elif profile == "plan_snapshot":
        # 读对方已建计划的订单快照 + 该计划的候选路由快照（不建视图、不碰源系统）
        if _writer is None:
            return _err("oracle_not_configured",
                        "服务端未配置 SOLVERBOX_ORACLE_DSN，暂不能使用 plan_snapshot 数据源")
        plan_id = body.get("plan_id")
        if not plan_id:
            return _err("invalid_request",
                        "data_profile=plan_snapshot 必须给 plan_id（对方系统创建计划时生成的号）")
        from .adapters import build_body_from_plan_snapshot
        from .oracle_io import OracleError, fetch_plan_snapshot
        try:
            snap_data = fetch_plan_snapshot(int(plan_id))
            ds_body = build_body_from_plan_snapshot(snap_data)
        except SnapshotFormatError as e:
            # 格式问题必须单独成码，避免调用方误判成「数据为空/运力不足」
            return _err("snapshot_format_unsupported", str(e), 400)
        except OracleError as e:
            return _err("data_fetch_failed", str(e), 502)
        # 求解前异常数据闸（第 3 块 2026-12-04）：快照体本身不带容量，请求里随行的
        # 点/线表原始行（业务桥从 OMNI 读的实时行）必须并进来，否则闸整类静默失效。
        if body.get("capacity"):
            ds_body["capacity"] = body["capacity"]
        fetch_meta = {"profile": "plan_snapshot", "plan_id": int(plan_id),
                      "orders": len(ds_body["orders"]),
                      "routes": len(ds_body["routes"])}
    elif profile == "llamasoft":
        # LlamaSoft / LLM Guru 导出表目录 → 单段直发网络（见 adapters_llamasoft 模块说明）
        from .adapters_llamasoft import load_llamasoft
        try:
            ds_body, fetch_meta = load_llamasoft(body.get("data_source") or {})
        except DataError as e:
            return _err("invalid_data", str(e))
    else:
        return _err("unsupported_data_profile",
                    f"data_profile={profile!r} 当前版本暂不支持，可用 {' / '.join(DATA_PROFILES)}")

    # ── 结果去向：api（本服务返回）或 oracle（写 JY_BASE_TASK/RUN/DECISION）──
    target = body.get("result_target") or {}
    mode = target.get("mode") or "api"
    plan_id = None
    if mode == "oracle":
        if _writer is None:
            return _err("oracle_not_configured",
                        "服务端未配置 SOLVERBOX_ORACLE_DSN，暂不能使用 oracle 结果模式")
        plan_id = target.get("plan_id")
        if not plan_id:
            return _err("invalid_request",
                        "result_target.mode=oracle 必须给 plan_id（由调用方系统创建计划后传入）")
    elif mode != "api":
        return _err("unsupported_result_target",
                    "result_target.mode 当前支持 api / oracle")

    # ── 终态回调地址（可选）：任务到 done/failed/cancelled 时主动 POST 一次 ──
    callback_url = body.get("callback_url")
    if callback_url is not None and not is_valid_callback(callback_url):
        return _err("invalid_request",
                    "callback_url 必须是 http:// 或 https:// 开头的绝对地址")

    # ── 目标/约束/档位翻译校验（未识别一律 400，不静默）──
    try:
        objective = translate_objective(body.get("objective"))
        constraints = translate_constraints(body.get("constraints"))
        time_mode = translate_time_policy(body.get("time_policy"))
        tier, time_limit_s, gap = resolve_tier(body.get("options"))
        postpone_mode = resolve_postpone(body.get("options"))
        rail_whole_train, rail_priority, rail_train_units = resolve_rail_options(body.get("options"))
        priority = (body.get("options") or {}).get("priority") or "normal"
        if priority not in ("normal", "high"):
            return _err("invalid_request", "options.priority 只接受 normal/high")
        # 快速档（贪心）带不了全局业务规则——明确 400，不静默降级（V2 档位矩阵同口径）
        if tier == "fast" and any(
                c["type"] in ("mode_share", "coverage_otd", "must_open_close")
                for c in constraints):
            return _err("invalid_request",
                        "快速档无法保证方式占比/时效覆盖/必开必关类规则，"
                        "请改用标准一或标准二")
    except (ContractError, ValueError) as e:
        return _err("invalid_request", str(e))

    task_id = _new_task_id()
    while _ledger.get(task_id):                 # 撞号重生成（概率极低）
        task_id = _new_task_id()

    # oracle 结果模式：先在 JY_BASE_TASK 建任务行（SEQ 取号，规范 6.1）。
    # point_plan=true 走「结果覆盖法」：建任务即 RUNNING + 自持租约（对方 worker 只扫 QUEUED，
    # 抢不到），算完把 plan 指到本 run —— 用于挂到对方已建的计划上。
    oracle_task_id = None
    oracle_token = None
    point_plan = bool(target.get("point_plan"))
    parameters_for_oracle = {k: body.get(k) for k in
                             ("objective", "constraints", "time_policy", "options",
                              "result_target")} if mode == "oracle" else {}
    if mode == "oracle":
        try:
            if point_plan:
                oracle_token = secrets.token_hex(16)
                oracle_task_id = _writer.create_task(
                    int(plan_id), parameters_for_oracle, claim_token=oracle_token)
            else:
                oracle_task_id = _writer.create_task(int(plan_id), parameters_for_oracle)
        except Exception as e:
            log.exception("create oracle task failed")
            return _err("oracle_write_failed", f"JY_BASE_TASK 建任务失败：{e}", 502)

    caller = request.headers.get("x-caller-id") or ""
    ok = _ledger.insert({
        "task_id": task_id,
        "client_request_id": str(crid) if crid else None,
        "caller_ip": request.client.host if request.client else "",
        "caller": caller,
        "submitted_at": datetime.now().isoformat(timespec="seconds"),
        "status": "queued",
        "tier": tier,
        "oracle_task_id": oracle_task_id,
    })
    if not ok:                                   # 并发窗口撞 crid：按幂等返回既有任务
        exist = _ledger.get_by_client_request_id(str(crid))
        return {"task_id": exist["task_id"], "status": exist["status"],
                "queued_at": exist["submitted_at"], "idempotent": True}

    _runner.register_callback(task_id, callback_url)     # 没给地址时内部直接跳过
    position = _runner.submit({
        "task_id": task_id, "tier": tier, "time_limit_s": time_limit_s,
        "gap": gap, "priority": priority,
        "time_mode": time_mode, "postpone_mode": postpone_mode,
        "rail_whole_train": rail_whole_train, "rail_priority": rail_priority,
        "rail_train_units": rail_train_units,
        "capacity_carryover": bool((body.get("options") or {}).get("capacity_carryover")),
        "body": ds_body, "objective": objective, "constraints": constraints,
        "date_range": data_date_range(ds_body),
        "data_profile": profile, "fetch_meta": fetch_meta,
        "plan_id": plan_id, "oracle_task_id": oracle_task_id,
        "oracle_token": oracle_token, "point_plan": point_plan,
        "parameters_for_oracle": parameters_for_oracle,
    })
    log.info("task %s queued tier=%s profile=%s mode=%s orders=%d pos=%d ip=%s",
             task_id, tier, profile, mode, len(ds_body["orders"]), position,
             request.client.host if request.client else "?")
    return JSONResponse(
        {"task_id": task_id, "status": "queued",
         "queued_at": iso8601_cn(datetime.now()),
         "queue_position": position,
         "estimated_wait_s": _runner.estimated_wait_s(position),
         **({"oracle_task_id": oracle_task_id} if oracle_task_id else {})},
        status_code=202)


# ── 2. 查询状态 GET /v1/runs/{task_id} ─────────────────────────────
@app.get("/v1/runs/{task_id}")
async def get_run(task_id: str):
    row = _ledger.get(task_id)
    if row is None:
        return _err("task_not_found", f"任务 {task_id} 不存在", 404)
    status = row["status"]
    if status in ("queued", "running"):
        progress: dict = {"stage": "排队中" if status == "queued" else "求解中",
                          "percent": None,
                          "elapsed_s": row["elapsed_s"]}
        out: dict = {"task_id": task_id, "status": status, "progress": progress}
        if status == "queued":
            pos = _runner.queue_position(task_id)
            if pos is not None:
                progress["queue_position"] = pos
                progress["estimated_wait_s"] = _runner.estimated_wait_s(pos)
        if row["oracle_task_id"]:
            out["oracle_task_id"] = row["oracle_task_id"]
        return out
    snap = _runner.load_snapshot(task_id)
    if snap:
        if row["oracle_run_id"]:
            snap["run_id"] = row["oracle_run_id"]     # oracle 模式：JY_BASE_RUN.ID
        if row["oracle_task_id"]:
            snap.setdefault("oracle_task_id", row["oracle_task_id"])
        return snap
    # 快照缺失时的最小兜底（不编造结果）
    body: dict = {"task_id": task_id, "status": status,
                  "meta": {"solve_status": row["solve_status"],
                           "elapsed_s": row["elapsed_s"]}}
    if row["oracle_run_id"]:
        body["run_id"] = row["oracle_run_id"]
    if status == "failed":
        code = "queue_timeout_expired" if row["solve_status"] == "timeout_expired" else "solve_failed"
        body["error"] = {"code": code, "message": "任务失败（详情见服务日志）"}
    return body


# ── 3. 取消 POST /v1/runs/{task_id}/cancel ────────────────────────
@app.post("/v1/runs/{task_id}/cancel")
async def cancel_run(task_id: str):
    row = _ledger.get(task_id)
    if row is None:
        return _err("task_not_found", f"任务 {task_id} 不存在", 404)
    if row["status"] not in ("queued", "running"):
        return _err("not_cancellable", f"任务已是终态 {row['status']}，不能取消", 409)
    _runner.request_cancel(task_id, row["status"])
    if row["oracle_task_id"] and _writer is not None:
        try:
            _writer.cancel(row["oracle_task_id"])   # 清租约置 CANCELLED（Team 版口径）
        except Exception:
            log.exception("oracle cancel failed task=%s", task_id)
    _ledger.update(task_id, status="cancelled",
                   finished_at=datetime.now().isoformat(timespec="seconds"))
    # 取消是终态之一，同样回调（queued 任务不会再经过 worker，必须在这里发）
    _runner.fire_callback(task_id, "cancelled")
    return {"task_id": task_id, "status": "cancelled"}


# ── 4. 能力查询 GET /v1/capabilities ───────────────────────────────
@app.get("/v1/capabilities")
async def capabilities():
    return {
        "version": VERSION,
        "profiles": [{"key": t, "expected_s": _EXPECTED_S[t],
                      "precision": _PRECISION[t]} for t in OPEN_TIERS],
        "objectives": list(OBJECTIVES),
        "constraints": list(SUPPORTED_CONSTRAINTS),
        "data_profiles": list(DATA_PROFILES),
        "result_modes": ["api"] + (["oracle"] if _writer is not None else []),
        "limits": {
            "max_orders_json_push": max_orders(),
            "concurrent_tasks": _runner.concurrency,
            "max_time_limit_s": 1800,
            "queue_max_minutes": 30,
        },
    }


# ── 5. 健康检查 GET /v1/health ─────────────────────────────────────
@app.get("/v1/health")
async def health():
    ledger_ok = True
    try:
        _ledger.count_running()
    except Exception:
        ledger_ok = False
    oracle = None
    if _writer is not None:
        oracle = "ok" if _writer.health() else "error"
    body = {"status": "ok" if ledger_ok else "degraded",
            "ledger": "ok" if ledger_ok else "error",
            "version": VERSION,
            "time": iso8601_cn(datetime.now())}
    if oracle is not None:
        body["oracle"] = oracle
        if oracle == "error":
            body["status"] = "degraded"
    return body


if __name__ == "__main__":
    import uvicorn
    # 默认只听本机：交付的部署都是「算法与业务同机」，绑 0.0.0.0 会让 Windows 每次启动
    # 弹防火墙询问，Windows Server 上弹窗不出现 = 被静默拦截（本地通、外部连不上，最难查）。
    # 容器场景请在 Dockerfile / compose 里显式设 SOLVERBOX_HOST=0.0.0.0。
    uvicorn.run(app, host=os.environ.get("SOLVERBOX_HOST", "127.0.0.1"),
                port=int(os.environ.get("SOLVERBOX_PORT", 8801)))
