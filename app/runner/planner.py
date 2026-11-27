# -*- coding: utf-8 -*-
"""预检：把"这门课现在缺什么"翻译成一张可执行的任务清单。

产出三种 item：
  study  学习进度（视频/资源）未达标的知识点
  quiz   知识点测验（**全部知识点都进清单**，达标的标 skipped 并写明原因）
  exam   考试任务（按平台 examStatus 分类，能做的才做）

对齐依据（2026-11-19 02:04 从原版运行实例抓到的真实预检输出）：
  * summary 字段：knowledge_total / total / pending / skipped / questions_total /
    questions_covered / coverage / target / video_not_done / study_not_done /
    bank{dir,found,knowledge,questions} / mastery_avg / exam_warnings /
    exam_total / exam_ready / exam_done / exam_skipped / exam_failed / exam_types
  * exam item：subtitle = "{类型} · 截止 {end_time}"；
    before 含 exam_id / exam_type / start_time / end_time / can_make_exam /
    can_restart / paper_type
  * quiz item：subtitle = "{主题} · 题库 {covered}/{questions}"；
    before 含 paper_mastery（来自 questions-paper 的 masteryScore）
  * 文案：「已完成并发布成绩：20.0/90.0，不再重复执行」
          「平台未下发试卷（paperId 为空），无法作答，不做无限重试」
          「平台已标记为已掌握，不需要重考」「掌握度已达 100，不需要重考」

设计约束（来自逆向取证报告）：
  * 执行单元是**知识点**，不是"任务"；
  * 掌握度一律以 `course-basic` 为准，`task-details` 里的同名字段不可信；
  * 考试是否可参加完全由 examStatus + 时间窗决定，不猜"它能考"。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from . import bank, store

EXAM_STATUS_TEXT = {1: "未开始", 2: "重做", 3: "作答中", 4: "已交卷待批阅",
                    5: "已批阅", 6: "成绩已发布", 7: "进行中", 8: "已结束", 9: "未提交"}

# taskType → 展示名。1=作业测试、2=章节考试（原版 subtitle 实测）
TYPE_LABELS = {1: "作业测试", 2: "章节考试", 3: "知识点任务",
               4: "作业", 5: "考试", 6: "期末考试", 7: "考试"}
EXAM_TASK_TYPES = tuple(range(1, 11))
# 视频侧平台上限约 83%（studyStatus=1 后锁死），不承诺刷到 100
SCHEDULE_CAP = 83.0

STUDY_KIND = "study"
QUIZ_KIND = "quiz"
EXAM_KIND = "exam"


def _now(now: datetime | None) -> datetime:
    return now or datetime.now()


def _parse_dt(value: Any) -> datetime | None:
    if not value:
        return None
    if isinstance(value, datetime):
        return value
    text = str(value).strip().replace("T", " ").replace("/", "-")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(text[:len(fmt) + 2], fmt)
        except ValueError:
            continue
    return None


def _fmt_score(v: Any) -> str:
    try:
        return f"{float(v):.1f}"
    except (TypeError, ValueError):
        return str(v)


# ==================================================================== 考试分类
def _classify_exam(task: dict[str, Any], prior: dict[str, Any] | None = None,
                   now: datetime | None = None) -> tuple[str, str, str]:
    """返回 (state, reason, phase)。顺序即优先级。

    顺序错了会出现"把已判分的卷子重开一次"这种不可逆事故，所以：
    先排除根本不能做的 → 再判断已经做完的 → 最后才是可以开考。
    """
    now = _now(now)
    status = task.get("examStatus")
    paper_id = task.get("paperId")
    score = task.get("score")
    total = task.get("totalScore")
    prior_state = (prior or {}).get("state") or ""

    if not paper_id:
        return "skipped", "平台未下发试卷（paperId 为空），无法作答，不做无限重试", "不可参加"

    if prior_state == "done":
        return "skipped", "本地已计分，跳过", "已完成"
    if prior_state == "unconfirmed":
        return "skipped", "本地待确认，等成绩入账后再判断", "待确认"

    if status in (5, 6) or score is not None:
        return "skipped", (f"已完成并发布成绩：{_fmt_score(score)}/{_fmt_score(total)}，"
                           f"不再重复执行"), "已完成"

    if status == 4:
        return "skipped", "已交卷待批阅，等平台出分", "待确认"

    end_at = _parse_dt(task.get("endTime"))
    if end_at and now > end_at:
        return "skipped", f"已过截止时间（{task.get('endTime')}），不可参加", "不可参加"
    start_at = _parse_dt(task.get("startTime"))
    if start_at and now < start_at:
        return "skipped", f"未到开放时间（{task.get('startTime')}），不可参加", "不可参加"

    if status == 3:
        return "pending", "上次作答未提交，继续作答", "待执行"
    return "pending", "", "待执行"


def _exam_item(task: dict[str, Any], state: str, reason: str,
               phase: str) -> dict[str, Any]:
    task_type = task.get("taskType")
    label = TYPE_LABELS.get(task_type, f"考试（类型 {task_type}）")
    end_time = task.get("endTime") or ""
    subtitle = f"{label} · 截止 {end_time}" if end_time else label
    return {
        "kind": EXAM_KIND,
        "target_id": str(task.get("taskId")),
        "title": task.get("taskName") or f"考试 {task.get('taskId')}",
        "subtitle": subtitle,
        "questions": 0,
        "covered": 0,
        "state": state,
        "reason": reason,
        "before": {
            "task_id": task.get("taskId"),
            "task_type": task_type,
            "exam_test_id": task.get("examTestId"),
            "paper_id": task.get("paperId"),
            "exam_id": task.get("examId"),
            "exam_type": task.get("examType"),
            "start_time": task.get("startTime"),
            "end_time": end_time,
            "total_score": task.get("totalScore"),
            "score_before": task.get("score"),
            "exam_status": task.get("examStatus"),
            "can_make_exam": task.get("canMakeExam"),
            "can_restart": task.get("canRestart"),
            "paper_type": task.get("examPaperType"),
            "phase": phase,
        },
    }


def _exam_items(api: Any, account_id: str, course_id: str,
                now: datetime | None = None
                ) -> tuple[list[dict[str, Any]], dict[str, Any], list[str]]:
    """枚举全量考试任务并分类。返回 (items, stats, warnings)。"""
    now = _now(now)
    seen: set[str] = set()
    items: list[dict[str, Any]] = []
    warns: list[str] = []
    types_hit: set[int] = set()

    for task_type in EXAM_TASK_TYPES:
        try:
            data = api.exam_task_list(task_type) or {}
        except Exception as e:          # 单个类型失败不影响其他类型
            warns.append(f"taskType={task_type} 枚举失败：{type(e).__name__} {e}")
            continue
        for task in data.get("tasks") or []:
            tid = task.get("taskId")
            if tid is None or not task.get("examTestId"):
                continue                # 没有考试 id 的"任务"不是考试
            key = str(tid)
            if key in seen:
                continue                # 同一场考试可能挂在多个 taskType 下
            seen.add(key)
            types_hit.add(int(task_type))
            prior = store.exam_already_scored(account_id, course_id, tid)
            state, reason, phase = _classify_exam(task, prior=prior, now=now)
            items.append(_exam_item(task, state, reason, phase))

    stats = {
        "exam_total": len(items),
        "exam_done": sum(1 for i in items if i["before"]["phase"] == "已完成"),
        "exam_skipped": sum(1 for i in items if i["state"] == "skipped"),
        "exam_ready": sum(1 for i in items if i["state"] == "pending"),
        "exam_failed": 0,
        "exam_types": len(types_hit),
        "exam_warnings": warns[:20],
    }
    return items, stats, warns


# ==================================================================== 知识点
def _num(v: Any) -> float | None:
    try:
        return None if v is None or v == "" else float(v)
    except (TypeError, ValueError):
        return None


def _walk_knowledge(detail: dict[str, Any]) -> list[dict[str, Any]]:
    """从 course-basic 的 detail 里摊平出知识点列表（含所属主题名）。"""
    out: list[dict[str, Any]] = []

    def take(node: dict[str, Any], theme: str = "") -> None:
        kid = node.get("knowledgeId") or node.get("id")
        if not kid:
            return
        if (node.get("schedule") is None and node.get("mastery") is None
                and node.get("schedulePercentage") is None
                and node.get("masteryPercentage") is None
                and node.get("masteryState") is None):
            return
        out.append({
            "knowledge_id": str(kid),
            "name": node.get("knowledgeName") or node.get("name") or str(kid),
            "theme": theme,
            "schedule": _num(node.get("schedule") if node.get("schedule") is not None
                             else node.get("schedulePercentage")),
            "mastery": _num(node.get("mastery") if node.get("mastery") is not None
                            else node.get("masteryPercentage")),
            # 实测：masteryState=5 也表示"平台已标记为已掌握"（4 是另一种表达），
            # 只认 4 会把这 10 个点当成"未掌握"重新开考——这是会真写答案的错。
            "mastered": (bool(node.get("mastered"))
                         or int(node.get("masteryState") or 0) in (4, 5)),
        })

    for theme in (detail.get("cakeThemeList") or detail.get("themeList") or []):
        if not isinstance(theme, dict):
            continue
        tname = theme.get("themeName") or theme.get("name") or ""
        for bucket in ("knowledgeList", "knowledgeVos", "children", "nodeList"):
            for node in theme.get(bucket) or []:
                if isinstance(node, dict):
                    take(node, tname)
        if theme.get("knowledgeId"):
            take(theme, tname)
    for node in (detail.get("knowledgeList") or []):
        if isinstance(node, dict):
            take(node, "")
    return out


def _paper_of(api: Any, kid: str) -> dict[str, Any]:
    """该知识点的试卷元信息 + 题目列表（用于算题库覆盖）。失败不阻塞预检。"""
    try:
        meta = api.quiz_meta(kid) or {}
    except Exception:
        return {}
    etid = meta.get("examTestId")
    paper_id = meta.get("paperId")
    qids: list[int] = []
    if etid:
        try:
            sheet = api.sheet(int(etid), int(paper_id) if paper_id else None) or {}
            qids = [int(q["questionId"]) for q in (sheet.get("questions") or [])
                    if q.get("questionId")]
        except Exception:
            qids = []
    return {"exam_test_id": etid, "paper_id": paper_id,
            "question_count": int(meta.get("questionNum") or len(qids)),
            "paper_mastery": _num(meta.get("masteryScore")),
            "qids": qids}


def _knowledge_items(api: Any, progress: dict[str, Any], target: float
                     ) -> tuple[list[dict[str, Any]], dict[str, Any], list[str]]:
    """知识点 → quiz / study 两类 item。**全部知识点都进清单**（与原版一致）。"""
    nodes = _walk_knowledge(progress.get("detail") or {})
    items: list[dict[str, Any]] = []
    warns: list[str] = []
    q_total = q_covered = 0
    video_not_done = study_not_done = 0
    mastery_sum: list[float] = []

    if not nodes:
        return items, {"knowledge_total": 0, "questions_total": 0,
                       "questions_covered": 0, "coverage": 0.0,
                       "video_not_done": 0, "study_not_done": 0,
                       "mastery_avg": None}, ["进度接口没有返回知识点明细，本次只执行考试任务"]

    cap = min(float(target), SCHEDULE_CAP)
    for n in nodes:
        kid = n["knowledge_id"]
        paper = _paper_of(api, kid) if api is not None else {}
        qn = paper.get("question_count") or 0
        # 题库按知识点归档（文件名 = knowledgeId），所以覆盖数以知识点为准；
        # 平台重发卷子会换 questionId，按 id 统计会虚低。
        bank_n = bank.kid_count(kid)
        covered = min(bank_n, qn) if qn else 0
        if qn and not bank_n and paper.get("qids"):
            covered = sum(1 for qid in paper["qids"] if bank.lookup(qid, None))
        q_total += qn
        q_covered += covered

        if n.get("mastery") is not None:
            mastery_sum.append(float(n["mastery"]))

        # ---- 学习进度项：只有"没看完"才产生
        sched = n.get("schedule")
        if sched is not None and sched < cap:
            study_not_done += 1
            video_not_done += 1
            items.append({
                "kind": STUDY_KIND, "target_id": kid, "title": n["name"],
                "subtitle": f"{n.get('theme') or '学习进度'} · 学习进度 {sched:.0f}",
                "questions": 0, "covered": 0, "state": "pending", "reason": "",
                "before": {"knowledge_id": kid, "schedule": sched,
                           "mastery": n.get("mastery"), "phase": "待执行"},
            })

        # ---- 测验项：全部进清单，达标的标 skipped 并写明原因
        if n.get("mastered"):
            state, reason = "skipped", "平台已标记为已掌握，不需要重考"
        elif n.get("mastery") is not None and float(n["mastery"]) >= float(target):
            state, reason = "skipped", f"掌握度已达 {float(n['mastery']):.0f}，不需要重考"
        else:
            state, reason = "pending", ""

        items.append({
            "kind": QUIZ_KIND, "target_id": kid, "title": n["name"],
            "subtitle": f"{n.get('theme') or '知识点测验'} · 题库 {covered}/{qn}",
            "questions": qn, "covered": covered, "state": state, "reason": reason,
            "before": {"knowledge_id": kid, "schedule": sched,
                       "mastery": n.get("mastery"),
                       "paper_mastery": paper.get("paper_mastery"),
                       "mastered": n.get("mastered", False),
                       "exam_test_id": paper.get("exam_test_id"),
                       "paper_id": paper.get("paper_id"),
                       "phase": "待执行" if state == "pending" else "已完成"},
        })

    stats = {
        "knowledge_total": len(nodes),
        "questions_total": q_total,
        "questions_covered": q_covered,
        "coverage": round(q_covered / q_total * 100, 1) if q_total else 0.0,
        "video_not_done": video_not_done,
        "study_not_done": study_not_done,
        # 原版口径：53 个点全参与平均，掌握度为空按 0 计。
        # (43×100 + 10×0)/53 = 81.1，与线上预检的 mastery_avg 完全吻合；
        # 只统计非空会算成 100.0，等于把 10 个没掌握的点藏起来。
        "mastery_avg": round(sum(mastery_sum) / len(nodes), 1) if nodes else None,
    }
    return items, stats, warns


# ==================================================================== 入口
def plan(account_id: str, course: dict[str, Any], target: float, *,
         adapter: Any, credential: dict[str, Any],
         now: datetime | None = None
         ) -> tuple[list[dict[str, Any]], dict[str, Any], list[str]]:
    """预检总入口：考试 + 知识点，一次性摊成清单。只读，不写平台。"""
    now = _now(now)
    items: list[dict[str, Any]] = []
    warns: list[str] = []
    stats: dict[str, Any] = {"target": float(target)}

    main_api = None
    try:
        new_api = getattr(adapter, "exam_api", None)
        main_api = new_api(credential, course) if callable(new_api) else None
        if main_api is None:
            from ..platforms.zhihuishu import ExamApi
            main_api = ExamApi(adapter._session(credential), adapter,
                               course["course_id"], course.get("class_id") or "")
    except Exception as e:
        warns.append(f"建立考试会话失败：{type(e).__name__} {e}")

    # ---- 考试（放前面，与原版 seq 顺序一致）
    try:
        e_items, e_stats, e_warns = _exam_items(main_api, account_id,
                                                course["course_id"], now)
        items.extend(e_items)
        stats.update(e_stats)
        warns.extend(e_warns)
    except Exception as e:
        warns.append(f"枚举考试任务失败：{type(e).__name__} {e}")
        stats.update({"exam_total": 0, "exam_done": 0, "exam_skipped": 0,
                      "exam_ready": 0, "exam_failed": 0, "exam_types": 0,
                      "exam_warnings": []})

    # ---- 知识点
    try:
        progress = adapter.get_learning_progress(credential, course)
        k_items, k_stats, k_warns = _knowledge_items(main_api, progress, target)
        items.extend(k_items)
        stats.update(k_stats)
        warns.extend(k_warns)
    except Exception as e:
        warns.append(f"读取学习进度失败：{type(e).__name__} {e}")
        stats.update({"knowledge_total": 0, "questions_total": 0,
                      "questions_covered": 0, "coverage": 0.0,
                      "video_not_done": 0, "study_not_done": 0,
                      "mastery_avg": None})

    # ---- 题库概况
    try:
        b = bank.stats()
        stats["bank"] = {"dir": b.get("dir") or "", "found": bool(b.get("dir")),
                         "knowledge": int(b.get("files") or 0),
                         "questions": int(b.get("total") or 0)}
    except Exception:
        stats["bank"] = {"dir": "", "found": False, "knowledge": 0, "questions": 0}

    stats["total"] = len(items)
    stats["pending"] = sum(1 for i in items if i["state"] == "pending")
    stats["skipped"] = sum(1 for i in items if i["state"] == "skipped")
    stats["study_total"] = sum(1 for i in items if i["kind"] == STUDY_KIND)
    stats["quiz_total"] = sum(1 for i in items if i["kind"] == QUIZ_KIND)
    return items, stats, warns
