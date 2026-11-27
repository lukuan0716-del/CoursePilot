# -*- coding: utf-8 -*-
"""运行日志与实时事件总线。

两件事：
1. log()：写 SQLite（持久）+ 推 WebSocket（实时）。UI 的「运行记录」页直接读这两处。
2. ws 广播：账号状态、登录阶段、同步进度都通过这里推给前端，不用前端轮询。
"""
from __future__ import annotations

import asyncio
import json
import threading
from collections import deque
from datetime import datetime
from typing import Any

from . import db

_ring: deque[dict[str, Any]] = deque(maxlen=500)
_ring_lock = threading.Lock()
_subscribers: set[asyncio.Queue] = set()
_loop: asyncio.AbstractEventLoop | None = None


def bind_loop(loop: asyncio.AbstractEventLoop) -> None:
    global _loop
    _loop = loop


def subscribe() -> asyncio.Queue:
    q: asyncio.Queue = asyncio.Queue(maxsize=200)
    _subscribers.add(q)
    return q


def unsubscribe(q: asyncio.Queue) -> None:
    _subscribers.discard(q)


def _broadcast(payload: dict[str, Any]) -> None:
    if not _subscribers:
        return
    data = json.dumps(payload, ensure_ascii=False)
    dead = []
    for q in list(_subscribers):
        try:
            q.put_nowait(data)
        except asyncio.QueueFull:
            dead.append(q)
    for q in dead:
        _subscribers.discard(q)


def emit(event: str, **fields: Any) -> None:
    """线程安全地向前端推事件（后台线程里也能调用）。"""
    payload = {"event": event, "ts": datetime.now().isoformat(timespec="seconds"), **fields}
    if _loop is None or _loop.is_closed():
        return
    try:
        _loop.call_soon_threadsafe(_broadcast, payload)
    except RuntimeError:
        pass


def log(level: str, message: str, *, category: str = "app",
        account_id: str | None = None, detail: str = "", persist: bool = True,
        push: bool = True) -> dict[str, Any]:
    ts = datetime.now().isoformat(timespec="seconds")
    record = {"ts": ts, "level": level, "category": category,
              "account_id": account_id, "message": message, "detail": detail}
    with _ring_lock:
        _ring.append(record)
    if persist:
        try:
            db.execute(
                "INSERT INTO app_logs(ts,level,category,account_id,message,detail) "
                "VALUES(?,?,?,?,?,?)",
                (ts, level, category, account_id, message, detail[:4000]))
        except Exception:
            pass
    if push:
        emit("log", **record)
    return record


def recent(limit: int = 100, level: str | None = None) -> list[dict[str, Any]]:
    if level:
        rows = db.query(
            "SELECT * FROM app_logs WHERE level=? ORDER BY id DESC LIMIT ?", (level, limit))
    else:
        rows = db.query("SELECT * FROM app_logs ORDER BY id DESC LIMIT ?", (limit,))
    return db.rows_to_dict(rows)


def clear() -> None:
    db.execute("DELETE FROM app_logs")
    with _ring_lock:
        _ring.clear()
