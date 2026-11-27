# -*- coding: utf-8 -*-
"""SQLite 持久层：建表、连接管理、通用查询助手。

设计原则：
1. 所有业务表都带 account_id（账号隔离的物理保证），查询必须显式带上；
2. 平台原始响应整包留在 *_json 字段，标准化字段只用于展示，便于回溯；
3. 凭据只以 BLOB 形式落库（DPAPI 密文），任何查询都不返回明文。
"""
from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from typing import Any, Iterable, Iterator

from .config import DB_PATH, ensure_dirs

_local = threading.local()

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS platforms (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    code        TEXT NOT NULL UNIQUE,
    enabled     INTEGER NOT NULL DEFAULT 1,
    supports_qr INTEGER NOT NULL DEFAULT 1,
    note        TEXT DEFAULT '',
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS accounts (
    id                    TEXT PRIMARY KEY,
    platform_id           TEXT NOT NULL REFERENCES platforms(id) ON DELETE CASCADE,
    label                 TEXT NOT NULL,
    external_uid          TEXT,
    credential            BLOB,
    credential_updated_at TEXT,
    status                TEXT NOT NULL DEFAULT 'unverified',
    is_active             INTEGER NOT NULL DEFAULT 0,
    last_verified_at      TEXT,
    last_error            TEXT,
    -- 令牌生命周期（jt-cas 是 24 小时 JWT，见 app/token.py 的实测结论）。
    -- 存「实际过期时间」而不是「有效期还剩多少」，避免进程重启后算错。
    token_source          TEXT DEFAULT '',      -- 目前恒为 'jt-cas'
    token_issued_at       TEXT,                 -- JWT 的 iat
    token_expires_at      TEXT,                 -- JWT 的 exp（本地时间）
    token_checked_at      TEXT,                 -- 最近一次解析的时刻
    token_state           TEXT DEFAULT '',      -- valid / expiring / expired / unknown
    -- 登录方式与自动续登（2026-11-16）。
    -- 密码单独一列存 DPAPI 密文：绝不与 cookie 混在一个 blob 里，
    -- 这样「删除已保存密码」只要把这一列置空，不会动到登录态。
    login_method          TEXT DEFAULT '',      -- 最近一次成功登录用的方式：qr / password
    pwd_blob              BLOB,                 -- DPAPI 加密的 {account, password}
    pwd_updated_at        TEXT,
    auto_login            INTEGER NOT NULL DEFAULT 0,
    last_login_at         TEXT,                 -- 最近一次成功登录时间
    auto_login_at         TEXT,                 -- 最近一次自动续登尝试时间
    auto_login_ok         INTEGER,              -- 1 成功 / 0 失败 / NULL 没试过
    auto_login_msg        TEXT,
    created_at            TEXT NOT NULL,
    updated_at            TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_accounts_ident
    ON accounts(platform_id, external_uid) WHERE external_uid IS NOT NULL;
CREATE INDEX IF NOT EXISTS ix_accounts_platform ON accounts(platform_id);

CREATE TABLE IF NOT EXISTS courses (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id  TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    platform_id TEXT NOT NULL,
    course_id   TEXT NOT NULL,
    class_id    TEXT DEFAULT '',
    name        TEXT NOT NULL DEFAULT '',
    term        TEXT DEFAULT '',
    teacher     TEXT DEFAULT '',
    extra_json  TEXT DEFAULT '{}',
    synced_at   TEXT NOT NULL,
    UNIQUE(account_id, course_id, class_id)
);
CREATE INDEX IF NOT EXISTS ix_courses_account ON courses(account_id);

CREATE TABLE IF NOT EXISTS score_snapshots (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id   TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    course_id    TEXT NOT NULL,
    class_id     TEXT DEFAULT '',
    captured_at  TEXT NOT NULL,
    total_score  REAL,
    class_rank   INTEGER,
    class_size   INTEGER,
    items_json   TEXT DEFAULT '[]',
    weights_json TEXT DEFAULT '{}',
    raw_json     TEXT DEFAULT '{}',
    source       TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS ix_scores_lookup
    ON score_snapshots(account_id, course_id, captured_at DESC);

CREATE TABLE IF NOT EXISTS tasks (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id  TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    course_id   TEXT NOT NULL,
    task_id     TEXT NOT NULL,
    name        TEXT NOT NULL DEFAULT '',
    kind        TEXT DEFAULT '',
    status      TEXT DEFAULT '',
    due_at      TEXT DEFAULT '',
    score       REAL,
    full_score  REAL,
    extra_json  TEXT DEFAULT '{}',
    synced_at   TEXT NOT NULL,
    UNIQUE(account_id, course_id, task_id)
);
CREATE INDEX IF NOT EXISTS ix_tasks_account ON tasks(account_id, course_id);

CREATE TABLE IF NOT EXISTS progress (
    account_id  TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    course_id   TEXT NOT NULL,
    percent     REAL,
    detail_json TEXT DEFAULT '{}',
    synced_at   TEXT NOT NULL,
    PRIMARY KEY(account_id, course_id)
);

CREATE TABLE IF NOT EXISTS sync_runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id  TEXT,
    course_id   TEXT DEFAULT '',
    kind        TEXT NOT NULL,
    ok          INTEGER NOT NULL DEFAULT 0,
    message     TEXT DEFAULT '',
    started_at  TEXT NOT NULL,
    finished_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_sync_runs_ts ON sync_runs(started_at DESC);

CREATE TABLE IF NOT EXISTS app_logs (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    ts         TEXT NOT NULL,
    level      TEXT NOT NULL DEFAULT 'info',
    category   TEXT NOT NULL DEFAULT 'app',
    account_id TEXT,
    message    TEXT NOT NULL,
    detail     TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS ix_app_logs_ts ON app_logs(ts DESC);

CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS backups (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    path       TEXT NOT NULL,
    size       INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    note       TEXT DEFAULT ''
);

-- ================================================================ 刷课运行
-- 一次「一键刷课」= 一条 runs + N 条 run_items + M 条 run_logs。
-- 断点恢复只依赖这三张表：进程被杀后，runs.state 仍是 running 的会被
-- 降级成 paused，用户点「继续」即可从 pending 项接着跑。
CREATE TABLE IF NOT EXISTS runs (
    id          TEXT PRIMARY KEY,
    account_id  TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    course_id   TEXT NOT NULL,
    class_id    TEXT DEFAULT '',
    course_name TEXT DEFAULT '',
    state       TEXT NOT NULL DEFAULT 'ready',
    policy_json TEXT DEFAULT '{}',
    summary_json TEXT DEFAULT '{}',
    total       INTEGER NOT NULL DEFAULT 0,
    done        INTEGER NOT NULL DEFAULT 0,
    skipped     INTEGER NOT NULL DEFAULT 0,
    failed      INTEGER NOT NULL DEFAULT 0,
    message     TEXT DEFAULT '',
    created_at  TEXT NOT NULL,
    started_at  TEXT,
    finished_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_runs_account ON runs(account_id, course_id, created_at DESC);

CREATE TABLE IF NOT EXISTS run_items (
    item_id    TEXT PRIMARY KEY,
    run_id     TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    seq        INTEGER NOT NULL DEFAULT 0,
    kind       TEXT NOT NULL,
    target_id  TEXT NOT NULL,
    title      TEXT DEFAULT '',
    subtitle   TEXT DEFAULT '',
    questions  INTEGER DEFAULT 0,
    covered    INTEGER DEFAULT 0,
    state      TEXT NOT NULL DEFAULT 'pending',
    reason     TEXT DEFAULT '',
    before_json TEXT DEFAULT '{}',
    after_json  TEXT DEFAULT '{}',
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_run_items_run ON run_items(run_id, seq);

CREATE TABLE IF NOT EXISTS run_logs (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id  TEXT NOT NULL,
    ts      TEXT NOT NULL,
    level   TEXT NOT NULL DEFAULT 'info',
    item_id TEXT DEFAULT '',
    message TEXT NOT NULL,
    detail  TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS ix_run_logs_run ON run_logs(run_id, id);

-- ================================================================ 成绩复核
-- unconfirmed 的考试按「提交后 30 秒 / 2 分钟 / 5 分钟」做只读复核。
-- 计划本身存在 run_items.after_json.review 里（重启可恢复），这张表只记审计流水：
-- 每一次复核的时间、结果、原因，都能单独查。
CREATE TABLE IF NOT EXISTS exam_reviews (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id      TEXT NOT NULL,
    run_id       TEXT NOT NULL,
    account_id   TEXT NOT NULL,
    course_id    TEXT NOT NULL,
    task_id      TEXT NOT NULL,
    exam_test_id TEXT DEFAULT '',
    attempt      INTEGER NOT NULL DEFAULT 1,
    scheduled_at TEXT NOT NULL,
    attempted_at TEXT NOT NULL,
    outcome      TEXT NOT NULL DEFAULT '',
    reason       TEXT DEFAULT '',
    rate_before  REAL,
    rate_after   REAL,
    rate_expected REAL,
    task_status  TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS ix_exam_reviews_item ON exam_reviews(item_id, id);
CREATE INDEX IF NOT EXISTS ix_exam_reviews_run ON exam_reviews(run_id, id);
"""

SEED_PLATFORMS = [
    ("zhihuishu", "智慧树 / 知到", "zhihuishu", 1, 1, "二维码登录 · 已接入"),
]  # 本开源版只带智慧树适配器；新平台按 app/platforms/base.py 的契约自行接入

# 登录需要图形验证码的平台：不接受"定时自动登录"，也不允许把验证码自动化
CAPTCHA_PLATFORMS = set()


def _connect() -> sqlite3.Connection:
    ensure_dirs()
    conn = sqlite3.connect(DB_PATH, timeout=15, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def get_conn() -> sqlite3.Connection:
    """每线程一个连接（sqlite3 连接不可跨线程共享）。"""
    conn = getattr(_local, "conn", None)
    if conn is None:
        conn = _connect()
        _local.conn = conn
    return conn


@contextmanager
def tx() -> Iterator[sqlite3.Connection]:
    conn = get_conn()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def reset_connection() -> None:
    """关闭并丢弃当前线程的连接（测试切换数据库路径时用）。"""
    conn = getattr(_local, "conn", None)
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass
    _local.conn = None


def query(sql: str, params: Iterable[Any] = ()) -> list[sqlite3.Row]:
    return list(get_conn().execute(sql, tuple(params)).fetchall())


def query_one(sql: str, params: Iterable[Any] = ()) -> sqlite3.Row | None:
    return get_conn().execute(sql, tuple(params)).fetchone()


def execute(sql: str, params: Iterable[Any] = ()) -> int:
    with tx() as conn:
        cur = conn.execute(sql, tuple(params))
        return cur.lastrowid or cur.rowcount


def init_db() -> None:
    ensure_dirs()
    conn = get_conn()
    conn.executescript(SCHEMA)
    conn.commit()
    _migrate(conn)
    from datetime import datetime
    now = datetime.now().isoformat(timespec="seconds")
    for pid, name, code, enabled, qr, note in SEED_PLATFORMS:
        cap = 1 if code in CAPTCHA_PLATFORMS else 0
        conn.execute(
            "INSERT INTO platforms(id,name,code,enabled,supports_qr,supports_captcha,"
            "note,created_at) VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET "
            "name=excluded.name,note=excluded.note,enabled=excluded.enabled,"
            "supports_captcha=excluded.supports_captcha",
            (pid, name, code, enabled, qr, cap, note, now))
    conn.commit()


# 老库补列：CREATE TABLE IF NOT EXISTS 不会给已存在的表加字段，
# 所以新增字段必须在这里显式 ALTER。全部按「缺了才加」处理，可重复执行。
_MIGRATIONS: tuple[tuple[str, str, str], ...] = (
    ("accounts", "token_source", "TEXT DEFAULT ''"),
    ("accounts", "token_issued_at", "TEXT"),
    ("accounts", "token_expires_at", "TEXT"),
    ("accounts", "token_checked_at", "TEXT"),
    ("accounts", "token_state", "TEXT DEFAULT ''"),
    ("accounts", "login_method", "TEXT DEFAULT ''"),
    ("accounts", "pwd_blob", "BLOB"),
    ("accounts", "pwd_updated_at", "TEXT"),
    ("accounts", "auto_login", "INTEGER NOT NULL DEFAULT 0"),
    ("accounts", "last_login_at", "TEXT"),
    ("accounts", "auto_login_at", "TEXT"),
    ("accounts", "auto_login_ok", "INTEGER"),
    ("accounts", "auto_login_msg", "TEXT"),
    ("platforms", "supports_captcha", "INTEGER NOT NULL DEFAULT 0"),
)


def _migrate(conn: sqlite3.Connection) -> None:
    for table, column, ddl in _MIGRATIONS:
        cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if not cols:            # 表还不存在（首次建库已由 SCHEMA 处理）
            continue
        if column in cols:
            continue
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
        conn.commit()


def row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


def rows_to_dict(rows: Iterable[sqlite3.Row]) -> list[dict[str, Any]]:
    return [dict(r) for r in rows]
