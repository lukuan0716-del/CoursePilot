# -*- coding: utf-8 -*-
"""交卷前核对：确保每一个题号都拿到了答案，且答案选项确实存在于本次卷子。

为什么单独一个模块：交卷是**不可逆**动作。缺一题就交，等于交一张残卷，
平台判分会把整卷算进去。所以这道闸必须独立、可单测、且在 save 之前跑。

重建说明（2026-11-19）：原文件被误删。规则来自《考试整合改造-交付说明》
"缺题整卷放弃"与 executor 的既有行为（缺题时不写一行答案、不交卷）。
"""
from __future__ import annotations

from typing import Any


def check(planned: list[tuple[int, list[str]]], total: int,
          options_by_qid: dict[int, set[str]] | None = None
          ) -> dict[str, Any]:
    """核对作答计划。

    planned: [(questionId, [optionId...]), ...]
    total:   这张卷子实际下发了几题
    options_by_qid: 可选，用来二次确认 optionId 属于该题（防止模板错位）

    返回 {"ok": bool, "reason": str, "missing": [...], "extra": [...]}
    """
    answered = {int(qid) for qid, ids in planned if ids}
    missing = [qid for qid, ids in planned if not ids]

    bad_option: list[dict[str, Any]] = []
    if options_by_qid:
        for qid, ids in planned:
            allowed = options_by_qid.get(int(qid))
            if allowed and not set(ids) <= allowed:
                bad_option.append({"questionId": qid,
                                   "ids": ids, "allowed": sorted(allowed)})

    if total and len(answered) < total:
        return {"ok": False, "missing": missing,
                "reason": f"卷面 {total} 题，只准备作答 {len(answered)} 题，拒绝交卷",
                "extra": [], "bad_option": bad_option}
    if missing:
        return {"ok": False, "missing": missing,
                "reason": f"{len(missing)} 题没有答案，拒绝交卷", "extra": [],
                "bad_option": bad_option}
    if bad_option:
        return {"ok": False, "missing": [], "extra": [],
                "reason": "有答案的选项不属于该题（选项错位），拒绝交卷",
                "bad_option": bad_option}
    return {"ok": True, "missing": [], "extra": [], "bad_option": [],
            "reason": f"{len(answered)} 题全部有答案"}


def summarize(questions: list[dict[str, Any]],
              planned: list[tuple[int, list[str]]]) -> dict[str, Any]:
    """按题型统计一次作答计划，写进日志用。"""
    types: dict[Any, int] = {}
    for q in questions or []:
        t = q.get("questionType") or q.get("type") or "?"
        types[t] = types.get(t, 0) + 1
    return {"total": len(questions or []), "planned": len(planned),
            "by_type": types, "multi": sum(1 for _, ids in planned if len(ids) > 1)}
