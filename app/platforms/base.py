# -*- coding: utf-8 -*-
"""平台适配器统一接口。

每条接口都显式带 credential（该账号自己的登录态），适配器内部不得使用任何全局 Cookie。
新增平台 = 新建一个子类 + 在 registry 里注册，不需要改 API 层和前端。
"""
from __future__ import annotations

import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any


# 登录会话状态机
STATUS_QR_READY = "qr_ready"        # 二维码已生成，等待扫码
STATUS_SCANNING = "scanning"        # 已扫码，等待手机端确认
STATUS_CONFIRMED = "confirmed"      # 已确认，正在换取登录态
STATUS_OAUTH_WAITING = "oauth_waiting"  # 浏览器登录页已打开，等用户在页里完成登录（短信验证码等）
STATUS_SUCCESS = "success"          # 登录态已拿到并保存
STATUS_EXPIRED = "expired"          # 二维码过期，需要重新生成
STATUS_FAILED = "failed"            # 登录失败
STATUS_CANCELLED = "cancelled"      # 用户主动取消

TERMINAL = {STATUS_SUCCESS, STATUS_EXPIRED, STATUS_FAILED, STATUS_CANCELLED}


@dataclass
class LoginSession:
    session_id: str
    platform_id: str
    status: str = STATUS_QR_READY
    qr_png: bytes | None = None
    qr_created_at: float = field(default_factory=time.time)
    expires_at: float = 0.0
    message: str = ""
    account_id: str | None = None
    account_label: str | None = None
    # 浏览器 OAuth 登录页地址（空表示不是 OAuth 会话）；前端用它新标签页打开登录页
    auth_url: str = ""
    # 适配器私有的运行时对象（requests.Session / token 等），不序列化、不出 API
    runtime: Any = None
    hk: dict[str, Any] = field(default_factory=dict)

    @property
    def is_terminal(self) -> bool:
        return self.status in TERMINAL

    def public(self) -> dict[str, Any]:
        age = int(time.time() - self.qr_created_at) if self.qr_png else 0
        return {
            "session_id": self.session_id,
            "platform_id": self.platform_id,
            "status": self.status,
            "message": self.message,
            "account_id": self.account_id,
            "account_label": self.account_label,
            "auth_url": self.auth_url,
            "has_qr": self.qr_png is not None,
            "qr_age": age,
            "qr_ttl_left": max(0, int(self.expires_at - time.time())) if self.expires_at else 0,
        }


class PlatformAdapter(ABC):
    """所有平台的契约。返回值统一为可 JSON 序列化的 dict/list。"""

    code: str = ""
    name: str = ""
    supports_qr: bool = True
    # 是否支持「账号密码」作为**独立登录方式**（不是扫码的补充）。
    # 支持者必须实现 login_with_password，且返回的凭据必须与扫码同构，
    # 这样两种登录才能共用同一套 Token 管理。
    supports_password: bool = False
    # 是否支持「浏览器 OAuth 登录」（新标签页打开平台登录页，短信验证码/
    # 扫码都在页里完成，回调自动带回 SSO token）。支持者必须实现
    # start_login/poll_login 的 OAuth 分支，并提供回调收 token 的入口。
    supports_oauth: bool = False
    # 是否支持"一键刷课"这类写操作。只读适配器
    # 显式置 False，预检阶段就拒绝，而不是等执行到一半才发现写不了。
    supports_execute: bool = True
    # 登录是否需要图形验证码（必须人工识别）。
    # 为 True 时，调用方必须先调 begin_captcha() 拿图，再把 code 随密码一起提交；
    # 同时这类平台不可能做到"无人值守自动登录"，因此 supports_auto_login 必须为 False。
    supports_captcha: bool = False
    # 是否允许「定时自动重新登录」。有验证码的平台一律 False。
    supports_auto_login: bool = True
    # 是否支持"一键刷课"这类写操作（开考、作答、提交、上报学时）。
    # 只读平台必须置 False：否则 planner 会硬着头皮往下走，
    # 最后抛一个"平台没有返回任何知识点"的误导性错误。
    supports_execute: bool = True

    def begin_captcha(self) -> dict[str, Any]:
        """获取一张登录验证码。

        返回 {"challenge_id": str, "png": bytes, "expires_in": int}。
        验证码通常与当时的匿名会话绑定，适配器需自行保存该会话，
        提交登录时用同一个会话，否则服务端对不上。
        """
        raise PlatformError(f"{self.name or self.code} 不需要验证码",
                            kind="unsupported")

    def login_with_password(self, account: str, password: str, *,
                            school_id: int | str | None = None,
                            captcha: dict[str, Any] | None = None
                            ) -> tuple[dict[str, Any], dict[str, Any]]:
        """账号密码登录。返回 (credential, identity)，与扫码产物同构。

        school_id 非空时表示用「学号 + 学校」通道（在校生常用）。
        captcha 形如 {"challenge_id": ..., "code": ...}，仅 supports_captcha 平台需要。
        """
        raise PlatformError(f"{self.name or self.code} 不支持账号密码登录",
                            kind="unsupported")

    # ---- 登录 ----
    @abstractmethod
    def start_login(self, session: LoginSession) -> LoginSession:
        """生成二维码，把 PNG 塞进 session.qr_png。"""

    @abstractmethod
    def poll_login(self, session: LoginSession) -> LoginSession:
        """查询扫码状态；成功后把凭据放进 session.hk['credential']。"""

    # ---- 登录态 ----
    @abstractmethod
    def refresh_session(self, credential: dict[str, Any]) -> tuple[bool, str]:
        """校验登录态是否仍然有效。返回 (是否有效, 说明)。"""

    @abstractmethod
    def get_account_info(self, credential: dict[str, Any]) -> dict[str, Any]:
        """返回 {external_uid, display_name, avatar, extra}。"""

    # ---- 业务数据 ----
    @abstractmethod
    def get_courses(self, credential: dict[str, Any]) -> list[dict[str, Any]]:
        """返回 [{course_id, class_id, name, term, teacher, extra}]。"""

    @abstractmethod
    def get_course_scores(self, credential: dict[str, Any],
                         course: dict[str, Any]) -> dict[str, Any]:
        """返回 {total_score, class_rank, class_size, items[], weights{}, raw{}}。"""

    def get_tasks(self, credential: dict[str, Any],
                  course: dict[str, Any]) -> list[dict[str, Any]]:
        raise NotImplementedError("该平台暂未实现任务同步")

    def get_learning_progress(self, credential: dict[str, Any],
                              course: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError("该平台暂未实现进度同步")


class PlatformError(Exception):
    """平台侧的业务错误（登录失效、接口变更等），消息可直接展示给用户。

    code 用于携带平台原始业务码（例如智慧树密码登录的 status），
    调用方据此区分「密码错」「要验证码」「被锁定」——这几种都必须**停止重试**，
    但给用户的提示完全不同。
    """

    def __init__(self, message: str, *, kind: str = "platform",
                 code: int | None = None):
        super().__init__(message)
        self.kind = kind
        self.code = code
