# -*- coding: utf-8 -*-
"""登录令牌（jt-cas）解析与生命周期判定。

实测结论（前端 bundle 取证）：

1. `jt-cas` 是一个 **ES256 签名的标准 JWT**（3 段，header 里带 kid），
   payload 可直接 base64 解出来：
     {"iss":"com.zhihuishu","aud":"CAS","sub":"示例用户",
      "iat":1700000000,"exp":1700086400,"jti":"...","uid":123456789}
2. `exp - iat` 恒等于 **86400 秒 = 24 小时**。
   二维码登录每次换到的都是新令牌（jti 不同、iat 就是扫码成功那一刻）。
3. 平台**没有任何 refresh 接口**：在学生端 bundle（主包 11.6MB + 3.2MB examloop
   + 各懒加载分块）里搜 `refreshToken` / `token/refresh` / `renewToken` /
   `refresh_token` 全部零命中；前端只会 read cookie 当 Authorization 用，
   或者在安全退出时 `remove` 掉 CASTGC / CASLOGC / jt-cas。
4. 唯一可能免扫码续期的路径是 CAS 的 TGT（`CASTGC`）：带着它还去请求
   passport 登录页，若 TGT 存活会 302 回 service 并重新下发一套 Cookie。
   实测 TGT 已失效——CAS 直接返回登录页并把 TGT cookie 清空。
   所以在本平台，「令牌过期」等价于「必须重新扫码」，没有静默续期可走。

因此本模块的职责是**提前、准确地知道它什么时候过期**，
而不是假装能续期。只做本地解析：不发请求、不验签。
exp 只是令牌自述的过期时间，服务端是否提前拒绝要靠实际请求验证，
所以状态里保留 `unknown` 这一档，不硬猜。
"""
from __future__ import annotations

import base64
import json
import os
import time
from datetime import datetime
from typing import Any

# 令牌来源：目前只有 jt-cas 带 exp。CASTGC 是 CAS 服务端的 TGT 字符串，
# 不含任何时间信息，无法本地判断，只能靠请求结果。
TOKEN_COOKIE = "jt-cas"
TGT_COOKIE = "CASTGC"
IDENTITY_COOKIE = "CASLOGC"

# 提前预警阈值：剩余不足这么多小时就提示「即将过期」。
# 默认 2 小时——够用户安排一次扫码，又不至于一登录就一直报警。
WARN_HOURS = float(os.environ.get("CP_TOKEN_WARN_HOURS") or 2.0)

STATE_VALID = "valid"
STATE_EXPIRING = "expiring"
STATE_EXPIRED = "expired"
STATE_UNKNOWN = "unknown"

STATE_TEXT = {
    STATE_VALID: "有效",
    STATE_EXPIRING: "即将过期",
    STATE_EXPIRED: "已过期",
    STATE_UNKNOWN: "无法判定",
}


# ---------------------------------------------------------------- base64
def _b64d(seg: str) -> bytes:
    seg = seg.strip()
    seg += "=" * (-len(seg) % 4)
    return base64.urlsafe_b64decode(seg)


def parse(token: str) -> dict[str, Any]:
    """解 JWT 三段，返回 {jwt, header, payload, error}。不验签。"""
    if not token:
        return {"jwt": False, "error": "令牌为空"}
    parts = token.split(".")
    if len(parts) != 3:
        return {"jwt": False, "error": f"不是三段式 JWT（实际 {len(parts)} 段）"}
    try:
        head = json.loads(_b64d(parts[0]))
        body = json.loads(_b64d(parts[1]))
    except Exception as e:
        return {"jwt": False, "error": f"解码失败：{type(e).__name__} {e}"}
    if not isinstance(body, dict):
        return {"jwt": False, "error": "payload 不是 JSON 对象"}
    return {"jwt": True, "header": head, "payload": body}


# ---------------------------------------------------------------- 取值
def _jar(credential: dict[str, Any] | None) -> dict[str, str]:
    """把凭据里的 cookies 统一成 {name: value}。兼容 list 与 dict 两种存法。"""
    jar = (credential or {}).get("cookies") or []
    if isinstance(jar, dict):
        return {str(k): str(v) for k, v in jar.items()}
    out: dict[str, str] = {}
    for c in jar:
        if isinstance(c, dict) and c.get("name"):
            out[str(c["name"])] = str(c.get("value") or "")
    return out


def token_of(credential: dict[str, Any] | None) -> str:
    return _jar(credential).get(TOKEN_COOKIE) or ""


def _iso(ts: Any) -> str | None:
    if not isinstance(ts, (int, float)):
        return None
    try:
        return datetime.fromtimestamp(float(ts)).isoformat(timespec="seconds")
    except (OverflowError, OSError, ValueError):
        return None


def state_of(remaining_seconds: float | None, warn_hours: float | None = None) -> str:
    """剩余秒数 → 状态。None 表示无法判定，绝不猜成有效。"""
    if remaining_seconds is None:
        return STATE_UNKNOWN
    if remaining_seconds <= 0:
        return STATE_EXPIRED
    if remaining_seconds <= (warn_hours if warn_hours is not None else WARN_HOURS) * 3600:
        return STATE_EXPIRING
    return STATE_VALID


def parse_iso(text: str | None) -> float | None:
    """把库里存的 ISO 时间串转回 epoch 秒。失败返回 None（不抛）。"""
    if not text:
        return None
    try:
        return datetime.fromisoformat(str(text)).timestamp()
    except (TypeError, ValueError):
        return None


def state_from_expires_at(expires_at: str | None, *, now: float | None = None,
                          warn_hours: float | None = None) -> dict[str, Any]:
    """只凭库里存的 token_expires_at 推断状态。

    列表页要显示「还剩几小时」，如果每次都去解密 BLOB 读 JWT，既慢又多余。
    exp 是绝对时间，存下来之后每次重算即可，永远是最新的。
    """
    now = time.time() if now is None else now
    ts = parse_iso(expires_at)
    if ts is None:
        return {"state": STATE_UNKNOWN, "state_text": STATE_TEXT[STATE_UNKNOWN],
                "remaining_hours": None, "remaining_seconds": None,
                "expires_at": expires_at or None}
    remaining = ts - now
    st = state_of(remaining, warn_hours)
    return {
        "state": st,
        "state_text": STATE_TEXT[st],
        "expires_at": expires_at,
        "remaining_seconds": round(remaining),
        "remaining_hours": round(remaining / 3600, 2),
    }


def inspect(credential: dict[str, Any] | None,
            *, now: float | None = None,
            warn_hours: float | None = None) -> dict[str, Any]:
    """凭据 → 令牌生命周期快照。纯本地，零网络。

    返回字段（可直接落库 / 给前端）：
      present / jwt / source / state / state_text / reason
      uid / sub / jti / alg / kid
      issued_at / expires_at / lifetime_hours / remaining_hours / remaining_seconds
    """
    now = time.time() if now is None else now
    tok = token_of(credential)
    jar = _jar(credential)
    out: dict[str, Any] = {
        "source": TOKEN_COOKIE,
        "present": bool(tok),
        "jwt": False,
        "has_tgt": bool(jar.get(TGT_COOKIE)),
        "has_identity": bool(jar.get(IDENTITY_COOKIE)),
        "checked_at": _iso(now),
    }
    if not tok:
        out.update(state=STATE_UNKNOWN, state_text=STATE_TEXT[STATE_UNKNOWN],
                   reason="凭据里没有 jt-cas，无法判断有效期")
        return out

    info = parse(tok)
    if not info.get("jwt"):
        out.update(state=STATE_UNKNOWN, state_text=STATE_TEXT[STATE_UNKNOWN],
                   reason=f"jt-cas 解析失败：{info.get('error')}")
        return out

    body = info["payload"]
    head = info.get("header") or {}
    iat, exp = body.get("iat"), body.get("exp")
    lifetime = (exp - iat) if isinstance(iat, (int, float)) and isinstance(exp, (int, float)) else None
    remaining = (exp - now) if isinstance(exp, (int, float)) else None

    out.update(
        jwt=True,
        alg=head.get("alg"),
        kid=head.get("kid"),
        uid=body.get("uid"),
        sub=body.get("sub"),
        jti=body.get("jti"),
        iss=body.get("iss"),
        aud=body.get("aud"),
        issued_at=_iso(iat),
        expires_at=_iso(exp),
        lifetime_hours=round(lifetime / 3600, 2) if lifetime else None,
        remaining_seconds=round(remaining) if remaining is not None else None,
        remaining_hours=round(remaining / 3600, 2) if remaining is not None else None,
    )
    out["state"] = state_of(remaining, warn_hours)
    out["state_text"] = STATE_TEXT[out["state"]]

    if out["state"] == STATE_EXPIRED:
        out["reason"] = (f"令牌已于 {out['expires_at']} 过期"
                         f"（超期 {-out['remaining_hours']:.1f} 小时）")
    elif out["state"] == STATE_EXPIRING:
        out["reason"] = f"令牌将在 {out['remaining_hours']:.1f} 小时后过期，建议尽快重新扫码"
    elif out["state"] == STATE_VALID:
        out["reason"] = f"令牌有效，剩余 {out['remaining_hours']:.1f} 小时"
    else:
        out["reason"] = "缺少 exp 字段，无法判定有效期"
    return out


def describe(result: dict[str, Any]) -> str:
    """给日志用的一行中文摘要。"""
    state = result.get("state")
    if state == STATE_EXPIRED:
        return f"登录已过期（{result.get('expires_at')}）"
    if state == STATE_EXPIRING:
        return f"登录即将过期（剩余 {result.get('remaining_hours')} 小时）"
    if state == STATE_VALID:
        return f"登录有效（剩余 {result.get('remaining_hours')} 小时）"
    return result.get("reason") or "登录态无法判定"
