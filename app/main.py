# -*- coding: utf-8 -*-
"""应用入口：python -m app.main

只监听 127.0.0.1，不对外网开放；不需要任何云端依赖。
"""
from __future__ import annotations

import asyncio
import sys
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from . import api, db, events
from .config import APP_NAME, APP_VERSION, HOST, PORT, WEB_DIR, ensure_dirs
from .platforms.base import PlatformError


def _startup_login_check() -> None:
    """启动自检：本地解出每个账号的令牌有效期，过期就明确播报。

    为什么放在启动而不是等用户点：jt-cas 只有 24 小时，而用户往往第二天才打开。
    等点下去才报错的体验是「所有按钮都失败」，先播报则是「谁要重新扫码」。
    这里只读本地凭据 + 解 JWT，不发任何网络请求，不会阻塞启动。
    """
    from .services import AccountService
    from . import token as token_info

    try:
        rows = AccountService.sweep_tokens()
    except Exception as e:      # 自检失败不能拖垮启动
        events.log("warn", f"登录态自检失败：{type(e).__name__} {e}", category="auth")
        return

    expired, expiring, ok = [], [], []
    for r in rows:
        info = r.get("token") or {}
        state = info.get("state")
        if r.get("error"):
            events.log("warn", f"{r['label']}：{r['error']}", category="auth")
        elif state == token_info.STATE_EXPIRED:
            expired.append(f"{r['label']}（{info.get('expires_at')} 过期）")
        elif state == token_info.STATE_EXPIRING:
            expiring.append(f"{r['label']}（剩 {info.get('remaining_hours')} 小时）")
        elif state == token_info.STATE_VALID:
            ok.append(f"{r['label']}（剩 {info.get('remaining_hours')} 小时）")

    if ok:
        events.log("info", "登录态有效：" + "、".join(ok), category="auth")
    if expiring:
        events.log("warn", "登录即将过期，请尽快重新扫码：" + "、".join(expiring),
                   category="auth")
    if expired:
        events.log("error",
                   f"{len(expired)} 个账号登录已过期，需要重新扫码：" + "、".join(expired),
                   category="auth")
        # 顺便告诉他们：断掉的刷课任务不会丢，扫码后能继续。
        for r in rows:
            if (r.get("token") or {}).get("state") != token_info.STATE_EXPIRED:
                continue
            try:
                pend = AccountService.resumable_runs(r["id"])
            except Exception:
                pend = []
            if pend:
                events.log("info",
                           f"{r['label']} 有 {len(pend)} 条被登录过期打断的运行，"
                           "重新扫码后可继续", category="auth")


@asynccontextmanager
async def lifespan(app: FastAPI):
    ensure_dirs()
    db.init_db()
    events.bind_loop(asyncio.get_running_loop())
    # 上次进程被杀时还在 running 的运行已经没有线程了，降级成 paused，
    # 否则前端会永远显示"执行中"且点不动。
    from .runner import store as run_store
    run_store.reconcile()
    # 成绩复核线程：把重启前停在 unconfirmed 的考试接着复核下去。
    # 它只调只读接口，开不开都不影响写路径。
    from .runner import review as run_review
    run_review.start()
    pending = run_review.pending_count()
    if pending:
        events.log("info", f"有 {pending} 场考试待复核，已恢复自动复核",
                   category="runner")
    # 自动续登：只对「用户主动保存密码并开启」的账号动作，启动后立刻扫一轮
    # （线程里第一件事就是 tick，不会等满一个周期）。
    from .runner import autologin as run_autologin
    if run_autologin.start():
        events.log("info", f"自动登录守护已启动（每 {run_autologin.TICK_SECONDS} 秒检查一次）",
                   category="auth")
    else:
        events.log("info", "自动登录守护未启用（CP_AUTOLOGIN=0 或已在运行）",
                   category="auth")
    events.log("success", f"{APP_NAME} v{APP_VERSION} 已启动 · http://{HOST}:{PORT}",
               category="system")
    _startup_login_check()
    yield
    run_review.stop()
    from .runner import autologin as run_autologin
    run_autologin.stop()
    events.log("warn", "服务已停止", category="system")


app = FastAPI(title=APP_NAME, version=APP_VERSION, lifespan=lifespan,
              docs_url="/api/docs", redoc_url=None)

app.include_router(api.router)
app.include_router(api.ws_router)


@app.exception_handler(PlatformError)
async def _platform_error_handler(_request, exc: PlatformError):
    return JSONResponse(status_code=400,
                        content={"detail": {"message": str(exc), "kind": exc.kind}})


class _NoCacheStatic(StaticFiles):
    """本地应用不需要缓存：避免改了 CSS/JS 之后浏览器还拿旧文件。"""

    async def get_response(self, path, scope):
        resp = await super().get_response(path, scope)
        resp.headers["Cache-Control"] = "no-cache, must-revalidate"
        return resp


app.mount("/assets", _NoCacheStatic(directory=str(WEB_DIR / "assets")), name="assets")


@app.get("/")
def index() -> FileResponse:
    return FileResponse(str(WEB_DIR / "index.html"),
                        headers={"Cache-Control": "no-store"})


@app.get("/favicon.ico")
def favicon() -> FileResponse:
    return FileResponse(str(WEB_DIR / "assets" / "favicon.svg"), media_type="image/svg+xml")


def main() -> None:
    import uvicorn
    uvicorn.run("app.main:app", host=HOST, port=PORT, reload=False, log_level="info")


if __name__ == "__main__":
    sys.exit(main())
