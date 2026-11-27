# -*- coding: utf-8 -*-
"""成绩复核：已交卷但"没确认入账"的考试，按 30s / 2min / 5min 只读复查。

为什么需要它：平台判分和"计入课程成绩"是两件事。判分了但考试模块得分率没涨，
说明还没真正并入成绩。这时不能报成功，也不能报失败——只能等，然后用只读接口反复确认。

铁律：**复核全程只读**。open/save/submit/heartbeat 一次都不许调。
测试里有专门的计数器盯着这四个方法（R8），调到了就失败。

重建说明（2026-11-19）：原文件被误删。三档时间点、流水字段、状态流转
由 tools/test_exam_review.py 的 R1~R10 逐条钉死。
"""
from __future__ import annotations

import os
import threading
import time
from datetime import datetime, timedelta
from typing import Any

from .. import db, events
from ..platforms import get_adapter
from ..platforms.zhihuishu import ExamApi
from ..services import AccountService, CourseService
from . import store

# 提交后 30 秒 / 2 分钟 / 5 分钟各查一次。三次都没入账就保留待确认。
REVIEW_DELAYS: tuple[int, ...] = (30, 120, 300)

ENABLED = (os.environ.get("RUNNER_REVIEW_ENABLED") or "1") not in ("0", "false", "False")
TICK_SECONDS = max(20, int(os.environ.get("RUNNER_REVIEW_TICK") or 30))

_stop = threading.Event()
_thread: threading.Thread | None = None


def _dt(value: Any) -> datetime | None:
    if not value:
        return None
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return None


def plan(submitted_at: str | datetime | None) -> dict[str, Any]:
    """按提交时间生成复核计划。计划本身存进 item.after.review，重启可续。"""
    base = _dt(submitted_at) or datetime.now()
    return {
        "deadlines": [(base + timedelta(seconds=s)).isoformat(timespec="seconds")
                      for s in REVIEW_DELAYS],
        "attempt": 0,
        "done": False,
        "submitted_at": base.isoformat(timespec="seconds"),
    }


# ------------------------------------------------------------------ 流水
def _add_record(*, item_id: str, run_id: str, account_id: str, course_id: str,
                task_id: Any, exam_test_id: Any, attempt: int,
                scheduled_at: str, outcome: str, reason: str = "",
                rate_before: float | None = None, rate_after: float | None = None,
                rate_expected: float | None = None, task_status: str = "") -> None:
    db.execute(
        "INSERT INTO exam_reviews(item_id,run_id,account_id,course_id,task_id,"
        "exam_test_id,attempt,scheduled_at,attempted_at,outcome,reason,"
        "rate_before,rate_after,rate_expected,task_status)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (item_id, run_id, account_id, course_id, str(task_id),
         str(exam_test_id or ""), int(attempt), scheduled_at,
         datetime.now().isoformat(timespec="seconds"), outcome, reason[:500],
         rate_before, rate_after, rate_expected, task_status))


def records(item_id: str | None = None, run_id: str | None = None,
            limit: int = 200) -> list[dict[str, Any]]:
    sql = "SELECT * FROM exam_reviews"
    where, params = [], []
    if item_id:
        where.append("item_id=?")
        params.append(item_id)
    if run_id:
        where.append("run_id=?")
        params.append(run_id)
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY id ASC LIMIT ?"
    params.append(max(1, limit))
    return [dict(r) for r in db.query(sql, params)]


def pending_count() -> int:
    row = db.query_one(
        "SELECT COUNT(*) AS n FROM run_items WHERE kind='exam' AND state='unconfirmed'")
    return int(row["n"]) if row else 0


def _open_items() -> list[dict[str, Any]]:
    rows = db.query(
        "SELECT * FROM run_items WHERE kind='exam' AND state='unconfirmed'"
        " ORDER BY updated_at ASC")
    out = []
    for r in rows:
        d = dict(r)
        d["before"] = {}
        d["after"] = _load(d.pop("after_json", None))
        out.append(d)
    return out


def _load(raw: Any) -> dict[str, Any]:
    import json
    try:
        return json.loads(raw or "{}")
    except Exception:
        return {}


# ------------------------------------------------------------------ 扫描
def scan(now: datetime | None = None, *, force: bool = False) -> dict[str, Any]:
    """扫一轮。返回 {scanned, skipped, due, scored, error}。"""
    now = now or datetime.now()
    stats = {"scanned": 0, "skipped": 0, "due": 0, "scored": 0, "error": 0,
             "at": now.isoformat(timespec="seconds")}
    for item in _open_items():
        stats["scanned"] += 1
        try:
            _review_one(item, now, force, stats)
        except Exception as e:
            stats["error"] += 1
            events.log("error", f"复核异常（{item.get('item_id')}）："
                                f"{type(e).__name__} {e}", category="runner")
    return stats


def _review_one(item: dict[str, Any], now: datetime, force: bool,
                stats: dict[str, Any]) -> None:
    after = dict(item.get("after") or {})
    pl = dict(after.get("review") or plan(after.get("submitted_at")))
    attempt = int(pl.get("attempt") or 0)
    deadlines = list(pl.get("deadlines") or [])

    if pl.get("done"):
        stats["skipped"] += 1
        return
    if attempt >= len(deadlines):
        pl["done"] = True
        after["review"] = pl
        store.update_item(item["item_id"], after=after)
        stats["skipped"] += 1
        return

    deadline = _dt(deadlines[attempt])
    if deadline and now < deadline and not force:
        stats["skipped"] += 1
        return

    stats["due"] += 1
    run = store.get(item["run_id"]) or {}
    account_id = run.get("account_id") or ""
    course_id = run.get("course_id") or item.get("target_id")
    task_id = after.get("task_id") or item.get("target_id")
    etid = after.get("exam_test_id")
    rate_before = after.get("exam_rate_before")
    scheduled_at = deadlines[attempt] if attempt < len(deadlines) else ""

    api = None
    try:
        code = AccountService.platform_code(account_id)
        adapter = get_adapter(code)
        course = CourseService.get(account_id, course_id)
        api = ExamApi(adapter._session(AccountService.credential(account_id)),
                      adapter, course_id, course.get("class_id") or "")

        task = _find_task(api, task_id)
        expected = None
        status = ""
        if task:
            status = str(task.get("examStatus") or "")
            score, total = task.get("score"), task.get("totalScore")
            if score is not None and total:
                expected = round(float(score) / float(total) * 100, 2)
        rate_now = api.exam_score_rate()
    except Exception as e:
        # 接口异常：记 error 流水，不改变结论，下一档继续
        attempt += 1
        pl["attempt"] = attempt
        if attempt >= len(deadlines):
            pl["done"] = True
        after["review"] = pl
        store.update_item(item["item_id"], after=after,
                          reason=f"复核接口异常（第 {attempt} 次）："
                                 f"{type(e).__name__} {e}"[:400])
        _add_record(item_id=item["item_id"], run_id=item["run_id"],
                    account_id=account_id, course_id=course_id, task_id=task_id,
                    exam_test_id=etid, attempt=attempt, scheduled_at=scheduled_at,
                    outcome="error", reason=f"异常：{type(e).__name__} {e}",
                    rate_before=rate_before, rate_expected=None)
        stats["error"] += 1
        events.log("warn", f"复核异常：{item.get('title')}（{e}）",
                   category="runner", account_id=account_id)
        return

    booked = (expected is not None and rate_now is not None
              and float(rate_now) + 0.01 >= float(expected))
    attempt += 1
    pl["attempt"] = attempt
    after["review"] = pl

    if booked:
        pl["done"] = True
        after.update({"phase": "已计分", "exam_rate_after": rate_now,
                      "scored": True})
        store.update_item(item["item_id"], state="done", reason="", after=after)
        _add_record(item_id=item["item_id"], run_id=item["run_id"],
                    account_id=account_id, course_id=course_id, task_id=task_id,
                    exam_test_id=etid, attempt=attempt, scheduled_at=scheduled_at,
                    outcome="scored", reason="已确认入账",
                    rate_before=rate_before, rate_after=rate_now,
                    rate_expected=expected, task_status=status)
        store.add_log(item["run_id"], "success",
                      f"{item.get('title')} 复核确认入账：得分率 {rate_now}",
                      item_id=item["item_id"])
        store.refresh_summary(item["run_id"], {"exam_rate": rate_now})
        stats["scored"] += 1
        return

    # 还没入账
    after["exam_rate_after"] = rate_now
    after["exam_rate_expected"] = expected
    left = max(0, len(deadlines) - attempt)
    if attempt >= len(deadlines):
        pl["done"] = True
        after["phase"] = "待确认"
        reason = (f"已复核 {attempt} 次仍未确认入账，保留待确认"
                  f"（期望得分率 {expected}，实际 {rate_now}）")
        store.update_item(item["item_id"], after=after, reason=reason)
        _add_record(item_id=item["item_id"], run_id=item["run_id"],
                    account_id=account_id, course_id=course_id, task_id=task_id,
                    exam_test_id=etid, attempt=attempt, scheduled_at=scheduled_at,
                    outcome="unconfirmed", reason="三次复核仍未入账",
                    rate_before=rate_before, rate_after=rate_now,
                    rate_expected=expected, task_status=status)
        stats["skipped"] += 1
        store.add_log(item["run_id"], "warn", f"{item.get('title')}：{reason}",
                      item_id=item["item_id"])
        return

    reason = (f"复核待进行（已查 {attempt}/{len(deadlines)} 次，剩余 {left} 次）；"
              f"期望得分率 {expected}，当前 {rate_now}")
    store.update_item(item["item_id"], after=after, reason=reason)
    _add_record(item_id=item["item_id"], run_id=item["run_id"],
                account_id=account_id, course_id=course_id, task_id=task_id,
                exam_test_id=etid, attempt=attempt, scheduled_at=scheduled_at,
                outcome="unconfirmed", reason="尚未入账",
                rate_before=rate_before, rate_after=rate_now,
                rate_expected=expected, task_status=status)
    stats["scored"] += 0
    stats["skipped"] += 0


def _find_task(api: Any, task_id: Any) -> dict[str, Any] | None:
    """在考试任务列表里找到这一场（只读）。taskType 可能是 1/2/7，逐个找。"""
    for task_type in (2, 1, 7, 3):
        try:
            data = api.exam_task_list(task_type) or {}
        except Exception:
            continue
        for t in data.get("tasks") or []:
            if str(t.get("taskId")) == str(task_id):
                return t
    return None


# ------------------------------------------------------------------ 线程
def _loop() -> None:
    while not _stop.is_set():
        try:
            scan()
        except Exception as e:
            events.log("error", f"复核线程异常：{type(e).__name__} {e}",
                       category="runner")
        _stop.wait(TICK_SECONDS)


def start() -> bool:
    global _thread
    if not ENABLED:
        return False
    if _thread and _thread.is_alive():
        return False
    _stop.clear()
    _thread = threading.Thread(target=_loop, name="exam-review", daemon=True)
    _thread.start()
    return True


def stop() -> None:
    _stop.set()


def is_running() -> bool:
    return bool(_thread and _thread.is_alive())
