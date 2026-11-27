# -*- coding: utf-8 -*-
"""运行状态存取层。

一次刷课 = 一条 runs + N 条 run_items + 若干 run_logs。
本模块只做"读写这张三张表"，不含任何业务判断——
判断在 planner（要做什么）和 executor（怎么做）里。

重建说明（2026-11-19）：原文件被误删，本文件按 db.py 的 SCHEMA、
api.py 的调用面与 tools/test_exam_integration.py 的验收用例重建。
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime
from typing import Any

from .. import db

# 未结束（可继续/可暂停）的状态
LIVE_STATES = ("ready", "running", "paused")
# 已结束的状态
FINAL_STATES = ("done", "cancelled", "failed")


def now() -> str:
    return datetime.now().isoformat(timespec="seconds")


# ------------------------------------------------------------------ 读
def _item(row: Any) -> dict[str, Any]:
    d = dict(row)
    d["before"] = json.loads(d.pop("before_json", None) or "{}")
    d["after"] = json.loads(d.pop("after_json", None) or "{}")
    return d


def _run(row: Any, *, with_items: bool = True) -> dict[str, Any]:
    d = dict(row)
    d["policy"] = json.loads(d.pop("policy_json", None) or "{}")
    d["summary"] = json.loads(d.pop("summary_json", None) or "{}")
    if with_items:
        d["items"] = items(d["id"])
    counts = dict(d["summary"].get("counts") or {})
    d["counts"] = counts
    total = sum(counts.values()) or int(d.get("total") or 0)
    left = counts.get("pending", 0) + counts.get("running", 0)
    d["progress"] = round((total - left) / total * 100, 1) if total else 0.0
    return d


def items(run_id: str) -> list[dict[str, Any]]:
    rows = db.query("SELECT * FROM run_items WHERE run_id=? ORDER BY seq", (run_id,))
    return [_item(r) for r in rows]


def get(run_id: str) -> dict[str, Any] | None:
    row = db.query_one("SELECT * FROM runs WHERE id=?", (run_id,))
    return _run(row) if row else None


def latest(account_id: str, course_id: str) -> dict[str, Any] | None:
    row = db.query_one(
        "SELECT * FROM runs WHERE account_id=? AND course_id=?"
        " ORDER BY created_at DESC LIMIT 1", (account_id, course_id))
    return _run(row) if row else None


def active(account_id: str) -> dict[str, Any] | None:
    """该账号当前"未结束"的那一条（准备中/执行中/已暂停）。"""
    row = db.query_one(
        "SELECT * FROM runs WHERE account_id=? AND state IN ('ready','running','paused')"
        " ORDER BY created_at DESC LIMIT 1", (account_id,))
    return _run(row) if row else None


def history(account_id: str, limit: int = 10) -> list[dict[str, Any]]:
    rows = db.query(
        "SELECT * FROM runs WHERE account_id=? ORDER BY created_at DESC LIMIT ?",
        (account_id, max(1, limit)))
    return [_run(r, with_items=False) for r in rows]


def get_item(item_id: str) -> dict[str, Any] | None:
    row = db.query_one("SELECT * FROM run_items WHERE item_id=?", (item_id,))
    return _item(row) if row else None


def pending_items(run_id: str) -> list[dict[str, Any]]:
    rows = db.query(
        "SELECT * FROM run_items WHERE run_id=? AND state IN ('pending','running')"
        " ORDER BY seq", (run_id,))
    return [_item(r) for r in rows]


def exam_already_scored(account_id: str, course_id: str,
                        task_id: Any) -> dict[str, Any] | None:
    """跨运行查询：这场的考试在本账号本课程下是否已经提交过。

    只要曾经 done（已计分）或 unconfirmed（已交卷待确认），就不该再开一次卷——
    重复开考会把平台上的那次成绩覆盖掉，是不可逆的破坏。
    """
    rows = db.query(
        "SELECT i.* FROM run_items i JOIN runs r ON r.id=i.run_id"
        " WHERE r.account_id=? AND r.course_id=? AND i.kind='exam' AND i.target_id=?"
        " AND i.state IN ('done','unconfirmed') ORDER BY i.updated_at DESC",
        (account_id, course_id, str(task_id)))
    if not rows:
        return None
    d = _item(rows[0])
    d["run_id"] = d.get("run_id")
    return d


def logs(run_id: str, limit: int = 300) -> list[dict[str, Any]]:
    rows = db.query(
        "SELECT * FROM run_logs WHERE run_id=? ORDER BY id DESC LIMIT ?",
        (run_id, max(1, limit)))
    return [dict(r) for r in reversed(list(rows))]


# ------------------------------------------------------------------ 写
def create(account_id: str, course: dict[str, Any], items: list[dict[str, Any]],
           policy: dict[str, Any], summary: dict[str, Any]) -> str:
    rid = uuid.uuid4().hex[:16]
    ts = now()
    with db.tx() as conn:
        conn.execute(
            "INSERT INTO runs(id,account_id,course_id,class_id,course_name,state,"
            "policy_json,summary_json,total,created_at) VALUES(?,?,?,?,?,'ready',?,?,?,?)",
            (rid, account_id, course["course_id"], course.get("class_id") or "",
             course.get("name") or "", json.dumps(policy, ensure_ascii=False),
             json.dumps(summary, ensure_ascii=False), len(items), ts))
        for i, it in enumerate(items):
            conn.execute(
                "INSERT INTO run_items(item_id,run_id,seq,kind,target_id,title,subtitle,"
                "questions,covered,state,reason,before_json,after_json,updated_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (f"{rid}-{i:03d}", rid, i, it["kind"], it["target_id"], it["title"],
                 it.get("subtitle") or "", int(it.get("questions") or 0),
                 int(it.get("covered") or 0), it["state"], it.get("reason") or "",
                 json.dumps(it.get("before") or {}, ensure_ascii=False), "{}", ts))
    return rid


def set_state(run_id: str, state: str, *, message: str | None = None,
              touch_started: bool = False, touch_finished: bool = False) -> None:
    sets = ["state=?"]
    params: list[Any] = [state]
    if message is not None:
        sets.append("message=?")
        params.append(message[:500])
    if touch_started:
        sets.append("started_at=COALESCE(started_at, ?)")
        params.append(now())
    if touch_finished:
        sets.append("finished_at=?")
        params.append(now())
    params.append(run_id)
    db.execute(f"UPDATE runs SET {', '.join(sets)} WHERE id=?", params)


_ITEM_COLUMNS = {"state", "reason", "questions", "covered", "title", "subtitle",
                 "target_id", "seq"}


def update_item(item_id: str, **fields: Any) -> None:
    sets: list[str] = []
    params: list[Any] = []
    for k, v in fields.items():
        if k in ("before", "after", "before_json", "after_json"):
            col = k if k.endswith("_json") else f"{k}_json"
            sets.append(f"{col}=?")
            params.append(json.dumps(v or {}, ensure_ascii=False))
        elif k in _ITEM_COLUMNS:
            sets.append(f"{k}=?")
            params.append(v)
        else:
            raise KeyError(f"run_items 没有这一列：{k}")
    sets.append("updated_at=?")
    params.append(now())
    params.append(item_id)
    db.execute(f"UPDATE run_items SET {', '.join(sets)} WHERE item_id=?", params)


def add_log(run_id: str, level: str, message: str, item_id: str = "",
            detail: str = "") -> None:
    db.execute(
        "INSERT INTO run_logs(run_id,ts,level,item_id,message,detail) VALUES(?,?,?,?,?,?)",
        (run_id, now(), level, item_id or "", message[:2000], (detail or "")[:8000]))


def refresh_summary(run_id: str, extra: dict[str, Any] | None = None) -> dict[str, Any]:
    """按 run_items 的实际状态重算计数并写回 runs。

    计数永远以明细为准，不从 summary 里累加——那样一旦中断就会算重。
    """
    rows = db.query("SELECT state, COUNT(*) c FROM run_items WHERE run_id=?"
                    " GROUP BY state", (run_id,))
    counts = {r["state"]: r["c"] for r in rows}
    # 零填充：界面上"待确认 0 项"和"这个字段不存在"是两回事，
    # 后者会让前端拿到 undefined 而报错（T11 就是盯这个）。
    for _st in ("pending", "running", "done", "skipped", "failed", "unconfirmed"):
        counts.setdefault(_st, 0)
    total = sum(counts.values())
    done = counts.get("done", 0)
    skipped = counts.get("skipped", 0)
    failed = counts.get("failed", 0)
    pending = counts.get("pending", 0) + counts.get("running", 0)
    unconfirmed = counts.get("unconfirmed", 0)

    row = db.query_one("SELECT summary_json FROM runs WHERE id=?", (run_id,))
    summary = json.loads(row["summary_json"] or "{}") if row else {}
    summary.update({
        "total": total, "done": done, "skipped": skipped, "failed": failed,
        "pending": pending, "unconfirmed": unconfirmed,
        "counts": counts,
    })
    if extra:
        summary.update(extra)
    db.execute("UPDATE runs SET total=?, done=?, skipped=?, failed=?, summary_json=?"
               " WHERE id=?",
               (total, done, skipped, failed,
                json.dumps(summary, ensure_ascii=False), run_id))
    return summary


def reconcile() -> None:
    """进程重启后的收尾：上一次还在 running 的运行已经没有线程了。

    降级成 paused，否则前端会永远显示"执行中"且点不动；
    剩余 item 保持 pending，用户点"继续"就能接着跑。
    """
    rows = db.query("SELECT id,message FROM runs WHERE state='running'")
    for r in rows:
        d = dict(r)
        msg = d.get("message") or ""
        set_state(d["id"], "paused",
                  message=(msg + " · 进程重启，已暂停").strip(" ·")[:500])
        add_log(d["id"], "warn", "进程重启，运行已暂停；剩余任务保持未完成，可点继续")
