# -*- coding: utf-8 -*-
"""HTTP API 层。只做参数校验 + 调服务层 + 统一错误映射，不写业务逻辑。"""
from __future__ import annotations

import asyncio
import html
import json
import shutil
import sqlite3
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Body, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import Response

from . import auth_state, db, events, security
from . import token as token_info
from .config import BACKUP_DIR, DB_PATH
from .platforms import get_adapter, has_adapter, list_codes
from .platforms.base import PlatformError
from .runner import RunService
from .runner import autologin as run_autologin
from .runner import review as run_review
from .services import (AccountService, CourseService, ProgressService,
                       ScoreService, TaskService, login_manager)

router = APIRouter(prefix="/api")


def _fail(e: Exception) -> HTTPException:
    if isinstance(e, PlatformError):
        return HTTPException(status_code=400, detail={"message": str(e), "kind": e.kind})
    return HTTPException(status_code=500, detail={"message": f"{type(e).__name__}: {e}",
                                                  "kind": "internal"})


def _acc(account_id: str | None) -> str:
    if account_id:
        return account_id
    a = AccountService.active()
    if not a:
        raise PlatformError("还没有任何账号，请先扫码添加", kind="no_account")
    return a["id"]


def _acc_optional(account_id: str | None) -> str | None:
    """只读列表用：没有账号就返回 None（前端展示空态），不报错。

    写操作（sync / verify / delete）必须用 _acc()，缺账号时明确报错。
    """
    if account_id:
        return account_id
    a = AccountService.active()
    return a["id"] if a else None


# ------------------------------------------------------------------ 系统
@router.get("/health")
def health() -> dict[str, Any]:
    return {"ok": True, "time": datetime.now().isoformat(timespec="seconds")}


@router.get("/system")
def system_info() -> dict[str, Any]:
    from .config import APP_NAME, APP_VERSION, HOST, PORT
    accounts = AccountService.list()
    return {
        "app": APP_NAME, "version": APP_VERSION,
        "host": HOST, "port": PORT,
        "credential_backend": security.backend_name(),
        "db_path": str(DB_PATH),
        "db_size": DB_PATH.stat().st_size if DB_PATH.exists() else 0,
        "platforms": _platforms(),
        "accounts": len(accounts),
        "active_account": next((a for a in accounts if a["is_active"]), None),
        "adapters": list_codes(),
    }


def _platforms() -> list[dict[str, Any]]:
    rows = db.query("SELECT * FROM platforms ORDER BY enabled DESC, name")
    out = []
    for r in rows:
        d = dict(r)
        d["ready"] = bool(d["enabled"]) and has_adapter(d["code"])
        d["account_count"] = db.query_one(
            "SELECT COUNT(*) c FROM accounts WHERE platform_id=?", (d["id"],))["c"]
        # 登录方式直接取适配器的真实能力，别让前端靠猜：
        # 之前这里没返回 supports_password，前端拿到的全是 undefined，
        # 某平台既不支持扫码也不支持密码，用户只能看到
        # 账号密码表单，提交才被后端拒绝（用户反馈）。
        if d["ready"]:
            adapter = get_adapter(d["code"])
            d["supports_qr"] = bool(getattr(adapter, "supports_qr", False))
            d["supports_password"] = bool(getattr(adapter, "supports_password", False))
            d["supports_token"] = callable(getattr(adapter, "login_with_token", None))
            d["supports_oauth"] = bool(getattr(adapter, "supports_oauth", False))
        else:
            d["supports_qr"] = bool(d.get("supports_qr"))
            d["supports_password"] = False
            d["supports_token"] = False
            d["supports_oauth"] = False
        out.append(d)
    return out


@router.get("/platforms")
def platforms() -> list[dict[str, Any]]:
    return _platforms()


# ------------------------------------------------------------------ 账号
@router.get("/accounts")
def accounts_list() -> list[dict[str, Any]]:
    return AccountService.list()


@router.get("/accounts/active")
def accounts_active() -> dict[str, Any] | None:
    return AccountService.active()


@router.post("/accounts/login/start")
def login_start(payload: dict = Body(default={})) -> dict[str, Any]:
    code = (payload or {}).get("platform_code") or "zhihuishu"
    mode = (payload or {}).get("mode") or "qr"
    try:
        sess = login_manager.start(code, mode=mode)
    except Exception as e:
        raise _fail(e) from e
    return sess.public()


@router.post("/accounts/login/captcha")
def login_captcha(payload: dict = Body(default={})) -> dict[str, Any]:
    """取一张登录图形验证码。仅 supports_captcha 平台可用。

    返回的 PNG 以 data URL 形式给前端直接 <img src>；验证码与匿名会话绑定，
    真实识别必须由人完成，服务端不提供任何自动识别。
    """
    import base64
    code = (payload or {}).get("platform_code") or "zhihuishu"
    try:
        data = AccountService.begin_captcha(code)
    except Exception as e:
        raise _fail(e) from e
    png = data.get("png") or b""
    return {
        "challenge_id": data["challenge_id"],
        "png": "data:image/png;base64," + base64.b64encode(png).decode("ascii"),
        "expires_in": int(data.get("expires_in") or 180),
    }


@router.post("/accounts/login/password")
def login_with_password(payload: dict = Body(default={})) -> dict[str, Any]:
    """账号密码登录。与扫码登录**并列**，不依赖扫码、也不需要先有账号。

    save_password=True 时才会把密码 DPAPI 加密存下来并开启自动登录；
    默认 False —— 只在内存里用一次。
    需要验证码的平台必须同时传 captcha_id + captcha_code，且不会被开启自动登录。
    """
    p = payload or {}
    account = (p.get("account") or "").strip()
    password = p.get("password") or ""
    platform_code = (p.get("platform_code") or "zhihuishu").strip()
    if not account or not password:
        raise HTTPException(status_code=400,
                            detail={"message": "账号和密码都不能为空",
                                    "kind": "password_wrong"})
    captcha = None
    cid = p.get("captcha_id") or p.get("challenge_id")
    if cid:
        captcha = {"challenge_id": str(cid), "code": str(p.get("captcha_code") or "")}
    try:
        res = AccountService.login_with_password(
            platform_code, account, password,
            save_password=bool(p.get("save_password")),
            school_id=p.get("school_id"),
            captcha=captcha)
        events.emit("accounts_changed")
        return res
    except Exception as e:
        raise _fail(e) from e


@router.post("/accounts/login/token")
def login_with_token(payload: dict = Body(default={})) -> dict[str, Any]:
    """Token 登录：粘贴浏览器 Network 里复制的 Bearer token。

    token 只在内存里用一次做校验，校验通过后进 DPAPI 加密的凭据库，
    接口返回里不含 token，日志里也不记。过期只能重新粘贴，无法自动续。
    """
    p = payload or {}
    platform_code = (p.get("platform_code") or "zhihuishu").strip()
    token = (p.get("access_token") or p.get("token") or "").strip()
    if not token:
        raise HTTPException(status_code=400,
                            detail={"message": "token 不能为空",
                                    "kind": "auth"})
    try:
        res = AccountService.login_with_token(platform_code, token)
        events.emit("accounts_changed")
        return res
    except Exception as e:
        raise _fail(e) from e


@router.get("/accounts/schools")
def accounts_schools(q: str = "", limit: int = 20,
                     platform_code: str = "zhihuishu") -> list[dict[str, Any]]:
    """学号登录用的学校检索。平台侧 9666 所学校、约 850KB，后端缓存一天。"""
    try:
        adapter = get_adapter(platform_code)
    except Exception:
        return []
    fn = getattr(adapter, "get_schools", None)
    if not callable(fn):
        return []
    try:
        return fn(q, limit)
    except Exception as e:
        raise _fail(e) from e



# ------------------------------------------------------------------ OAuth 回调
def _oauth_page(ok: bool, message: str = "") -> str:
    """SSO 回调落页：成功只告诉用户回 CoursePilot，不回显 token；
    失败显示原因（error 来自 SSO，先转义）。"""
    title = "登录成功" if ok else "登录失败"
    body = ("请回到 CoursePilot，账号会自动加上，本页可以关闭。"
            if ok else (message or "没有收到登录凭证，请重新操作。"))
    return (
        '<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">'
        f'<title>{title} - CoursePilot</title></head>'
        '<body style="font-family:system-ui,sans-serif;display:flex;min-height:100vh;'
        'align-items:center;justify-content:center;background:#f4f6f8;color:#222;margin:0">'
        '<div style="text-align:center;padding:32px">'
        f'<h1 style="font-size:22px;margin:0 0 12px">{title}</h1>'
        f'<p style="color:#666;margin:0">{html.escape(body)}</p></div>'
        '<script>setTimeout(function(){try{window.close()}catch(e){}},1500);</script>'
        '</body></html>'
    )


@router.get("/accounts/login/oauth/callback/{sid}")
def oauth_callback(sid: str, token: str | None = None,
                   error: str | None = None):
    """SSO OAuth 回调：浏览器里短信登录完，SSO 把 ?token=<SSO token> 带回这里。

    只把 token 存进内存会话，真正的换取在轮询线程的 poll_login 里做；
    本页不回显 token。回调地址是本机回环（127.0.0.1:8787），sid 是
    16 位随机串，10 分钟过期。"""
    sess = login_manager.get(sid)
    if sess is None:
        return Response(content=_oauth_page(False, "登录会话不存在或已过期"),
                        media_type="text/html", status_code=404)
    if sess.is_terminal:
        return Response(content=_oauth_page(False, "这个登录会话已经结束"),
                        media_type="text/html", status_code=400)
    if token:
        sess.hk["sso_token"] = token
        return Response(content=_oauth_page(True), media_type="text/html")
    return Response(content=_oauth_page(False, error or "没有收到登录凭证"),
                    media_type="text/html", status_code=400)


@router.get("/accounts/login/{sid}")
def login_status(sid: str) -> dict[str, Any]:
    sess = login_manager.get(sid)
    if sess is None:
        raise HTTPException(404, detail={"message": "登录会话不存在或已过期", "kind": "not_found"})
    return sess.public()


@router.get("/accounts/login/{sid}/qr.png")
def login_qr(sid: str) -> Response:
    sess = login_manager.get(sid)
    if sess is None or not sess.qr_png:
        raise HTTPException(404, detail={"message": "二维码不可用", "kind": "not_found"})
    return Response(content=sess.qr_png, media_type="image/png",
                    headers={"Cache-Control": "no-store, max-age=0"})


@router.post("/accounts/login/{sid}/cancel")
def login_cancel(sid: str) -> dict[str, Any]:
    ok = login_manager.cancel(sid)
    return {"ok": ok}


@router.post("/accounts/{aid}/activate")
def account_activate(aid: str) -> dict[str, Any]:
    try:
        return AccountService.activate(aid)
    except Exception as e:
        raise _fail(e) from e


@router.post("/accounts/{aid}/verify")
def account_verify(aid: str) -> dict[str, Any]:
    try:
        return AccountService.verify(aid)
    except Exception as e:
        raise _fail(e) from e


@router.delete("/accounts/{aid}")
def account_delete(aid: str) -> dict[str, Any]:
    try:
        AccountService.delete(aid)
        return {"ok": True}
    except Exception as e:
        raise _fail(e) from e


# ------------------------------------------------------------------ 密码与自动登录
@router.post("/accounts/{aid}/password")
def account_set_password(aid: str, payload: dict = Body(default={})) -> dict[str, Any]:
    """修改已保存的密码。enable_auto 省略时保持原来的开关状态。"""
    p = payload or {}
    account = (p.get("account") or "").strip()
    password = p.get("password") or ""
    if not account or not password:
        raise HTTPException(status_code=400,
                            detail={"message": "账号和密码都不能为空",
                                    "kind": "password_wrong"})
    try:
        res = AccountService.set_password(aid, account, password,
                                          enable_auto=p.get("enable_auto"),
                                          school_id=p.get("school_id"))
        events.emit("accounts_changed")
        return res
    except Exception as e:
        raise _fail(e) from e


@router.delete("/accounts/{aid}/password")
def account_clear_password(aid: str) -> dict[str, Any]:
    """删除保存的密码，同时关闭自动登录（没有密码就没法自动登）。"""
    try:
        res = AccountService.clear_password(aid)
        events.emit("accounts_changed")
        return res
    except Exception as e:
        raise _fail(e) from e


@router.post("/accounts/{aid}/auto-login")
def account_set_auto_login(aid: str, payload: dict = Body(default={})) -> dict[str, Any]:
    try:
        res = AccountService.set_auto_login(aid, bool((payload or {}).get("enabled")))
        events.emit("accounts_changed")
        return res
    except Exception as e:
        raise _fail(e) from e


@router.post("/accounts/{aid}/relogin")
def account_relogin(aid: str) -> dict[str, Any]:
    """立即用已保存的密码重登一次。同样只尝试一次，失败即止。"""
    try:
        res = AccountService.relogin_with_password(aid, trigger="manual")
        events.emit("accounts_changed")
        return res
    except Exception as e:
        raise _fail(e) from e


# ------------------------------------------------------------------ 登录态
@router.get("/auth/state")
def auth_state_list() -> dict[str, Any]:
    """所有账号的令牌状态汇总。纯本地计算，不发网络请求。"""
    rows = AccountService.list()
    return {
        "accounts": [{"id": a["id"], "label": a["label"], "status": a["status"],
                      "is_active": a["is_active"], "token": a["token"],
                      "login_method": a["login_method"],
                      "login_method_text": a["login_method_text"],
                      "has_password": a["has_password"],
                      "auto_login": a["auto_login"],
                      "last_login_at": a["last_login_at"],
                      "auto_login_at": a["auto_login_at"],
                      "auto_login_ok": a["auto_login_ok"],
                      "auto_login_msg": a["auto_login_msg"],
                      "auth_lost": a["auth_lost"],
                      "auth_lost_reason": a["auth_lost_reason"]} for a in rows],
        "lost": auth_state.all_lost(),
        "warn_hours": token_info.WARN_HOURS,
        "autologin": {"enabled": run_autologin.ENABLED,
                      "running": run_autologin.is_running(),
                      "tick_seconds": run_autologin.TICK_SECONDS},
        "now": datetime.now().isoformat(timespec="seconds"),
    }


@router.post("/auth/refresh-hours")
def auth_refresh_hours(payload: dict = Body(default={})) -> dict[str, Any]:
    """调整「即将过期」预警阈值（小时）。0 表示关闭预警。"""
    hours = float((payload or {}).get("hours") or 0)
    token_info.WARN_HOURS = max(0.0, hours)
    events.log("info", f"登录过期预警阈值已设为 {token_info.WARN_HOURS} 小时",
               category="auth")
    return {"warn_hours": token_info.WARN_HOURS}


@router.get("/auth/resumable")
def auth_resumable(account_id: str | None = None) -> dict[str, Any]:
    """被登录过期打断、重新扫码后可以继续的运行。"""
    aid = _acc_optional(account_id)
    if not aid:
        return {"runs": [], "auth_lost": False}
    return {"runs": AccountService.resumable_runs(aid),
            "auth_lost": auth_state.is_lost(aid)}


# ------------------------------------------------------------------ 课程
@router.get("/courses")
def courses(account_id: str | None = Query(default=None)) -> list[dict[str, Any]]:
    aid = _acc_optional(account_id)
    return CourseService.list(aid) if aid else []


@router.post("/courses/sync")
def courses_sync(payload: dict = Body(default={})) -> list[dict[str, Any]]:
    aid = _acc((payload or {}).get("account_id"))
    try:
        return CourseService.sync(aid)
    except Exception as e:
        raise _fail(e) from e


# ------------------------------------------------------------------ 成绩
@router.get("/scores")
def scores(account_id: str | None = None, course_id: str | None = None) -> dict[str, Any]:
    aid = _acc_optional(account_id)
    if not aid:
        return {"total_score": None, "items": [], "message": "还没有账号，请先扫码添加"}
    cid = course_id or (CourseService.list(aid)[0]["course_id"]
                        if CourseService.list(aid) else None)
    if not cid:
        return {"total_score": None, "items": [], "message": "该账号还没有课程数据"}
    snap = ScoreService.latest(aid, cid)
    return snap or {"total_score": None, "items": [],
                    "message": "暂无成绩快照，请先同步"}


@router.post("/scores/sync")
def scores_sync(payload: dict = Body(default={})) -> dict[str, Any]:
    aid = _acc((payload or {}).get("account_id"))
    cid = (payload or {}).get("course_id")
    if not cid:
        lst = CourseService.list(aid)
        if not lst:
            raise _fail(PlatformError("请先同步课程列表", kind="no_course"))
        cid = lst[0]["course_id"]
    try:
        return ScoreService.sync(aid, cid)
    except Exception as e:
        raise _fail(e) from e


@router.get("/scores/history")
def scores_history(account_id: str | None = None, course_id: str | None = None,
                   limit: int = 30) -> list[dict[str, Any]]:
    aid = _acc_optional(account_id)
    if not aid:
        return []
    cid = course_id or (CourseService.list(aid)[0]["course_id"]
                        if CourseService.list(aid) else None)
    if not cid:
        return []
    return ScoreService.history(aid, cid, limit)


# ------------------------------------------------------------------ 任务 / 进度
@router.get("/tasks")
def tasks(account_id: str | None = None, course_id: str | None = None) -> list[dict[str, Any]]:
    aid = _acc_optional(account_id)
    return TaskService.list(aid, course_id) if aid else []


@router.post("/tasks/sync")
def tasks_sync(payload: dict = Body(default={})) -> list[dict[str, Any]]:
    aid = _acc((payload or {}).get("account_id"))
    cid = (payload or {}).get("course_id")
    if not cid:
        lst = CourseService.list(aid)
        if not lst:
            raise _fail(PlatformError("请先同步课程列表", kind="no_course"))
        cid = lst[0]["course_id"]
    try:
        return TaskService.sync(aid, cid)
    except Exception as e:
        raise _fail(e) from e


@router.get("/progress")
def progress(account_id: str | None = None, course_id: str | None = None) -> dict[str, Any]:
    aid = _acc_optional(account_id)
    if not aid:
        return {"percent": None}
    cid = course_id or (CourseService.list(aid)[0]["course_id"]
                        if CourseService.list(aid) else None)
    if not cid:
        return {"percent": None}
    return ProgressService.get(aid, cid)


@router.post("/progress/sync")
def progress_sync(payload: dict = Body(default={})) -> dict[str, Any]:
    aid = _acc((payload or {}).get("account_id"))
    cid = (payload or {}).get("course_id")
    if not cid:
        lst = CourseService.list(aid)
        if not lst:
            raise _fail(PlatformError("请先同步课程列表", kind="no_course"))
        cid = lst[0]["course_id"]
    try:
        return ProgressService.sync(aid, cid)
    except Exception as e:
        raise _fail(e) from e


# ------------------------------------------------------------------ 刷课运行
def _course_or_default(account_id: str, course_id: str | None) -> str:
    if course_id:
        return course_id
    lst = CourseService.list(account_id)
    if not lst:
        raise PlatformError("请先同步课程列表", kind="no_course")
    return lst[0]["course_id"]


@router.post("/runs/precheck")
def runs_precheck(payload: dict = Body(default={})) -> dict[str, Any]:
    """只读检查：展开知识点、算题库覆盖率、给出跳过原因。不写平台。"""
    aid = _acc((payload or {}).get("account_id"))
    cid = _course_or_default(aid, (payload or {}).get("course_id"))
    try:
        target = float((payload or {}).get("target") or 90)
    except (TypeError, ValueError):
        target = 90.0
    try:
        return RunService.precheck(aid, cid, target)
    except Exception as e:
        raise _fail(e) from e


@router.get("/runs/active")
def runs_active(account_id: str | None = None) -> dict[str, Any] | None:
    aid = _acc_optional(account_id)
    return RunService.active(aid) if aid else None


@router.get("/runs")
def runs_list(account_id: str | None = None,
              limit: int = 10) -> list[dict[str, Any]]:
    aid = _acc_optional(account_id)
    return RunService.history(aid, limit) if aid else []


@router.get("/runs/{run_id}")
def run_get(run_id: str, account_id: str | None = None,
            with_logs: bool = True) -> dict[str, Any]:
    aid = _acc(account_id)
    try:
        run = RunService.get(run_id, aid)
        run["logs"] = RunService.logs(run_id, aid, 200) if with_logs else []
        return run
    except Exception as e:
        raise _fail(e) from e


@router.post("/runs/{run_id}/start")
def run_start(run_id: str, payload: dict = Body(default={})) -> dict[str, Any]:
    aid = _acc((payload or {}).get("account_id"))
    try:
        return RunService.start(run_id, aid,
                                confirm=bool((payload or {}).get("confirm")),
                                max_points=int((payload or {}).get("max_points") or 0))
    except Exception as e:
        raise _fail(e) from e


@router.post("/runs/{run_id}/pause")
def run_pause(run_id: str, payload: dict = Body(default={})) -> dict[str, Any]:
    aid = _acc((payload or {}).get("account_id"))
    try:
        return RunService.pause(run_id, aid)
    except Exception as e:
        raise _fail(e) from e


@router.post("/runs/{run_id}/resume")
def run_resume(run_id: str, payload: dict = Body(default={})) -> dict[str, Any]:
    aid = _acc((payload or {}).get("account_id"))
    try:
        return RunService.resume(run_id, aid,
                                 confirm=bool((payload or {}).get("confirm")),
                                 max_points=int((payload or {}).get("max_points") or 0))
    except Exception as e:
        raise _fail(e) from e


@router.post("/runs/{run_id}/cancel")
def run_cancel(run_id: str, payload: dict = Body(default={})) -> dict[str, Any]:
    aid = _acc((payload or {}).get("account_id"))
    try:
        return RunService.cancel(run_id, aid)
    except Exception as e:
        raise _fail(e) from e


# ------------------------------------------------------------------ 成绩复核
@router.post("/runs/{run_id}/review")
def run_review_now(run_id: str, payload: dict = Body(default={})) -> dict[str, Any]:
    """手动触发一次成绩复核（只读：只重查任务状态与成绩接口）。

    自动复核按 30s/2min/5min 跑；这里给用户一个"我现在就想知道"
    的按钮，忽略时间点，但**不会**开考或交卷。
    """
    aid = _acc((payload or {}).get("account_id"))
    try:
        RunService.get(run_id, aid)          # 顺带做账号归属校验
        result = run_review.scan(run_id, force=True)
        result["pending"] = run_review.pending_count()
        return result
    except Exception as e:
        raise _fail(e) from e


@router.get("/exam-reviews")
def exam_review_records(item_id: str = "", run_id: str = "",
                        limit: int = 50) -> dict[str, Any]:
    """复核流水：每次复核的时间、结果、原因、前后得分率。"""
    return {"pending": run_review.pending_count(),
            "worker": run_review.is_running(),
            "delays": list(run_review.REVIEW_DELAYS),
            "records": run_review.records(item_id=item_id, run_id=run_id,
                                          limit=limit)}


# ------------------------------------------------------------------ 总览
@router.get("/overview")
def overview() -> dict[str, Any]:
    acc = AccountService.active()
    if not acc:
        return {"account": None, "courses": 0, "score": None, "progress": None,
                "tasks": [], "empty": True}
    aid = acc["id"]
    courses = CourseService.list(aid)
    cid = courses[0]["course_id"] if courses else None
    snap = ScoreService.latest(aid, cid) if cid else None
    prog = ProgressService.get(aid, cid) if cid else {"percent": None}
    runs = db.rows_to_dict(db.query(
        "SELECT * FROM sync_runs WHERE account_id=? ORDER BY id DESC LIMIT 5", (aid,)))
    return {
        "account": acc,
        "courses": len(courses),
        "course": courses[0] if courses else None,
        "score": snap,
        "progress": prog,
        "tasks": TaskService.list(aid, cid)[:6] if cid else [],
        "recent_sync": runs,
        "empty": not courses,
    }


# ------------------------------------------------------------------ 日志
@router.get("/logs")
def logs(limit: int = 100, level: str | None = None) -> list[dict[str, Any]]:
    return events.recent(limit, level)


@router.delete("/logs")
def logs_clear() -> dict[str, Any]:
    events.clear()
    return {"ok": True}


# ------------------------------------------------------------------ 备份
@router.post("/backup")
def backup() -> dict[str, Any]:
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    dst = BACKUP_DIR / f"coursepilot-{ts}.db"
    src = db.get_conn()
    src.commit()
    try:
        dst_conn = sqlite3.connect(dst)
        src.backup(dst_conn)
        dst_conn.close()
    except Exception:
        shutil.copy2(DB_PATH, dst)
    size = dst.stat().st_size
    db.execute("INSERT INTO backups(path,size,created_at,note) VALUES(?,?,?,?)",
               (str(dst), size, datetime.now().isoformat(timespec="seconds"),
                "manual backup"))
    events.log("success", f"已创建数据库备份：{dst.name}（{size} 字节）", category="backup")
    return {"path": str(dst), "size": size}


@router.get("/backups")
def backups() -> list[dict[str, Any]]:
    return db.rows_to_dict(db.query("SELECT * FROM backups ORDER BY id DESC LIMIT 20"))


# ------------------------------------------------------------------ WebSocket
ws_router = APIRouter()


@ws_router.websocket("/api/ws")
async def ws_endpoint(ws: WebSocket) -> None:
    await ws.accept()
    q = events.subscribe()
    try:
        await ws.send_text(json.dumps({"event": "hello",
                                       "ts": datetime.now().isoformat(timespec="seconds")}))
        while True:
            try:
                msg = await asyncio.wait_for(q.get(), timeout=20)
                await ws.send_text(msg)
            except asyncio.TimeoutError:
                await ws.send_text(json.dumps({"event": "ping"}))
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        events.unsubscribe(q)


@router.get("/debug/routes")
def debug_routes(request: Request) -> list[str]:
    return sorted({f"{r.methods} {r.path}" for r in request.app.routes
                   if hasattr(r, "methods") and r.path.startswith("/api")})
