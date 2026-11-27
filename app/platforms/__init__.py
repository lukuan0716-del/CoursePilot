# -*- coding: utf-8 -*-
"""适配器注册表。本开源版只带智慧树 / 知到适配器。"""
from __future__ import annotations

from .base import PlatformAdapter
from .zhihuishu import ZhihuishuAdapter

_INSTANCES: dict[str, PlatformAdapter] = {
    a.code: a for a in (ZhihuishuAdapter(),)
}


def get_adapter(code: str) -> PlatformAdapter:
    try:
        return _INSTANCES[code]
    except KeyError:
        raise KeyError(f"平台未接入：{code}") from None


def has_adapter(code: str) -> bool:
    return code in _INSTANCES


def list_codes() -> list[str]:
    return list(_INSTANCES)
