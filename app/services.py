# -*- coding: utf-8 -*-
"""业务服务层：账号、登录会话、课程、成绩、任务、进度。

隔离原则（本文件是唯一执行点）：
  任何一次平台调用都必须先 _credential(account_id) 取到「该账号自己的」凭据，
  适配器每次都用全新的 requests.Session，不存在跨账号共享 Cookie 的可能。
"""
from __future__ import annotations

import json
import threading
import time
import uuid
from datetime import datetime
from typing import Any

from . import auth_state, db, events, security
from . import token as token_info
from .config import QR_POLL_INTERVAL
from .platforms import get_adapter, has_adapter
from .platforms.base import (LoginSession, PlatformError, STATUS_CANCELLED,
                             STATUS_EXPIRED, STATUS_FAILED, STATUS_SUCCESS)


def now() -> str:
    return datetime.now().isoformat(timespec="seconds")


# ==================================================================== 登录会话
class LoginManager:
    """内存态登录会话 + 每会话一个轮询线程。会话本身不入库（一次性）。"""

    def __init__(self) -> None:
        self._sessions: dict[str, LoginSession] = {}
        self._lock = threading.Lock()

    def start(self, platform_code: str, mode: str = "qr") -> LoginSession:
        """发起一次登录会话。mode="qr" 走扫码；mode="oauth" 走浏览器 OAuth
        （适配器自己在 start_login 里按 hk["login_mode"] 分流）。"""
        if not has_adapter(platform_code):
            raise PlatformError(f"平台未接入：{platform_code}", kind="unsupported")
        row = db.query_one("SELECT * FROM platforms WHERE code=?", (platform_code,))
        if row is None:
            raise PlatformError(f"未知平台：{platform_code}", kind="unsupported")
        if not row["enabled"]:
            raise PlatformError(f"{row['name']} 适配器尚未接入", kind="unsupported")

        sid = uuid.uuid4().hex[:16]
        sess = LoginSession(session_id=sid, platform_id=row["id"])
        sess.hk["login_mode"] = mode
        adapter = get_adapter(platform_code)
        sess = adapter.start_login(sess)

        with self._lock:
            self._sessions[sid] = sess
        events.log("info", f"发起{'浏览器' if mode == 'oauth' else '扫码'}登录：{row['name']}", category="login")
        events.emit("login", **sess.public())

        if sess.is_terminal:
            return sess
        threading.Thread(target=self._pump, args=(sid, platform_code),
                         name=f"login-{sid}", daemon=True).start()
        return sess

    def _pump(self, sid: str, platform_code: str) -> None:
        adapter = get_adapter(platform_code)
        last_status = None
        while True:
            with self._lock:
                sess = self._sessions.get(sid)
            if sess is None or sess.is_terminal:
                return
            try:
                sess = adapter.poll_login(sess)
            except Exception as e:  # 轮询线程绝不能死
                sess.status = STATUS_FAILED
                sess.message = f"轮询异常：{e}"
            if sess.status != last_status:
                last_status = sess.status
                events.emit("login", **sess.public())
            if sess.is_terminal:
                self._on_terminal(sess, platform_code)
                return
            time.sleep(QR_POLL_INTERVAL)

    def _on_terminal(self, sess: LoginSession, platform_code: str) -> None:
        if sess.status == STATUS_SUCCESS and sess.hk.get("credential"):
            try:
                account = AccountService.upsert_from_login(
                    platform_id=sess.platform_id,
                    credential=sess.hk["credential"],
                    identity=sess.hk.get("identity") or {},
                    platform_code=platform_code)
                sess.account_id = account["id"]
                sess.account_label = account["label"]
                events.log("success", f"账号已保存：{account['label']}", category="login",
                           account_id=account["id"])
            except Exception as e:
                sess.status = STATUS_FAILED
                sess.message = f"保存账号失败：{e}"
                events.log("error", sess.message, category="login")
            sess.runtime = None
            events.emit("login", **sess.public())
            events.emit("accounts_changed")
        elif sess.status == STATUS_EXPIRED:
            events.log("warn", "二维码已过期", category="login", push=False)
        elif sess.status == STATUS_FAILED:
            events.log("error", f"登录失败：{sess.message}", category="login")
        elif sess.status == STATUS_SUCCESS:
            # 平台说成功但没拿到凭据：数据不完整。不能报「登录成功」却留一个
            # 空账号列表，必须降级为失败让用户重扫。
            sess.status = STATUS_FAILED
            sess.message = "平台返回成功但未拿到登录凭据，请重新扫码"
            sess.runtime = None
            events.log("error", sess.message, category="login")
            events.emit("login", **sess.public())

    def get(self, sid: str) -> LoginSession | None:
        with self._lock:
            return self._sessions.get(sid)

    def cancel(self, sid: str) -> bool:
        with self._lock:
            sess = self._sessions.get(sid)
        if sess is None or sess.is_terminal:
            return False
        sess.status = STATUS_CANCELLED
        sess.runtime = None
        events.emit("login", **sess.public())
        return True

    def gc(self, older_than: float = 900) -> None:
        cutoff = time.time() - older_than
        with self._lock:
            for sid in [k for k, v in self._sessions.items()
                        if v.is_terminal and v.qr_created_at < cutoff]:
                self._sessions.pop(sid, None)


login_manager = LoginManager()


# ==================================================================== 账号
# ==================================================================== 登录方式
LOGIN_METHOD_TEXT = {"qr": "扫码", "password": "账号密码", "token": "Token",
                     "": "未知"}
# 这些错误类型重试没有意义，必须停下来等人工处理。
PWD_HARD_FAIL = {"password_wrong", "password_captcha", "password_sms",
                 "password_locked", "password_need_auth"}


# ==================================================================== 密码保管
class PasswordVault:
    """账号密码的加密保管。只有用户主动勾选「保存密码」时才写入。

    单独一列（pwd_blob）而不是塞进 credential：
      - 删除密码只需把这一列置空，绝不影响当前登录态；
      - 导出/排查 credentail 时不会连带把密码带出去；
      - 加密仍走 security.protect_json（Windows 上是 DPAPI，绑定当前用户+机器）。
    """

    @staticmethod
    def save(account_id: str, account: str, password: str,
             *, school_id: int | str | None = None) -> None:
        blob = security.protect_json({"v": 2, "account": account,
                                      "password": password,
                                      "school_id": school_id})
        db.execute("UPDATE accounts SET pwd_blob=?, pwd_updated_at=?, updated_at=?"
                   " WHERE id=?", (blob, now(), now(), account_id))

    @staticmethod
    def load(account_id: str) -> dict[str, Any] | None:
        row = AccountService._row(account_id)
        blob = row["pwd_blob"] if "pwd_blob" in row.keys() else None
        if not blob:
            return None
        try:
            data = security.unprotect_json(blob)
        except Exception:
            return None
        return data if isinstance(data, dict) else None

    @staticmethod
    def has(account_id: str) -> bool:
        return PasswordVault.load(account_id) is not None

    @staticmethod
    def clear(account_id: str) -> None:
        """删掉保存的密码，同时把自动登录关掉——没有密码就没法自动登。"""
        db.execute("UPDATE accounts SET pwd_blob=NULL, pwd_updated_at=NULL,"
                   " auto_login=0, updated_at=? WHERE id=?", (now(), account_id))


class AccountService:
    # ---------------------------------------------------------- 令牌元数据
    @staticmethod
    def _token_snapshot(credential: dict[str, Any]) -> dict[str, Any]:
        """从凭据里解出有效期。纯本地，零网络。"""
        return token_info.inspect(credential)

    @staticmethod
    def token_state(account_id: str) -> dict[str, Any]:
        """实时算一个账号的令牌状态（不联网、不解密）。"""
        row = AccountService._row(account_id)
        keys = row.keys() if hasattr(row, "keys") else []
        exp = row["token_expires_at"] if "token_expires_at" in keys else None
        state = token_info.state_from_expires_at(exp)
        lost = auth_state.state(account_id)
        state["interrupted_by_auth"] = bool(lost)
        state["lost_reason"] = (lost or {}).get("reason")
        state["lost_at"] = (lost or {}).get("at")
        state["expires_at"] = exp
        return state

    @staticmethod
    def persist_token(account_id: str, credential: dict[str, Any]) -> dict[str, Any]:
        """把解析出来的有效期写回库。登录成功、手动校验、启动自检都走这里。"""
        info = AccountService._token_snapshot(credential)
        db.execute(
            "UPDATE accounts SET token_source=?, token_issued_at=?, token_expires_at=?,"
            " token_checked_at=?, token_state=?, updated_at=? WHERE id=?",
            (info.get("source") or "", info.get("issued_at"), info.get("expires_at"),
             now(), info.get("state") or "", now(), account_id))
        return info

    @staticmethod
    def _row(account_id: str):
        row = db.query_one("SELECT * FROM accounts WHERE id=?", (account_id,))
        if row is None:
            raise PlatformError("账号不存在", kind="not_found")
        return row

    @staticmethod
    def credential(account_id: str) -> dict[str, Any]:
        row = AccountService._row(account_id)
        if not row["credential"]:
            raise PlatformError("该账号没有可用凭据，请重新扫码登录", kind="auth")
        return security.unprotect_json(row["credential"])

    @staticmethod
    def platform_code(account_id: str) -> str:
        row = AccountService._row(account_id)
        p = db.query_one("SELECT code FROM platforms WHERE id=?", (row["platform_id"],))
        return p["code"] if p else ""

    @staticmethod
    def upsert_from_login(*, platform_id: str, credential: dict[str, Any],
                          identity: dict[str, Any], platform_code: str,
                          login_method: str = "qr") -> dict[str, Any]:
        adapter = get_adapter(platform_code)
        info = adapter.get_account_info(credential)
        uid = info.get("external_uid") or identity.get("uuid") or ""
        label = info.get("display_name") or "未命名账号"
        blob = security.protect_json(credential)
        ts = now()
        tok = AccountService._token_snapshot(credential)

        existing = db.query_one(
            "SELECT * FROM accounts WHERE platform_id=? AND external_uid=?",
            (platform_id, uid)) if uid else None

        if existing:
            db.execute(
                "UPDATE accounts SET credential=?, credential_updated_at=?, status='active',"
                " label=?, last_verified_at=?, last_error=NULL, updated_at=?,"
                " token_source=?, token_issued_at=?, token_expires_at=?,"
                " token_checked_at=?, token_state=?, login_method=?, last_login_at=?,"
                " auto_login_ok=NULL, auto_login_msg=NULL WHERE id=?",
                (blob, ts, label, ts, ts,
                 tok.get("source") or "", tok.get("issued_at"), tok.get("expires_at"),
                 ts, tok.get("state") or "", login_method, ts, existing["id"]))
            events.log("info", f"已更新账号凭据：{label}（{LOGIN_METHOD_TEXT.get(login_method, login_method)}）",
                       category="account", account_id=existing["id"])
            AccountService._after_relogin(existing["id"], label, tok)
            return {**dict(existing), "label": label, "status": "active",
                    "token": tok, "login_method": login_method, "created": False}

        aid = uuid.uuid4().hex[:16]
        has_active = db.query_one("SELECT id FROM accounts WHERE is_active=1")
        with db.tx() as conn:
            conn.execute(
                "INSERT INTO accounts(id,platform_id,label,external_uid,credential,"
                "credential_updated_at,status,is_active,last_verified_at,created_at,updated_at,"
                "token_source,token_issued_at,token_expires_at,token_checked_at,token_state,"
                "login_method,last_login_at)"
                " VALUES(?,?,?,?,?,?,'active',?,?,?,?,?,?,?,?,?,?,?)",
                (aid, platform_id, label, uid, blob, ts, 0 if has_active else 1, ts, ts, ts,
                 tok.get("source") or "", tok.get("issued_at"), tok.get("expires_at"),
                 ts, tok.get("state") or "", login_method, ts))
        AccountService._after_relogin(aid, label, tok)
        return {"id": aid, "label": label, "status": "active",
                "external_uid": uid, "platform_id": platform_id, "token": tok,
                "login_method": login_method, "created": True}

    @staticmethod
    def _after_relogin(account_id: str, label: str, tok: dict[str, Any]) -> None:
        """重新扫码成功后：解除熔断，并把「被登录过期打断的运行」标出来。

        运行本身一直是 paused + 剩余 item 还是 pending，所以不需要重建，
        只要把熔断标记清掉，用户点「继续」就能接着跑。
        """
        was_lost = auth_state.clear(account_id)
        if was_lost:
            events.log("success", f"{label} 登录态已恢复，中断的运行可以继续",
                       category="account", account_id=account_id)
        # 令牌寿命顺便记一笔：24 小时是平台固定的，写出来方便对照。
        lh = tok.get("lifetime_hours")
        if lh:
            events.log("info", f"{label} 新令牌有效期 {lh} 小时，"
                               f"到期 {tok.get('expires_at')}",
                       category="account", account_id=account_id)

    @staticmethod
    def resumable_runs(account_id: str) -> list[dict[str, Any]]:
        """因登录过期被打断、且仍可继续的运行。"""
        rows = db.query(
            "SELECT id, course_id, course_name, state, message, started_at"
            " FROM runs WHERE account_id=? AND state='paused'"
            " AND message LIKE '%登录%' ORDER BY started_at DESC LIMIT 5",
            (account_id,))
        return db.rows_to_dict(rows)

    @staticmethod
    def sweep_tokens() -> list[dict[str, Any]]:
        """启动自检：把每个账号的令牌有效期重新解出来写库，并给出汇总。

        纯本地操作（解密 BLOB + 解 JWT），不发任何网络请求，几毫秒就能跑完。
        目的：程序一启动就知道「谁能用、谁要重新扫码」，而不是等用户点下去才报错。
        """
        out: list[dict[str, Any]] = []
        for r in db.query("SELECT id,label,credential,login_method,last_login_at,"
                          "credential_updated_at FROM accounts"):
            d = dict(r)
            row: dict[str, Any] = {"id": d["id"], "label": d["label"]}
            try:
                cred = security.unprotect_json(d["credential"]) if d["credential"] else None
            except Exception as e:
                row["error"] = f"凭据解密失败：{e}"
                out.append(row)
                continue
            if not cred:
                row["error"] = "没有凭据"
                out.append(row)
                continue
            info = AccountService.persist_token(d["id"], cred)
            row.update(token=info)
            # 老库里的账号都是早期扫码登录留下的，login_method 是空串。
            # 补一个 'qr'，否则界面上会显示"未知登录方式"。
            if not (d.get("login_method") if "login_method" in d else ""):
                db.execute("UPDATE accounts SET login_method='qr' WHERE id=?"
                           " AND (login_method IS NULL OR login_method='')", (d["id"],))
            # 老账号没有 last_login_at，用凭据更新时间补上，界面上不至于显示"—"
            if not d.get("last_login_at") and d.get("credential_updated_at"):
                db.execute("UPDATE accounts SET last_login_at=? WHERE id=?"
                           " AND last_login_at IS NULL",
                           (d["credential_updated_at"], d["id"]))
            if info.get("state") == token_info.STATE_EXPIRED:
                db.execute("UPDATE accounts SET status='expired' WHERE id=? AND status!='expired'",
                           (d["id"],))
                auth_state.mark_lost(token_info.describe(info), code=401,
                                     account_id=d["id"])
            out.append(row)
        return out

    @staticmethod
    def list() -> list[dict[str, Any]]:
        rows = db.query(
            "SELECT a.id,a.platform_id,a.label,a.external_uid,a.status,a.is_active,"
            "a.last_verified_at,a.last_error,a.created_at,p.name AS platform_name,"
            "p.code AS platform_code,p.enabled AS platform_enabled,"
            "a.token_source,a.token_issued_at,a.token_expires_at,a.token_checked_at,"
            "a.login_method,a.auto_login,a.pwd_updated_at,a.last_login_at,"
            "a.auto_login_at,a.auto_login_ok,a.auto_login_msg,"
            "(a.pwd_blob IS NOT NULL) AS has_password,"
            "(SELECT COUNT(*) FROM courses c WHERE c.account_id=a.id) AS course_count "
            "FROM accounts a JOIN platforms p ON p.id=a.platform_id "
            "ORDER BY a.is_active DESC, a.created_at ASC")
        out = []
        for r in rows:
            d = dict(r)
            d["has_credential"] = True
            # 绝不返回 cookie / 密文。令牌状态只给「还剩多久」，不给原文。
            # exp 是绝对时间，每次重算即可，所以这里永远是最新的，
            # 不依赖上次校验是什么时候跑的。
            st = token_info.state_from_expires_at(d.get("token_expires_at"))
            d["token"] = {
                "source": d.pop("token_source", "") or "jt-cas",
                "issued_at": d.pop("token_issued_at", None),
                "expires_at": d.pop("token_expires_at", None),
                "checked_at": d.pop("token_checked_at", None),
                **st,
            }
            lost = auth_state.state(d["id"])
            d["auth_lost"] = bool(lost)
            d["auth_lost_reason"] = (lost or {}).get("reason")
            # 登录方式与自动登录：只暴露「有没有密码」「开没开」，绝不返回密码或密文
            d["login_method"] = d.get("login_method") or ""
            d["login_method_text"] = LOGIN_METHOD_TEXT.get(d["login_method"], "未知")
            d["has_password"] = bool(d.pop("has_password", 0))
            d["auto_login"] = bool(d.pop("auto_login", 0))
            d["pwd_updated_at"] = d.get("pwd_updated_at")
            d["last_login_at"] = d.get("last_login_at")
            d["auto_login_at"] = d.get("auto_login_at")
            ok = d.pop("auto_login_ok", None)
            d["auto_login_ok"] = None if ok is None else bool(ok)
            d["auto_login_msg"] = d.get("auto_login_msg")
            out.append(d)
        return out

    @staticmethod
    def active() -> dict[str, Any] | None:
        rows = AccountService.list()
        for r in rows:
            if r["is_active"]:
                return r
        return rows[0] if rows else None

    @staticmethod
    def activate(account_id: str) -> dict[str, Any]:
        row = AccountService._row(account_id)
        with db.tx() as conn:
            conn.execute("UPDATE accounts SET is_active=0, updated_at=? WHERE is_active=1", (now(),))
            conn.execute("UPDATE accounts SET is_active=1, updated_at=? WHERE id=?", (now(), account_id))
        events.log("info", f"切换当前账号：{row['label']}", category="account",
                   account_id=account_id)
        events.emit("accounts_changed")
        return {"id": account_id, "label": row["label"]}

    @staticmethod
    def delete(account_id: str) -> None:
        row = AccountService._row(account_id)
        was_active = bool(row["is_active"])
        db.execute("DELETE FROM accounts WHERE id=?", (account_id,))
        if was_active:
            nxt = db.query_one("SELECT id FROM accounts ORDER BY created_at LIMIT 1")
            if nxt:
                db.execute("UPDATE accounts SET is_active=1 WHERE id=?", (nxt["id"],))
        events.log("warn", f"已删除账号：{row['label']}", category="account")
        events.emit("accounts_changed")

    @staticmethod
    def verify(account_id: str) -> dict[str, Any]:
        row = AccountService._row(account_id)
        code = AccountService.platform_code(account_id)
        adapter = get_adapter(code)
        try:
            cred = AccountService.credential(account_id)
            ok, msg = adapter.refresh_session(cred)
        except PlatformError as e:
            ok, msg = False, str(e)
        except Exception as e:  # 网络异常也要落到账号状态上
            ok, msg = False, f"{type(e).__name__}: {e}"
        ts = now()
        db.execute("UPDATE accounts SET status=?, last_verified_at=?, last_error=?, updated_at=?"
                   " WHERE id=?",
                   ("active" if ok else "expired", ts, None if ok else msg[:500], ts, account_id))
        # 校验顺带刷新令牌元数据：这样列表页的「还剩几小时」不用再解密。
        tok: dict[str, Any] = {}
        try:
            cred = AccountService.credential(account_id)
            tok = AccountService.persist_token(account_id, cred)
            if not ok:
                auth_state.mark_lost(msg, code=401, account_id=account_id)
        except Exception:
            pass
        events.log("info" if ok else "warn",
                   f"{row['label']} 登录态校验：{'有效' if ok else '失效'} · {msg}",
                   category="account", account_id=account_id)
        events.emit("accounts_changed")
        return {"id": account_id, "ok": ok, "message": msg,
                "checked_at": ts, "token": tok}

    # ---------------------------------------------------------- 账号密码登录
    @staticmethod
    def _platform_id(platform_code: str) -> str | None:
        row = db.query_one("SELECT id FROM platforms WHERE code=?", (platform_code,))
        return row["id"] if row else None

    @staticmethod
    def begin_captcha(platform_code: str) -> dict[str, Any]:
        """取一张登录验证码（仅 supports_captcha 平台）。

        返回 {"challenge_id", "png": bytes, "expires_in"}；PNG 由调用方转 base64。
        """
        adapter = get_adapter(platform_code)
        if not getattr(adapter, "supports_captcha", False):
            raise PlatformError(f"{adapter.name} 的登录不需要验证码", kind="unsupported")
        return adapter.begin_captcha()

    @staticmethod
    def login_with_password(platform_code: str, account: str, password: str, *,
                            save_password: bool = False,
                            school_id: int | str | None = None,
                            captcha: dict[str, Any] | None = None) -> dict[str, Any]:
        """账号密码登录（可作为首次登录，不依赖扫码）。

        school_id 非空 → 走「学号 + 学校」通道（在校生主用）；
        否则走「手机号 + 密码」通道。两条路的产物完全同构。

        与扫码登录走**同一个** upsert_from_login，所以：
          - 同一 UID 只会更新，不会产生重复账号；
          - token 元数据由同一段代码写入，不存在第二套 Token 管理。
        """
        pid = AccountService._platform_id(platform_code)
        if not pid:
            raise PlatformError(f"平台未接入：{platform_code}", kind="unsupported")
        adapter = get_adapter(platform_code)
        if not getattr(adapter, "supports_password", False):
            raise PlatformError(f"{adapter.name} 不支持账号密码登录", kind="unsupported")

        try:
            credential, identity = adapter.login_with_password(
                account, password, school_id=school_id, captcha=captcha)
        except PlatformError as e:
            # 每一次密码登录都要留痕：否则用户报"账号密码错误"时无据可查。
            # 账号做脱敏，密码永不进日志。
            events.log("warn",
                       f"密码登录失败：{security.mask_secret(account)} → "
                       f"{e.kind}（平台返回 {getattr(e, 'code', None)}）{e}",
                       category="auth")
            raise
        result = AccountService.upsert_from_login(
            platform_id=pid, credential=credential, identity=identity,
            platform_code=platform_code, login_method="password")

        if save_password:
            PasswordVault.save(result["id"], account.strip(), password,
                               school_id=school_id)
            # 有验证码的平台无法无人值守重登，禁止顺带打开自动登录，
            # 否则用户第二天会看到一条注定失败的自动登录记录。
            can_auto = bool(getattr(adapter, "supports_auto_login", True))
            db.execute("UPDATE accounts SET auto_login=?, updated_at=? WHERE id=?",
                       (1 if can_auto else 0, now(), result["id"]))
            if can_auto:
                events.log("info", f"已保存密码并启用自动登录：{result['label']}",
                           category="account", account_id=result["id"])
            else:
                events.log("info",
                           f"已保存密码，但该平台登录需要验证码，未启用自动登录："
                           f"{result['label']}",
                           category="account", account_id=result["id"])
        return {**result,
                "has_password": PasswordVault.has(result["id"]),
                "auto_login": bool(save_password) or AccountService._auto_login_on(result["id"]),
                "created": bool(result.get("created"))}

    @staticmethod
    def login_with_token(platform_code: str, access_token: str) -> dict[str, Any]:
        """Token 登录（无扫码/无密码直登的平台）。

        与密码登录走同一个 upsert_from_login：同一 UID 只更新、不重复建号。
        token 不会静默续期，所以自动登录一律关掉，过期了重新粘贴一条。
        token 只进 DPAPI 加密的凭据库，永不进日志。
        """
        pid = AccountService._platform_id(platform_code)
        if not pid:
            raise PlatformError(f"平台未接入：{platform_code}", kind="unsupported")
        adapter = get_adapter(platform_code)
        login_fn = getattr(adapter, "login_with_token", None)
        if not callable(login_fn):
            raise PlatformError(f"{adapter.name} 不支持 Token 登录",
                                kind="unsupported")
        try:
            credential, identity = login_fn(access_token)
        except PlatformError as e:
            events.log("warn",
                       f"Token 登录失败：{e.kind}（平台返回 "
                       f"{getattr(e, 'code', None)}）{e}",
                       category="auth")
            raise
        result = AccountService.upsert_from_login(
            platform_id=pid, credential=credential, identity=identity,
            platform_code=platform_code, login_method="token")
        db.execute("UPDATE accounts SET auto_login=0, updated_at=? WHERE id=?",
                   (now(), result["id"]))
        return {**result,
                "has_password": False,
                "auto_login": False,
                "created": bool(result.get("created"))}

    @staticmethod
    def _auto_login_on(account_id: str) -> bool:
        row = db.query_one("SELECT auto_login FROM accounts WHERE id=?", (account_id,))
        return bool(row["auto_login"]) if row else False

    @staticmethod
    def set_password(account_id: str, account: str, password: str, *,
                     enable_auto: bool | None = None,
                     school_id: int | str | None = None) -> dict[str, Any]:
        """修改已保存的密码（不触发登录）。enable_auto=None 表示保持原开关。"""
        row = AccountService._row(account_id)
        PasswordVault.save(account_id, account.strip(), password,
                           school_id=school_id)
        if enable_auto is None:
            on = bool(row["auto_login"]) if "auto_login" in row.keys() else False
        else:
            on = bool(enable_auto)
        db.execute("UPDATE accounts SET auto_login=?, updated_at=? WHERE id=?",
                   (1 if on else 0, now(), account_id))
        events.log("info", f"已更新保存的密码：{row['label']}"
                           f"（自动登录{'开' if on else '关'}）",
                   category="account", account_id=account_id)
        return {"id": account_id, "has_password": True, "auto_login": on}

    @staticmethod
    def clear_password(account_id: str) -> dict[str, Any]:
        row = AccountService._row(account_id)
        PasswordVault.clear(account_id)
        events.log("info", f"已删除保存的密码并关闭自动登录：{row['label']}",
                   category="account", account_id=account_id)
        return {"id": account_id, "has_password": False, "auto_login": False}

    @staticmethod
    def set_auto_login(account_id: str, enabled: bool) -> dict[str, Any]:
        row = AccountService._row(account_id)
        if enabled and not PasswordVault.has(account_id):
            raise PlatformError("还没有保存密码，无法启用自动登录", kind="state")
        if enabled:
            adapter = get_adapter(AccountService.platform_code(account_id))
            if not getattr(adapter, "supports_auto_login", True):
                raise PlatformError(
                    f"{adapter.name} 登录需要图形验证码，无法自动登录；"
                    "请每次手动登录", kind="unsupported")
        db.execute("UPDATE accounts SET auto_login=?, updated_at=? WHERE id=?",
                   (1 if enabled else 0, now(), account_id))
        events.log("info", f"{'启用' if enabled else '关闭'}自动登录：{row['label']}",
                   category="account", account_id=account_id)
        return {"id": account_id, "auto_login": bool(enabled),
                "has_password": PasswordVault.has(account_id)}

    @staticmethod
    def relogin_with_password(account_id: str, *, trigger: str = "auto") -> dict[str, Any]:
        """用已保存的密码重登一次。**只尝试一次，不做任何重试。**

        无论成功失败都会落一条结果（auto_login_at / ok / msg），
        账号页面上能直接看到「最近一次自动登录结果」。
        """
        row = AccountService._row(account_id)
        label = row["label"]
        ts = now()
        pwd = PasswordVault.load(account_id)
        if not pwd:
            msg = "没有保存密码，无法自动登录"
            db.execute("UPDATE accounts SET auto_login_at=?, auto_login_ok=0,"
                       " auto_login_msg=? WHERE id=?", (ts, msg, account_id))
            return {"ok": False, "kind": "no_password", "message": msg,
                    "trigger": trigger, "at": ts}

        code = AccountService.platform_code(account_id)
        adapter = get_adapter(code)
        if not getattr(adapter, "supports_auto_login", True):
            msg = f"{adapter.name} 登录需要图形验证码，无法自动重登，请手动登录"
            db.execute("UPDATE accounts SET auto_login_at=?, auto_login_ok=0,"
                       " auto_login_msg=? WHERE id=?", (ts, msg, account_id))
            return {"ok": False, "kind": "captcha_required", "message": msg,
                    "trigger": trigger, "at": ts}
        try:
            credential, identity = adapter.login_with_password(
                str(pwd.get("account") or ""), str(pwd.get("password") or ""),
                school_id=pwd.get("school_id"))
        except PlatformError as e:
            msg = str(e)
            db.execute("UPDATE accounts SET auto_login_at=?, auto_login_ok=0,"
                       " auto_login_msg=?, updated_at=? WHERE id=?",
                       (ts, msg[:500], ts, account_id))
            events.log("error", f"{label} 自动登录失败（{e.kind}）：{msg}",
                       category="auth", account_id=account_id)
            return {"ok": False, "kind": e.kind, "code": e.code,
                    "message": msg, "trigger": trigger, "at": ts,
                    "hard_fail": e.kind in PWD_HARD_FAIL}
        except Exception as e:
            msg = f"{type(e).__name__}: {e}"
            db.execute("UPDATE accounts SET auto_login_at=?, auto_login_ok=0,"
                       " auto_login_msg=?, updated_at=? WHERE id=?",
                       (ts, msg[:500], ts, account_id))
            events.log("error", f"{label} 自动登录异常：{msg}", category="auth",
                       account_id=account_id)
            return {"ok": False, "kind": "exception", "message": msg,
                    "trigger": trigger, "at": ts, "hard_fail": True}

        # 防串号：密码登录必须落到同一个 UID，否则就是把别人的号覆盖进来
        uid = str(identity.get("userId") or identity.get("uuid") or "")
        if row["external_uid"] and uid and uid != str(row["external_uid"]):
            msg = f"登录到的账号 UID={uid} 与本地记录 {row['external_uid']} 不一致，已拒绝写入"
            db.execute("UPDATE accounts SET auto_login_at=?, auto_login_ok=0,"
                       " auto_login_msg=? WHERE id=?", (ts, msg[:500], account_id))
            events.log("error", f"{label} 自动登录被拒：{msg}", category="auth",
                       account_id=account_id)
            return {"ok": False, "kind": "uid_mismatch", "message": msg,
                    "trigger": trigger, "at": ts, "hard_fail": True}

        blob = security.protect_json(credential)
        tok = AccountService._token_snapshot(credential)
        db.execute(
            "UPDATE accounts SET credential=?, credential_updated_at=?, status='active',"
            " last_verified_at=?, last_error=NULL, updated_at=?,"
            " token_source=?, token_issued_at=?, token_expires_at=?, token_checked_at=?,"
            " token_state=?, login_method='password', last_login_at=?,"
            " auto_login_at=?, auto_login_ok=1, auto_login_msg=? WHERE id=?",
            (blob, ts, ts, ts,
             tok.get("source") or "", tok.get("issued_at"), tok.get("expires_at"),
             ts, tok.get("state") or "", ts, ts, "登录成功", account_id))
        auth_state.clear(account_id)
        events.log("success", f"{label} 自动登录成功，新令牌到期 {tok.get('expires_at')}",
                   category="auth", account_id=account_id)

        # 验证新凭据确实可用，再谈恢复任务
        verified, vmsg = True, "未校验"
        try:
            verified, vmsg = adapter.refresh_session(credential)
        except Exception as e:
            verified, vmsg = False, f"{type(e).__name__}: {e}"

        resumed: list[str] = []
        if verified:
            resumed = AccountService._resume_after_login(account_id, label)
        return {"ok": True, "kind": "ok", "message": "登录成功",
                "trigger": trigger, "at": ts, "token": tok,
                "verified": verified, "verify_message": vmsg,
                "resumed_runs": resumed}

    @staticmethod
    def _resume_after_login(account_id: str, label: str, limit: int = 3) -> list[str]:
        """自动恢复被登录过期打断的运行。放在函数里 import 以避免循环依赖。"""
        from .runner.service import RunService
        done: list[str] = []
        try:
            runs = AccountService.resumable_runs(account_id)[:limit]
        except Exception:
            return done
        for r in runs:
            try:
                RunService.resume(r["id"], account_id, confirm=True)
                done.append(r["id"])
            except Exception as e:
                events.log("warn", f"{label} 恢复运行 {r['id']} 失败：{e}",
                           category="runner", account_id=account_id)
        if done:
            events.log("success", f"{label} 已恢复 {len(done)} 条被登录过期打断的运行",
                       category="runner", account_id=account_id)
        return done

    @staticmethod
    def account_by_uid(platform_code: str, uid: str) -> dict[str, Any] | None:
        pid = AccountService._platform_id(platform_code)
        row = db.query_one("SELECT * FROM accounts WHERE platform_id=? AND external_uid=?",
                           (pid, uid))
        return dict(row) if row else None


# ==================================================================== 课程
class CourseService:
    @staticmethod
    def sync(account_id: str) -> list[dict[str, Any]]:
        code = AccountService.platform_code(account_id)
        adapter = get_adapter(code)
        cred = AccountService.credential(account_id)
        run_id = db.execute(
            "INSERT INTO sync_runs(account_id,kind,ok,message,started_at) VALUES(?,?,0,?,?)",
            (account_id, "courses", "进行中", now()))
        try:
            courses = adapter.get_courses(cred)
        except Exception as e:
            db.execute("UPDATE sync_runs SET ok=0,message=?,finished_at=? WHERE id=?",
                       (str(e)[:500], now(), run_id))
            events.log("error", f"课程同步失败：{e}", category="sync", account_id=account_id)
            raise
        ts = now()
        for c in courses:
            db.execute(
                "INSERT INTO courses(account_id,platform_id,course_id,class_id,name,term,teacher,"
                "extra_json,synced_at) VALUES(?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(account_id,course_id,class_id) DO UPDATE SET "
                "platform_id=excluded.platform_id,"
                "name=excluded.name,term=excluded.term,teacher=excluded.teacher,"
                "extra_json=excluded.extra_json,synced_at=excluded.synced_at",
                (account_id, code, c["course_id"], c.get("class_id") or "",
                 c.get("name") or "", c.get("term") or "", c.get("teacher") or "",
                 json.dumps(c.get("extra") or {}, ensure_ascii=False), ts))
        db.execute("UPDATE sync_runs SET ok=1,message=?,finished_at=? WHERE id=?",
                   (f"同步 {len(courses)} 门课程", now(), run_id))
        events.log("success", f"课程同步完成：{len(courses)} 门", category="sync",
                   account_id=account_id)
        return CourseService.list(account_id)

    @staticmethod
    def list(account_id: str | None = None) -> list[dict[str, Any]]:
        if account_id:
            rows = db.query("SELECT * FROM courses WHERE account_id=? ORDER BY term DESC, name",
                            (account_id,))
        else:
            rows = db.query("SELECT * FROM courses ORDER BY synced_at DESC")
        return db.rows_to_dict(rows)

    @staticmethod
    def get(account_id: str, course_id: str) -> dict[str, Any]:
        row = db.query_one("SELECT * FROM courses WHERE account_id=? AND course_id=?",
                           (account_id, course_id))
        if row is None:
            raise PlatformError("课程不存在，请先同步课程列表", kind="not_found")
        return dict(row)


# ==================================================================== 成绩
# 成绩模块的中文名一律以 key 为准，不信任快照里存下来的 label。
# 原因（2026-11-15 踩坑）：label 是在「采集那一刻」写进 score_snapshots.items_json 的，
# 之后修正了映射也只对新快照生效，页面读旧快照就会一直显示错文案——
# 旧值：testScore 叫「测验任务」、examScore 叫「期末考试」。
# 正确口径：testScore = 作业测试(taskType=1)；examScore = 考试(taskType=2)，
# 平台根本没有独立的期末考试模块。详见 测验任务-逆向取证报告.md 第 10~11 章。
SCORE_LABELS: dict[str, str] = {
    "studyScheduleScore": "学习进度",
    "masteryScore": "知识点掌握度",
    "testScore": "作业测试",
    "examScore": "考试",
    "offlineExamScore": "线下成绩",
    # 权重为 0 的模块不进 items，这里保留映射只为兜底展示
    "attendanceScore": "考勤",
    "topicDiscussionScore": "讨论",
    "groupTestScore": "小组测试",
    "classroomActivitiesScore": "课堂活动",
    "projectScore": "项目",
    "experimentScore": "实验",
    "customScore": "自定义",
    "exploreScore": "探究",
    "resourceScore": "资源学习",
    "agentTestTaskScore": "智能测试",
}


def normalize_score_items(items: list[Any]) -> list[Any]:
    """把成绩项里的 label 按 key 重写为当前正确中文名。

    只改 label，不动 weight / score / rate / rank 等任何数值。
    key 带下标（offlineExamScore[0]）时保留「线下成绩1」这种编号形式。
    """
    out: list[Any] = []
    for it in items:
        if not isinstance(it, dict):
            out.append(it)
            continue
        key = str(it.get("key") or "")
        base = key.split("[", 1)[0]
        canon = SCORE_LABELS.get(base)
        if canon:
            suffix = ""
            if "[" in key:
                idx = key.split("[", 1)[1].rstrip("]")
                if idx.isdigit():
                    suffix = str(int(idx) + 1)
            it = dict(it)
            it["label"] = canon + suffix
        out.append(it)
    return out


class ScoreService:
    @staticmethod
    def sync(account_id: str, course_id: str) -> dict[str, Any]:
        code = AccountService.platform_code(account_id)
        adapter = get_adapter(code)
        cred = AccountService.credential(account_id)
        course = CourseService.get(account_id, course_id)
        run_id = db.execute(
            "INSERT INTO sync_runs(account_id,course_id,kind,ok,message,started_at)"
            " VALUES(?,?,?,0,'进行中',?)", (account_id, course_id, "scores", now()))
        try:
            data = adapter.get_course_scores(cred, course)
        except Exception as e:
            db.execute("UPDATE sync_runs SET ok=0,message=?,finished_at=? WHERE id=?",
                       (str(e)[:500], now(), run_id))
            events.log("error", f"成绩同步失败：{e}", category="sync", account_id=account_id)
            raise
        ts = now()
        db.execute(
            "INSERT INTO score_snapshots(account_id,course_id,class_id,captured_at,total_score,"
            "class_rank,class_size,items_json,weights_json,raw_json,source)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (account_id, course_id, course.get("class_id") or "", ts,
             data.get("total_score"), data.get("class_rank"), data.get("class_size"),
             json.dumps(data.get("items") or [], ensure_ascii=False),
             json.dumps(data.get("weights") or {}, ensure_ascii=False),
             json.dumps(data.get("raw") or {}, ensure_ascii=False),
             data.get("source") or ""))
        db.execute("UPDATE sync_runs SET ok=1,message=?,finished_at=? WHERE id=?",
                   (f"总分 {data.get('total_score')}", now(), run_id))
        events.log("success", f"成绩同步完成：总分 {data.get('total_score')}",
                   category="sync", account_id=account_id)
        return ScoreService.latest(account_id, course_id) or data

    @staticmethod
    def latest(account_id: str, course_id: str) -> dict[str, Any] | None:
        row = db.query_one(
            "SELECT * FROM score_snapshots WHERE account_id=? AND course_id=?"
            " ORDER BY captured_at DESC, id DESC LIMIT 1", (account_id, course_id))
        if row is None:
            return None
        d = dict(row)
        d["items"] = normalize_score_items(json.loads(d.pop("items_json") or "[]"))
        d["weights"] = json.loads(d.pop("weights_json") or "{}")
        d.pop("raw_json", None)
        return d

    @staticmethod
    def history(account_id: str, course_id: str, limit: int = 30) -> list[dict[str, Any]]:
        rows = db.query(
            "SELECT captured_at,total_score,class_rank FROM score_snapshots"
            " WHERE account_id=? AND course_id=? ORDER BY captured_at DESC LIMIT ?",
            (account_id, course_id, limit))
        return db.rows_to_dict(rows)


# ==================================================================== 任务
class TaskService:
    @staticmethod
    def sync(account_id: str, course_id: str) -> list[dict[str, Any]]:
        code = AccountService.platform_code(account_id)
        adapter = get_adapter(code)
        cred = AccountService.credential(account_id)
        course = CourseService.get(account_id, course_id)
        tasks = adapter.get_tasks(cred, course)
        ts = now()
        for t in tasks:
            db.execute(
                "INSERT INTO tasks(account_id,course_id,task_id,name,kind,status,due_at,"
                "score,full_score,extra_json,synced_at) VALUES(?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(account_id,course_id,task_id) DO UPDATE SET name=excluded.name,"
                "kind=excluded.kind,status=excluded.status,due_at=excluded.due_at,"
                "score=excluded.score,full_score=excluded.full_score,"
                "extra_json=excluded.extra_json,synced_at=excluded.synced_at",
                (account_id, course_id, t["task_id"], t.get("name") or "",
                 t.get("kind") or "", t.get("status") or "", t.get("due_at") or "",
                 t.get("score"), t.get("full_score"),
                 json.dumps(t.get("extra") or {}, ensure_ascii=False), ts))
        events.log("success", f"任务同步完成：{len(tasks)} 项", category="sync",
                   account_id=account_id)
        return TaskService.list(account_id, course_id)

    @staticmethod
    def list(account_id: str | None = None, course_id: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM tasks WHERE 1=1"
        params: list[Any] = []
        if account_id:
            sql += " AND account_id=?"
            params.append(account_id)
        if course_id:
            sql += " AND course_id=?"
            params.append(course_id)
        sql += " ORDER BY synced_at DESC, name"
        return db.rows_to_dict(db.query(sql, params))


# ==================================================================== 进度
class ProgressService:
    @staticmethod
    def sync(account_id: str, course_id: str) -> dict[str, Any]:
        code = AccountService.platform_code(account_id)
        adapter = get_adapter(code)
        cred = AccountService.credential(account_id)
        course = CourseService.get(account_id, course_id)
        data = adapter.get_learning_progress(cred, course)
        db.execute(
            "INSERT INTO progress(account_id,course_id,percent,detail_json,synced_at)"
            " VALUES(?,?,?,?,?) ON CONFLICT(account_id,course_id) DO UPDATE SET"
            " percent=excluded.percent,detail_json=excluded.detail_json,"
            " synced_at=excluded.synced_at",
            (account_id, course_id, data.get("percent"),
             json.dumps(data.get("detail") or {}, ensure_ascii=False), now()))
        events.log("info", f"进度同步：{data.get('percent')}%", category="sync",
                   account_id=account_id)
        return ProgressService.get(account_id, course_id)

    @staticmethod
    def get(account_id: str, course_id: str) -> dict[str, Any]:
        row = db.query_one("SELECT * FROM progress WHERE account_id=? AND course_id=?",
                           (account_id, course_id))
        if row is None:
            return {"percent": None, "synced_at": None}
        d = dict(row)
        d["detail"] = json.loads(d.pop("detail_json") or "{}")
        return d
