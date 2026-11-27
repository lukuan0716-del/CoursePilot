# -*- coding: utf-8 -*-
"""RunService：一键刷课对外的唯一门面。

API 层只跟这里打交道，不直接碰 store/planner/executor。
职责边界：
  * 校验账号归属（别人的 run 不能操作）
  * 登录闸（令牌过期直接拒绝，不发任何请求）
  * 预检 → 建 run → 启动执行 → 暂停/继续/取消
  * 执行细节全部交给 executor，这里不写业务规则

重建说明（2026-11-19）：原文件被误删。方法签名与参数完全按 app/api.py
里的调用点还原；登录闸的报错文案由 tools/test_token_guard.py 的 T7 钉死。
"""
from __future__ import annotations

from typing import Any

from .. import auth_state, events
from .. import token as token_info
from ..platforms import get_adapter
from ..platforms.base import PlatformError
from ..services import AccountService, CourseService
from . import executor, planner, store

DEFAULT_TARGET = 90.0


def _ensure_login(account_id: str) -> None:
    """执行前的登录闸：令牌已过期就别发请求了，直接让用户重登。

    放在这里而不是 executor 里，是因为"能不能开始"应该在点按钮的那一刻就知道，
    而不是等开了卷、写了答案才发现登录失效——那时已经在平台上留下痕迹了。
    """
    row = AccountService._row(account_id)
    exp = row["token_expires_at"] if "token_expires_at" in row.keys() else None
    st = token_info.state_from_expires_at(exp)
    if st["state"] == token_info.STATE_EXPIRED:
        left = abs(float(st.get("remaining_hours") or 0))
        raise PlatformError(
            f"登录已过期（{exp}，已超期 {left:.1f} 小时），请重新扫码后再执行",
            kind="auth")
    if st["state"] == token_info.STATE_UNKNOWN:
        # 没有 exp 信息时不拦：老凭据可能仍然有效，交给平台 401 去判定
        return


def _ensure_executable(account_id: str) -> None:
    """只读平台的适配器没有执行能力，必须在预检前就明确拒绝。

    只读平台只提供读取，
    适配器上没有 supports_execute 或它为 False 时，一键刷课一律不放行。
    """
    from .. import services as _services       # 经模块取，便于测试替换
    code = AccountService.platform_code(account_id)
    adapter = _services.get_adapter(code)
    if not getattr(adapter, "supports_execute", True):
        raise PlatformError(
            f"{adapter.name} 是只读平台：只提供进度与成绩读取，不支持一键刷课",
            kind="unsupported")


class RunService:

    # ------------------------------------------------------------ 读
    @staticmethod
    def get(run_id: str, account_id: str | None = None) -> dict[str, Any]:
        run = store.get(run_id)
        if not run:
            raise PlatformError("运行不存在或已被删除", kind="state")
        if account_id and run["account_id"] != account_id:
            raise PlatformError("这条运行不属于当前账号", kind="state")
        return run

    @staticmethod
    def logs(run_id: str, account_id: str | None = None,
             limit: int = 200) -> list[dict[str, Any]]:
        RunService.get(run_id, account_id)
        return store.logs(run_id, limit)

    @staticmethod
    def active(account_id: str) -> dict[str, Any] | None:
        return store.active(account_id)

    @staticmethod
    def history(account_id: str, limit: int = 10) -> list[dict[str, Any]]:
        return store.history(account_id, limit)

    # ------------------------------------------------------------ 预检
    @staticmethod
    def precheck(account_id: str, course_id: str, target: float = DEFAULT_TARGET
                 ) -> dict[str, Any]:
        """只读：展开知识点、枚举考试、算题库覆盖，然后落一条 ready 的 run。"""
        _ensure_login(account_id)
        _ensure_executable(account_id)
        course = CourseService.get(account_id, course_id)
        code = AccountService.platform_code(account_id)
        adapter = get_adapter(code)
        credential = AccountService.credential(account_id)

        items, stats, warns = planner.plan(account_id, course, target,
                                           adapter=adapter, credential=credential)
        for w in warns:
            events.log("warn", f"预检：{w}", category="runner", account_id=account_id)

        if not items:
            raise PlatformError(
                "没有需要执行的任务：知识点进度与掌握度都已达标，考试也已结束或已完成",
                kind="state")

        policy = {"target": target,
                  "rounds": executor.MAX_ROUNDS_FOR_100,
                  "max_points": int(target)}
        rid = store.create(account_id, course, items, policy, stats)
        store.refresh_summary(rid, stats)
        store.add_log(rid, "info",
                      f"预检完成：{len(items)} 项"
                      f"（知识点 {stats.get('study_total', 0)} / "
                      f"测验 {stats.get('quiz_total', 0)} / "
                      f"考试 {stats.get('exam_total', 0)}），"
                      f"题库 {stats.get('bank_dir') or '未找到'}")
        events.log("info", f"预检完成：{course.get('name')} → {len(items)} 项",
                   category="runner", account_id=account_id)
        return store.get(rid)

    # ------------------------------------------------------------ 执行控制
    @staticmethod
    def start(run_id: str, account_id: str, *, confirm: bool = False,
              max_points: int = 0) -> dict[str, Any]:
        run = RunService.get(run_id, account_id)
        if run["state"] == "running":
            raise PlatformError("这条运行已经在执行中", kind="state")
        if run["state"] in store.FINAL_STATES:
            raise PlatformError("这条运行已结束，请重新预检", kind="state")
        _ensure_login(account_id)

        policy = dict(run.get("policy") or {})
        if max_points:
            policy["target"] = float(max_points)
            policy["max_points"] = int(max_points)
        policy["confirmed"] = bool(confirm)

        pending = store.pending_items(run_id)
        if not pending:
            store.set_state(run_id, "done", message="没有待执行的任务",
                            touch_finished=True)
            return store.get(run_id)

        executor.launch(run_id)
        events.log("info", f"开始执行运行 {run_id}（{len(pending)} 项）",
                   category="runner", account_id=account_id)
        return store.get(run_id)

    @staticmethod
    def pause(run_id: str, account_id: str) -> dict[str, Any]:
        run = RunService.get(run_id, account_id)
        if run["state"] != "running":
            raise PlatformError("只有执行中的运行可以暂停", kind="state")
        executor.pause(run_id)
        store.set_state(run_id, "paused", message="已请求暂停")
        store.add_log(run_id, "warn", "用户请求暂停")
        return store.get(run_id)

    @staticmethod
    def resume(run_id: str, account_id: str, *, confirm: bool = False,
               max_points: int = 0) -> dict[str, Any]:
        run = RunService.get(run_id, account_id)
        if run["state"] == "running":
            raise PlatformError("这条运行正在执行，无需继续", kind="state")
        if run["state"] in ("done", "cancelled"):
            raise PlatformError("这条运行已结束，请重新预检", kind="state")
        _ensure_login(account_id)

        pending = store.pending_items(run_id)
        if not pending:
            store.set_state(run_id, "done", message="没有剩余任务",
                            touch_finished=True)
            return store.get(run_id)

        policy = dict(run.get("policy") or {})
        if max_points:
            policy["target"] = float(max_points)
        policy["confirmed"] = bool(confirm)
        executor.launch(run_id)
        store.add_log(run_id, "info", f"继续执行，剩余 {len(pending)} 项")
        events.log("info", f"继续运行 {run_id}（剩余 {len(pending)} 项）",
                   category="runner", account_id=account_id)
        return store.get(run_id)

    @staticmethod
    def cancel(run_id: str, account_id: str) -> dict[str, Any]:
        run = RunService.get(run_id, account_id)
        if run["state"] in ("done", "cancelled"):
            return store.get(run_id)
        executor.signal_stop(run_id)
        store.set_state(run_id, "cancelled", message="用户取消", touch_finished=True)
        store.add_log(run_id, "warn", "用户取消运行")
        events.log("warn", f"取消运行 {run_id}", category="runner",
                   account_id=account_id)
        return store.get(run_id)
