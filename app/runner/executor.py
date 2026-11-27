# -*- coding: utf-8 -*-
"""执行器：把 plan 出来的 item 一个个落到平台上。

三条执行线：
  study  知识点视频/资源进度 —— 只补未达标的部分，不承诺 100%（平台上限约 83%）
  quiz   知识点测验 —— 题库匹配 → 逐题作答 → 交卷 → 回读掌握度，不够就再刷一轮
  exam   考试任务 —— 开卷前复核 → 开卷 → 逐题作答 → 交卷 → 判分 → 入账校验

几条硬规矩（都是踩过坑才写进来的）：
  1. **缺题不交卷**：任何一题在题库里匹配不到，整卷放弃（state=skipped），
     并把这题单独记进 after.unmatched，绝不猜答案。
  2. **重复保护**：开卷前先查 result()，平台已判分就跳过；本地已计分/待确认也跳过。
  3. **不虚报成功**：判分了不等于入账。只有"考试模块得分率真的涨到期望值"才算 done，
     否则记 unconfirmed，交给 review 去复核。
  4. **401 熔断**：任一请求撞到登录过期，立刻停止派发剩余任务，运行转 paused，
     剩余 item 保持 pending，扫码后可以接着跑。

重建说明（2026-11-19）：原文件被误删。考试链路的每个分支由
tools/test_exam_integration.py 的 T4~T9 逐条钉死；study/quiz 链路依据
平台层 AiStudyApi / ExamApi 的可用方法与《刷课器-能力矩阵》的实测结论还原。
"""
from __future__ import annotations

import os
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime
from typing import Any

from .. import auth_state, events
from ..platforms import get_adapter
from ..platforms.base import PlatformError
from ..platforms.zhihuishu import AiStudyApi, ExamApi
from ..services import AccountService, CourseService
from . import bank, store

# ---- 可调参数（测试会直接改这几个常量）
WORKERS = max(1, int(os.environ.get("RUNNER_WORKERS") or 4))
MAX_ROUNDS_FOR_100 = max(1, int(os.environ.get("RUNNER_MAX_ROUNDS") or 3))
STUDY_DELAY = float(os.environ.get("RUNNER_STUDY_DELAY") or 1.0)
SAVE_DELAY = float(os.environ.get("RUNNER_SAVE_DELAY") or 0.6)
EXAM_SCORE_WAIT = int(os.environ.get("RUNNER_EXAM_SCORE_WAIT") or 20)
EXAM_SCORE_POLLS = max(1, int(os.environ.get("RUNNER_EXAM_SCORE_POLLS") or 6))

# 单次视频上报的步长（秒）。旧项目实测：studyTotalTime 传"本次增量"，
# 不是累计值；换算系数约 0.83，超出部分会被平台丢弃。
REPORT_STEP = 5

_lock = threading.Lock()
_stop: dict[str, threading.Event] = {}
_pause: dict[str, threading.Event] = {}
_threads: dict[str, threading.Thread] = {}


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def is_running(run_id: str) -> bool:
    t = _threads.get(run_id)
    return bool(t and t.is_alive())


def _flags(run_id: str) -> tuple[threading.Event, threading.Event]:
    with _lock:
        return (_stop.setdefault(run_id, threading.Event()),
                _pause.setdefault(run_id, threading.Event()))


def launch(run_id: str) -> None:
    stop_ev, _ = _flags(run_id)
    stop_ev.clear()
    t = threading.Thread(target=_loop, args=(run_id,), name=f"run-{run_id[:6]}",
                         daemon=True)
    with _lock:
        _threads[run_id] = t
    t.start()


def pause(run_id: str) -> None:
    _, pause_ev = _flags(run_id)
    pause_ev.set()


def signal_stop(run_id: str) -> None:
    stop_ev, pause_ev = _flags(run_id)
    pause_ev.clear()
    stop_ev.set()


def clear(run_id: str) -> None:
    with _lock:
        _threads.pop(run_id, None)
        _stop.pop(run_id, None)
        _pause.pop(run_id, None)


# ==================================================================== 主循环
def _loop(run_id: str) -> None:
    run = store.get(run_id)
    if not run:
        return
    account_id = run["account_id"]
    auth_state.set_current(account_id)
    stop_ev, pause_ev = _flags(run_id)
    policy = run.get("policy") or {}
    target = float(policy.get("target") or 90)
    rounds = int(policy.get("rounds") or MAX_ROUNDS_FOR_100)

    try:
        ctx = _build_ctx(run, target)
    except Exception as e:
        store.set_state(run_id, "failed", message=f"{type(e).__name__}: {e}",
                        touch_finished=True)
        store.add_log(run_id, "error", f"初始化失败：{e}")
        return

    pending = store.pending_items(run_id)
    if not pending:
        _finish(run_id, run_id and account_id)
        return

    store.set_state(run_id, "running", message=f"开始执行 {len(pending)} 项",
                    touch_started=True)
    store.add_log(run_id, "info", f"开始执行，共 {len(pending)} 项，目标 {target}")

    auth_lost = False
    # 有界派发：同一时刻最多 WORKERS 条在跑。每完成一条才补下一条，
    # 这样熔断（401）能在"下一条开始之前"生效——否则一次性全提交，
    # 撞到登录过期时后面的任务已经派出去了，会白撞一串 401。
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        queue = list(pending)
        inflight: dict[Any, dict[str, Any]] = {}
        while queue or inflight:
            while queue and len(inflight) < WORKERS:
                if stop_ev.is_set() or pause_ev.is_set():
                    queue.clear()
                    break
                if auth_state.is_lost(account_id):
                    auth_lost = True
                    queue.clear()
                    break
                item = queue.pop(0)
                inflight[pool.submit(_guarded, run_id, item, ctx, target,
                                     rounds)] = item
            if not inflight:
                break
            done, _pending = wait(list(inflight), return_when=FIRST_COMPLETED)
            for fut in done:
                item = inflight.pop(fut)
                try:
                    fut.result()
                except PlatformError as e:
                    if e.kind == "auth":
                        auth_lost = True
                        auth_state.mark_lost(str(e), code=getattr(e, "code", 401))
                        # 这条不是"失败"，是"被打断"：退回 pending，
                        # 重新登录后 resume 能原样重跑，不会留下半个状态。
                        store.update_item(item["item_id"], state="pending",
                                          reason="登录态失效，已退回待执行")
                    store.add_log(run_id, "error", f"{item['title']} 执行失败：{e}",
                                  item_id=item["item_id"])
                except Exception as e:
                    store.add_log(run_id, "error",
                                  f"{item['title']} 异常：{type(e).__name__} {e}",
                                  item_id=item["item_id"])

    store.refresh_summary(run_id)
    if auth_lost or auth_state.is_lost(account_id):
        store.set_state(run_id, "paused",
                        message="登录态已失效，已停止派发剩余任务；重新登录后可继续")
        store.add_log(run_id, "error", "登录态失效，运行已暂停，剩余任务保持待执行")
    elif pause_ev.is_set():
        store.set_state(run_id, "paused", message="已暂停")
        store.add_log(run_id, "warn", "用户暂停")
    elif stop_ev.is_set():
        store.set_state(run_id, "cancelled", message="已取消", touch_finished=True)
        store.add_log(run_id, "warn", "用户取消")
    else:
        _finish(run_id, account_id)


def _finish(run_id: str, account_id: str) -> None:
    summary = store.refresh_summary(run_id)
    failed = int(summary.get("failed") or 0)
    pending = int(summary.get("pending") or 0)
    unconfirmed = int(summary.get("unconfirmed") or 0)
    if failed and not summary.get("done"):
        store.set_state(run_id, "failed", message=f"{failed} 项失败", touch_finished=True)
    else:
        msg = f"完成 {summary.get('done', 0)} 项"
        if unconfirmed:
            msg += f" · {unconfirmed} 项待确认（等待平台入账）"
        if failed:
            msg += f" · {failed} 项失败"
        if pending:
            msg += f" · {pending} 项未执行"
        store.set_state(run_id, "done", message=msg, touch_finished=True)
    store.add_log(run_id, "info", "执行结束：" + (summary and str(
        {k: summary.get(k) for k in ("done", "skipped", "failed", "unconfirmed")})))


def _guarded(run_id: str, item: dict[str, Any], ctx: dict[str, Any],
             target: float, rounds: int) -> None:
    """单条任务的执行壳：状态机 + 异常兜底，保证一条坏了不拖累其他条。"""
    stop_ev, pause_ev = _flags(run_id)
    if stop_ev.is_set() or pause_ev.is_set():
        return
    store.update_item(item["item_id"], state="running")
    store.add_log(run_id, "info", f"开始：{item['title']}", item_id=item["item_id"])
    try:
        _run_item(run_id, item, ctx["api"], ctx, target, rounds)
        fresh = store.get_item(item["item_id"]) or {}
        if fresh.get("state") == "running":
            store.update_item(item["item_id"], state="done")
        store.add_log(run_id, "info",
                      f"完成：{item['title']}（{fresh.get('state')}）",
                      item_id=item["item_id"])
    except PlatformError as e:
        if e.kind == "auth":
            raise
        store.update_item(item["item_id"], state="failed", reason=str(e)[:400])
        store.add_log(run_id, "error", f"{item['title']}：{e}", item_id=item["item_id"])
    except Exception as e:
        store.update_item(item["item_id"], state="failed",
                          reason=f"{type(e).__name__}: {e}"[:400])
        store.add_log(run_id, "error",
                      f"{item['title']} 异常：{type(e).__name__} {e}",
                      item_id=item["item_id"])


def _run_item(run_id: str, item: dict[str, Any], api: Any, ctx: dict[str, Any],
              target: float, rounds: int) -> None:
    kind = item["kind"]
    if kind == "exam":
        _run_exam_item(run_id, item, api, ctx)
    elif kind == "quiz":
        _run_quiz_item(run_id, item, api, ctx, target, rounds)
    elif kind == "study":
        _run_study_item(run_id, item, ctx)
    else:
        raise PlatformError(f"未知任务类型：{kind}", kind="internal")


def _new_api(ctx: dict[str, Any]) -> Any:
    """按上下文造平台接口对象。测试里会把这个函数整体换掉。"""
    return ExamApi(ctx["session"], ctx["adapter"],
                   ctx["course"]["course_id"], ctx["course"]["class_id"])


def _build_ctx(run: dict[str, Any], target: float) -> dict[str, Any]:
    """按账号取凭据、建平台会话。整条运行共用一套，单条任务不重复登录。"""
    account_id = run["account_id"]
    course = {"course_id": run["course_id"], "class_id": run.get("class_id") or "",
              "name": run.get("course_name") or ""}
    code = AccountService.platform_code(account_id)
    adapter = get_adapter(code)
    credential = AccountService.credential(account_id)
    session = adapter._session(credential)
    ctx = {
        "account_id": account_id, "course": course, "adapter": adapter,
        "credential": credential,
        "study": AiStudyApi(session, adapter, course["course_id"], course["class_id"]),
        "session": session, "target": target,
    }
    ctx["api"] = _new_api(ctx)
    return ctx


# ==================================================================== 考试
def _run_exam_item(run_id: str, item: dict[str, Any], api: Any,
                   ctx: dict[str, Any]) -> None:
    """一场考试的全流程。任何一步不满足都**停下并说明原因**，不勉强交卷。"""
    before = dict(item.get("before") or {})
    etid = int(before.get("exam_test_id") or 0)
    paper_id = int(before.get("paper_id") or 0)
    after = dict(item.get("after") or {})
    after.update({"task_id": before.get("task_id"),
                  "task_type": before.get("task_type"),
                  "exam_test_id": etid})
    item_id = item["item_id"]

    if not etid or not paper_id:
        _skip(run_id, item_id, after, "没有试卷信息（examTestId/paperId 缺失）")
        return

    # ---- 1. 开卷前复核：平台已判分就不动
    try:
        info = api.result(etid) or {}
    except PlatformError as e:
        if e.kind == "auth":
            raise
        _fail(run_id, item_id, after, str(e))
        return
    except Exception as e:
        _fail(run_id, item_id, after, f"读取考试状态失败：{type(e).__name__} {e}")
        return
    state = info.get("examState")
    if state in (5, 6) or info.get("score") is not None:
        _skip(run_id, item_id, after,
              f"平台已有判分（examState={state}），不重复开考")
        return
    if state == 8:
        _skip(run_id, item_id, after, "考试已结束（examState=8）")
        return

    # ---- 2. 开卷
    try:
        api.open(etid, paper_id)
    except PlatformError as e:
        if e.kind == "auth":
            raise
        _fail(run_id, item_id, after, str(e))
        return
    except Exception as e:
        _fail(run_id, item_id, after, f"开卷失败：{type(e).__name__} {e}")
        return
    after["phase"] = "作答中"
    store.update_item(item_id, after=after)
    store.add_log(run_id, "info", f"已开卷：{item['title']}", item_id=item_id)

    try:
        opened = api.result(etid) or {}
    except Exception:
        opened = {}
    real_paper = int(opened.get("examPaperId") or paper_id)

    # ---- 3. 取卷 + 逐题匹配题库
    try:
        sheet = api.sheet(etid, real_paper) or {}
        questions = [q for q in (sheet.get("questions") or [])
                     if q.get("questionId")]
    except Exception as e:
        _fail(run_id, item_id, after, f"取卷失败：{type(e).__name__} {e}")
        return

    planned: list[tuple[int, list[str]]] = []
    unmatched: list[dict[str, Any]] = []
    used: set[str] = set()
    for q in questions:
        qid = int(q["questionId"])
        try:
            detail = api.question(etid, real_paper, qid) or {}
        except Exception as e:
            unmatched.append({"questionId": qid, "reason": f"取题失败：{e}"})
            continue
        stem = detail.get("content") or detail.get("stem") or ""
        options = detail.get("optionVos") or detail.get("options") or []
        ids, kid, how = bank.find_option_ids(qid, stem, options)
        if not ids:
            unmatched.append({"questionId": qid, "stem": str(stem)[:120],
                              "reason": "题库未收录或选项对不上", "kid": kid,
                              "match": how})
            continue
        used.add(str(kid))
        planned.append((qid, ids))

    total_q = len(questions)
    matched = len(planned)
    after.update({
        "questions": total_q, "covered": matched,
        "match_rate": round(matched / total_q * 100, 2) if total_q else 0.0,
        "match_by": ",".join(sorted(k for k in used if k)),
        "unmatched": unmatched,
    })

    # ---- 4. 缺题 → 整卷放弃（不猜答案，也不交半张卷）
    if unmatched or not planned:
        after.update({"phase": "跳过"})
        reason = (f"题库缺 {len(unmatched)}/{total_q} 题，整卷放弃（不猜答案）"
                  if unmatched else "这张卷子没有可作答的题目")
        store.update_item(item_id, state="skipped", reason=reason, after=after)
        store.add_log(run_id, "warn", f"{item['title']}：{reason}", item_id=item_id,
                      detail=str([u.get("questionId") for u in unmatched]))
        return

    # ---- 4.5 交卷前核对：每个题号都必须有答案，且选项属于该题
    from . import examcheck
    gate = examcheck.check(planned, total_q)
    if not gate["ok"]:
        after.update({"phase": "跳过", "gate": gate["reason"]})
        store.update_item(item_id, state="skipped", reason=gate["reason"], after=after)
        store.add_log(run_id, "warn", f"{item['title']}：{gate['reason']}",
                      item_id=item_id)
        return

    # ---- 5. 逐题作答
    rate_before = None
    try:
        rate_before = api.exam_score_rate()
    except Exception:
        rate_before = None
    after["exam_rate_before"] = rate_before

    for qid, ids in planned:
        api.save(etid, real_paper, qid, ids)
        store.add_log(run_id, "info", f"作答 {qid} → {','.join(ids)}", item_id=item_id)
        if SAVE_DELAY:
            time.sleep(SAVE_DELAY)

    # ---- 6. 交卷
    try:
        api.submit(etid, real_paper, None)
    except PlatformError as e:
        if e.kind == "auth":
            raise
        _fail(run_id, item_id, after, str(e))
        return
    except Exception as e:
        _fail(run_id, item_id, after, f"交卷失败：{type(e).__name__} {e}")
        return
    store.add_log(run_id, "info", f"已交卷：{item['title']}", item_id=item_id)

    # ---- 7. 等判分
    score = total = None
    for i in range(max(1, EXAM_SCORE_POLLS)):
        if EXAM_SCORE_WAIT:
            time.sleep(EXAM_SCORE_WAIT)
        try:
            res = api.result(etid) or {}
        except Exception:
            continue
        if res.get("examState") in (4, 5, 6) or res.get("score") is not None:
            score = res.get("score")
            total = res.get("totalScore")
            break

    after.update({"score": score, "total": total, "submitted_at": _now()})
    expected = None
    if score is not None and total:
        expected = round(float(score) / float(total) * 100, 2)
    after["exam_rate_expected"] = expected

    # ---- 8. 入账校验：判分 ≠ 计入课程成绩
    rate_after = None
    try:
        rate_after = api.exam_score_rate()
    except Exception as e:
        after["verify_error"] = f"{type(e).__name__}: {e}"
    after["exam_rate_after"] = rate_after

    # 只要"考试模块得分率达到这场考试的期望值"就算入账。
    # 不能要求"比执行前更高"：如果这场分数早就并入过（或同时有多场考试），
    # 执行前就已经等于期望值，那样会被误判成未入账（T7 就是这么暴露的）。
    scored = (expected is not None and rate_after is not None
              and abs(float(rate_after) - float(expected)) < 0.51)
    after["scored"] = bool(scored)

    if scored:
        after.update({"phase": "已计分"})
        store.update_item(item_id, state="done", reason="", after=after)
        store.refresh_summary(run_id, {"exam_rate": rate_after})
        store.add_log(run_id, "success",
                      f"{item['title']} 已计分：{score}/{total}，"
                      f"考试模块得分率 {rate_before} → {rate_after}",
                      item_id=item_id)
        return

    # 没入账：如实记 unconfirmed，交给 review 去等
    after.update({"phase": "待确认"})
    if expected is None:
        reason = "已交卷但未拿到分数，成绩尚未确认入账；将通过复核继续跟踪"
    elif rate_after is None:
        reason = "已交卷，考试成绩接口暂时读不到，尚未确认入账"
    else:
        reason = (f"已交卷且平台已判分（{score}/{total}，期望得分率 {expected}），"
                  f"但考试模块仍是 {rate_after}，尚未确认入账；将通过复核继续跟踪")
    store.update_item(item_id, state="unconfirmed", reason=reason, after=after)
    store.add_log(run_id, "warn", f"{item['title']}：{reason}", item_id=item_id)


def _skip(run_id: str, item_id: str, after: dict[str, Any], reason: str) -> None:
    after = dict(after)
    after.setdefault("phase", "跳过")
    store.update_item(item_id, state="skipped", reason=reason[:400], after=after)
    store.add_log(run_id, "warn", reason, item_id=item_id)


def _fail(run_id: str, item_id: str, after: dict[str, Any], reason: str) -> None:
    after = dict(after)
    after.setdefault("phase", "失败")
    store.update_item(item_id, state="failed", reason=reason[:400], after=after)
    store.add_log(run_id, "error", reason, item_id=item_id)


# ==================================================================== 知识点测验
def _run_quiz_item(run_id: str, item: dict[str, Any], api: Any,
                   ctx: dict[str, Any], target: float, rounds: int) -> None:
    """知识点测验：作答 → 交卷 → 回读掌握度，不够就再刷一轮（有上限）。"""
    kid = str(item["target_id"])
    before = dict(item.get("before") or {})
    after = dict(item.get("after") or {})
    item_id = item["item_id"]
    mastery_from = before.get("mastery")

    # 预检已经把这张卷子解析过（before.exam_test_id / paper_id），直接用，
    # 省掉一次 questions-paper 请求；只有缺失时才回查。
    etid = int(before.get("exam_test_id") or 0)
    paper_id = int(before.get("paper_id") or 0)
    if not etid:
        try:
            meta = api.quiz_meta(kid) or {}
        except PlatformError as e:
            if e.kind == "auth":
                raise
            _fail(run_id, item_id, after, str(e))
            return
        except Exception as e:
            _fail(run_id, item_id, after, f"读取测验元信息失败：{type(e).__name__} {e}")
            return
        etid = int(meta.get("examTestId") or 0)
        paper_id = int(meta.get("paperId") or 0)
    if not etid:
        _fail(run_id, item_id, after, "平台未返回该知识点的测验试卷")
        return

    best = mastery_from
    for rnd in range(1, max(1, rounds) + 1):
        try:
            sheet = api.sheet(etid, paper_id) or {}
            questions = [q for q in (sheet.get("questions") or []) if q.get("questionId")]
        except PlatformError as e:
            if e.kind == "auth":
                raise
            _fail(run_id, item_id, after, str(e))
            return
        except Exception as e:
            _fail(run_id, item_id, after, f"取卷失败：{type(e).__name__} {e}")
            return

        planned, unmatched = [], []
        for q in questions:
            qid = int(q["questionId"])
            detail = api.question(etid, paper_id, qid) or {}
            ids, _kid, how = bank.find_option_ids(
                qid, detail.get("content") or detail.get("stem") or "",
                detail.get("optionVos") or detail.get("options") or [])
            if not ids:
                unmatched.append(qid)
                continue
            planned.append((qid, ids))

        after.update({"round": rnd, "questions": len(questions),
                      "covered": len(planned),
                      "unmatched": unmatched})
        if unmatched:
            after["phase"] = "跳过"
            store.update_item(item_id, state="skipped", after=after,
                              reason=f"题库缺 {len(unmatched)} 题，本轮放弃（不猜答案）")
            return

        try:
            api.open(etid, paper_id)
        except PlatformError as e:
            if e.kind == "auth":
                raise
            _fail(run_id, item_id, after, str(e))
            return
        except Exception as e:
            _fail(run_id, item_id, after, f"开始测验失败：{type(e).__name__} {e}")
            return
        for qid, ids in planned:
            api.save(etid, paper_id, qid, ids)
            if SAVE_DELAY:
                time.sleep(SAVE_DELAY)
        try:
            api.submit(etid, paper_id, None)
        except PlatformError as e:
            if e.kind == "auth":
                raise
            _fail(run_id, item_id, after, str(e))
            return
        except Exception as e:
            _fail(run_id, item_id, after, f"提交测验失败：{type(e).__name__} {e}")
            return

        # 回读掌握度：只认 course-basic，task-details 的同名字段不可信
        mastery_now = _read_mastery(ctx, kid)
        after["mastery"] = mastery_now
        store.add_log(run_id, "info",
                      f"{item['title']} 第 {rnd} 轮完成，掌握度 {mastery_from} → {mastery_now}",
                      item_id=item_id)
        if mastery_now is None:
            break
        best = mastery_now
        if mastery_now >= target:
            break

    after["phase"] = "已掌握" if (best or 0) >= target else "未达标"
    after["mastered"] = bool((best or 0) >= target)
    store.update_item(item_id, state="done", after=after,
                      reason="" if after["mastered"]
                      else f"掌握度 {best}，未达到目标 {target}（已按上限 {rounds} 轮）")


def _read_mastery(ctx: dict[str, Any], kid: str) -> float | None:
    from . import planner
    try:
        progress = ctx["adapter"].get_learning_progress(ctx["credential"],
                                                        ctx["course"])
    except Exception:
        return None
    for n in planner._walk_knowledge(progress.get("detail") or {}):
        if n["knowledge_id"] == str(kid):
            return n.get("mastery")
    return None


# ==================================================================== 学习进度
def _run_study_item(run_id: str, item: dict[str, Any], ctx: dict[str, Any]) -> None:
    """知识点视频/资源：只补未播放的部分，按平台节奏上报。

    平台的 schedule 上限约 83%（实测：studyStatus=1 之后锁死），
    所以这里不做"刷到 100%"的承诺，把实际结果如实写回。
    """
    kid = str(item["target_id"])
    after = dict(item.get("after") or {})
    before = dict(item.get("before") or {})
    item_id = item["item_id"]
    api = ctx["study"]

    try:
        resources = api.list_resources(kid) or []
    except PlatformError as e:
        if e.kind == "auth":
            raise
        _fail(run_id, item_id, after, str(e))
        return
    except Exception as e:
        _fail(run_id, item_id, after, f"读取资源失败：{type(e).__name__} {e}")
        return

    videos = [r for r in resources if r.get("fileId") or r.get("file_id")]
    after["resources"] = len(videos)
    done = 0
    for r in videos:
        file_id = str(r.get("fileId") or r.get("file_id"))
        try:
            duration = int(api.video_time(file_id) or 0)
        except Exception:
            continue
        if duration <= 0:
            continue
        # 从平台记录的位置续播，避免重复上报被判定无效
        start = int(r.get("lastWatchTime") or r.get("studyTotalTime") or 0)
        pos = start
        while pos < duration:
            step = min(REPORT_STEP, duration - pos)
            pos += step
            try:
                api.report_video(kid, file_id, pos, step, duration)
            except PlatformError as e:
                if e.kind == "auth":
                    raise
                _fail(run_id, item_id, after, str(e))
                return
            except Exception as e:
                store.add_log(run_id, "warn",
                              f"{item['title']} 上报失败于 {pos}s：{e}",
                              item_id=item_id)
                break
            if STUDY_DELAY:
                time.sleep(STUDY_DELAY)
        done += 1
        try:
            api.complete(kid, str(r.get("resourcesUid") or r.get("uid") or ""))
        except Exception:
            pass

    after["done"] = done
    sched = _read_schedule(ctx, kid)
    after["schedule_after"] = sched
    after["phase"] = "已达标" if (sched or 0) >= min(ctx["target"], 83.0) else "未达标"
    store.update_item(item_id, state="done", after=after,
                      reason="" if after["phase"] == "已达标"
                      else f"学习进度 {sched}（平台上限约 83%）")


def _read_schedule(ctx: dict[str, Any], kid: str) -> float | None:
    from . import planner
    try:
        progress = ctx["adapter"].get_learning_progress(ctx["credential"],
                                                        ctx["course"])
    except Exception:
        return None
    for n in planner._walk_knowledge(progress.get("detail") or {}):
        if n["knowledge_id"] == str(kid):
            return n.get("schedule")
    return None
