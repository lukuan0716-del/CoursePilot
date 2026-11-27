# -*- coding: utf-8 -*-
"""登录闭环测试：扫码成功 → 账号落库 → 多账号隔离。

不触网。用一个假的适配器替换注册表里的真实实例，把「平台返回成功」
之后的所有本地逻辑（凭据加密、账号新增/更新、活跃账号唯一、级联删除）
跑一遍——这是 P0 里最容易静默出错的一段。

真实网络链路（二维码签发、状态轮询、身份解析）由 tools/smoke_test.py
与手工扫码覆盖，这里只锁本地写库行为。
"""
from __future__ import annotations

import shutil
import uuid
from pathlib import Path

import pytest

from app import db, security
from app.platforms import _INSTANCES
from app.platforms.base import (LoginSession, PlatformAdapter, PlatformError,
                                STATUS_FAILED, STATUS_SUCCESS)
from app.services import AccountService, LoginManager

PLATFORM = "zhihuishu"


# ------------------------------------------------------------------ 假适配器
class FakeAdapter(PlatformAdapter):
    """只实现被测路径用到的方法；身份由凭据里的 uid 决定。"""

    code = PLATFORM
    name = "假平台"

    def get_account_info(self, cred):
        uid = cred.get("uid", "")
        if not uid:
            raise PlatformError("凭据里没有身份信息", kind="auth")
        return {
            "external_uid": uid,
            "display_name": f"用户{uid}",
            "avatar": "",
            "extra": {"uuid": cred.get("uuid", "")},
        }

    def refresh_session(self, cred):
        return True, "ok"

    # 以下方法本次不测，留空实现只为满足抽象契约
    def start_login(self, sess):
        return sess

    def poll_login(self, sess):
        return sess

    def get_courses(self, cred):
        return []

    def get_course_scores(self, cred, course):
        return {}


@pytest.fixture()
def temp_db():
    base = Path(__file__).resolve().parent.parent / "data"
    d = base / f".test-{uuid.uuid4().hex[:8]}"
    d.mkdir(parents=True, exist_ok=True)
    old = db.DB_PATH
    db.DB_PATH = d / "test.db"
    db.reset_connection()
    db.init_db()
    try:
        yield d
    finally:
        db.reset_connection()
        db.DB_PATH = old
        shutil.rmtree(d, ignore_errors=True)


@pytest.fixture()
def fake_adapter():
    """临时把注册表里的智慧树适配器换成假的，测试后还原。"""
    original = _INSTANCES.get(PLATFORM)
    _INSTANCES[PLATFORM] = FakeAdapter()
    try:
        yield _INSTANCES[PLATFORM]
    finally:
        if original is not None:
            _INSTANCES[PLATFORM] = original


def _cred(uid: str) -> dict:
    return {
        "cookies": [{"name": "CASLOGC", "value": "x", "domain": ".zhihuishu.com"}],
        "uid": uid,
        "uuid": f"uuid-{uid}",
        "v": 1,
    }


# ------------------------------------------------------------------ 落库
def test_login_success_creates_account(temp_db, fake_adapter):
    acc = AccountService.upsert_from_login(
        platform_id=PLATFORM, credential=_cred("u1"),
        identity={"uuid": "uuid-u1"}, platform_code=PLATFORM)

    rows = db.query("SELECT * FROM accounts")
    assert len(rows) == 1
    assert rows[0]["external_uid"] == "u1"
    assert rows[0]["label"] == "用户u1"
    assert rows[0]["is_active"] == 1          # 第一个账号自动成为活跃账号
    assert acc["id"] == rows[0]["id"]


def test_credential_encrypted_and_recoverable(temp_db, fake_adapter):
    AccountService.upsert_from_login(
        platform_id=PLATFORM, credential=_cred("u1"),
        identity={}, platform_code=PLATFORM)
    aid = db.query_one("SELECT id FROM accounts")["id"]

    blob = db.query_one("SELECT credential FROM accounts WHERE id=?", (aid,))["credential"]
    assert isinstance(blob, bytes)
    # 库里不能出现任何明文痕迹
    for word in (b"u1", b"uuid-u1", b"cookies", b"CASLOGC"):
        assert word not in blob

    # 唯一解密入口能还原出完整凭据
    assert AccountService.credential(aid) == _cred("u1")


def test_relogin_same_uid_updates_instead_of_duplicating(temp_db, fake_adapter):
    first = AccountService.upsert_from_login(
        platform_id=PLATFORM, credential=_cred("u1"),
        identity={}, platform_code=PLATFORM)

    # 换了一份新 Cookie 重新扫码，uid 不变
    newer = _cred("u1")
    newer["cookies"][0]["value"] = "fresh-cookie"
    second = AccountService.upsert_from_login(
        platform_id=PLATFORM, credential=newer,
        identity={}, platform_code=PLATFORM)

    assert second["id"] == first["id"]
    assert len(db.query("SELECT * FROM accounts")) == 1
    assert AccountService.credential(first["id"])["cookies"][0]["value"] == "fresh-cookie"


def test_two_uids_make_two_isolated_accounts(temp_db, fake_adapter):
    a1 = AccountService.upsert_from_login(
        platform_id=PLATFORM, credential=_cred("u1"),
        identity={}, platform_code=PLATFORM)
    a2 = AccountService.upsert_from_login(
        platform_id=PLATFORM, credential=_cred("u2"),
        identity={}, platform_code=PLATFORM)

    assert a1["id"] != a2["id"]
    assert len(db.query("SELECT * FROM accounts")) == 2
    # 两个账号的活跃标记互斥
    active = db.query("SELECT id FROM accounts WHERE is_active=1")
    assert len(active) == 1

    # 各自的凭据互不串号
    assert AccountService.credential(a1["id"])["uid"] == "u1"
    assert AccountService.credential(a2["id"])["uid"] == "u2"


def test_switch_active_account_moves_flag(temp_db, fake_adapter):
    a1 = AccountService.upsert_from_login(
        platform_id=PLATFORM, credential=_cred("u1"), identity={}, platform_code=PLATFORM)
    a2 = AccountService.upsert_from_login(
        platform_id=PLATFORM, credential=_cred("u2"), identity={}, platform_code=PLATFORM)

    AccountService.activate(a2["id"])
    assert AccountService.active()["id"] == a2["id"]
    assert len(db.query("SELECT id FROM accounts WHERE is_active=1")) == 1
    assert db.query_one("SELECT is_active FROM accounts WHERE id=?", (a1["id"],))["is_active"] == 0


def test_delete_active_account_promotes_another(temp_db, fake_adapter):
    a1 = AccountService.upsert_from_login(
        platform_id=PLATFORM, credential=_cred("u1"), identity={}, platform_code=PLATFORM)
    a2 = AccountService.upsert_from_login(
        platform_id=PLATFORM, credential=_cred("u2"), identity={}, platform_code=PLATFORM)
    AccountService.activate(a1["id"])

    AccountService.delete(a1["id"])
    assert db.query_one("SELECT * FROM accounts WHERE id=?", (a1["id"],)) is None
    assert AccountService.active()["id"] == a2["id"]


def test_delete_account_drops_its_synced_data(temp_db, fake_adapter):
    a1 = AccountService.upsert_from_login(
        platform_id=PLATFORM, credential=_cred("u1"), identity={}, platform_code=PLATFORM)
    a2 = AccountService.upsert_from_login(
        platform_id=PLATFORM, credential=_cred("u2"), identity={}, platform_code=PLATFORM)

    for aid, tag in ((a1["id"], "u1"), (a2["id"], "u2")):
        db.execute("INSERT INTO courses(account_id,platform_id,course_id,class_id,name,synced_at)"
                   " VALUES(?,?,?,?,'课程', 't')", (aid, PLATFORM, f"c-{tag}", ""))
        db.execute("INSERT INTO score_snapshots(account_id,course_id,total_score,source,captured_at)"
                   " VALUES(?,?,?,?, 't')", (aid, f"c-{tag}", 88.0, "api"))

    AccountService.delete(a1["id"])
    assert [r["account_id"] for r in db.query("SELECT account_id FROM courses")] == [a2["id"]]
    assert [r["account_id"] for r in db.query("SELECT account_id FROM score_snapshots")] == [a2["id"]]


# ------------------------------------------------------------------ 会话终结
def _session(sid: str, status: str, cred: dict | None) -> LoginSession:
    s = LoginSession(session_id=sid, platform_id=PLATFORM)
    s.status = status
    s.hk = {"credential": cred} if cred else {}
    return s


def test_terminal_success_writes_account_and_backfills_session(temp_db, fake_adapter):
    mgr = LoginManager()
    sess = _session("s1", STATUS_SUCCESS, _cred("u9"))

    mgr._on_terminal(sess, PLATFORM)

    assert sess.account_id, "成功会话必须回填 account_id"
    assert sess.account_label == "用户u9"
    assert sess.runtime is None, "成功后必须释放内存里的 Cookie jar"
    row = db.query_one("SELECT * FROM accounts WHERE id=?", (sess.account_id,))
    assert row is not None and row["external_uid"] == "u9"


def test_terminal_success_without_credential_fails_loudly(temp_db, fake_adapter):
    mgr = LoginManager()
    sess = _session("s2", STATUS_SUCCESS, None)

    mgr._on_terminal(sess, PLATFORM)

    # 状态标 success 却没凭据 = 数据不完整，必须当失败处理，不能落一个空壳账号
    assert sess.status == STATUS_FAILED
    assert db.query("SELECT * FROM accounts") == []


def test_terminal_failure_writes_no_account(temp_db, fake_adapter):
    mgr = LoginManager()
    sess = _session("s3", STATUS_FAILED, None)
    sess.message = "平台拒绝"

    mgr._on_terminal(sess, PLATFORM)

    assert db.query("SELECT * FROM accounts") == []


def test_terminal_success_uses_identity_fallback(temp_db, fake_adapter):
    """适配器拿不到 external_uid 时，回退到 CASLOGC 里的 uuid，不能落成空 uid。"""
    class NoUidAdapter(FakeAdapter):
        def get_account_info(self, cred):
            return {"external_uid": "", "display_name": "回退用户", "avatar": "", "extra": {}}

    _INSTANCES[PLATFORM] = NoUidAdapter()
    try:
        acc = AccountService.upsert_from_login(
            platform_id=PLATFORM, credential=_cred("u1"),
            identity={"uuid": "uuid-fallback"}, platform_code=PLATFORM)
    finally:
        _INSTANCES[PLATFORM] = FakeAdapter()

    assert acc["external_uid"] == "uuid-fallback"
