# -*- coding: utf-8 -*-
"""本地凭据保护。

Windows：优先用 DPAPI（CryptProtectData），密文只能被「当前 Windows 用户 + 当前机器」解开，
          换用户或拷走数据库都解不开。数据库被复制到别处 = 一堆废字节。
其他系统：退化到 AES-GCM + 本地密钥文件（data/.master.key，权限尽量收紧），
          仅作为开发/CI 的兜底，不用于生产。

对外只暴露 protect() / unprotect()，调用方不感知底层实现。
"""
from __future__ import annotations

import base64
import ctypes
import ctypes.wintypes as wt
import json
import os
import sys
from pathlib import Path
from typing import Any

from .config import DATA_DIR, DPAPI_ENTROPY

IS_WINDOWS = sys.platform.startswith("win")

# ---------------------------------------------------------------- DPAPI
_CRYPTPROTECT_UI_FORBIDDEN = 0x1


class _DataBlob(ctypes.Structure):
    _fields_ = [("cbData", wt.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _to_blob(data: bytes) -> _DataBlob:
    buf = ctypes.create_string_buffer(data, len(data))
    return _DataBlob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))


def _from_blob(blob: _DataBlob) -> bytes:
    try:
        return ctypes.string_at(blob.pbData, blob.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.cast(blob.pbData, ctypes.c_void_p))


def _dpapi_protect(data: bytes) -> bytes:
    blob_in = _to_blob(data)
    blob_entropy = _to_blob(DPAPI_ENTROPY)
    blob_out = _DataBlob()
    ok = ctypes.windll.crypt32.CryptProtectData(
        ctypes.byref(blob_in), None, ctypes.byref(blob_entropy),
        None, None, _CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(blob_out))
    if not ok:
        raise OSError(f"CryptProtectData failed: {ctypes.GetLastError()}")
    return _from_blob(blob_out)


def _dpapi_unprotect(data: bytes) -> bytes:
    blob_in = _to_blob(data)
    blob_entropy = _to_blob(DPAPI_ENTROPY)
    blob_out = _DataBlob()
    ok = ctypes.windll.crypt32.CryptUnprotectData(
        ctypes.byref(blob_in), None, ctypes.byref(blob_entropy),
        None, None, _CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(blob_out))
    if not ok:
        raise OSError(f"CryptUnprotectData failed: {ctypes.GetLastError()}")
    return _from_blob(blob_out)


# ---------------------------------------------------------------- AES 兜底
_KEY_FILE = DATA_DIR / ".master.key"


def _local_key() -> bytes:
    if _KEY_FILE.exists():
        return _KEY_FILE.read_bytes()
    key = os.urandom(32)
    _KEY_FILE.parent.mkdir(parents=True, exist_ok=True)
    _KEY_FILE.write_bytes(key)
    try:
        os.chmod(_KEY_FILE, 0o600)
    except OSError:
        pass
    return key


def _aes_protect(data: bytes) -> bytes:
    from Crypto.Cipher import AES
    cipher = AES.new(_local_key(), AES.MODE_GCM)
    ct, tag = cipher.encrypt_and_digest(data)
    return b"AGCM" + cipher.nonce + tag + ct


def _aes_unprotect(data: bytes) -> bytes:
    from Crypto.Cipher import AES
    if not data.startswith(b"AGCM"):
        raise ValueError("unknown ciphertext format")
    body = data[4:]
    nonce, tag, ct = body[:16], body[16:32], body[32:]
    cipher = AES.new(_local_key(), AES.MODE_GCM, nonce=nonce)
    return cipher.decrypt_and_verify(ct, tag)


# ---------------------------------------------------------------- 对外
def protect_text(text: str) -> bytes:
    raw = text.encode("utf-8")
    return _dpapi_protect(raw) if IS_WINDOWS else _aes_protect(raw)


def unprotect_text(blob: bytes) -> str:
    if not blob:
        return ""
    raw = _dpapi_unprotect(blob) if IS_WINDOWS else _aes_unprotect(blob)
    return raw.decode("utf-8")


def protect_json(obj: Any) -> bytes:
    return protect_text(json.dumps(obj, ensure_ascii=False, separators=(",", ":")))


def unprotect_json(blob: bytes) -> Any:
    text = unprotect_text(blob)
    return json.loads(text) if text else {}


def backend_name() -> str:
    return "Windows DPAPI" if IS_WINDOWS else "AES-256-GCM (本机密钥文件)"


def mask_secret(value: str, keep: int = 4) -> str:
    """对外展示用的遮蔽，绝不返回原文。"""
    if not value:
        return ""
    if len(value) <= keep * 2:
        return "*" * len(value)
    return value[:keep] + "*" * (len(value) - keep * 2) + value[-keep:]


def fingerprint(value: str) -> str:
    """稳定的短指纹，用于「同账号去重」和 UI 展示，不可逆。"""
    import hashlib
    return hashlib.sha256((value or "").encode("utf-8")).hexdigest()[:16]


__all__ = [
    "protect_text", "unprotect_text", "protect_json", "unprotect_json",
    "backend_name", "mask_secret", "fingerprint", "IS_WINDOWS",
]

# 避免 lint 误报：Path 用于类型提示
_ = Path
_ = base64
