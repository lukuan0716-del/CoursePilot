# -*- coding: utf-8 -*-
"""全局配置。所有路径都基于项目根目录，便于整目录拷贝/备份。"""
from __future__ import annotations

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
WEB_DIR = ROOT / "web"
QR_DIR = DATA_DIR / "qr"
BACKUP_DIR = DATA_DIR / "backups"

DB_PATH = DATA_DIR / "coursepilot.db"

HOST = os.environ.get("CP_HOST", "127.0.0.1")
PORT = int(os.environ.get("CP_PORT", "8787"))
APP_NAME = "CoursePilot"
APP_VERSION = "1.0.0"

# 平台身份标签，用于凭据加密时的附加熵（不同平台互不可解）
DPAPI_ENTROPY = b"CoursePilot/credential/v1"

# 二维码有效期（智慧树官方约 180 秒）
QR_TTL_SECONDS = 180
QR_POLL_INTERVAL = 1.0
HTTP_TIMEOUT = 15

# ---- 本地题库 ----
# 逐题答案的唯一来源。按顺序找第一个存在的目录；都没有时执行器会把所有知识点
# 标成「题库缺失」而不是猜答案。
BANK_CANDIDATES = [
    os.environ.get("CP_BANK_DIR", ""),
    str(DATA_DIR / "questions"),
]  # 本地题库目录：用 CP_BANK_DIR 环境变量指定，或放在 data/questions/ 下


def bank_dir() -> Path | None:
    for c in BANK_CANDIDATES:
        if not c:
            continue
        p = Path(c)
        if p.is_dir() and any(p.glob("*.json")):
            return p
    return None


def ensure_dirs() -> None:
    for d in (DATA_DIR, QR_DIR, BACKUP_DIR):
        d.mkdir(parents=True, exist_ok=True)