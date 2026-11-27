# -*- coding: utf-8 -*-
"""账号密码「自动续登」守护。

设计目标只有一个：**在用户主动启用后，把「每天要人扫码」变成「没人管也能跑」**。
它不改变会话时长——jt-cas 固定 24 小时，谁都改不了（见 app/token.py 的实测）。

硬性约束（写进代码，不靠自觉）：
  1. 只对 auto_login=1 且**已保存密码**的账号动作；
  2. 同一次令牌过期**只尝试一次**（用 token_expires_at 作为"这一次"的标记）；
  3. 失败即停：密码错、验证码、短信验证、账号锁定都属不可重试，
     记下原因等人工处理，绝不循环重试（平台连续 5 次错会锁 5 分钟）；
  4. 成功且新凭据验证通过后，自动恢复被登录过期打断的运行。

线程每 TICK 秒扫一次，只做本地判断（读库里的 token_expires_at），
真正需要重登时才发一次登录请求。可以用 CP_AUTOLOGIN=0 整体关掉。
"""
from __future__ import annotations

import os
import threading
import time
from datetime import datetime
from typing import Any

from .. import db, events
from ..services import AccountService, PasswordVault

ENABLED = (os.environ.get("CP_AUTOLOGIN") or "1") not in ("0", "false", "False")
TICK_SECONDS = max(30, int(os.environ.get("CP_AUTOLOGIN_TICK") or 300))

_stop = threading.Event()
_thread: threading.Thread | None = None
_lock = threading.Lock()
# 进程内再兜一层：记录每个账号「为哪个 exp 值尝试过」，防止多线程/多次 tick 重复打
_attempted: dict[str, str] = {}


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def candidates(now: float | None = None) -> list[dict[str, Any]]:
    """挑出「该自动续登」的账号。只看库里的绝对过期时间，不发请求。"""
    from .. import token as token_info

    now = time.time() if now is None else now
    out: list[dict[str, Any]] = []
    rows = db.query(
        "SELECT id,label,token_expires_at,auto_login,pwd_blob,auto_login_at"
        " FROM accounts WHERE auto_login=1")
    for r in rows:
        d = dict(r)
        if not d.get("pwd_blob"):
            continue            # 开关开着但密码被删了，跳过（正常流程不会出现）
        st = token_info.state_from_expires_at(d.get("token_expires_at"), now=now)
        exp = d.get("token_expires_at") or ""
        if st["state"] != token_info.STATE_EXPIRED:
            continue
        if _attempted.get(d["id"]) == exp:
            continue            # 这一次过期已经试过了，等下次过期再说
        d["token"] = st
        out.append(d)
    return out


def tick(now: float | None = None, *, force: bool = False) -> dict[str, Any]:
    """扫一轮。返回 {checked, tried, ok, failed, results}。

    force=True 时忽略「本次过期已尝试」的闸门（供手动"立即重登"使用）。
    """
    if not ENABLED and not force:
        return {"checked": 0, "tried": 0, "ok": 0, "failed": 0,
                "results": [], "disabled": True}

    cands = candidates(now)
    results: list[dict[str, Any]] = []
    for d in cands:
        exp = d.get("token_expires_at") or ""
        with _lock:
            if _attempted.get(d["id"]) == exp:
                continue
            _attempted[d["id"]] = exp      # 先占坑，避免并发重复登录
        events.log("info", f"{d['label']} 登录已过期，尝试自动登录",
                   category="auth", account_id=d["id"])
        res = AccountService.relogin_with_password(d["id"], trigger="auto")
        results.append({"account_id": d["id"], "label": d["label"], **res})
        if not res.get("ok"):
            events.log("warn",
                       f"{d['label']} 自动登录失败：{res.get('message')}"
                       f"（{res.get('kind')}），等待人工处理",
                       category="auth", account_id=d["id"])
    ok = sum(1 for r in results if r.get("ok"))
    return {"checked": len(cands), "tried": len(results), "ok": ok,
            "failed": len(results) - ok, "results": results,
            "at": _now()}


def _loop() -> None:
    while not _stop.is_set():
        try:
            r = tick()
            if r.get("tried"):
                events.log("info", f"自动登录：尝试 {r['tried']} 个，成功 {r['ok']}",
                           category="auth")
        except Exception as e:      # 守护线程绝不能因为异常死掉
            events.log("error", f"自动登录线程异常：{type(e).__name__} {e}",
                       category="auth")
        _stop.wait(TICK_SECONDS)


def start() -> bool:
    global _thread
    if not ENABLED:
        return False
    with _lock:
        if _thread and _thread.is_alive():
            return False
        _stop.clear()
        _thread = threading.Thread(target=_loop, name="autologin", daemon=True)
        _thread.start()
        return True


def stop() -> None:
    _stop.set()


def is_running() -> bool:
    return bool(_thread and _thread.is_alive())


def reset_attempts() -> None:
    """测试用：清掉进程内的「已尝试」记录。"""
    with _lock:
        _attempted.clear()
