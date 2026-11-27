# -*- coding: utf-8 -*-
"""本地题库：跨知识点检索 + 题干归一化 + 热更新。

题库是**逐题答案的唯一来源**。这里的原则只有一条：
**匹配不到就返回 None，绝不猜。** 猜错的代价是整卷答错，比不答更糟。

存储形态：`BANK_DIR/*.json`，一个文件一个知识点（kid）：
    {"kid": "kid-1", "examTestId": 111, "paperId": 222,
     "questions": [{"id": 9001, "stem": "...", "answerKeys": ["B"],
                    "options": [{"key": "B", "isCorrect": true,
                                 "optionId": "o2"}]}]}

重建说明（2026-11-19）：原文件被误删。归一化算法与 tools/import_exam_paper.py
里的 normalize 保持完全同构（该脚本注释明确写了这一点），匹配顺序
（questionId → 归一化题干）也以那里的判重顺序为依据。
"""
from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any

from .. import config

# 归一化时丢弃的字符：HTML 标签、全半角标点、空白。
# 与 import_exam_paper.PUNCT 必须保持一致，否则导入判重和运行时匹配会分叉。
PUNCT = set("（）()【】[]{}，,。.、；;：:！!？?“”\"'‘’《》<>—-~·　 \t\r\n")

_lock = threading.Lock()
# 目录 + mtime + 解析结果。测试会用 bank._cache.update(...) 强制重载。
_cache: dict[str, Any] = {"dir": None, "mtime": 0.0, "data": {}}


def normalize(text: Any) -> str:
    """去 HTML 标签、去标点与空白，用于跨来源的题干比对。"""
    out: list[str] = []
    depth = 0
    for ch in str(text or ""):
        if ch == "<":
            depth += 1
        elif ch == ">":
            depth = max(0, depth - 1)
        elif depth == 0 and ch not in PUNCT:
            out.append(ch)
    return "".join(out)


def bank_dir() -> Path | None:
    return config.bank_dir()


def _scan(folder: Path) -> dict[str, Any]:
    by_id: dict[str, dict[str, Any]] = {}
    by_stem: dict[str, dict[str, Any]] = {}
    kids: dict[str, int] = {}
    for f in sorted(folder.glob("*.json")):
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            continue                      # 单个文件坏了不能拖垮整个题库
        kid = str(d.get("kid") or f.stem)
        qs = d.get("questions") or []
        kids[kid] = len(qs)
        for q in qs:
            rec = {"kid": kid, "file": f.name, "q": q}
            qid = q.get("id")
            if qid is not None:
                by_id.setdefault(str(qid), rec)
            norm = normalize(q.get("stem") or q.get("stemHtml") or "")
            if norm:
                by_stem.setdefault(norm, rec)
    return {"by_id": by_id, "by_stem": by_stem, "kids": kids,
            "total": sum(kids.values())}


def _ensure() -> dict[str, Any]:
    """按目录 mtime 热重载。题库是外部工具随时会补录的，不能只在启动时读一次。"""
    folder = bank_dir()
    if folder is None:
        return {}
    try:
        mt = folder.stat().st_mtime
    except OSError:
        return {}
    with _lock:
        if _cache["dir"] != str(folder) or _cache["mtime"] != mt or not _cache["data"]:
            _cache["data"] = _scan(folder)
            _cache["dir"] = str(folder)
            _cache["mtime"] = mt
        return _cache["data"]


def reload() -> None:
    with _lock:
        _cache.update(dir=None, mtime=0.0, data={})


def stats() -> dict[str, Any]:
    data = _ensure()
    return {"dir": _cache["dir"], "files": len(data.get("kids") or {}),
            "total": int(data.get("total") or 0),
            "kids": dict(data.get("kids") or {})}


def _option_ids(rec: dict[str, Any], paper_ids: set[str]) -> list[str] | None:
    """把题库里"哪个选项对"翻译成**本次卷子**的 optionId。

    题库和卷子是两套 id：方向键（A/B/C）才是共同语言。
    换算后必须全部存在于本次卷子，否则说明选项顺序/数量变了，等同于没匹配。
    """
    q = rec.get("q") or {}
    keys = [str(k).strip().upper() for k in (q.get("answerKeys") or [])]
    if not keys:
        return None
    key_to_id: dict[str, str] = {}
    for opt in q.get("options") or []:
        k = str(opt.get("key") or "").strip().upper()
        oid = opt.get("optionId") or opt.get("id")
        if k and oid is not None:
            key_to_id.setdefault(k, str(oid))
    ids = [key_to_id[k] for k in keys if k in key_to_id]
    if not ids:
        return None
    if paper_ids and not all(i in paper_ids for i in ids):
        return None
    return ids


def find_option_ids(question_id: Any, stem: Any, options: list[dict[str, Any]]
                    ) -> tuple[list[str] | None, str | None, str]:
    """返回 (optionId 列表, kid, 命中方式)。

    命中方式：`question_id`（同 id）→ `stem`（归一化题干相同）→ `miss`。
    任何一步对不上都返回 (None, …, "miss")，调用方据此判定"缺题"。
    """
    data = _ensure()
    if not data:
        return None, None, "miss"
    paper_ids = {str(o.get("id") or o.get("optionId")) for o in (options or [])
                 if (o.get("id") or o.get("optionId")) is not None}

    rec = None
    how = "miss"
    if question_id is not None:
        rec = (data.get("by_id") or {}).get(str(question_id))
        if rec:
            how = "question_id"
    if rec is None:
        norm = normalize(stem or "")
        if norm:
            rec = (data.get("by_stem") or {}).get(norm)
            if rec:
                how = "stem"
    if rec is None:
        return None, None, "miss"

    ids = _option_ids(rec, paper_ids)
    if ids is None:
        return None, rec.get("kid"), "miss"
    return ids, rec.get("kid"), how


def kid_count(kid: Any) -> int:
    """该知识点名下归档了多少题。

    真实题库的文件名就是平台的 knowledgeId（实测 53 个文件对应 53 个知识点），
    所以"题库覆盖"按知识点统计比按 questionId 更准——平台重发卷子时
    questionId 会换，但知识点归属不变。
    """
    data = _ensure()
    return int((data.get("kids") or {}).get(str(kid)) or 0)


def lookup(question_id: Any, stem: Any) -> dict[str, Any] | None:
    """只要记录，不要 optionId 换算（导出/审计用）。"""
    data = _ensure()
    if question_id is not None:
        rec = (data.get("by_id") or {}).get(str(question_id))
        if rec:
            return rec
    norm = normalize(stem or "")
    return (data.get("by_stem") or {}).get(norm) if norm else None
