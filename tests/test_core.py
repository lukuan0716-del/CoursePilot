# -*- coding: utf-8 -*-
"""核心单元测试：加密、Cookie 序列化、身份解析、账号隔离。

不依赖网络，不依赖 httpx（当前环境未安装 starlette TestClient 所需的 httpx），
所以这里只测纯逻辑 + 持久层；HTTP 层由 tools/smoke_test.py 用真实请求覆盖。
"""
from __future__ import annotations

import json
import urllib.parse

import pytest
from Crypto.Cipher import AES

from app import db, security
from app.platforms.base import LoginSession
from app.platforms.zhihuishu import (AESCipher, IV, ZhihuishuAdapter,
                                     _cookie_jar_to_list, _list_to_cookie_jar,
                                     parse_caslogc)


# ------------------------------------------------------------------ 加密
def test_dpapi_or_aes_roundtrip():
    secret = '{"cookies":[{"name":"CASTGC","value":"abc123"}],"v":1}'
    blob = security.protect_text(secret)
    assert isinstance(blob, bytes) and blob != secret.encode()
    assert secret.encode() not in blob          # 密文里不能出现明文
    assert security.unprotect_text(blob) == secret


def test_protect_json_roundtrip():
    obj = {"a": 1, "中文": "值", "nested": {"x": [1, 2, 3]}}
    assert security.unprotect_json(security.protect_json(obj)) == obj


def test_unprotect_rejects_garbage():
    with pytest.raises(Exception):
        security.unprotect_text(b"\x00\x01\x02not-a-valid-blob")


def test_mask_secret():
    assert security.mask_secret("abcdefghijkl") == "abcd****ijkl"
    assert security.mask_secret("ab") == "**"
    assert security.mask_secret("") == ""


def test_fingerprint_is_stable_and_short():
    a = security.fingerprint("XM8Rnjaa")
    assert a == security.fingerprint("XM8Rnjaa")
    assert len(a) == 16 and a != "XM8Rnjaa"


# ------------------------------------------------------------------ AES 信封
def test_aes_cipher_uses_pkcs_padding():
    key = b"hw2fdlwcj4cs1mx7"
    plain = '{"courseId":"1234567890123456789","classId":"123456"}'
    enc = AESCipher(key).encrypt(plain)
    raw = AES.new(key, AES.MODE_CBC, IV).decrypt(
        __import__("base64").b64decode(enc))
    pad = raw[-1]
    assert 1 <= pad <= 16
    assert raw[:-pad].decode() == plain


def test_aes_cipher_output_is_base64():
    import base64
    enc = AESCipher(b"7q9oko0vqb3la20r").encrypt("{}")
    assert base64.b64decode(enc)  # 不抛异常即为合法 base64


# ------------------------------------------------------------------ Cookie
def _fake_caslogc() -> str:
    payload = {"realName": "测试用户", "userId": 123456,
               "uuid": "TESTUUID", "headPic": "https://x/y.png"}
    return urllib.parse.quote(json.dumps(payload, ensure_ascii=False))


def test_cookie_roundtrip_preserves_domain():
    jar = _list_to_cookie_jar([
        {"name": "CASLOGC", "value": _fake_caslogc(), "domain": ".zhihuishu.com"},
        {"name": "CASTGC", "value": "tk", "domain": "passport.zhihuishu.com"},
    ])
    items = _cookie_jar_to_list(jar)
    names = {i["name"] for i in items}
    assert names == {"CASLOGC", "CASTGC"}
    domains = {i["domain"] for i in items}
    assert ".zhihuishu.com" in domains
    again = _list_to_cookie_jar(items)
    assert again.get("CASTGC") == "tk"


def test_parse_caslogc_extracts_identity():
    jar = _list_to_cookie_jar([{"name": "CASLOGC", "value": _fake_caslogc(),
                                "domain": ".zhihuishu.com"}])
    info = parse_caslogc(jar)
    assert info["realName"] == "测试用户"
    assert info["userId"] == 123456
    assert info["uuid"] == "TESTUUID"


def test_parse_caslogc_returns_empty_when_missing():
    assert parse_caslogc(_list_to_cookie_jar([])) == {}


def test_adapter_account_info_without_caslogc_raises():
    adapter = ZhihuishuAdapter()
    with pytest.raises(Exception):
        adapter.get_account_info({"cookies": []})


def test_adapter_account_info_maps_fields():
    adapter = ZhihuishuAdapter()
    cred = {"cookies": [{"name": "CASLOGC", "value": _fake_caslogc(),
                         "domain": ".zhihuishu.com"}]}
    info = adapter.get_account_info(cred)
    assert info["external_uid"] == "123456"
    assert info["display_name"] == "测试用户"


# ------------------------------------------------------------------ 会话模型
def test_login_session_public_hides_runtime():
    s = LoginSession(session_id="abc", platform_id="zhihuishu")
    s.runtime = object()
    s.hk["credential"] = {"secret": "x"}
    pub = s.public()
    assert "runtime" not in pub and "hk" not in pub
    # auth_url 是公开的（前端拿它开 SSO 登录页），hk 里的 sso_token 绝不能出来
    assert set(pub) == {"session_id", "platform_id", "status", "message",
                        "account_id", "account_label", "auth_url", "has_qr",
                        "qr_age", "qr_ttl_left"}


def test_login_session_terminal_flags():
    s = LoginSession(session_id="a", platform_id="p")
    assert not s.is_terminal
    s.status = "success"
    assert s.is_terminal


# ------------------------------------------------------------------ 账号隔离
@pytest.fixture()
def temp_db():
    """用项目内的临时目录建库（系统 Temp 在部分环境下不可写）。"""
    import shutil
    import uuid
    from pathlib import Path
    base = Path(__file__).resolve().parent.parent / "data"
    d = base / f".test-{uuid.uuid4().hex[:8]}"
    d.mkdir(parents=True, exist_ok=True)
    db.DB_PATH = d / "test.db"
    db.reset_connection()
    db.init_db()
    try:
        yield d
    finally:
        db.reset_connection()
        shutil.rmtree(d, ignore_errors=True)


def _insert_account(aid: str, uid: str, active: int) -> None:
    db.execute(
        "INSERT INTO accounts(id,platform_id,label,external_uid,credential,status,is_active,"
        "created_at,updated_at) VALUES(?,?,?,?,?, 'active', ?, 't','t')",
        (aid, "zhihuishu", f"账号{uid}", uid,
         security.protect_json({"cookies": [], "uid": uid}), active))


def test_accounts_are_isolated_by_account_id(temp_db):
    _insert_account("a1", "u1", 1)
    _insert_account("a2", "u2", 0)

    rows = db.query("SELECT id, external_uid FROM accounts ORDER BY id")
    assert [r["id"] for r in rows] == ["a1", "a2"]

    c1 = security.unprotect_json(
        db.query_one("SELECT credential FROM accounts WHERE id=?", ("a1",))["credential"])
    c2 = security.unprotect_json(
        db.query_one("SELECT credential FROM accounts WHERE id=?", ("a2",))["credential"])
    assert c1["uid"] == "u1" and c2["uid"] == "u2"
    assert c1 != c2


def test_credential_is_encrypted_at_rest(temp_db):
    _insert_account("a1", "u1", 1)
    blob = db.query_one("SELECT credential FROM accounts WHERE id=?", ("a1",))["credential"]
    assert isinstance(blob, bytes)
    assert b"u1" not in blob                    # 明文 uid 不能出现在库里
    assert b"cookies" not in blob


def test_delete_account_cascades_related_rows(temp_db):
    _insert_account("a1", "u1", 1)
    db.execute("INSERT INTO courses(account_id,platform_id,course_id,class_id,name,synced_at)"
               " VALUES('a1','zhihuishu','c1','','课程','t')")
    db.execute("INSERT INTO tasks(account_id,course_id,task_id,name,synced_at)"
               " VALUES('a1','c1','t1','任务','t')")
    assert len(db.query("SELECT * FROM courses")) == 1

    db.execute("DELETE FROM accounts WHERE id='a1'")
    assert db.query("SELECT * FROM courses") == []
    assert db.query("SELECT * FROM tasks") == []


def test_only_one_active_account(temp_db):
    _insert_account("a1", "u1", 1)
    _insert_account("a2", "u2", 0)
    db.execute("UPDATE accounts SET is_active=0 WHERE is_active=1")
    db.execute("UPDATE accounts SET is_active=1 WHERE id='a2'")
    rows = db.query("SELECT id FROM accounts WHERE is_active=1")
    assert len(rows) == 1 and rows[0]["id"] == "a2"


# ------------------------------------------------------------------ 成绩模块名
def test_score_items_label_normalized_by_key():
    """旧快照里 testScore 叫「测验任务」、examScore 叫「期末考试」，
    读取时必须按 key 改写成「作业测试」「考试」，且数值一个都不能动。"""
    from app.services import normalize_score_items

    legacy = [
        {"key": "testScore", "label": "测验任务", "weight": 20,
         "score": 4.44, "rate": 22.22, "rank": 7},
        {"key": "examScore", "label": "期末考试", "weight": 20,
         "score": 10.0, "rate": 50.0, "rank": 1},
    ]
    fixed = normalize_score_items(legacy)
    assert [i["label"] for i in fixed] == ["作业测试", "考试"]
    # 数值原样保留
    assert fixed[0]["score"] == 4.44 and fixed[1]["rate"] == 50.0
    # 不能就地改掉入参（快照对象可能被复用）
    assert legacy[0]["label"] == "测验任务"


def test_score_items_label_keeps_index_suffix():
    from app.services import normalize_score_items

    items = normalize_score_items([
        {"key": "offlineExamScore[0]", "label": "旧名1", "weight": 10},
        {"key": "offlineExamScore[1]", "label": "旧名2", "weight": 10},
    ])
    assert [i["label"] for i in items] == ["线下成绩1", "线下成绩2"]


def test_score_items_label_unknown_and_non_dict_passthrough():
    from app.services import normalize_score_items

    items = normalize_score_items([
        {"key": "somethingNew", "label": "平台自定义"}, "not-a-dict"])
    assert items[0]["label"] == "平台自定义"
    assert items[1] == "not-a-dict"
