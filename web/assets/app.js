/* ==========================================================================
   CoursePilot — 前端交互层
   纯原生 JS，所有数据都来自 /api，没有一处假数据、假按钮。
   ========================================================================== */
"use strict";

/* ------------------------------------------------------------------ 工具 */
const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

const PAGE_NAMES = {
  overview: "总览", courses: "课程管理", accounts: "账号管理",
  grades: "成绩分析", tasks: "学习任务", automation: "本地工具箱",
  data: "数据中心", logs: "运行记录", settings: "设置",
};

function toast(message, kind = "") {
  const el = document.createElement("div");
  el.className = "toast " + kind;
  el.textContent = message;
  $("#toastWrap").appendChild(el);
  setTimeout(() => {
    el.style.transition = "opacity .3s, transform .3s";
    el.style.opacity = "0";
    el.style.transform = "translateY(8px)";
    setTimeout(() => el.remove(), 320);
  }, 2600);
}

function fmtNum(v, digits = 2) {
  if (v === null || v === undefined || v === "") return "—";
  const n = Number(v);
  if (!isFinite(n)) return "—";
  return n.toFixed(digits);
}

function fmtTime(iso) {
  if (!iso) return "—";
  const d = new Date(iso);
  if (isNaN(d)) return iso;
  const p = (x) => String(x).padStart(2, "0");
  return `${d.getMonth() + 1}/${d.getDate()} ${p(d.getHours())}:${p(d.getMinutes())}`;
}

function shortTime(iso) {
  if (!iso) return "—";
  const d = new Date(iso);
  if (isNaN(d)) return iso;
  const p = (x) => String(x).padStart(2, "0");
  return `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
}

function initial(text) {
  const t = (text || "").trim();
  return t ? t.slice(0, 1).toUpperCase() : "?";
}

async function api(path, options = {}) {
  const opt = { headers: {}, ...options };
  if (opt.body && typeof opt.body !== "string") {
    opt.body = JSON.stringify(opt.body);
    opt.headers["Content-Type"] = "application/json";
  }
  const res = await fetch("/api" + path, opt);
  let data = null;
  const text = await res.text();
  if (text) {
    try { data = JSON.parse(text); } catch { data = text; }
  }
  if (!res.ok) {
    const detail = (data && data.detail) || {};
    const msg = typeof detail === "string" ? detail : (detail.message || `HTTP ${res.status}`);
    const err = new Error(msg);
    err.kind = (detail && detail.kind) || "";
    throw err;
  }
  return data;
}

/* ------------------------------------------------------------------ 状态 */
const state = {
  system: null,
  accounts: [],
  active: null,
  overview: null,
  courses: [],
  score: null,
  history: [],
  tasks: [],
  logs: [],
  backup: [],
  currentPage: "overview",
  sysText: "",
  wsOk: false,
  login: { sid: null, timer: null, status: null, platform: "", mode: "qr",
           pwdMode: "phone", schoolId: null, schoolTimer: null, authUrl: null,
           captchaId: "", captchaExpire: 0 },
  busy: false,
};

/* ------------------------------------------------------------------ 路由 */
function showPage(name) {
  if (!PAGE_NAMES[name]) name = "overview";
  state.currentPage = name;
  $$(".page").forEach((p) => p.classList.toggle("active", p.id === "page-" + name));
  $$(".nav-item").forEach((b) => b.classList.toggle("active", b.dataset.page === name));
  $("#crumbName").textContent = PAGE_NAMES[name];
  $("#accountMenu").classList.remove("open");
  location.hash = name;
  // 进入页面时拉一次对应数据，保证看到的是最新
  const loaders = {
    accounts: loadAccounts, courses: loadCourses, grades: loadGrades,
    tasks: loadTasks, logs: loadLogs, data: loadBackups, settings: loadSettings,
    overview: loadOverview,
  };
  if (loaders[name]) loaders[name]();
}

/* ------------------------------------------------------------------ 账号 */
async function loadAccounts() {
  try {
    state.accounts = await api("/accounts");
  } catch (e) {
    state.accounts = [];
    toast("读取账号失败：" + e.message, "err");
  }
  state.active = state.accounts.find((a) => a.is_active) || state.accounts[0] || null;
  renderAccountSwitcher();
  renderAccountRows();
  renderOverviewAccounts();
  $("#navAccountCount").textContent = state.accounts.length;
}

/** 令牌寿命文案：后端已按 jt-cas 的 exp 实时算好，这里只翻译成人话。
 *  实测令牌固定 24 小时，且平台没有续期接口，所以「剩余多久」就是全部命运。 */
function tokenMeta(acc) {
  const t = (acc && acc.token) || {};
  const h = t.remaining_hours;
  const detail = t.expires_at ? `${fmtTime(t.expires_at)} 到期` : "";
  if (t.state === "expired") {
    return { dot: "bad", text: "登录已过期，需重新扫码", detail, pill: "red" };
  }
  if (t.state === "expiring") {
    return { dot: "warn", text: `登录剩余 ${fmtNum(h, 1)} 小时`, detail, pill: "amber" };
  }
  if (t.state === "valid") {
    return { dot: "ok", text: `登录剩余 ${fmtNum(h, 1)} 小时`, detail, pill: "green" };
  }
  return { dot: "warn", text: "登录态未校验", detail: "", pill: "gray" };
}

function statusMeta(acc) {
  if (!acc) return { dot: "", text: "未连接", detail: "", pill: "gray" };
  const tm = tokenMeta(acc);
  // 令牌状态优先于 accounts.status：status 是"上次校验的结论"，
  // 而 exp 是绝对时间，随时算随时准，不会因为没人校验就骗人。
  if (tm.dot !== "warn") return tm;
  if (acc.status === "expired") return { dot: "bad", text: "登录态已失效", detail: "", pill: "red" };
  if (acc.status === "active") return { ...tm, text: "登录态已保存" };
  return { dot: "warn", text: "未校验", detail: "", pill: "gray" };
}

function renderAccountSwitcher() {
  const active = state.active;
  $("#activeAvatar").textContent = active ? initial(active.label) : "·";
  $("#activeName").textContent = active ? active.label : "未添加账号";
  const meta = statusMeta(active);
  $("#activeDot").className = "status-dot " + meta.dot;
  $("#activeStatus").textContent = active ? meta.text + (active.platform_name ? " · " + active.platform_name : "") : "点击添加";

  const list = $("#accountMenuList");
  list.innerHTML = "";
  if (!state.accounts.length) {
    list.innerHTML = '<div class="menu-head" style="padding-bottom:4px">还没有账号，先扫码添加一个</div>';
  }
  state.accounts.forEach((acc) => {
    const btn = document.createElement("button");
    btn.className = "account-option";
    const m = statusMeta(acc);
    btn.innerHTML = `
      <span class="avatar">${initial(acc.label)}</span>
      <span class="meta"><b>${escapeHtml(acc.label)}</b>
        <small>${escapeHtml(acc.platform_name || "")} · ${m.text}</small></span>
      ${acc.is_active ? '<span class="tick">✓</span>' : ""}`;
    btn.addEventListener("click", () => activateAccount(acc.id));
    list.appendChild(btn);
  });
}

function renderAccountRows() {
  const tb = $("#accountRows");
  tb.innerHTML = "";
  if (!state.accounts.length) {
    tb.innerHTML = '<tr class="empty-row"><td colspan="5">还没有账号。点击右上角「扫码添加账号」开始。</td></tr>';
    return;
  }
  state.accounts.forEach((acc) => {
    const m = statusMeta(acc);
    const pillCls = m.pill === "red" ? "pill red"
      : (m.pill === "amber" ? "pill amber"
        : (m.pill === "green" ? "pill green" : "pill gray"));
    // 自动登录：没密码就显示"未保存密码"，失败用红标，成功用绿标
    let autoTag;
    if (!acc.has_password) {
      autoTag = '<span class="auto-tag off">未保存密码</span>';
    } else if (acc.auto_login) {
      autoTag = acc.auto_login_ok === false
        ? '<span class="auto-tag bad">自动登录失败</span>'
        : '<span class="auto-tag">自动登录</span>';
    } else {
      autoTag = '<span class="auto-tag off">已存密码·自动登录关</span>';
    }
    const autoLine = acc.auto_login_at
      ? `<span class="sub">${acc.auto_login_ok ? "自动登录成功" : "自动登录失败"} · ${fmtTime(acc.auto_login_at)}`
        + (acc.auto_login_msg && !acc.auto_login_ok ? `<br>${escapeHtml(acc.auto_login_msg)}` : "")
        + "</span>"
      : '<span class="sub">—</span>';
    const tr = document.createElement("tr");
    tr.innerHTML = `
      <td><b>${escapeHtml(acc.label)}</b><br>
          <span class="sub">${escapeHtml(acc.platform_name || "")} · ${acc.external_uid || "—"}${acc.is_active ? " · 当前账号" : ""}</span></td>
      <td>${escapeHtml(acc.login_method_text || "未知")}<br>${autoTag}</td>
      <td><span class="${pillCls}">${m.text}</span>${m.detail ? `<br><span class="sub">${m.detail}</span>` : ""}</td>
      <td>${acc.last_login_at ? `<span class="sub">${fmtTime(acc.last_login_at)}</span>` : '<span class="sub">—</span>'}
          <br>${autoLine}</td>
      <td><div class="actions">
        <button class="btn mini" data-act="activate" data-id="${acc.id}" ${acc.is_active ? "disabled" : ""}>切换</button>
        <button class="btn mini" data-act="verify" data-id="${acc.id}">校验</button>
        <button class="btn mini" data-act="password" data-id="${acc.id}">${acc.has_password ? "改密" : "存密码"}</button>
        <button class="btn mini" data-act="auto" data-id="${acc.id}" ${acc.has_password ? "" : "disabled"}>${acc.auto_login ? "关自动" : "开自动"}</button>
        <button class="btn mini danger" data-act="delete" data-id="${acc.id}">删除</button>
      </div></td>`;
    tb.appendChild(tr);
  });
  $$("[data-act]", tb).forEach((btn) => {
    btn.addEventListener("click", () => accountAction(btn.dataset.act, btn.dataset.id, btn));
  });
}

function renderOverviewAccounts() {
  const box = $("#overviewAccounts");
  if (!box) return;
  box.innerHTML = "";
  if (!state.accounts.length) {
    box.innerHTML = '<div class="empty-row" style="padding:18px;color:var(--faint);font-size:12px">还没有账号</div>';
    return;
  }
  state.accounts.slice(0, 4).forEach((acc) => {
    const m = statusMeta(acc);
    const row = document.createElement("div");
    row.className = "account-row";
    row.innerHTML = `
      <span class="avatar">${initial(acc.label)}</span>
      <div class="details"><b>${escapeHtml(acc.label)}</b>
        <small><i class="status-dot ${m.dot}"></i>${escapeHtml(acc.platform_name || "")} · ${m.text}</small></div>
      <span class="pill ${acc.is_active ? "" : "gray"}">${acc.is_active ? "当前" : "备用"}</span>`;
    box.appendChild(row);
  });
}

async function activateAccount(id) {
  try {
    await api(`/accounts/${id}/activate`, { method: "POST" });
    toast("已切换账号");
    // 运行状态是账号维度的：切换账号必须先清空，避免把上一个账号的进度显示过来
    resetRunState();
    await loadAccounts();
    await refreshAll();
    await restoreActiveRun();
  } catch (e) { toast(e.message, "err"); }
}

/* 切账号/删账号时调用：抽屉里的一切都清掉，绝不让两个账号的进度混在一起 */
function resetRunState() {
  stopRunPoll();
  run.id = null; run.data = null; run.activeRun = null;
  run.courseId = null; run.courseName = ""; run.confirming = null;
  showRunDrawer(false);
  $("#runStats").innerHTML = "";
  $("#runItems").innerHTML = "";
  $("#runLogs").innerHTML = "";
  $("#runFoot").innerHTML = "";
  $("#runCourseName").textContent = "—";
  renderCourseBadges();
}

function pushRunLog(msg) {
  const box = $("#runLogs");
  if (!box || !run.id) return;
  if (box.firstChild && box.firstChild.classList.contains("run-empty")) box.innerHTML = "";
  const el = document.createElement("div");
  el.className = "run-log " + (msg.level || "info");
  el.innerHTML = `<time>${shortTime(msg.ts)}</time><span>${escapeHtml(msg.message || "")}</span>`;
  box.insertBefore(el, box.firstChild);
  while (box.children.length > 60) box.lastChild.remove();
  $("#runLogsHint").textContent = `${box.children.length} 条`;
}

async function accountAction(act, id, btn) {
  if (act === "activate") return activateAccount(id);
  if (act === "password") {
    const acc = state.accounts.find((a) => a.id === id) || {};
    const account = prompt("智慧树手机号（账号）");
    if (!account) return;
    const password = prompt("登录密码（仅用于加密保存，不会明文落库）");
    if (!password) return;
    const enable = acc.auto_login
      ? true
      : confirm("同时启用「令牌过期时自动登录」吗？\n取消则只保存密码、不自动登录。");
    btn.disabled = true;
    try {
      await api(`/accounts/${id}/password`, {
        method: "POST",
        body: { account, password, enable_auto: enable },
      });
      toast(enable ? "密码已保存，自动登录已启用" : "密码已保存（自动登录未启用）", "ok");
      await loadAccounts();
    } catch (e) { toast(e.message, "err"); }
    finally { btn.disabled = false; }
    return;
  }
  if (act === "auto") {
    const acc = state.accounts.find((a) => a.id === id) || {};
    const next = !acc.auto_login;
    btn.disabled = true;
    try {
      await api(`/accounts/${id}/auto-login`, {
        method: "POST", body: { enabled: next },
      });
      toast(next ? "已启用自动登录" : "已关闭自动登录", "ok");
      await loadAccounts();
    } catch (e) { toast(e.message, "err"); }
    finally { btn.disabled = false; }
    return;
  }
  if (act === "verify") {
    btn.disabled = true; btn.textContent = "校验中";
    try {
      const r = await api(`/accounts/${id}/verify`, { method: "POST" });
      toast(r.ok ? "登录态有效" : "登录态失效：" + r.message, r.ok ? "ok" : "err");
      await loadAccounts();
    } catch (e) { toast(e.message, "err"); }
    finally { btn.disabled = false; btn.textContent = "校验"; }
    return;
  }
  if (act === "delete") {
    const acc = state.accounts.find((a) => a.id === id);
    if (!confirm(`删除账号「${acc ? acc.label : id}」？该账号的课程、成绩、任务记录会一并删除。`)) return;
    try {
      await api(`/accounts/${id}`, { method: "DELETE" });
      toast("账号已删除");
      resetRunState();
      await loadAccounts();
      await refreshAll();
    } catch (e) { toast(e.message, "err"); }
  }
}

/* ------------------------------------------------------------------ 扫码登录 */
function openQrModal() {
  $("#qrModal").classList.add("show");
  $("#accountMenu").classList.remove("open");
  setLoginMode("qr");          // 每次打开都回到扫码页，但两种方式都能独立用
  loadPlatformTabs();
}

function closeQrModal() {
  $("#qrModal").classList.remove("show");
  if (state.login.sid) {
    api(`/accounts/login/${state.login.sid}/cancel`, { method: "POST" }).catch(() => {});
  }
  stopLoginPolling();
  state.login.sid = null;
  state.login.status = null;
  $("#qrImage").hidden = true;
  $("#qrImage").removeAttribute("src");
  $("#qrSkeleton").hidden = false;
  $("#qrSkeleton").textContent = "正在向平台申请二维码…";
  $("#qrMask").hidden = true;
  $("#refreshQr").hidden = true;
  $("#toPwdMode").hidden = true;
  $("#qrStatus").textContent = "准备中";
  $("#qrNote").textContent = "二维码由平台实时下发，扫码后本机直接换取登录态。";
  $("#pwdAccount").value = "";
  $("#pwdPassword").value = "";
  $("#tokenInput").value = "";
  $("#tokenMsg").hidden = true;
  $("#oauthMsg").hidden = true;
  $("#oauthOpenBtn").disabled = false;
  $("#oauthOpenBtn").textContent = "打开登录页";
  state.login.authUrl = null;
  $("#pwdSchool").value = "";
  $("#pwdSchoolList").innerHTML = "";
  setPwdMode("phone");
  $("#pwdSave").checked = false;          // 默认不保存密码
  $("#pwdMsg").hidden = true;
  setSteps(1);
}

/** 两个并列入口：切换时互不影响，二维码会话在密码页会被取消，反之亦然 */
function setLoginMode(mode) {
  state.login.mode = mode;
  $$("#loginModes .login-mode").forEach((b) => {
    b.classList.toggle("on", b.dataset.mode === mode);
  });
  $("#qrPane").hidden = mode !== "qr";
  $("#pwdPane").hidden = mode !== "password";
  $("#tokenPane").hidden = mode !== "token";
  $("#oauthPane").hidden = mode !== "oauth";

  if (mode === "token") {
    // 切到 Token 登录就别再轮询二维码了，跟密码页一个处理
    if (state.login.sid) {
      api(`/accounts/login/${state.login.sid}/cancel`, { method: "POST" }).catch(() => {});
      stopLoginPolling();
      state.login.sid = null;
    }
    $("#tokenMsg").hidden = true;
    setTimeout(() => $("#tokenInput").focus(), 60);
    return;
  }

  if (mode === "oauth") {
    // 切到短信登录：停掉二维码轮询，登录页由用户点按钮再开
    if (state.login.sid) {
      api(`/accounts/login/${state.login.sid}/cancel`, { method: "POST" }).catch(() => {});
      stopLoginPolling();
      state.login.sid = null;
    }
    state.login.authUrl = null;
    $("#oauthMsg").hidden = true;
    const b = $("#oauthOpenBtn");
    b.disabled = false;
    b.textContent = "打开登录页";
    return;
  }

  if (mode === "password") {
    // 切到密码登录就别再轮询二维码了，省得后台一直请求
    if (state.login.sid) {
      api(`/accounts/login/${state.login.sid}/cancel`, { method: "POST" }).catch(() => {});
      stopLoginPolling();
      state.login.sid = null;
    }
    $("#pwdMsg").hidden = true;
    setPwdMode(state.login.pwdMode || "phone");
    syncCaptcha();
    setTimeout(() => $("#pwdAccount").focus(), 60);
  } else if (state.login.platform) {
    const p = platformOf(state.login.platform);
    if (!p.supports_qr) {
      // 该平台没有扫码能力：留在扫码页也不能假装在出二维码
      resetQrPane("该平台不支持扫码登录",
                  "改用「账号密码登录」：需要账号、密码，以及图中验证码。",
                  { toPwd: true });
      return;
    }
    startLogin(state.login.platform);
  }
}

/** 密码登录的二级通道：手机号 / 学号+学校 */
function setPwdMode(mode) {
  state.login.pwdMode = mode;
  state.login.schoolId = null;
  $$("#pwdSub button").forEach((b) => b.classList.toggle("on", b.dataset.sub === mode));
  const isCode = mode === "code";
  $("#pwdSchoolRow").hidden = !isCode;
  $("#pwdAccountLabel").textContent = isCode ? "账号（学号）" : "账号（手机号）";
  $("#pwdAccount").placeholder = isCode ? "学号，如 2023010101" : "智慧树手机号";
  $("#pwdMsg").hidden = true;
}

/** 学校检索：平台有 9666 所，边输边搜，最多给 20 条 */
async function searchSchools(kw) {
  const list = $("#pwdSchoolList");
  if (!kw || kw.trim().length < 1) { list.innerHTML = ""; return; }
  try {
    const rows = await api(`/accounts/schools?q=${encodeURIComponent(kw.trim())}&limit=20`);
    list.innerHTML = "";
    rows.forEach((s) => {
      const op = document.createElement("option");
      op.value = s.name;
      op.dataset.id = s.school_id;
      list.appendChild(op);
    });
  } catch { /* 搜索失败不打扰用户，提交时还会再解析一次 */ }
}

/** 提交前把学校名解析成 schoolId（允许用户只输入了名字） */
async function resolveSchoolId(name) {
  if (!name) return null;
  const opt = Array.from($("#pwdSchoolList").options).find((o) => o.value === name);
  if (opt && opt.dataset.id) return Number(opt.dataset.id);
  try {
    const rows = await api(`/accounts/schools?q=${encodeURIComponent(name)}&limit=50`);
    const hit = rows.find((r) => r.name === name) || rows[0];
    return hit ? hit.school_id : null;
  } catch { return null; }
}

/** 当前平台是否需要图形验证码；需要时把验证码行显示出来并取一张图 */function syncCaptcha() {
  const p = platformsCache.find((x) => x.code === state.login.platform);
  const need = !!(p && p.supports_captcha);
  const row = $("#pwdCaptchaRow");
  if (!row) return;
  row.hidden = !need;
  // 「手机号登录 / 学号+学校」是智慧树的二级通道，对新平台不适用
  const sub = $("#pwdSub");
  if (sub) sub.hidden = need || state.login.platform !== "zhihuishu";
  const saveBox = $("#pwdSave");
  if (need) {
    // 有验证码就不可能无人值守重登，直接把"保存密码并启用自动登录"关掉
    if (saveBox) { saveBox.checked = false; saveBox.disabled = true; }
    $("#pwdNotice").textContent =
      "该平台登录需要图形验证码：验证码必须由人识别，因此不提供自动登录。"
      + "密码可保存（DPAPI 加密），但每次登录仍需输入一次验证码。";
    $("#pwdAccountLabel").textContent = "账号（学号）";
    $("#pwdAccount").placeholder = "学号";
    if (!state.login.captchaId) loadCaptcha();
  } else if (!state.login.captchaId || state.login.captchaPlatform !== state.login.platform) {
    if (saveBox) saveBox.disabled = false;
    $("#pwdNotice").textContent =
      "默认不保存密码，只在本次登录时使用。勾选后密码将以 DPAPI 加密写入本机，"
      + "仅在令牌过期时自动重登一次，失败立即停止并提示人工处理。";
  }
}

/** 取一张登录验证码（服务端绑定匿名会话，一次性） */
async function loadCaptcha() {
  const img = $("#pwdCaptchaImg");
  const codeInput = $("#pwdCaptcha");
  if (!img) return;
  state.login.captchaId = "";
  state.login.captchaPlatform = state.login.platform;
  if (codeInput) codeInput.value = "";
  try {
    const r = await api("/accounts/login/captcha", {
      method: "POST", body: { platform_code: state.login.platform },
    });
    state.login.captchaId = r.challenge_id || "";
    state.login.captchaExpire = Date.now() + (r.expires_in || 180) * 1000;
    img.src = r.png;
  } catch (e) {
    img.removeAttribute("src");
    const msg = $("#pwdMsg");
    if (msg) { msg.hidden = false; msg.textContent = "验证码获取失败：" + e.message; }
  }
}

async function submitPasswordLogin() {
  const isCode = state.login.pwdMode === "code";
  const account = ($("#pwdAccount").value || "").trim();
  const password = $("#pwdPassword").value || "";
  const save = !!$("#pwdSave").checked;
  const msg = $("#pwdMsg");
  const say = (text, ok) => {
    msg.hidden = false;
    msg.className = "pwd-msg" + (ok ? " ok" : "");
    msg.textContent = text;
  };
  if (!account || !password) return say("请填写账号和密码");
  const needCaptcha = !!($("#pwdCaptchaRow") && !$("#pwdCaptchaRow").hidden);
  let captchaCode = "";
  if (needCaptcha) {
    captchaCode = ($("#pwdCaptcha").value || "").trim();
    if (!captchaCode) return say("请输入图中的验证码");
    if (!state.login.captchaId) {
      await loadCaptcha();
      return say("验证码已刷新，请重新输入");
    }
  }
  let schoolId = null;
  if (isCode && !needCaptcha) {
    const schoolName = ($("#pwdSchool").value || "").trim();
    if (!schoolName) return say("请先输入并选择学校");
    schoolId = await resolveSchoolId(schoolName);
    if (!schoolId) return say("没有找到这个学校，请从下拉提示里选一个");
  }

  const btn = $("#pwdLoginBtn");
  btn.disabled = true;
  btn.textContent = "登录中…";
  msg.hidden = true;
  try {
    const body = { account, password, save_password: save,
                   platform_code: state.login.platform || "zhihuishu" };
    if (schoolId) body.school_id = schoolId;
    if (needCaptcha) {
      body.captcha_id = state.login.captchaId;
      body.captcha_code = captchaCode;
    }
    const res = await api("/accounts/login/password", { method: "POST", body });
    say(`登录成功：${res.label || account}`
        + (save ? "，已保存密码并启用自动登录" : "（未保存密码）"), true);
    $("#pwdPassword").value = "";
    if (needCaptcha) $("#pwdCaptcha").value = "";
    setTimeout(async () => {
      closeQrModal();
      await loadAccounts();
      await checkTokenAlerts();
      await refreshAll();
    }, 700);
  } catch (e) {
    say(e.message || "登录失败");
    // 验证码错/过期/被要求换一张：立刻刷新，别让用户对着废图反复输
    if (needCaptcha && String(e.kind || "").startsWith("captcha")) {
      await loadCaptcha();
    }
  } finally {
    btn.disabled = false;
    btn.textContent = "登录";
  }
}

/** Token 登录：仅实现 login_with_token 的适配器可用；智慧树适配器不支持。 */
/** 短信登录（OAuth）：仅实现 supports_oauth 的适配器可用；智慧树适配器不支持。
 *  登录页被浏览器拦截时会提示，不会悄悄失败。 */
async function startOAuth() {
  const msg = $("#oauthMsg");
  const say = (text) => {
    msg.hidden = false;
    msg.className = "pwd-msg";
    msg.textContent = text;
  };
  const btn = $("#oauthOpenBtn");
  // 已有进行中的会话：直接重开同一张登录页，不另起会话
  if (state.login.sid && state.login.status === "oauth_waiting" && state.login.authUrl) {
    const w = window.open(state.login.authUrl, "_blank");
    if (!w) say("浏览器拦截了新标签页，请允许本站弹出窗口后重试。");
    return;
  }
  btn.disabled = true;
  btn.textContent = "正在打开登录页…";
  msg.hidden = true;
  try {
    const sess = await api("/accounts/login/start", {
      method: "POST",
      body: { platform_code: state.login.platform || "zhihuishu", mode: "oauth" },
    });
    state.login.sid = sess.session_id;
    state.login.authUrl = sess.auth_url || "";
    state.login.status = sess.status;
    const w = window.open(state.login.authUrl, "_blank");
    if (!w) {
      say("浏览器拦截了新标签页，请允许本站弹出窗口后点「重新打开登录页」重试。");
      btn.disabled = false;
      btn.textContent = "重新打开登录页";
      return;
    }
    say("登录页已打开：按页里提示完成登录，回到这里自动完成。");
    btn.textContent = "等待登录完成…";
    stopLoginPolling();
    state.login.timer = setInterval(pollLogin, 1500);
  } catch (e) {
    say(e.message || "打开登录页失败");
    btn.disabled = false;
    btn.textContent = "打开登录页";
  }
}

async function submitTokenLogin() {
  const token = ($("#tokenInput").value || "").trim();
  const msg = $("#tokenMsg");
  const say = (text, ok) => {
    msg.hidden = false;
    msg.className = "pwd-msg" + (ok ? " ok" : "");
    msg.textContent = text;
  };
  if (!token) return say("请先粘贴 token");
  const btn = $("#tokenLoginBtn");
  btn.disabled = true;
  btn.textContent = "登录中…";
  msg.hidden = true;
  try {
    const res = await api("/accounts/login/token", {
      method: "POST",
      body: { platform_code: state.login.platform || "zhihuishu",
              access_token: token },
    });
    say(`登录成功：${res.label || "账号"}（token 已加密保存）`, true);
    $("#tokenInput").value = "";
    setTimeout(async () => {
      closeQrModal();
      await loadAccounts();
      await checkTokenAlerts();
      await refreshAll();
    }, 700);
  } catch (e) {
    say(e.message || "登录失败");
  } finally {
    btn.disabled = false;
    btn.textContent = "登录";
  }
}

let platformsCache = [];
async function loadPlatformTabs() {
  try {
    platformsCache = await api("/platforms");
  } catch { platformsCache = []; }
  const box = $("#platformTabs");
  box.innerHTML = "";
  platformsCache.forEach((p) => {
    const b = document.createElement("button");
    b.className = "platform-tab" + (p.ready ? "" : " disabled");
    b.textContent = p.name + (p.ready ? "" : "（待接入）");
    b.disabled = !p.ready;
    b.dataset.code = p.code;
    if (p.ready) b.addEventListener("click", () => selectPlatform(p.code));
    box.appendChild(b);
  });
  const ready = platformsCache.find((p) => p.ready);
  if (ready) selectPlatform(ready.code);
  else $("#qrStatus").textContent = "暂无可用平台";
}

/** 选平台：扫码模式下选完就开始出二维码；密码模式下只记下平台，不动二维码 */
/** 当前选中的平台配置（含 supports_qr / supports_captcha） */
function platformOf(code) {
  return platformsCache.find((x) => x.code === code) || {};
}

/** 把扫码面板恢复成"干净的空态"。
 *  之前切换平台时只改了骨架文字，qrStatus / qrNote 还留着上一家的话，
 *  于是出现「该平台不支持扫码登录」和「约 179 秒后过期」同屏的破绽。 */
function resetQrPane(title, note, opts = {}) {
  stopLoginPolling();
  state.login.sid = null;
  state.login.status = null;
  $("#qrImage").hidden = true;
  $("#qrImage").removeAttribute("src");
  $("#qrMask").hidden = true;
  $("#refreshQr").hidden = !opts.canRetry;
  $("#toPwdMode").hidden = !opts.toPwd;
  $("#qrSkeleton").hidden = false;
  $("#qrSkeleton").textContent = title;
  $("#qrStatus").textContent = opts.status || "不支持扫码";
  $("#qrNote").textContent = note;
  setSteps(1);
}

/** 按平台真实能力显示登录入口：不支持的方式直接藏起来，别让人填了半天才报错。
 *  比如某平台只有 Token 登录，扫码和账号密码两个按钮都会藏掉，
 *  当前模式要是不支持就自动切到第一个支持的。 */
function syncLoginModes(p) {
  if (!("supports_qr" in p) && !("supports_token" in p)) return; // 老数据兜底：全显示
  const modes = { qr: !!p.supports_qr, oauth: !!p.supports_oauth,
                  password: !!p.supports_password, token: !!p.supports_token };
  $$("#loginModes .login-mode").forEach((b) => {
    b.hidden = !modes[b.dataset.mode];
  });
  if (!modes[state.login.mode]) {
    const first = ["qr", "oauth", "password", "token"].find((m) => modes[m]);
    if (first) setLoginMode(first);
  }
}

function selectPlatform(code) {
  state.login.platform = code;
  $$("#platformTabs .platform-tab").forEach((b) => {
    b.classList.toggle("active", b.dataset.code === code);
  });
  const p = platformOf(code);
  syncLoginModes(p);

  if (state.login.mode === "qr") {
    if (!p.supports_qr) {
      // 该平台压根没有二维码入口：不发请求、不留旧文案，直接引导到账号密码
      resetQrPane("该平台不支持扫码登录",
                  "改用「账号密码登录」：需要账号、密码，以及图中验证码。",
                  { toPwd: true });
      if (p.supports_password) {
        toast("该平台不支持扫码，已切换到账号密码登录");
        setLoginMode("password");
      }
      return;
    }
    startLogin(code);
    return;
  }

  $("#pwdMsg").hidden = true;
  syncCaptcha();
  setTimeout(() => $("#pwdAccount").focus(), 60);
}

async function startLogin(code) {
  stopLoginPolling();
  $$("#platformTabs .platform-tab").forEach((b) => b.classList.toggle("active", b.dataset.code === code));
  setSteps(1);
  $("#qrImage").hidden = true;
  $("#qrSkeleton").hidden = false;
  $("#qrSkeleton").textContent = "正在向平台申请二维码…";
  $("#qrMask").hidden = true;
  $("#refreshQr").hidden = true;
  $("#toPwdMode").hidden = true;
  $("#qrStatus").textContent = "正在获取二维码";
  $("#qrNote").textContent = "二维码由平台实时下发，扫码后本机直接换取登录态。";

  try {
    const sess = await api("/accounts/login/start", { method: "POST", body: { platform_code: code } });
    state.login.sid = sess.session_id;
    applyLoginStatus(sess);
    state.login.timer = setInterval(pollLogin, 1500);
  } catch (e) {
    // 失败也要把面板收成干净状态：不能再留着"正在获取二维码 + 上一家的过期提示"
    resetQrPane("获取二维码失败：" + e.message,
                "可以点「重新生成二维码」再试，或改用账号密码登录。",
                { canRetry: true, toPwd: true, status: "登录失败" });
    toast(e.message, "err");
  }
}

function stopLoginPolling() {
  if (state.login.timer) clearInterval(state.login.timer);
  state.login.timer = null;
}

async function pollLogin() {
  if (!state.login.sid) return;
  try {
    const sess = await api(`/accounts/login/${state.login.sid}`);
    applyLoginStatus(sess);
  } catch (e) {
    stopLoginPolling();
    $("#qrStatus").textContent = "会话已失效";
    $("#qrSkeleton").hidden = false;
    $("#qrSkeleton").textContent = e.message;
  }
}

function setSteps(n) {
  $$(".login-steps .step").forEach((el, i) => {
    el.classList.toggle("active", i === n - 1);
    el.classList.toggle("done", i < n - 1);
  });
}

function applyLoginStatus(sess) {
  const prev = state.login.status;
  state.login.status = sess.status;
  const img = $("#qrImage");

  if (sess.status === "oauth_waiting") {
    setSteps(2);
    const m = $("#oauthMsg");
    m.hidden = false;
    m.className = "pwd-msg";
    m.textContent = "登录页已打开：在新标签页里选「手机号验证码登录」，输验证码登好，回到这里自动完成。";
    const b = $("#oauthOpenBtn");
    b.disabled = true;
    b.textContent = "等待登录完成…";
    return;
  }

  if (sess.status === "qr_ready" || sess.status === "scanning" || sess.status === "confirmed") {
    if (sess.has_qr && (!img.src || prev === "expired" || prev === "failed")) {
      img.src = `/api/accounts/login/${sess.session_id}/qr.png?t=${Date.now()}`;
      img.hidden = false;
      $("#qrSkeleton").hidden = true;
    }
  }

  if (sess.status === "qr_ready") {
    $("#qrStatus").textContent = "等待扫码";
    $("#qrNote").textContent = `用「智慧树」或「知到」App 扫码。二维码约 ${sess.qr_ttl_left || 0} 秒后过期，过期会自动提示刷新。`;
    $("#qrMask").hidden = true;
    $("#refreshQr").hidden = true;
    setSteps(2);
  } else if (sess.status === "scanning") {
    $("#qrStatus").textContent = "已扫码，待确认";
    $("#qrNote").textContent = "请在手机端点击确认登录。";
    $("#qrMask").hidden = false;
    $("#qrMaskText").textContent = "已扫码 · 请在手机上确认";
    setSteps(2);
  } else if (sess.status === "confirmed") {
    $("#qrStatus").textContent = "正在保存登录态";
    setSteps(3);
  } else if (sess.status === "success") {
    stopLoginPolling();
    setSteps(3);
    $("#qrStatus").textContent = "登录成功";
    $("#qrNote").textContent = "账号已保存，凭据已加密写入本地数据库。";
    toast("账号已添加：" + (sess.account_label || ""), "ok");
    setTimeout(async () => {
      closeQrModal();
      await loadAccounts();
      // 刚扫码成功的那个账号：解熔断 + 看看有没有被打断的运行
      const just = state.accounts.find((a) => a.label === sess.account_label)
        || state.accounts.find((a) => a.is_active);
      await afterRelogin(just && just.id);
      await refreshAll();
    }, 600);
  } else if (sess.status === "expired") {
    stopLoginPolling();
    if (state.login.mode === "oauth") {
      const m = $("#oauthMsg");
      m.hidden = false;
      m.className = "pwd-msg";
      m.textContent = "登录超时（10 分钟），请重新打开登录页。";
      const b = $("#oauthOpenBtn");
      b.disabled = false;
      b.textContent = "重新打开登录页";
      return;
    }
    $("#qrStatus").textContent = "二维码已过期";
    $("#qrMask").hidden = false;
    $("#qrMaskText").textContent = "二维码已过期\n点击下方按钮重新生成";
    $("#refreshQr").hidden = false;
    $("#qrNote").textContent = "平台二维码有效期约 180 秒。";
  } else if (sess.status === "failed") {
    stopLoginPolling();
    if (state.login.mode === "oauth") {
      const m = $("#oauthMsg");
      m.hidden = false;
      m.className = "pwd-msg";
      m.textContent = sess.message || "登录失败";
      const b = $("#oauthOpenBtn");
      b.disabled = false;
      b.textContent = "重新打开登录页";
      toast(sess.message || "登录失败", "err");
      return;
    }
    $("#qrStatus").textContent = "登录失败";
    $("#qrMask").hidden = false;
    $("#qrMaskText").textContent = sess.message || "登录失败";
    $("#refreshQr").hidden = false;
    toast(sess.message || "登录失败", "err");
  } else if (sess.status === "cancelled") {
    stopLoginPolling();
  }
}

/* ------------------------------------------------------------------ 总览 */
async function loadOverview() {
  let data;
  try {
    data = await api("/overview");
  } catch (e) {
    toast("读取总览失败：" + e.message, "err");
    return;
  }
  state.overview = data;
  const acc = data.account;

  if (!acc) {
    $("#greeting").textContent = "欢迎使用 CoursePilot";
    $("#overviewSub").textContent = "还没有账号。点击右上角「添加账号」，用手机扫码登录教学平台。";
    $("#statTotal").textContent = "—";
    $("#statMastery").textContent = "—";
    $("#statProgress").textContent = "—";
    $("#statCourses").textContent = "0";
    $("#scoreLines").innerHTML = '<div style="color:var(--faint);font-size:12px">同步成绩后显示五项构成</div>';
    $("#overviewTasks").innerHTML = '<div style="color:var(--faint);font-size:12px">暂无任务</div>';
    $("#lastSync").textContent = "尚未同步";
    return;
  }

  $("#greeting").textContent = `${greetingWord()}，${acc.label}`;
  $("#overviewSub").textContent = `${acc.platform_name} · 数据来自最近一次成功同步`;

  const score = data.score;
  const items = score ? score.items || [] : [];
  const mastery = items.find((i) => i.key === "masteryScore");
  const progress = data.progress || {};

  $("#statTotal").innerHTML = score && score.total_score != null
    ? `${fmtNum(score.total_score)}<small> / 100</small>` : "—";
  $("#statTotalFoot").textContent = score
    ? (score.class_rank ? `班级排名 ${score.class_rank}` : "已同步") : "尚未同步成绩";

  $("#statMastery").innerHTML = mastery && mastery.rate != null
    ? `${fmtNum(mastery.rate, 0)}<small>%</small>` : "—";
  $("#statMasteryFoot").innerHTML = mastery && Number(mastery.rate) >= 99.9
    ? '<span class="green">● 已达到满值</span>' : "知识点掌握度";

  $("#statProgress").innerHTML = progress.percent != null
    ? `${fmtNum(progress.percent, 0)}<small>%</small>` : "—";
  $("#statProgressFoot").textContent = progress.synced_at
    ? `同步于 ${fmtTime(progress.synced_at)}` : "尚未同步进度";

  $("#statCourses").innerHTML = `${data.courses}<small> 门</small>`;
  $("#statCoursesFoot").textContent = data.course ? data.course.term || "当前账号" : "当前账号";

  renderScoreLines(items, score);
  renderOverviewTasks(data.tasks || []);

  const syncs = data.recent_sync || [];
  $("#lastSync").textContent = syncs.length
    ? "最近同步：" + fmtTime(syncs[0].finished_at || syncs[0].started_at)
    : "尚未同步";
}

function greetingWord() {
  const h = new Date().getHours();
  if (h < 6) return "夜深了";
  if (h < 11) return "早上好";
  if (h < 14) return "中午好";
  if (h < 18) return "下午好";
  return "晚上好";
}

function renderScoreLines(items, score) {
  const box = $("#scoreLines");
  box.innerHTML = "";
  if (!items.length) {
    box.innerHTML = '<div style="color:var(--faint);font-size:12px">暂无成绩数据，请先在「成绩分析」里重新读取。</div>';
    $("#donutValue").textContent = "—";
    $("#donut").style.setProperty("--p", 0);
    return;
  }
  items.forEach((it) => {
    const rate = it.rate != null ? Number(it.rate) : null;
    const weight = it.weight != null ? Number(it.weight) : null;
    const row = document.createElement("div");
    row.className = "score-line";
    const pct = rate != null ? Math.max(0, Math.min(100, rate)) : 0;
    row.innerHTML = `
      <label title="${escapeHtml(it.label)}">${escapeHtml(it.label)}</label>
      <div class="track"><div class="fill ${pct <= 0 ? "muted" : ""}" style="width:${pct}%"></div></div>
      <strong>${rate != null ? fmtNum(rate, 1) + "%" : "—"}${weight != null ? `<span style="color:var(--muted);font-size:11px;font-weight:400"> 权重 ${weight}</span>` : ""}</strong>`;
    box.appendChild(row);
  });
  const total = score && score.total_score != null ? Number(score.total_score) : null;
  $("#donutValue").textContent = total != null ? fmtNum(total, 1) : "—";
  $("#donut").style.setProperty("--p", total != null ? Math.max(0, Math.min(100, total)) : 0);
  $("#scoreHint").textContent = score && score.captured_at
    ? "采集于 " + fmtTime(score.captured_at) : "五项权重以平台实际配置为准";
}

function renderOverviewTasks(tasks) {
  const box = $("#overviewTasks");
  box.innerHTML = "";
  $("#taskHint").textContent = tasks.length ? `${tasks.length} 项` : "暂无任务";
  if (!tasks.length) {
    box.innerHTML = '<div style="color:var(--faint);font-size:12px">还没有任务数据。同步后显示平台返回的任务清单。</div>';
    return;
  }
  tasks.forEach((t) => {
    const row = document.createElement("div");
    row.className = "task";
    row.innerHTML = `
      <div class="task-mark"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M4 7.2l1.9 1.9L9.4 5"/><path d="M4 16.2l1.9 1.9L9.4 14"/><path d="M13 7.6h7M13 16.6h7"/></svg></div>
      <div class="task-main"><b>${escapeHtml(t.name || "未命名任务")}</b>
        <small>${escapeHtml(t.due_at || "无截止时间")}</small></div>
      <span class="pill gray" title="智慧树原始类型编号 ${escapeHtml(t.kind || "")}">T${escapeHtml(t.kind || "—")}</span>`;
    box.appendChild(row);
  });
}

/* ------------------------------------------------------------------ 课程 */
async function loadCourses() {
  const box = $("#courseGrid");
  try {
    state.courses = await api("/courses");
  } catch (e) {
    box.innerHTML = `<div style="color:var(--faint);font-size:12px">${escapeHtml(e.message)}</div>`;
    return;
  }
  $("#coursesHint").textContent = state.courses.length ? `${state.courses.length} 门课程` : "未同步";
  box.innerHTML = "";
  if (!state.courses.length) {
    box.innerHTML = '<div style="color:var(--faint);font-size:12px">还没有课程数据。点击右上角「同步课程」。</div>';
    return;
  }
  state.courses.forEach((c) => {
    const card = document.createElement("div");
    card.className = "course-card";
    card.innerHTML = `
      <h3>${escapeHtml(c.name || "未命名课程")}</h3>
      <div class="meta"><span>${escapeHtml(c.term || "—")}</span><span>·</span>
        <span>${escapeHtml(c.teacher || "教师未提供")}</span></div>
      <div class="course-run">
        <button class="btn primary run-btn" data-run-course="${escapeHtml(c.course_id)}">
          <span class="run-btn-text">一键刷课</span>
        </button>
      </div>
      <div class="course-foot">
        <span class="cid">${escapeHtml(c.course_id)}</span>
        <span class="pill gray">同步 ${fmtTime(c.synced_at)}</span>
      </div>`;
    card.querySelector("[data-run-course]")
      .addEventListener("click", () => openRunDrawer(c));
    box.appendChild(card);
  });
  renderCourseBadges();
}

async function syncCourses() {
  const btn = $("#syncCourses");
  btn.disabled = true; btn.textContent = "同步中…";
  try {
    const list = await api("/courses/sync", { method: "POST", body: {} });
    toast(`已同步 ${list.length} 门课程`, "ok");
    await loadCourses();
  } catch (e) { toast(e.message, "err"); }
  finally { btn.disabled = false; btn.textContent = "同步课程"; }
}

/* ------------------------------------------------------------------ 成绩 */
async function loadGrades() {
  try {
    state.score = await api("/scores");
    state.history = await api("/scores/history");
  } catch (e) {
    $("#gradesHint").textContent = e.message;
  }
  const score = state.score || {};
  $("#gradesHint").textContent = score.captured_at
    ? `采集于 ${fmtTime(score.captured_at)}` : (score.message || "尚无数据");
  const box = $("#gradeLines");
  box.innerHTML = "";
  const items = score.items || [];
  if (!items.length) {
    box.innerHTML = '<div style="color:var(--faint);font-size:12px">暂无成绩数据。</div>';
  } else {
    items.forEach((it) => {
      const rate = it.rate != null ? Number(it.rate) : 0;
      const row = document.createElement("div");
      row.className = "score-line";
      row.innerHTML = `
        <label>${escapeHtml(it.label)}</label>
        <div class="track"><div class="fill ${rate <= 0 ? "muted" : ""}" style="width:${Math.max(0, Math.min(100, rate))}%"></div></div>
        <strong>${it.score != null ? fmtNum(it.score, 2) : "—"}${it.weight != null ? `<span style="color:var(--faint);font-size:10px;font-weight:400"> / ${it.weight} 权重</span>` : ""}</strong>`;
      box.appendChild(row);
    });
  }
  $("#gradeNotice").textContent = score.total_score != null
    ? `总分 ${fmtNum(score.total_score)}${score.class_rank ? " · 班级排名 " + score.class_rank : ""}。数据来源：${score.source || "平台接口"}。本地不写回平台。`
    : "成绩以平台接口返回为准；本地只做展示与历史快照，不写回平台。";

  const tb = $("#historyRows");
  tb.innerHTML = "";
  if (!state.history.length) {
    tb.innerHTML = '<tr class="empty-row"><td colspan="3">还没有历史快照</td></tr>';
  } else {
    state.history.forEach((h) => {
      const tr = document.createElement("tr");
      tr.innerHTML = `<td>${fmtTime(h.captured_at)}</td><td>${fmtNum(h.total_score)}</td>
        <td>${h.class_rank || "—"}</td>`;
      tb.appendChild(tr);
    });
  }
}

async function syncScores() {
  const btn = $("#syncScores");
  btn.disabled = true; btn.textContent = "读取中…";
  try {
    await api("/scores/sync", { method: "POST", body: {} });
    toast("成绩已更新", "ok");
    await loadGrades();
    await loadOverview();
  } catch (e) { toast(e.message, "err"); }
  finally { btn.disabled = false; btn.textContent = "重新读取"; }
}

/* ------------------------------------------------------------------ 任务 */
async function loadTasks() {
  try {
    state.tasks = await api("/tasks");
  } catch (e) { state.tasks = []; }
  $("#navTaskCount").textContent = state.tasks.length;
  $("#tasksHint").textContent = state.tasks.length ? `${state.tasks.length} 项` : "未同步";
  const tb = $("#taskRows");
  tb.innerHTML = "";
  if (!state.tasks.length) {
    tb.innerHTML = '<tr class="empty-row"><td colspan="5">还没有任务数据。点击右上角「同步任务」。</td></tr>';
    return;
  }
  state.tasks.forEach((t) => {
    const tr = document.createElement("tr");
    // 平台的 taskType / status 只有数字编号，接口不返回名称。这里不做猜测映射：
    // 类型显示原始编号并附说明，状态位置改为可可靠计算的剩余时间。
    const left = remainText(t.due_at);
    tr.innerHTML = `
      <td><b>${escapeHtml(t.name)}</b><br><span class="sub">${escapeHtml(t.task_id)}</span></td>
      <td><span class="pill gray" title="智慧树原始类型编号 ${escapeHtml(t.kind || "")}">T${escapeHtml(t.kind || "—")}</span></td>
      <td class="${left.cls}">${escapeHtml(left.text)}</td>
      <td class="sub">${escapeHtml(t.due_at || "—")}</td>
      <td>${t.score != null ? fmtNum(t.score, 1) : "—"}${t.full_score ? `<span class="sub"> / ${fmtNum(t.full_score, 0)}</span>` : ""}</td>`;
    tb.appendChild(tr);
  });
}

/** 距截止还有多久。返回 {text, cls}，纯按 due_at 计算，不依赖平台状态字段。 */
function remainText(due) {
  if (!due) return { text: "—", cls: "sub" };
  const end = new Date(String(due).replace(/-/g, "/"));
  if (isNaN(end.getTime())) return { text: "—", cls: "sub" };
  const days = Math.ceil((end - Date.now()) / 86400000);
  if (days < 0) return { text: `已过期 ${-days} 天`, cls: "urgent" };
  if (days === 0) return { text: "今天截止", cls: "urgent" };
  if (days <= 7) return { text: `还剩 ${days} 天`, cls: "urgent" };
  return { text: `还剩 ${days} 天`, cls: "sub" };
}

async function syncTasks() {
  const btn = $("#syncTasks");
  btn.disabled = true; btn.textContent = "同步中…";
  try {
    const list = await api("/tasks/sync", { method: "POST", body: {} });
    toast(`已同步 ${list.length} 项任务`, "ok");
    await loadTasks();
  } catch (e) { toast(e.message, "err"); }
  finally { btn.disabled = false; btn.textContent = "同步任务"; }
}

/* ------------------------------------------------------------------ 日志 / 备份 / 设置 */
async function loadLogs() {
  try {
    state.logs = await api("/logs?limit=200");
  } catch (e) { state.logs = []; }
  $("#logHint").textContent = `${state.logs.length} 条`;
  const box = $("#logList");
  box.innerHTML = "";
  if (!state.logs.length) {
    box.innerHTML = '<div style="color:var(--faint);font-size:12px;padding:12px">暂无日志</div>';
    return;
  }
  state.logs.forEach((l) => box.appendChild(logNode(l)));
}

function logNode(l) {
  const el = document.createElement("div");
  el.className = "log-item";
  el.innerHTML = `<time>${shortTime(l.ts)}</time>
    <span class="log-level ${l.level}">${String(l.level).toUpperCase()}</span>
    <span class="log-msg">${escapeHtml(l.message)}</span>`;
  return el;
}

function pushLog(l) {
  const box = $("#logList");
  if (!box) return;
  if (box.firstChild && box.firstChild.classList.contains("empty-row")) box.innerHTML = "";
  const node = logNode(l);
  box.insertBefore(node, box.firstChild);
  while (box.children.length > 300) box.lastChild.remove();
  $("#logHint").textContent = `${box.children.length} 条`;
}

async function loadBackups() {
  try {
    state.backup = await api("/backups");
  } catch { state.backup = []; }
  const tb = $("#backupRows");
  tb.innerHTML = "";
  if (!state.backup.length) {
    tb.innerHTML = '<tr class="empty-row"><td colspan="3">还没有备份</td></tr>';
    return;
  }
  state.backup.forEach((b) => {
    const tr = document.createElement("tr");
    tr.innerHTML = `<td>${escapeHtml(b.path.split(/[\\/]/).pop())}</td>
      <td>${(b.size / 1024).toFixed(1)} KB</td><td class="sub">${fmtTime(b.created_at)}</td>`;
    tb.appendChild(tr);
  });
}

async function loadSettings() {
  try {
    state.system = await api("/system");
  } catch (e) { return; }
  const s = state.system;
  const rows = [
    ["应用版本", `${s.app} v${s.version}`],
    ["监听地址", `http://${s.host}:${s.port}`],
    ["凭据加密方式", s.credential_backend],
    ["数据库路径", s.db_path],
    ["数据库大小", `${(s.db_size / 1024).toFixed(1)} KB`],
    ["已接入适配器", (s.adapters || []).join(", ") || "—"],
    ["账号数量", String(s.accounts)],
  ];
  $("#settingsRows").innerHTML = rows
    .map(([k, v]) => `<tr><td>${escapeHtml(k)}</td><td>${escapeHtml(v)}</td></tr>`).join("");
}

/* ------------------------------------------------------------------ 工具 */
async function runTool(name) {
  const out = $("#toolConsole");
  out.textContent = "执行中…";
  try {
    if (name === "syncAll") {
      const res = await syncAll();
      out.textContent = res;
    } else if (name === "verify") {
      if (!state.active) throw new Error("还没有账号");
      const r = await api(`/accounts/${state.active.id}/verify`, { method: "POST" });
      out.textContent = `账号：${state.active.label}\n登录态：${r.ok ? "有效" : "失效"}\n说明：${r.message}\n时间：${r.checked_at}`;
      await loadAccounts();
    } else if (name === "backup") {
      const r = await api("/backup", { method: "POST" });
      out.textContent = `备份完成\n路径：${r.path}\n大小：${(r.size / 1024).toFixed(1)} KB`;
      await loadBackups();
    } else if (name === "clearLogs") {
      await api("/logs", { method: "DELETE" });
      out.textContent = "日志已清空。";
      await loadLogs();
    }
  } catch (e) {
    out.textContent = "执行失败：" + e.message;
    toast(e.message, "err");
  }
}

async function syncAll() {
  if (!state.active) throw new Error("还没有账号，请先扫码添加");
  const log = [];
  const courses = await api("/courses/sync", { method: "POST", body: {} });
  log.push(`课程：${courses.length} 门`);
  if (courses.length) {
    const cid = courses[0].course_id;
    try {
      const s = await api("/scores/sync", { method: "POST", body: { course_id: cid } });
      log.push(`成绩：总分 ${s.total_score ?? "—"}`);
    } catch (e) { log.push(`成绩：失败（${e.message}）`); }
    try {
      const t = await api("/tasks/sync", { method: "POST", body: { course_id: cid } });
      log.push(`任务：${t.length} 项`);
    } catch (e) { log.push(`任务：失败（${e.message}）`); }
    try {
      const p = await api("/progress/sync", { method: "POST", body: { course_id: cid } });
      log.push(`进度：${p.percent ?? "—"}%`);
    } catch (e) { log.push(`进度：失败（${e.message}）`); }
  }
  await refreshAll();
  return log.join("\n");
}

async function refreshAll() {
  await loadAccounts();
  await loadOverview();
  await loadCourses();
  await loadTasks();
}

/* ------------------------------------------------------------------ 一键刷课 */
/* 全部状态都来自后端 /api/runs，前端不自己编进度。 */

const RUN_TEXT = {
  ready: "等待确认", running: "正在执行", paused: "已暂停",
  done: "已完成", failed: "失败", cancelled: "已取消", checking: "正在检查任务",
};

const run = {
  id: null, data: null, timer: null, courseId: null, courseName: "",
  activeRun: null, confirming: null, submitting: false,
  target: 90,        // 达标线：90 = 只需达标；100 = 连已达标的也重做刷满分
};

function runAccount() {
  if (!state.active) throw new Error("还没有账号，请先扫码添加");
  return state.active.id;
}

function showRunDrawer(show) {
  $("#runDrawer").classList.toggle("show", !!show);
}

async function openRunDrawer(course) {
  run.courseId = course.course_id;
  run.courseName = course.name || course.course_id;
  $("#runCourseName").textContent = run.courseName;
  showRunDrawer(true);
  resetRunPanel();
  try {
    const aid = runAccount();
    const existing = await api(`/runs/active?account_id=${aid}`);
    if (existing && existing.course_id === run.courseId &&
        existing.state !== "done" && existing.state !== "cancelled" &&
        Number((existing.summary || {}).target || 0) === run.target) {
      attachRun(existing);
      return;
    }
    await doPrecheck(run.courseId);
  } catch (e) {
    setRunState("failed", e.message);
    renderRunFoot("failed");
    toast(e.message, "err");
  }
}

function resetRunPanel() {
  stopRunPoll();
  run.id = null; run.data = null; run.confirming = null; run.submitting = false;
  $("#runStats").innerHTML = "";
  $("#runItems").innerHTML = "";
  $("#runExams").innerHTML = "";
  $("#runExams").hidden = true;
  $("#runExamHead").hidden = true;
  $("#runReviewBtn").hidden = true;
  $("#runLogs").innerHTML = "";
  $("#runItemsHint").textContent = "—";
  $("#runExamHint").textContent = "—";
  $("#runLogsHint").textContent = "—";
  $("#runProgress").hidden = true;
  $("#runFoot").innerHTML = "";
  setRunState("checking", "正在读取课程知识点与题库");
}

function setRunState(key, sub) {
  const dot = $("#runDot");
  dot.className = "run-dot " + key;
  $("#runStateText").textContent = RUN_TEXT[key] || key;
  $("#runStateSub").textContent = sub || "";
  const pill = $("#runStatePill");
  pill.hidden = false;
  pill.className = "pill " + ({
    ready: "amber", running: "", paused: "amber",
    done: "green", failed: "red", cancelled: "gray", checking: "gray",
  }[key] || "gray");
  pill.textContent = RUN_TEXT[key] || key;
}

async function doPrecheck(courseId) {
  run.confirming = null;
  setRunState("checking", run.target >= 100
    ? "按满分目标重算，已达标的也要重做"
    : "正在读取知识点、试卷与题库覆盖");
  $("#runFoot").innerHTML = "";
  // 换目标会重新预检：先把上一条还没开始的运行取消，免得 ready 越堆越多
  if (run.id && run.data && run.data.state === "ready") {
    try {
      await api(`/runs/${run.id}/cancel`,
        { method: "POST", body: { account_id: runAccount() } });
    } catch { /* 清理失败不影响新预检 */ }
  }
  try {
    const data = await api("/runs/precheck", {
      method: "POST",
      body: { account_id: runAccount(), course_id: courseId, target: run.target },
    });
    attachRun(data);
  } catch (e) {
    setRunState("failed", e.message);
    $("#runStatePill").hidden = true;
    run.data = null;
    renderRunFoot("failed");
    toast(e.message, "err");
  }
}

/** 手动触发一次成绩复核（只读：只重查任务状态与成绩接口，不会开考/交卷） */
async function triggerReview() {
  if (!run.id) return;
  const btn = $("#runReviewBtn");
  btn.disabled = true;
  const label = btn.textContent;
  btn.textContent = "复核中…";
  try {
    const res = await api(`/runs/${run.id}/review`, {
      method: "POST", body: { account_id: runAccount() },
    });
    const msg = res.scored ? `复核通过 ${res.scored} 场，已计入课程成绩`
      : res.error ? "复核时接口异常，稍后自动重试"
      : "仍未入账，稍后自动重试";
    toast(msg, res.scored ? "ok" : "");
    const data = await api(`/runs/${run.id}?account_id=${runAccount()}`);
    attachRun(data);
  } catch (e) {
    toast(e.message, "err");
  } finally {
    btn.disabled = false;
    btn.textContent = label;
  }
}

function attachRun(data) {
  run.id = data.id;
  run.data = data;
  run.courseName = data.course_name || run.courseName;
  $("#runCourseName").textContent = run.courseName;
  renderRun();
  if (data.state === "running") startRunPoll();
  else stopRunPoll();
}

function startRunPoll() {
  stopRunPoll();
  run.timer = setInterval(async () => {
    if (!run.id) return;
    try {
      const data = await api(`/runs/${run.id}?account_id=${runAccount()}`);
      attachRun(data);
    } catch (e) { /* 轮询失败不打断界面，下一轮继续 */ }
  }, 1500);
}

function stopRunPoll() {
  if (run.timer) clearInterval(run.timer);
  run.timer = null;
}

function renderRun() {
  const d = run.data;
  if (!d) return;
  const c = d.counts || {};
  const s = d.summary || {};
  setRunState(d.state, d.message || "");

  const stats = [
    ["可执行", fmtNum(s.pending, 0), "知识点"],
    ["已完成", `${c.done || 0}/${d.total || 0}`, "本轮"],
    ["跳过", fmtNum(c.skipped, 0), "不猜答案"],
    ["失败", fmtNum(c.failed, 0), "见原因"],
    ["题库覆盖", `${fmtNum(s.coverage, 1)}%`, `${s.questions_covered || 0}/${s.questions_total || 0} 题`],
  ];
  // 考试任务单独出卡片：发现 / 可参加 / 已完成 / 跳过，跟知识点共用同一条进度
  if (s.exam_total) {
    stats.push(
      ["考试发现", `${fmtNum(s.exam_total, 0)} 场`, `覆盖 ${fmtNum(s.exam_types, 0)} 种类型`],
      ["可参加", `${fmtNum(s.exam_ready, 0)} 场`, "本次会执行"],
      ["考试已完成", `${fmtNum(s.exam_done, 0)} 场`, "已计分不重刷"],
      ["考试跳过", `${fmtNum(s.exam_skipped, 0)} 场`, `失败 ${fmtNum(s.exam_failed, 0)}`],
    );
  }
  if (c.unconfirmed) {
    stats.push(["待确认", fmtNum(c.unconfirmed, 0), "已交卷待入账"]);
  }
  $("#runStats").innerHTML = stats.map(([k, v, sub]) => `
    <div class="run-stat"><span>${k}</span><b>${v}</b><small>${escapeHtml(sub)}</small></div>
  `).join("");

  const showBar = ["running", "paused", "done", "failed"].includes(d.state);
  $("#runProgress").hidden = !showBar;
  $("#runBar").style.width = Math.max(2, d.progress || 0) + "%";

  renderRunItems(d.items || []);
  renderRunLogs(d.logs || []);
  renderRunFoot(d.state);
}

const ITEM_TEXT = {
  pending: "待执行", running: "进行中", done: "已完成",
  skipped: "跳过", failed: "失败", unconfirmed: "待确认",
};

// 平台 examStatus 的中文（答题页枚举）
const EXAM_STATUS_TEXT = {
  1: "未开始", 2: "重做", 3: "作答中", 4: "已交卷待批阅",
  5: "已批阅", 6: "成绩已发布", 7: "进行中", 8: "已结束", 9: "未提交",
};

const STATE_PILL = {
  done: "green", failed: "red", unconfirmed: "amber", running: "",
};

function renderRunItems(items) {
  renderExamItems(items.filter((i) => i.kind === "exam"));
  renderPointItems(items.filter((i) => i.kind !== "exam"));
}

/** 考试区：名称 / 任务状态 / 试卷分数 / 是否计入课程成绩 / 题库匹配率 / 待确认原因 */
function renderExamItems(exams) {
  const box = $("#runExams");
  const head = $("#runExamHead");
  if (!box) return;
  box.innerHTML = "";
  if (!exams.length) {
    box.hidden = true;
    if (head) head.hidden = true;
    return;
  }
  box.hidden = false;
  if (head) head.hidden = false;

  const booked = exams.filter((e) => e.state === "done").length;
  const pending = exams.filter((e) => e.state === "unconfirmed").length;
  $("#runExamHint").textContent =
    `${exams.length} 场 · 已计分 ${booked}` + (pending ? ` · 待确认 ${pending}` : "");
  const btn = $("#runReviewBtn");
  if (btn) btn.hidden = !pending || !run.id;

  exams.forEach((it) => {
    const after = it.after || {};
    const before = it.before || {};
    const phase = after.phase || before.phase || ITEM_TEXT[it.state] || it.state;
    const stText = EXAM_STATUS_TEXT[before.exam_status] || "—";
    const scoreText = (after.score != null && after.total != null)
      ? `${fmtNum(after.score, 0)}/${fmtNum(after.total, 0)}`
      : (before.total_score ? `—/${fmtNum(before.total_score, 0)}` : "—");
    const matchText = after.match_rate != null
      ? `${fmtNum(after.match_rate, 0)}%（${after.covered || 0}/${after.questions || 0} 题）`
      : "—";
    const bookedText = (after.scored === true || it.state === "done")
      ? "已计入课程成绩"
      : it.state === "unconfirmed" ? "尚未确认入账" : "未计入";

    const row = document.createElement("div");
    row.className = "run-item " + it.state;
    const reason = it.reason
      ? `<small class="${it.state === "failed" ? "run-reason" : "run-note"}">${escapeHtml(it.reason)}</small>`
      : "";
    row.innerHTML = `
      <div class="run-item-main">
        <b>${escapeHtml(it.title)}</b>
        <small>${escapeHtml(it.subtitle || "")} · 平台状态 ${escapeHtml(stText)}</small>
        <small>试卷分数 ${scoreText} · 题库匹配 ${matchText} · ${bookedText}</small>
        ${reason}
      </div>
      <span class="pill ${STATE_PILL[it.state] ?? "gray"}">${escapeHtml(phase)}</span>`;
    box.appendChild(row);
  });
}

/** 知识点区（原有渲染，只把考试项排除掉） */
function renderPointItems(items) {
  const box = $("#runItems");
  box.innerHTML = "";
  const done = items.filter((i) => i.state === "done").length;
  $("#runItemsHint").textContent = `${items.length} 项 · 已完成 ${done}`;
  if (!items.length) {
    box.innerHTML = '<div class="run-empty">没有待执行的知识点</div>';
    return;
  }
  items.forEach((it) => {
    const after = it.after || {};
    const before = it.before || {};
    const row = document.createElement("div");
    row.className = "run-item " + it.state;
    const isStudy = it.kind === "study";
    let line;
    if (isStudy) {
      // 学习进度项：显示 studyProgress 而非掌握度
      const sFrom = before.schedule == null ? "—" : fmtNum(before.schedule, 0);
      const sTo = after.schedule_after == null ? "" : ` → ${fmtNum(after.schedule_after, 0)}`;
      const res = after.resources ? ` · ${after.done || 0}/${after.resources} 资源` : "";
      line = `进度 ${sFrom}${sTo}${res}`;
    } else {
      // 平台的"已掌握"有两种表达：给百分比（97/98），或直接不给百分比（mastered=true）
      const mFrom = before.mastery == null ? "—" : fmtNum(before.mastery, 0);
      const mTo = after.mastered ? " → 已掌握"
        : (after.mastery == null ? "" : ` → ${fmtNum(after.mastery, 0)}`);
      const mText = (before.mastered && !after.mastered) ? "已掌握" : `掌握 ${mFrom}${mTo}`;
      // 执行轮次 + 本轮作答时长：冲满分时同一个点可能要刷 2~3 轮
      const rnd = after.round ? ` · 第 ${after.round} 轮` : "";
      const spent = after.answer_seconds ? ` · 作答 ${fmtNum(after.answer_seconds, 0)}s` : "";
      line = mText + rnd + spent;
    }
    const reason = it.reason ? `<small class="run-reason">${escapeHtml(it.reason)}</small>` : "";
    const qText = (!isStudy && it.questions) ? ` · ${it.questions} 题` : "";
    row.innerHTML = `
      <div class="run-item-main">
        <b>${escapeHtml(it.title)}</b>
        <small>${escapeHtml(it.subtitle || "")}${qText}
          · ${line}</small>
        ${reason}
      </div>
      <span class="pill ${STATE_PILL[it.state] ?? "gray"}">${ITEM_TEXT[it.state] || it.state}</span>`;
    box.appendChild(row);
  });
}

function renderRunLogs(logs) {
  const box = $("#runLogs");
  box.innerHTML = "";
  $("#runLogsHint").textContent = logs.length ? `${logs.length} 条` : "—";
  if (!logs.length) {
    box.innerHTML = '<div class="run-empty">暂无日志</div>';
    return;
  }
  logs.slice(0, 40).reverse().forEach((l) => {
    const el = document.createElement("div");
    el.className = "run-log " + (l.level || "info");
    el.innerHTML = `<time>${shortTime(l.ts)}</time><span>${escapeHtml(l.message)}</span>`;
    box.appendChild(el);
  });
  box.scrollTop = box.scrollHeight;   // 新日志在底部，自动跟着滚
}

function renderRunFoot(state) {
  const foot = $("#runFoot");
  if (run.confirming) {
    foot.innerHTML = `
      <div class="run-confirm">
        <b>${escapeHtml(run.confirming.title)}</b>
        <p>${escapeHtml(run.confirming.desc)}</p>
        <div class="run-confirm-actions">
          <button class="btn" data-run="abort-confirm">返回</button>
          <button class="btn primary" data-run="confirm">${escapeHtml(run.confirming.ok)}</button>
        </div>
      </div>`;
    bindRunButtons();
    return;
  }
  const btns = {
    ready: `<button class="btn" data-run="cancel">取消运行</button>
            <button class="btn primary" data-run="ask-start">开始执行</button>`,
    running: `<button class="btn" data-run="cancel">取消运行</button>
              <button class="btn" data-run="pause">暂停</button>`,
    paused: `<button class="btn" data-run="cancel">取消运行</button>
             <button class="btn primary" data-run="ask-resume">继续执行</button>`,
    done: `<button class="btn" data-run="close">关闭</button>
           <button class="btn primary" data-run="recheck">重新检查</button>`,
    failed: `<button class="btn" data-run="close">关闭</button>
             <button class="btn primary" data-run="ask-resume">重试剩余项</button>
             <button class="btn" data-run="recheck">重新检查</button>`,
    cancelled: `<button class="btn" data-run="close">关闭</button>
                <button class="btn primary" data-run="recheck">重新检查</button>`,
  }[state] || "";
  foot.innerHTML = btns;
  bindRunButtons();
}

function bindRunButtons() {
  $$("[data-run]", $("#runFoot")).forEach((b) => {
    b.addEventListener("click", () => runAction(b.dataset.run));
  });
}

async function runAction(act) {
  if (run.submitting) return;
  const d = run.data || {};
  const aid = runAccount();
  try {
    if (act === "close") { showRunDrawer(false); loadCourses(); return; }
    if (act === "recheck") { await doPrecheck(run.courseId); return; }
    if (act === "abort-confirm") { run.confirming = null; renderRunFoot(d.state); return; }

    if (act === "ask-start" || act === "ask-resume") {
      const n = (d.summary || {}).pending || 0;
      const target = (d.summary || {}).target || 90;
      run.confirming = {
        title: act === "ask-start" ? "确认开始执行？" : "确认继续执行？",
        desc: `将向平台真实写入：掌握度（开卷 → 逐题保存 → 交卷，目标 ${target}）`
              + ` + 学习进度（刷完知识点下的视频与资料）。`
              + `本轮待执行 ${n} 个知识点，会改动平台上的作答记录、掌握度与学习进度；`
              + `题库没有覆盖的题目会自动跳过，不会猜答案。`,
        ok: act === "ask-start" ? "确认执行" : "确认继续",
        next: act === "ask-start" ? "start" : "resume",
      };
      renderRunFoot(d.state);
      return;
    }

    run.submitting = true;
    const foot = $("#runFoot");
    foot.style.opacity = ".6";

    if (act === "confirm") {
      const next = run.confirming.next;
      run.confirming = null;
      const path = next === "start" ? "start" : "resume";
      const data = await api(`/runs/${run.id}/${path}`, {
        method: "POST", body: { account_id: aid, confirm: true },
      });
      attachRun(data);
      toast(next === "start" ? "已开始执行" : "已继续执行", "ok");
      loadCourses();
    } else if (act === "pause") {
      const data = await api(`/runs/${run.id}/pause`, {
        method: "POST", body: { account_id: aid },
      });
      toast("已请求暂停，当前知识点结束后停下");
      attachRun(data);
    } else if (act === "cancel") {
      if (!confirm("取消这次运行？已写入平台的内容不会回滚。")) return;
      const data = await api(`/runs/${run.id}/cancel`, {
        method: "POST", body: { account_id: aid },
      });
      attachRun(data);
      loadCourses();
    }
  } catch (e) {
    toast(e.message, "err");
  } finally {
    run.submitting = false;
    const foot2 = $("#runFoot");
    if (foot2) foot2.style.opacity = "";
  }
}

/* 页面刷新后恢复：当前账号有未完成的运行就直接接着显示 */
async function restoreActiveRun() {
  if (!state.active) return;
  try {
    const active = await api(`/runs/active?account_id=${state.active.id}`);
    run.activeRun = active;
    renderCourseBadges();
    if (active && (active.state === "running" || active.state === "paused")) {
      run.courseId = active.course_id;
      run.courseName = active.course_name || "";
      $("#runCourseName").textContent = run.courseName || active.course_id;
      showRunDrawer(true);
      attachRun(active);
    }
  } catch { /* 没有运行记录时忽略 */ }
}

function renderCourseBadges() {
  const a = run.activeRun;
  $$("[data-run-course]").forEach((btn) => {
    const cid = btn.dataset.runCourse;
    const card = btn.closest(".course-card");
    const label = btn.querySelector(".run-btn-text");
    if (!label) return;
    if (a && a.course_id === cid && a.state === "running") {
      label.textContent = "执行中…";
      btn.classList.add("running");
    } else if (a && a.course_id === cid && (a.state === "paused" || a.state === "ready")) {
      label.textContent = "继续刷课";
      btn.classList.add("running");
    } else {
      label.textContent = "一键刷课";
      btn.classList.remove("running");
    }
    if (card) card.classList.toggle("has-run", !!(a && a.course_id === cid));
  });
}


/* ------------------------------------------------------------------ 转义 */
function escapeHtml(str) {
  return String(str == null ? "" : str).replace(/[&<>"']/g, (s) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[s]));
}

/* ------------------------------------------------------------------ WebSocket */
let ws = null;

/* 本地服务状态行：系统信息与 WebSocket 状态合并显示，避免互相覆盖 */
function renderServiceLine() {
  const el = $("#serviceLine");
  if (!el) return;
  if (state.wsOk) {
    el.textContent = "本地服务已连接 · 数据不出本机" + (state.sysText ? " · " + state.sysText : "");
  } else {
    el.textContent = state.sysText || "连接已断开，正在重连…";
  }
}

function connectWs() {
  const proto = location.protocol === "https:" ? "wss" : "ws";
  ws = new WebSocket(`${proto}://${location.host}/api/ws`);
  ws.onopen = () => {
    state.wsOk = true;
    $("#wsDot").classList.add("on");
    renderServiceLine();
  };
  ws.onclose = () => {
    state.wsOk = false;
    $("#wsDot").classList.remove("on");
    renderServiceLine();
    setTimeout(connectWs, 5000);
  };
  ws.onerror = () => { try { ws.close(); } catch {} };
  ws.onmessage = (ev) => {
    let msg;
    try { msg = JSON.parse(ev.data); } catch { return; }
    if (msg.event === "log") {
      pushLog(msg);
    } else if (msg.event === "login") {
      if (state.login.sid === msg.session_id) applyLoginStatus(msg);
    } else if (msg.event === "accounts_changed") {
      loadAccounts();
    } else if (msg.event === "run" && run.id && msg.run_id === run.id) {
      // 状态变化（开跑 / 暂停 / 收尾）立刻拉一次，不等轮询
      api(`/runs/${run.id}?account_id=${runAccount()}`).then(attachRun).catch(() => {});
    } else if (msg.event === "run_log" && run.id && msg.run_id === run.id) {
      pushRunLog(msg);
    } else if (msg.event === "ping") {
      /* 心跳，忽略 */
    }
  };
}

/* ------------------------------------------------------------------ 启动 */
function bindEvents() {
  $$(".nav-item").forEach((b) => b.addEventListener("click", () => showPage(b.dataset.page)));
  $$("[data-go]").forEach((b) => b.addEventListener("click", (e) => {
    e.preventDefault();
    showPage(b.dataset.go);
  }));

  $("#accountTrigger").addEventListener("click", (e) => {
    e.stopPropagation();
    $("#accountMenu").classList.toggle("open");
  });
  document.addEventListener("click", (e) => {
    if (!e.target.closest(".account-switch")) $("#accountMenu").classList.remove("open");
  });

  ["#quickAdd", "#menuAdd", "#addFromAccounts"].forEach((sel) => {
    const el = $(sel);
    if (el) el.addEventListener("click", openQrModal);
  });
  $("#closeModal").addEventListener("click", closeQrModal);
  $$("#loginModes .login-mode").forEach((b) => {
    b.addEventListener("click", () => setLoginMode(b.dataset.mode));
  });
  $("#pwdLoginBtn").addEventListener("click", submitPasswordLogin);
  $("#tokenLoginBtn").addEventListener("click", submitTokenLogin);
  $("#oauthOpenBtn").addEventListener("click", startOAuth);
  $("#tokenInput").addEventListener("keydown", (e) => {
    if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) {
      e.preventDefault();
      submitTokenLogin();
    }
  });
  $("#pwdCaptchaImg")?.addEventListener("click", loadCaptcha);
  $$("#pwdSub button").forEach((b) => {
    b.addEventListener("click", () => setPwdMode(b.dataset.sub));
  });
  $("#pwdSchool").addEventListener("input", (e) => {
    clearTimeout(state.login.schoolTimer);
    const kw = e.target.value;
    state.login.schoolTimer = setTimeout(() => searchSchools(kw), 280);
  });
  [$("#pwdAccount"), $("#pwdPassword")].forEach((el) => {
    el.addEventListener("keydown", (e) => {
      if (e.key === "Enter") { e.preventDefault(); submitPasswordLogin(); }
    });
  });
  $("#cancelModal").addEventListener("click", closeQrModal);
  $("#qrModal").addEventListener("click", (e) => {
    if (e.target === $("#qrModal")) closeQrModal();
  });
  $("#refreshQr").addEventListener("click", () => {
    const active = $$("#platformTabs .platform-tab.active")[0];
    startLogin(active ? active.dataset.code : "zhihuishu");
  });
  $("#toPwdMode").addEventListener("click", () => setLoginMode("password"));

  $("#syncCourses").addEventListener("click", syncCourses);
  $("#syncScores").addEventListener("click", syncScores);
  $("#syncTasks").addEventListener("click", syncTasks);
  $("#refreshLogs").addEventListener("click", loadLogs);
  $("#makeBackup").addEventListener("click", () => runTool("backup"));
  $("#runReviewBtn").addEventListener("click", triggerReview);
  $("#runClose").addEventListener("click", () => {
    showRunDrawer(false);
    stopRunPoll();
    loadCourses();
  });
  $("#runDrawer").addEventListener("click", (e) => {
    if (e.target === $("#runDrawer")) {
      showRunDrawer(false);
      stopRunPoll();
      loadCourses();
    }
  });
  // 目标切换：达标 90（只做没达标的）/ 满分 100（已达标的也重做）
  $$("#runTargetSeg button").forEach((b) => {
    b.addEventListener("click", () => {
      const t = Number(b.dataset.target);
      if (t === run.target) return;
      run.target = t;
      $$("#runTargetSeg button").forEach((x) => x.classList.toggle("on", x === b));
      const st = run.data && run.data.state;
      if (st === "running" || st === "paused") {
        toast("运行中不能改目标，先取消本条运行");
        return;
      }
      doPrecheck(run.courseId);
    });
  });
  $("#quickSyncAll").addEventListener("click", async () => {
    try {
      const r = await syncAll();
      toast("同步完成", "ok");
      $("#toolConsole").textContent = r;
    } catch (e) { toast(e.message, "err"); }
  });

  $$("[data-tool]").forEach((b) => b.addEventListener("click", () => runTool(b.dataset.tool)));

  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      $("#accountMenu").classList.remove("open");
      if ($("#qrModal").classList.contains("show")) closeQrModal();
    }
  });
}

async function boot() {
  bindEvents();
  connectWs();
  try {
    state.system = await api("/system");
    state.sysText = `v${state.system.version} · ${state.system.host}:${state.system.port}`;
  } catch { /* 离线时保持占位文案 */ }
  renderServiceLine();
  await loadAccounts();
  // 登录态自检放在最前面提示：令牌过期时后面所有页面都会是空的，
  // 先告诉用户原因，比让他一页页翻着找问题好。
  await checkTokenAlerts();
  await loadOverview();
  await loadCourses();
  await loadTasks();
  await restoreActiveRun();
  loadBackups();
  loadSettings();
  const fromHash = (location.hash || "").replace("#", "");
  showPage(PAGE_NAMES[fromHash] ? fromHash : "overview");
}

/** 启动时的登录态播报：过期要醒目，临期要提醒，正常就安静。 */
async function checkTokenAlerts() {
  if (!state.accounts.length) return;
  const expired = state.accounts.filter((a) => (a.token || {}).state === "expired");
  const expiring = state.accounts.filter((a) => (a.token || {}).state === "expiring");

  if (expired.length) {
    const names = expired.map((a) => a.label).join("、");
    toast(`${names} 登录已过期，请重新扫码`, "err");
    // 顺手看看有没有被打断的运行，能恢复的就直接说清楚怎么恢复
    for (const a of expired) {
      try {
        const r = await api(`/auth/resumable?account_id=${encodeURIComponent(a.id)}`);
        if ((r.runs || []).length) {
          toast(`${a.label} 有 ${r.runs.length} 条运行被打断，扫码后点「继续」可接着跑`, "");
          break;
        }
      } catch { /* 提示失败不影响主流程 */ }
    }
  } else if (expiring.length) {
    const names = expiring.map((a) => `${a.label}（剩 ${fmtNum((a.token || {}).remaining_hours, 1)} 小时）`).join("、");
    toast(`${names} 登录即将过期`, "warn");
  }
}

/** 重新扫码成功后：清理熔断并提示可恢复的运行。 */
async function afterRelogin(accountId) {
  if (!accountId) return;
  try {
    const r = await api(`/auth/resumable?account_id=${encodeURIComponent(accountId)}`);
    if ((r.runs || []).length) {
      toast(`登录已恢复，有 ${r.runs.length} 条运行可以继续`, "ok");
    }
  } catch { /* 忽略 */ }
}

document.addEventListener("DOMContentLoaded", boot);
