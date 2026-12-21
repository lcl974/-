"""任务终态回调：算完主动唤醒调用方，替代 worker 高频轮询。

契约（2026-11-25 21:23 定）：

    POST {callback_url}
    Content-Type: application/json
    {"task_id": "<算法侧 task_id>", "status": "done|failed|cancelled"}

    · 超时 2 秒；失败重试 2 次（等待 1 秒、2 秒）
    · 后台线程 fire-and-forget，绝不阻塞求解返回
    · **任何异常只写日志**——回调失败不影响求解结果，也不影响 /v1/runs 查询
    · 同一 task_id 重复回调是允许的（调用方靠轮询兜底，不做去重）
    · 未提供 callback_url 时完全不进入本模块（老路径行为不变）

只用标准库 urllib：Nuitka 打包不带新依赖。
"""
from __future__ import annotations

import json
import logging
import threading
import time
import urllib.error
import urllib.request

log = logging.getLogger("solverbox.callback")

TIMEOUT_S = 2.0
RETRY_DELAYS = (1.0, 2.0)          # 首次失败后等 1s，再失败等 2s，共 3 次尝试
_SCHEMES = ("http://", "https://")

TERMINAL_STATUSES = ("done", "failed", "cancelled")


def is_valid_url(url) -> bool:
    """只接受 http/https 绝对地址（其余一律当作未提供，不做回调）。"""
    return isinstance(url, str) and url.lower().startswith(_SCHEMES) and len(url) > 8


def _post_once(url: str, payload: dict) -> bool:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url, data=body, method="POST",
        headers={"Content-Type": "application/json",
                 "Content-Length": str(len(body))})
    with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:
        return 200 <= resp.status < 300


def _deliver(url: str, task_id: str, status: str) -> None:
    """后台线程主体：完整吞掉所有异常，只留日志。"""
    payload = {"task_id": task_id, "status": status}
    attempts = len(RETRY_DELAYS) + 1
    for i in range(attempts):
        try:
            if _post_once(url, payload):
                log.info("callback delivered task=%s status=%s attempt=%d",
                         task_id, status, i + 1)
                return
            log.warning("callback rejected task=%s status=%s attempt=%d (non-2xx)",
                        task_id, status, i + 1)
        except Exception as e:                       # noqa: BLE001 —— 绝不能抛出去
            log.warning("callback failed task=%s status=%s attempt=%d: %s",
                        task_id, status, i + 1, str(e)[:160])
        if i < len(RETRY_DELAYS):
            try:
                time.sleep(RETRY_DELAYS[i])
            except Exception:                        # 解释器退出中
                return
    log.warning("callback gave up task=%s status=%s after %d attempts",
                task_id, status, attempts)


def notify(url: str, task_id: str, status: str) -> None:
    """发起回调（异步）。任何情况下都立即返回，不向调用方抛异常。"""
    if not url or status not in TERMINAL_STATUSES:
        return
    try:
        threading.Thread(target=_deliver, args=(url, task_id, status),
                         name=f"solverbox-callback-{task_id}", daemon=True).start()
    except Exception as e:                           # noqa: BLE001
        log.warning("callback spawn failed task=%s: %s", task_id, str(e)[:160])
