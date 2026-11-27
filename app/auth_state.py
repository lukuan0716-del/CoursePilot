# -*- coding: utf-8 -*-
"""认证失效的进程内熔断状态。

为什么需要它：平台的登录态过期后，**每一个**业务接口都会返回 401。
如果执行器按「一个知识点失败不影响其他知识点」的既有策略继续跑，
就会变成 53 个知识点每个都发几次请求、全部 401、全部记失败——
既污染运行结果，也让日志里真正的根因（登录过期）被淹没。

做法：平台层一旦捕获 401，就调用 `mark_lost()` 打上标记；
执行器在每个任务开始前查 `is_lost()`，命中就**不再派发**剩余任务，
把整条运行停在「等重新扫码」的状态，扫码成功后 `clear()` 再继续。

为什么用 ContextVar 而不是全局变量：一次运行里可能有多个账号的会话，
也可能是服务进程里同时存在别的账号操作。ContextVar 让「当前正在为哪个账号
发请求」这件事跟着线程走，不会张冠李戴。
（注意：线程池不会自动继承父线程的 context，所以执行器必须在每个
 worker 的开头显式 `set_current()`——见 executor.work。）
"""
from __future__ import annotations

import threading
from contextvars import ContextVar
from datetime import datetime
from typing import Any

_CUR: ContextVar[str] = ContextVar("cp_current_account", default="")

_LOCK = threading.Lock()
# account_id -> {"reason": str, "at": iso, "code": int, "generation": int}
_LOST: dict[str, dict[str, Any]] = {}
# 每次登录成功 +1，用来识别「这是登录前的旧失败」
_GENERATION: dict[str, int] = {}


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


# ---------------------------------------------------------------- 当前账号
def set_current(account_id: str) -> None:
    _CUR.set(account_id or "")


def current() -> str:
    return _CUR.get() or ""


# ---------------------------------------------------------------- 熔断
def mark_lost(reason: str = "", *, code: int = 401,
              account_id: str | None = None) -> dict[str, Any] | None:
    """标记某账号登录已失效。返回当前状态；无账号上下文时返回 None。"""
    aid = account_id or current()
    if not aid:
        return None
    with _LOCK:
        prev = _LOST.get(aid)
        # 已经标记过就不覆盖首次原因：第一次的 401 才是真根因，
        # 后面的多半是并发线程跟着一起撞上来的。
        if prev is not None:
            prev["hits"] = int(prev.get("hits") or 1) + 1
            return dict(prev)
        state = {
            "reason": reason or "登录态已失效，请重新扫码",
            "at": _now(),
            "code": code,
            "hits": 1,
            "generation": _GENERATION.get(aid, 0),
        }
        _LOST[aid] = state
        return dict(state)


def is_lost(account_id: str | None = None) -> bool:
    aid = account_id or current()
    if not aid:
        return False
    with _LOCK:
        return aid in _LOST


def state(account_id: str) -> dict[str, Any] | None:
    with _LOCK:
        s = _LOST.get(account_id)
        return dict(s) if s else None


def clear(account_id: str, *, bump_generation: bool = True) -> int:
    """清除熔断标记。重新扫码成功后调用。

    返回被解除的账号数量（0/1），方便调用方决定要不要提示「已恢复」。
    """
    with _LOCK:
        hit = 1 if _LOST.pop(account_id, None) else 0
        if bump_generation:
            _GENERATION[account_id] = _GENERATION.get(account_id, 0) + 1
        return hit


def generation(account_id: str) -> int:
    with _LOCK:
        return _GENERATION.get(account_id, 0)


def all_lost() -> dict[str, dict[str, Any]]:
    with _LOCK:
        return {k: dict(v) for k, v in _LOST.items()}


def reset_all() -> None:
    """测试用：清空全部状态。"""
    with _LOCK:
        _LOST.clear()
        _GENERATION.clear()
