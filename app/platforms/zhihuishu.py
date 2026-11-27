# -*- coding: utf-8 -*-
"""智慧树 / 知到 适配器。

协议来源：fuckZHS（MIT，VermiIIi0n）已跑通的实现，本项目只做封装，不修改上游。
所有密钥都取自官方前端 bundle，不是自己编的。

登录：passport.zhihuishu.com 的 qrCodeLogin 三接口
      getLoginQrImg  → 拿 qrToken + base64 PNG
      getLoginQrInfo → status: -1 未扫 / 0 已扫 / 1 成功(oncePassword) / 2 过期
      login?pwd=oncePassword → 落地 Cookie
身份：CASLOGC Cookie 内是 URL 编码的 JSON，含 realName / userId / uuid / headPic
      —— 完全无需求助额外接口，也不存在"猜"的成分。
业务：所有 POST 走 AES-CBC(secretStr) + dateFormate 信封。
"""
from __future__ import annotations

import json
import time
import urllib.parse
from base64 import b64decode, b64encode
from typing import Any

import requests
from Crypto.Cipher import AES

from .. import auth_state
from .. import token as token_info
from ..config import HTTP_TIMEOUT, QR_POLL_INTERVAL, QR_TTL_SECONDS
from .base import (LoginSession, PlatformAdapter, PlatformError,
                   STATUS_CONFIRMED, STATUS_EXPIRED, STATUS_FAILED,
                   STATUS_QR_READY, STATUS_SCANNING, STATUS_SUCCESS)

# ---- 官方前端常量 ----
IV = b"1g3qqdh4jvbskb9x"
HOME_KEY = b"7q9oko0vqb3la20r"
AI_KEY = b"hw2fdlwcj4cs1mx7"
VIDEO_KEY = b"azp53h0kft7qi78q"
# 考试/测验域专用密钥。前端按域名分 6 类下发（KL 表里 studentexamtest = 第 3 类），
# 已用真实账号验证：getAnswerSheetInformation / getExamQuestionInfo 均可解开。
EXAM_KEY = b"onbfhdyvz8x7otrp"

LOGIN_PAGE = ("https://passport.zhihuishu.com/login"
              "?service=https://onlineservice-api.zhihuishu.com/login/gologin")
QR_IMG = "https://passport.zhihuishu.com/qrCodeLogin/getLoginQrImg"
QR_INFO = "https://passport.zhihuishu.com/qrCodeLogin/getLoginQrInfo"
# 账号密码登录的唯一真实入口（2026-11-16 实测）。页面里那个
# <form action="/login" id="f_sign_up"> 是空壳：带齐 lt/execution/_eventId
# 提交后仍原样返回登录页（84317 字节），不产生任何 Set-Cookie。
# 前端真正的提交在 sign_up.js 里，走这个 AJAX，且 secretStr 只是
# btoa(encodeURI(json))，并不是真的 AES。
PWD_VALIDATE = "https://passport.zhihuishu.com/user/validateAccountAndPassword"
# 在校生更常用的一条：学号 + 密码 + 学校ID。成功后的落地入口与手机号登录完全一致。
CODE_VALIDATE = "https://passport.zhihuishu.com/user/validateCodeAndPassword"
SCHOOL_LIST = "https://passport.zhihuishu.com/user/getAllSchool"
# 学校列表 9666 条、约 850KB，进程内缓存一天，避免每次登录都拉一遍。
_SCHOOL_CACHE: dict[str, Any] = {"at": 0.0, "list": []}
SCHOOL_TTL = 86400

# 平台业务码 → (错误类别, 给用户看的文案)
# ⚠️ 2026-11-16 实测修正：这个接口**只认 secretStr 通道**。
#   空 body / 只有 account / 明文 account+password 一律返回 -1（服务端没读到凭证）；
#   只有 secretStr 能进到真正的校验分支（secretStr 传垃圾时返回 -2）。
#   早期照抄上游明文表单，导致"密码明明是对的却报账号或密码错误"。
PWD_STATUS = {
    1: ("ok", "登录成功"),
    # -1 的实测语义（2026-11-16）：空 body、只传 account、明文参数、真实账号+错密码
    # 全都返回 -1，而"secretStr 传垃圾"返回 -2。所以 -1 更像是
    # 「该通道没能定位到这个账号（账号类型不对/不存在/密码不匹配）」，
    # 不能简单说成"密码错"。
    -1: ("password_wrong",
         "平台未能通过该通道识别此账号（若你平时只用扫码登录，账号可能还没设置过密码）"),
    -2: ("password_wrong", "账号或密码错误"),
    -4: ("password_captcha", "多次输入错误，平台要求图形验证码，请人工在浏览器完成一次登录"),
    -5: ("password_need_auth", "该账号需要先升级或补全密码"),
    -6: ("password_locked", "连续 5 次密码错误，账号已被平台锁定 5 分钟"),
    -7: ("password_need_auth", "该账号需要补充认证信息（如真实姓名匹配）"),
    -8: ("password_captcha", "图形验证码错误"),
    -9: ("password_sms", "该账号需要短信验证，请人工在浏览器完成一次登录"),
}
# 与 JS encodeURI 等价的安全字符集（encodeURI 不会转义这些）
_ENCODE_URI_SAFE = ";/?:@&=+$,-_.!~*'()#"


def pwd_secret(account: str, password: str, validate: str = "") -> str:
    """还原线上前端的 Encrypt()：btoa(encodeURI(JSON))。

    前端 `Encrypt` 名字叫 AES、旁边还放着 key/iv，但真正的实现是被替换过的
    `btoa(encodeURI(word))`（旧版 AES 代码已注释掉）。服务端按 decodeURI + JSON.parse
    解，所以必须严格按 encodeURI 的转义规则来，不能直接用 quote(safe='')。
    """
    raw = json.dumps({"account": account, "password": password,
                      "validate": validate}, separators=(",", ":"),
                     ensure_ascii=False)
    return b64encode(urllib.parse.quote(raw, safe=_ENCODE_URI_SAFE).encode()).decode()


def code_secret(code: str, password: str, school_id: int | str,
                validate: str = "") -> str:
    """学号登录的密文：字段名与手机号登录不同（code / password / schoolId）。"""
    raw = json.dumps({"code": code, "password": password,
                      "schoolId": school_id, "validate": validate},
                     separators=(",", ":"), ensure_ascii=False)
    return b64encode(urllib.parse.quote(raw, safe=_ENCODE_URI_SAFE).encode()).decode()

AI_BASE = "https://kg-ai-run.zhihuishu.com/run/gateway/t/stu"
# ⚠️ 考试任务列表不在 /t/stu 下，而在 /t 下（实测 URL：
#   https://kg-ai-run.zhihuishu.com/run/gateway/t/task/exam/get-exam-task-list）。
# 拼成 {AI_BASE}/task/... 会直接 404 —— 这个坑 2026-11-15 踩过一次。
AI_TASK_BASE = "https://kg-ai-run.zhihuishu.com/run/gateway/t"
ONLINE_BASE = "https://onlineservice-api.zhihuishu.com/gateway/t/v1"
TASK_BASE = "https://kg-run-student.zhihuishu.com/student/gateway/t"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")


class AESCipher:
    def __init__(self, key: bytes, iv: bytes = IV):
        self.key, self.iv = key, iv

    def encrypt(self, text: str) -> str:
        pad = 16 - len(text.encode()) % 16
        data = (text + chr(pad) * pad).encode()
        return b64encode(AES.new(self.key, AES.MODE_CBC, self.iv).encrypt(data)).decode()


def _cookie_jar_to_list(jar) -> list[dict[str, Any]]:
    out = []
    for c in jar:
        out.append({"name": c.name, "value": c.value, "domain": c.domain or "",
                    "path": c.path or "/", "secure": bool(c.secure),
                    "expires": c.expires})
    return out


def _list_to_cookie_jar(items: list[dict[str, Any]]) -> requests.cookies.RequestsCookieJar:
    jar = requests.cookies.RequestsCookieJar()
    for it in items or []:
        try:
            jar.set(it["name"], it["value"], domain=it.get("domain") or None,
                    path=it.get("path") or "/")
        except Exception:
            continue
    return jar


def _term_from_range(start: Any, end: Any) -> str:
    """课程起止时间 → 学期标签。真实响应里没有 termName，只有起止时间。"""
    def ym(v: Any) -> str:
        s = str(v or "").strip()
        return s[:7] if len(s) >= 7 and s[4] == "-" else ""

    a, b = ym(start), ym(end)
    if a and b:
        return f"{a} ~ {b}"
    return a or b or ""


def parse_caslogc(jar) -> dict[str, Any]:
    """从 CASLOGC 解出身份。返回 {} 表示未登录/格式变化。"""
    raw = jar.get("CASLOGC")
    if not raw:
        raw = jar.get("CASLOGC", domain=".zhihuishu.com")
    if not raw:
        return {}
    try:
        return json.loads(urllib.parse.unquote(raw))
    except Exception:
        return {}


class ZhihuishuAdapter(PlatformAdapter):
    code = "zhihuishu"
    name = "智慧树 / 知到"
    supports_qr = True
    supports_password = True

    # ------------------------------------------------------------ session
    def _session(self, credential: dict[str, Any] | None = None) -> requests.Session:
        s = requests.Session()
        s.headers.update({
            "User-Agent": UA,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9",
            "Origin": "https://aiagent.zhihuishu.com",
            "Referer": "https://aiagent.zhihuishu.com/",
        })
        if credential:
            jar = credential.get("cookies") or []
            if isinstance(jar, dict):
                s.cookies = _list_to_cookie_jar(
                    [{"name": k, "value": v, "domain": ".zhihuishu.com"} for k, v in jar.items()])
            else:
                s.cookies = _list_to_cookie_jar(jar)
        return s

    @staticmethod
    def _credential_payload(s: requests.Session) -> dict[str, Any]:
        payload = {
            "v": 1,
            "cookies": _cookie_jar_to_list(s.cookies),
            "user_agent": s.headers.get("User-Agent", UA),
            "saved_at": int(time.time()),
        }
        # 顺手把令牌寿命一起写进凭据：凭据和解密出来的 exp 同源，
        # 以后换电脑/清库也能从备份里看出这批 Cookie 是什么时候签发的。
        info = token_info.inspect(payload)
        payload["token"] = {
            "source": info.get("source"),
            "issued_at": info.get("issued_at"),
            "expires_at": info.get("expires_at"),
            "lifetime_hours": info.get("lifetime_hours"),
            "uid": info.get("uid"),
        }
        return payload

    # ------------------------------------------------------------ 登录
    def start_login(self, session: LoginSession) -> LoginSession:
        s = self._session()
        try:
            s.get(LOGIN_PAGE, timeout=HTTP_TIMEOUT)
            r = s.get(QR_IMG, timeout=HTTP_TIMEOUT)
            r.raise_for_status()
            payload = r.json()
        except Exception as e:  # 网络/解析异常都要落到 UI 上，不吞
            session.status = STATUS_FAILED
            session.message = f"获取二维码失败：{type(e).__name__} {e}"
            return session

        token = payload.get("qrToken")
        img_b64 = payload.get("img") or ""
        if not token or not img_b64:
            session.status = STATUS_FAILED
            session.message = f"二维码接口返回异常：{str(payload)[:180]}"
            return session
        try:
            png = b64decode(img_b64)
        except Exception as e:
            session.status = STATUS_FAILED
            session.message = f"二维码解码失败：{e}"
            return session

        session.runtime = s
        session.qr_png = png
        session.qr_created_at = time.time()
        session.expires_at = session.qr_created_at + QR_TTL_SECONDS
        session.hk["qr_token"] = token
        session.status = STATUS_QR_READY
        session.message = "二维码已生成，请用手机扫码"
        return session

    def poll_login(self, session: LoginSession) -> LoginSession:
        s: requests.Session | None = session.runtime
        token = session.hk.get("qr_token")
        if s is None or not token:
            session.status = STATUS_FAILED
            session.message = "登录会话已失效，请重新发起"
            return session
        if time.time() > session.expires_at and session.status in (STATUS_QR_READY, STATUS_SCANNING):
            session.status = STATUS_EXPIRED
            session.message = "二维码已过期，请刷新"
            return session

        try:
            r = s.get(QR_INFO, params={"qrToken": token}, timeout=HTTP_TIMEOUT)
            info = r.json()
        except Exception as e:
            session.message = f"状态查询失败：{e}"
            return session

        status = info.get("status")
        if status == -1:
            session.status = STATUS_QR_READY
            session.message = "等待扫码"
        elif status == 0:
            session.status = STATUS_SCANNING
            session.message = info.get("msg") or "已扫码，请在手机上确认登录"
        elif status == 1:
            session.status = STATUS_CONFIRMED
            session.message = "手机已确认，正在换取登录态"
            self._finish_login(session, s, info)
        elif status == 2:
            session.status = STATUS_EXPIRED
            session.message = info.get("msg") or "二维码已过期，请刷新"
        else:
            session.status = STATUS_FAILED
            session.message = f"未知扫码状态：{status} {info.get('msg', '')}"
        return session

    def _finish_login(self, session: LoginSession, s: requests.Session,
                      info: dict[str, Any]) -> None:
        pwd = info.get("oncePassword")
        if not pwd:
            session.status = STATUS_FAILED
            session.message = "平台未返回一次性凭证，登录失败"
            return
        try:
            s.get(LOGIN_PAGE, params={"pwd": pwd}, timeout=HTTP_TIMEOUT)
        except Exception as e:
            session.status = STATUS_FAILED
            session.message = f"换取登录态失败：{e}"
            return

        identity = parse_caslogc(s.cookies)
        if not identity.get("uuid"):
            session.status = STATUS_FAILED
            session.message = "登录态写入失败（未拿到 CASLOGC）"
            return

        session.hk["credential"] = self._credential_payload(s)
        session.hk["identity"] = identity
        session.account_label = identity.get("realName") or identity.get("userId") or "智慧树账号"
        session.status = STATUS_SUCCESS
        session.message = "登录成功"

    def get_schools(self, keyword: str = "", limit: int = 20) -> list[dict[str, Any]]:
        """学校列表（带进程内缓存）。keyword 为空时只返回前 limit 条。"""
        now = time.time()
        if not _SCHOOL_CACHE["list"] or now - _SCHOOL_CACHE["at"] > SCHOOL_TTL:
            s = self._session()
            s.trust_env = False
            s.get(LOGIN_PAGE, timeout=HTTP_TIMEOUT)
            js = s.post(SCHOOL_LIST, data={}, timeout=60).json()
            _SCHOOL_CACHE["list"] = js.get("listSchool") or []
            _SCHOOL_CACHE["at"] = now
        items = _SCHOOL_CACHE["list"]
        kw = (keyword or "").strip()
        if kw:
            hits = [x for x in items if kw in str(x.get("name") or "")]
            # 精确匹配优先，其次是"以关键词开头"，最后按名字长度（越短越可能是主校名）。
            # 不排序的话，搜"浙江大学"返回的第一屏全是"浙江大学××研究院/出版社"。
            hits.sort(key=lambda x: (
                0 if str(x.get("name") or "") == kw else
                (1 if str(x.get("name") or "").startswith(kw) else 2),
                len(str(x.get("name") or ""))))
            items = hits
        return [{"school_id": x.get("schoolId"), "name": x.get("name"),
                 "letter": x.get("letter")} for x in items[:max(1, limit)]]

    def login_with_password(self, account: str, password: str, *,
                            school_id: int | str | None = None
                            ) -> tuple[dict[str, Any], dict[str, Any]]:
        """账号密码登录。返回 (credential, identity)，与扫码产物**完全同构**。

        两条真实链路（2026-11-16 实测）：
          1) 校验：
             - 手机号：POST /user/validateAccountAndPassword
               secretStr = btoa(encodeURI({account,password,validate}))
             - 学号  ：POST /user/validateCodeAndPassword
               secretStr = btoa(encodeURI({code,password,schoolId,validate}))
             → {"status":1, "uuid":..., "pwd":"<一次性密码>"}
               非 1 时按 PWD_STATUS 映射成可区分的错误，**不重试**。
          2) GET  /login?account=..&pwd=<一次性密码>&validate=0&service=..
             —— 与扫码登录 `_finish_login()` 落地的**同一个入口**，
                这才是 CASTGC / CASLOGC / jt-cas 真正下发的地方。

        ⚠️ 关键实测：这个接口**只认 secretStr**。明文 account/password、
        空 body 一律返回 -1（服务端根本没读到凭证），会让人误以为"密码错"。
        2026-11-16 就因为照抄上游明文表单踩过这个坑。

        所以密码登录拿到的 jt-cas 与扫码没有区别：同样的 24 小时、
        同样由 CAS 签发。它解决的是「不用人扫码」，不是「会话更久」。
        """
        account = (account or "").strip()
        if not account or not password:
            raise PlatformError("账号和密码都不能为空", kind="password_wrong")

        by_code = school_id not in (None, "", 0, "0")
        url = CODE_VALIDATE if by_code else PWD_VALIDATE
        secret = (code_secret(account, password, school_id) if by_code
                  else pwd_secret(account, password))

        s = self._session()
        s.trust_env = False
        # 先拿一次登录页，让 passport 种下 JSESSIONID / SERVERID 等前置 cookie
        try:
            s.get(LOGIN_PAGE, timeout=HTTP_TIMEOUT)
        except Exception as e:
            raise PlatformError(f"连接登录页失败：{type(e).__name__} {e}", kind="api")

        try:
            r = s.post(url, data={"secretStr": secret},
                       timeout=HTTP_TIMEOUT, allow_redirects=False,
                       headers={"X-Requested-With": "XMLHttpRequest",
                                "Origin": "https://passport.zhihuishu.com",
                                "Referer": LOGIN_PAGE})
        except Exception as e:
            raise PlatformError(f"提交账号密码失败：{type(e).__name__} {e}", kind="api")

        if r.status_code in (401, 403):
            raise PlatformError(f"密码校验接口拒绝访问（HTTP {r.status_code}）",
                                kind="api", code=r.status_code)
        try:
            js = r.json()
        except Exception:
            raise PlatformError(f"密码校验返回非 JSON：{(r.text or '')[:120]}", kind="api")

        status = js.get("status")
        kind, msg = PWD_STATUS.get(status, ("password_unknown",
                                           f"未识别的登录结果 status={status}"))
        if kind != "ok":
            # 把平台原始码打在消息里：以后用户截图就能直接定位，
            # 不用再猜"到底是我密码错还是接口变了"。
            hint = "（当前用手机号通道）" if not by_code else "（当前用学号通道）"
            raise PlatformError(f"{msg}{hint}（平台返回 {status}）",
                                kind=kind, code=status)

        pwd_once = js.get("pwd")
        if not pwd_once:
            raise PlatformError("平台未返回一次性密码，无法换取登录态",
                                kind="password_unknown", code=status)

        try:
            params = {"account": account, "pwd": pwd_once, "validate": 0}
            if by_code:
                params["schoolId"] = school_id
            s.get(LOGIN_PAGE, params=params, timeout=HTTP_TIMEOUT,
                  allow_redirects=True)
        except Exception as e:
            raise PlatformError(f"换取登录态失败：{type(e).__name__} {e}", kind="api")

        identity = parse_caslogc(s.cookies)
        if not identity.get("uuid"):
            raise PlatformError("密码正确但登录态未写入（未拿到 CASLOGC）",
                                kind="password_unknown", code=status)
        return self._credential_payload(s), identity

    # ------------------------------------------------------------ 登录态
    def refresh_session(self, credential: dict[str, Any]) -> tuple[bool, str]:
        """校验登录态。**先看本地 JWT 的 exp，再决定要不要发请求。**

        为什么要先本地判定：jt-cas 过期之后，任何业务接口都必然 401。
        与其花一个网络往返去换一个确定的 401（还会顺手把熔断标记点亮），
        不如直接读出 exp 告诉用户「几点过期、已过多久」。
        """
        info = token_info.inspect(credential)
        if info.get("state") == token_info.STATE_EXPIRED:
            auth_state.mark_lost(token_info.describe(info), code=401)
            return False, (f"{token_info.describe(info)}。"
                           "平台没有令牌续期接口，只能重新扫码。")

        identity = parse_caslogc(_list_to_cookie_jar(credential.get("cookies") or []))
        if not identity.get("uuid"):
            return False, "本地凭据已损坏或缺少 CASLOGC"
        try:
            courses = self.get_courses(credential)
        except PlatformError as e:
            return False, str(e)
        except Exception as e:
            return False, f"校验异常：{e}"
        return True, f"{token_info.describe(info)}，可见课程 {len(courses)} 门"

    def get_account_info(self, credential: dict[str, Any]) -> dict[str, Any]:
        identity = parse_caslogc(_list_to_cookie_jar(credential.get("cookies") or []))
        if not identity.get("uuid"):
            raise PlatformError("无法从凭据解析账号身份（CASLOGC 缺失）", kind="auth")
        return {
            "external_uid": str(identity.get("userId") or identity.get("uuid")),
            "display_name": identity.get("realName") or "未命名",
            "avatar": identity.get("headPic") or "",
            "extra": {"uuid": identity.get("uuid"), "userId": identity.get("userId")},
        }

    # ------------------------------------------------------------ 加密查询
    def _post(self, s: requests.Session, url: str, data: dict[str, Any],
              key: bytes, *, mode: str = "json") -> requests.Response:
        payload = {
            "secretStr": AESCipher(key).encrypt(json.dumps(data, separators=(",", ":"))),
            "dateFormate": int(time.time()) * 1000,
        }
        headers = {"Content-Type": "application/json;charset=UTF-8"} if mode == "json" else {}
        body = json.dumps(payload) if mode == "json" else payload
        return s.post(url, data=body, headers=headers, timeout=HTTP_TIMEOUT)

    def _call(self, s: requests.Session, url: str, data: dict[str, Any],
              combos: tuple[tuple[bytes, str], ...],
              ok_codes: tuple[int, ...] = (0, 200)) -> dict[str, Any]:
        """按「(密钥, 编码)」组合顺序尝试，命中即返回。

        首选组合来自上游已跑通的实现（fuckZHS / 早期成绩探针），
        其余组合只作为接口改版时的兜底，避免硬编码猜一个。
        """
        last = ""
        for key, mode in combos:
            try:
                r = self._post(s, url, data, key, mode=mode)
            except Exception as e:
                last = f"网络异常 {type(e).__name__}: {e}"
                continue
            if r.status_code == 401:
                # 401 = 认证问题：令牌过期/未携带。这个必须熔断，
                # 否则剩余几十个任务会挨个撞一遍，全是同一个根因。
                auth_state.mark_lost(f"接口返回 401，登录态已过期：{url.rsplit('/', 1)[-1]}",
                                     code=401)
                raise PlatformError("登录态已过期（HTTP 401），请重新扫码", kind="auth")
            if r.status_code == 403:
                # 403 = 业务权限问题。登录是好的，只是这个账号没有这项权限。
                # 绝不能当"登录过期"处理，否则会误导用户去重新扫码（白费一次）。
                raise PlatformError(
                    f"没有访问权限（HTTP 403），这不是登录过期：{url.rsplit('/', 1)[-1]}",
                    kind="forbidden")
            if r.status_code != 200:
                last = f"HTTP {r.status_code}"
                continue
            try:
                js = r.json()
            except Exception:
                last = f"响应非 JSON：{r.text[:120]}"
                continue
            code = js.get("code")
            if code in ok_codes or (code is None and ("data" in js or "rt" in js)):
                return js
            last = f"code={code} msg={js.get('message') or js.get('msg') or ''}"
        raise PlatformError(f"接口调用失败：{last or '未知错误'}", kind="api")

    @staticmethod
    def _unwrap(js: dict[str, Any]) -> Any:
        if "rt" in js and js["rt"] is not None:
            return js["rt"]
        if "data" in js:
            return js["data"]
        return js

    # ------------------------------------------------------------ 业务
    def get_courses(self, credential: dict[str, Any]) -> list[dict[str, Any]]:
        s = self._session(credential)
        js = self._call(s, f"{ONLINE_BASE}/student/queryStudentAICourseList",
                        {"status": 3}, ((HOME_KEY, "form"), (HOME_KEY, "json"), (AI_KEY, "json")))
        raw = self._unwrap(js)
        items = raw if isinstance(raw, list) else (raw.get("courseList") or raw.get("list") or [])
        courses: list[dict[str, Any]] = []
        for it in items:
            if not isinstance(it, dict):
                continue
            cid = it.get("courseId") or it.get("course_id")
            if not cid:
                continue
            courses.append({
                "course_id": str(cid),
                "class_id": str(it.get("classId") or it.get("class_id") or ""),
                "name": it.get("courseName") or it.get("name") or f"课程 {cid}",
                "term": (it.get("termName") or it.get("term")
                         or _term_from_range(it.get("startTime"), it.get("endTime"))),
                "teacher": it.get("teacherName") or it.get("teacherUserName") or "",
                "extra": it,
            })
        if not courses:
            raise PlatformError("未返回任何课程，登录态可能已失效", kind="auth")
        return courses

    def get_course_scores(self, credential: dict[str, Any],
                          course: dict[str, Any]) -> dict[str, Any]:
        s = self._session(credential)
        body = {"courseId": course["course_id"], "classId": course.get("class_id") or ""}
        js = self._call(s, f"{AI_BASE}/score/score-analysis", body, ((AI_KEY, "json"), (AI_KEY, "form"), (HOME_KEY, "json")))
        data = self._unwrap(js) or {}
        if not isinstance(data, dict):
            raise PlatformError("成绩接口返回结构异常", kind="api")

        items: list[dict[str, Any]] = []
        # 真实字段名（2026-11-13 / 2026-11-15 用真实账号核对过 score-analysis 的响应）：
        #   studyScheduleScore 学习进度 / masteryScore 知识点掌握度 /
        #   testScore 作业测试(taskType=1) / examScore 考试(taskType=2) /
        #   offlineExamScore 线下成绩(数组)
        # ⚠️ 2026-11-15 修正：examScore 曾被这里误标为「期末考试」，导致后续排查走偏。
        #   平台前端（SocreAnalysis-CP5sqtGq.js）把它渲染为 title:"考试"；
        #   其数值 = 所有 taskType=2 考试任务得分率的算术平均，课程里根本没有独立的期末考试模块。
        # 权重为 0 的项（考勤、讨论、小组测试等）不参与总分，不列进来干扰阅读。
        for key, label in (("studyScheduleScore", "学习进度"),
                           ("masteryScore", "知识点掌握度"),
                           ("testScore", "作业测试"),
                           ("examScore", "考试"),
                           ("offlineExamScore", "线下成绩")):
            node = data.get(key)

            # offlineExamScore 可能是数组：一个课程挂多条线下成绩
            nodes: list[dict[str, Any]] = []
            if isinstance(node, dict):
                nodes = [node]
            elif isinstance(node, list):
                nodes = [n for n in node if isinstance(n, dict)]

            for idx, nd in enumerate(nodes):
                weight = nd.get("weight")
                if not weight:      # None 或 0 都不计入总分
                    continue
                items.append({
                    "key": key if len(nodes) == 1 else f"{key}[{idx}]",
                    "label": nd.get("name") or (label if len(nodes) == 1
                                                else f"{label}{idx + 1}"),
                    "weight": weight,
                    "score": nd.get("score"),
                    "rate": nd.get("scoreRate"),
                    "rank": nd.get("classRank"),
                })
        return {
            "total_score": data.get("totalScore"),
            "class_rank": data.get("classRank"),
            "class_size": data.get("classSize") or data.get("totalNum"),
            "items": items,
            "weights": {i["key"]: i["weight"] for i in items},
            "raw": data,
            "source": f"{AI_BASE}/score/score-analysis",
        }

    def get_tasks(self, credential: dict[str, Any],
                  course: dict[str, Any]) -> list[dict[str, Any]]:
        s = self._session(credential)
        base = {"courseId": course["course_id"], "classId": course.get("class_id") or ""}

        types: list[Any] = []
        try:
            js = self._call(s, f"{TASK_BASE}/home/query-course-task-type", dict(base),
                            ((AI_KEY, "json"), (AI_KEY, "form"), (HOME_KEY, "json")))
            raw = self._unwrap(js)
            if isinstance(raw, list):
                types = [t.get("taskType") if isinstance(t, dict) else t for t in raw]
            elif isinstance(raw, dict):
                for k, v in raw.items():
                    if "type" in k.lower() and isinstance(v, (int, str)):
                        types.append(v)
        except PlatformError:
            types = []
        types = [t for t in dict.fromkeys(types) if t not in (None, "")]
        if not types:
            types = [1, 2, 3, 4, 5, 6]

        out: list[dict[str, Any]] = []
        ok_any = False
        last_err = ""
        for t in types[:8]:
            try:
                js = self._call(s, f"{TASK_BASE}/task/taskList", {**base, "taskType": t},
                                ((AI_KEY, "json"), (AI_KEY, "form"), (HOME_KEY, "json")))
            except PlatformError as e:
                last_err = str(e)
                continue
            ok_any = True
            raw = self._unwrap(js)
            lst = raw if isinstance(raw, list) else (
                (raw or {}).get("taskList") or (raw or {}).get("list") or [])
            for it in lst:
                if not isinstance(it, dict):
                    continue
                tid = it.get("taskId") or it.get("id")
                if not tid:
                    continue
                out.append({
                    "task_id": str(tid),
                    "name": it.get("taskName") or it.get("name") or f"任务 {tid}",
                    "kind": str(it.get("taskType") or t),
                    "status": str(it.get("status") or it.get("taskStatus") or ""),
                    "due_at": it.get("endTime") or it.get("deadline") or "",
                    "score": it.get("score") or it.get("getScore"),
                    "full_score": it.get("totalScore") or it.get("fullScore"),
                    "extra": it,
                })
        if not ok_any:
            raise PlatformError(f"任务接口不可用：{last_err or '全部 taskType 均失败'}", kind="api")
        return out

    def get_learning_progress(self, credential: dict[str, Any],
                              course: dict[str, Any]) -> dict[str, Any]:
        s = self._session(credential)
        body = {"courseId": course["course_id"], "classId": course.get("class_id") or ""}
        js = self._call(s, f"{AI_BASE}/knowledge-study/course-basic", body,
                        ((AI_KEY, "json"), (AI_KEY, "form"), (HOME_KEY, "json")))
        data = self._unwrap(js) or {}
        if not isinstance(data, dict):
            raise PlatformError("进度接口返回结构异常", kind="api")

        # 真实响应结构（2026-11-13 核对）：进度和掌握度都埋在 knowledgeStatistics 里
        #   {"knowledgeStatistics": {"knowledgeCount":53, "studyProgress":100,
        #                            "masteryPercentage":6, ...}, "cakeThemeList": [...]}
        ks = data.get("knowledgeStatistics") or {}
        percent = (data.get("schedule") or data.get("progress")
                   or data.get("studySchedule") or ks.get("studyProgress"))
        if percent is None:
            done = data.get("completeNum") or data.get("finishedNum")
            total = data.get("resourceNum") or data.get("totalNum")
            if isinstance(done, (int, float)) and isinstance(total, (int, float)) and total:
                percent = round(done / total * 100, 2)
        return {
            "percent": percent,
            "mastery_percent": ks.get("masteryPercentage"),
            "knowledge_count": ks.get("knowledgeCount"),
            "detail": data,
            "source": f"{AI_BASE}/knowledge-study/course-basic",
        }


# ==================================================================== 考试 / 测验
EXAM_BASE = "https://studentexamtest.zhihuishu.com/gateway/t/v1"

# 作答状态机（来自答题页 bundle 的枚举，用于解释平台返回值）
EXAM_STATE = {1: "未开始", 2: "重做", 3: "作答中", 4: "已交卷待批阅",
              5: "已批阅", 6: "成绩已发布", 7: "进行中", 8: "已结束", 9: "未提交"}


class ExamApi:
    """知识点测验 / 章节测试的接口封装（EXAM_KEY 域）。

    一次「刷课运行」持有一个 requests.Session，所有方法共用它，
    避免每道题重建 Cookie 造成服务端会话漂移。

    读接口（sheet / question / result）不产生作答记录；
    写接口（open / save / submit）会真实落平台数据，调用方必须先拿到用户确认。
    """

    def __init__(self, session: requests.Session, adapter: "ZhihuishuAdapter",
                 course_id: str, class_id: str):
        self.s = session
        self.adapter = adapter
        self.course_id = str(course_id)
        self.class_id = str(class_id)

    # ------------------------------------------------------------ 信封
    @staticmethod
    def _payload(data: dict[str, Any]) -> dict[str, Any]:
        return {
            "secretStr": AESCipher(EXAM_KEY).encrypt(
                json.dumps(data, separators=(",", ":"))),
            "date": int(time.time() * 1000),
        }

    @staticmethod
    def _json(r: requests.Response) -> Any:
        if r.status_code == 401:
            auth_state.mark_lost("考试域返回 401，登录态已过期", code=401)
            raise PlatformError(f"登录态已过期（HTTP {r.status_code}），请重新扫码",
                                kind="auth")
        if r.status_code == 403:
            raise PlatformError(
                f"没有访问权限（HTTP {r.status_code}），这不是登录过期",
                kind="forbidden")
        if r.status_code != 200:
            raise PlatformError(f"考试接口 HTTP {r.status_code}", kind="api")
        try:
            js = r.json()
        except Exception:
            raise PlatformError(f"考试接口响应非 JSON：{r.text[:120]}", kind="api")
        code = js.get("code")
        if code not in (0, "0", 200, "200", None):
            raise PlatformError(
                f"{js.get('message') or js.get('msg') or '考试接口返回错误'}（code={code}）",
                kind="api")
        return js.get("data")

    def _get(self, path: str, data: dict[str, Any]) -> Any:
        r = self.s.get(EXAM_BASE + path, params=self._payload(data),
                       timeout=HTTP_TIMEOUT)
        return self._json(r)

    def _post(self, path: str, data: dict[str, Any]) -> Any:
        # POST 必须走 form-urlencoded：实测同样的密文放进 JSON body 会被平台
        # 判成 aes加密参数异常（GET 才用 query）。
        r = self.s.post(EXAM_BASE + path, data=self._payload(data),
                        timeout=HTTP_TIMEOUT)
        return self._json(r)

    # ------------------------------------------------------------ 读
    def quiz_meta(self, knowledge_id: str) -> dict[str, Any]:
        """该知识点的试卷元信息：examTestId / paperId / questionNum / masteryScore。"""
        js = self.adapter._call(
            self.s, f"{AI_BASE}/exam/questions-paper",
            {"scMapId": self.course_id, "courseId": self.class_id,
             "classId": self.class_id, "knowledgeId": knowledge_id},
            ((AI_KEY, "json"), (AI_KEY, "form"), (HOME_KEY, "json")))
        data = self.adapter._unwrap(js) or {}
        return data if isinstance(data, dict) else {}

    def sheet(self, exam_test_id: int, paper_id: int | None = None) -> dict[str, Any]:
        """答题卡。返回 {questions:[{questionId,version,questionType,answerState}], ...}"""
        body: dict[str, Any] = {"examTestId": exam_test_id}
        if paper_id:
            body["examPaperId"] = paper_id
            body["examPaperid"] = paper_id  # 前端历史上存在大小写两种写法
        data = self._get("/exam/user/getAnswerSheetInformation", body) or {}
        qs: list[dict[str, Any]] = []
        for part in data.get("partSheetVos") or []:
            for q in (part.get("questionSheetVos") or []):
                if isinstance(q, dict) and q.get("questionId"):
                    qs.append(q)
        return {"questions": qs, "raw": data}

    def question(self, exam_test_id: int, paper_id: int, question_id: int) -> dict[str, Any]:
        data = self._get("/question/getExamQuestionInfo",
                         {"questionId": question_id, "examTestId": exam_test_id,
                          "examPaperId": paper_id})
        return data if isinstance(data, dict) else {}

    def result(self, exam_test_id: int) -> dict[str, Any]:
        data = self._get("/exam/user/getExamTestUserInfo", {"examTestId": exam_test_id})
        return data if isinstance(data, dict) else {}

    # ------------------------------------------------------------ 考试任务（只读）
    def exam_task_list(self, task_type: int) -> dict[str, Any]:
        """按 taskType 枚举课程里的考试任务。只读，不改变任何考试状态。

        2026-11-15 用真实账号实测出来的三个必填/易错点：
          - 必须同时给 pageNumber / pageSize，否则平台直接报
            「『pageNumber』当前页不能为空」；
          - 必须给 status=-1，缺省时 stuTaskExamList 是空数组（看起来像"没有考试"）；
          - taskType=1 是作业测试、2 是章节考试，本科目下 3~12 都没有任务，
            但仍然全量枚举 —— 平台新增考试类型时必须自动发现，不能硬编码。
        """
        body = {"courseId": self.course_id, "classId": self.class_id,
                "taskType": int(task_type), "pageNumber": 1, "pageSize": 50,
                "status": -1}
        js = self.adapter._call(
            self.s, f"{AI_TASK_BASE}/task/exam/get-exam-task-list", body,
            ((AI_KEY, "json"), (AI_KEY, "form"),
             (HOME_KEY, "json"), (HOME_KEY, "form")))
        data = self.adapter._unwrap(js) or {}
        if not isinstance(data, dict):
            return {"task_type": int(task_type), "tasks": [], "counts": {}}
        tasks = data.get("stuTaskExamList") or []
        return {
            "task_type": int(task_type),
            "tasks": [t for t in tasks if isinstance(t, dict)],
            "counts": {k: data.get(k) for k in
                       ("uncompleted", "notBegin", "running", "finished")},
        }

    def exam_score_rate(self) -> float | None:
        """课程成绩接口里「考试」模块的得分率（examScore.scoreRate，0~100）。

        入账校验专用：答卷提交成功 ≠ 计入课程成绩。这里读的是成绩单同一份数据。
        实测口径（2026-11-15 定案）：examScore = 所有 taskType=2 考试任务
        得分率的算术平均，不是"Σ得分/Σ满分"，也不是期末考试。
        """
        js = self.adapter._call(
            self.s, f"{AI_BASE}/score/score-analysis",
            {"courseId": self.course_id, "classId": self.class_id},
            ((AI_KEY, "json"), (AI_KEY, "form"), (HOME_KEY, "json")))
        data = self.adapter._unwrap(js) or {}
        node = data.get("examScore") if isinstance(data, dict) else None
        if isinstance(node, dict):
            try:
                return float(node.get("scoreRate"))
            except (TypeError, ValueError):
                return None
        return None

    # ------------------------------------------------------------ 写
    def open(self, exam_test_id: int, paper_id: int) -> Any:
        return self._post("/exam/user/openExam",
                          {"examTestId": exam_test_id, "examPaperId": paper_id,
                           "courseId": self.course_id})

    def save(self, exam_test_id: int, paper_id: int, question_id: int,
             answer_keys: list[str]) -> Any:
        """单题保存。answer 用 '#@#' 连接，多选即 'A#@#C'。"""
        return self._post("/answer/saveAnswer",
                          {"recruitId": self.course_id, "examTestId": exam_test_id,
                           "examPaperId": paper_id, "questionId": question_id,
                           "dataVos": None,
                           "answer": "#@#".join(str(a) for a in answer_keys)})

    def submit(self, exam_test_id: int, paper_id: int,
               knowledge_id: str | None = None) -> Any:
        body: dict[str, Any] = {"examTestId": exam_test_id, "courseId": self.course_id,
                                "courseType": 8, "examPaperId": paper_id}
        if knowledge_id:
            body["aiKnlowledgeId"] = knowledge_id  # 平台字段名本身拼错（Knlowledge）
        return self._post("/exam/user/submit", body)

    def heartbeat(self, exam_test_id: int, paper_id: int,
                  used_ms: int | None = None) -> Any:
        """作答心跳：前端答题页每隔一段时间上报"已用时长"。

        接口直提答案时如果不发心跳，平台记录的 duration 一直是 0，
        掌握度会被打折（实测同样答案全对：duration=0 → 96~98，
        真人前端作答 → 100）。这里补上心跳，让平台看到真实作答时长。
        """
        body = {"examTestId": exam_test_id, "examPaperId": paper_id,
                "heartbeatTime": int(used_ms if used_ms is not None
                                     else time.time() * 1000)}
        return self._post("/exam/user/updateUserUsedTime", body)


class AiStudyApi:
    """AI 课程「学习进度」接口封装（kg-ai-run 域，AI_BASE）。

    学习进度和掌握度是两个独立口径（2026-11-14 实测确认）：
      - 掌握度 = 做知识点测验提升（ExamApi）
      - 学习进度 = 看知识点下的资源（视频/PPT/图文/文档）提升（本类）

    资源结构（list-knowledge-resource → resourceList[]，字段在 resourcesDetail 里）：
      resourcesType=1 & resourcesDistributeType=3 → 主视频（有 resourcesFileId，
        必须用 report 上报 lastWatchTime 才能标满；实测单次 report 标到视频时长即 100%）
      resourcesType=1 & resourcesDistributeType=4 → PPT/文档（completed 秒完成）
      resourcesType=2 & resourcesDistributeType=1 → 图文（completed 秒完成）
      resourcesType=1 & resourcesDistributeType=6 → 视频链接（无 fileId，completed 秒完成）
    实测 completed 对主视频（type1/3）不生效、返回 null，视频只能走 report。

    写接口（report / completed）会真实落平台进度，调用方必须先拿到用户确认。
    """

    def __init__(self, session: requests.Session, adapter: "ZhihuishuAdapter",
                 course_id: str, class_id: str):
        self.s = session
        self.adapter = adapter
        self.course_id = str(course_id)
        self.class_id = str(class_id)

    def _call(self, path: str, data: dict[str, Any]) -> Any:
        js = self.adapter._call(self.s, f"{AI_BASE}{path}", data,
                                ((AI_KEY, "json"), (AI_KEY, "form"), (HOME_KEY, "json")))
        return self.adapter._unwrap(js)

    def list_resources(self, knowledge_id: str) -> list[dict[str, Any]]:
        """某知识点下的资源列表。"""
        data = self._call("/resources/list-knowledge-resource",
                          {"courseId": self.course_id, "classId": self.class_id,
                           "knowledgeId": knowledge_id})
        if isinstance(data, dict):
            return data.get("resourceList") or []
        return data or []

    def video_time(self, file_id: str) -> int:
        """视频时长（秒）。读不到返回 0。"""
        data = self._call("/resources-lab/get-video-time",
                          {"courseId": self.course_id, "classId": self.class_id,
                           "videoIdList": [file_id]})
        if isinstance(data, list) and data:
            return int((data[0] or {}).get("time") or 0)
        return 0

    def report_video(self, knowledge_id: str, file_id: str,
                     last_watch: int, study_total: int) -> Any:
        """上报视频进度。lastWatchTime 是累计播放位置，平台以其为准，
        单次上报到视频时长即把该视频标满。studyTotalTime 是本次新增时长。"""
        data = {"courseId": self.course_id, "classId": self.class_id,
                "fileId": file_id, "knowledgeId": knowledge_id,
                "lastWatchTime": int(last_watch), "studyTotalTime": int(study_total),
                "shareCourseId": "", "nodeType": 0, "watchUId": 1,
                "fileType": 1, "dateFormate": int(time.time() * 1000)}
        return self._call("/studyRecord/report", data)

    def complete(self, knowledge_id: str, resources_uid: str) -> Any:
        """把非视频资源（PPT/图文/文档/视频链接）标记为完成。"""
        return self._call("/studyRecord/completed",
                          {"courseId": self.course_id, "classId": self.class_id,
                           "knowledgeId": knowledge_id,
                           "resourcesUid": resources_uid, "watchUId": 1})
