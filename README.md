# CoursePilot — 智慧树 / 知到本地学习控制台

一个只跑在本机的智慧树学习控制台：一个进程、一个数据库、一个浏览器页面，
不依赖云服务器，不依赖 Agent，不依赖外部大模型 API。

> 本开源版只带 **智慧树 / 知到** 一个平台，不含任何账号、令牌、课程数据和题库。
> 首次启动会自动建库，`data/` 下的所有内容都是你自己跑出来的本地数据，
> 不要提交到 Git。

## 基本信息

- 语言 / 栈：Python 3.12 / 3.13 + FastAPI + SQLite + 原生 JavaScript（无前端构建步骤）
- 运行地址：`http://127.0.0.1:8787`（仅本机回环，局域网不可达）
- 依赖：`fastapi`、`uvicorn`、`requests`、`pycryptodome`（见 `requirements.txt`）
- 许可证：MIT（见 `LICENSE`）
- 平台：Windows 为主（凭据用 Windows DPAPI 加密）；macOS / Linux 可跑，
  凭据加密会退化为 AES-GCM + 本地密钥文件 `data/.master.key`，
  该文件只放本机，绝不要提交

## 来源说明：用了 fuckZHS

智慧树协议底座来自开源项目 **fuckZHS**（MIT 协议，作者 VermiIIi0n）：

- https://github.com/VermiIIi0n/fuckZHS

fuckZHS 已经跑通的部分，本项目只做封装，不改上游逻辑，包括：

- 扫码登录三接口（`getLoginQrImg` → `getLoginQrInfo` → `login` 落地 Cookie）
- 业务 POST 的 AES-CBC + `dateFormate` 信封，所用密钥取自智慧树官方前端 bundle，
  不是自己编的
- `CASLOGC` 里解析身份（`realName` / `userId` / `uuid` / `headPic`）

CoursePilot 在这之上加的东西，主要是 fuckZHS 原版没有的：

- 掌握度（mastery）统计与知识点测验规划
- Web 控制台：多账号、课程 / 成绩 / 任务同步、成绩构成与排名、运行记录
- 一键执行器：预检（precheck）→ 规划（planner）→ 执行（executor）→ 复核（review），
  支持暂停 / 恢复 / 取消，登录过期打断的运行扫码后可继续
- 令牌生命周期管理：`jt-cas` 是 24 小时 JWT，无刷新接口，
  提前预警、过期必须重新扫码，不假装能续期
- 凭据加密存储（DPAPI / AES-GCM）、本地备份、WebSocket 实时日志

如果你只想要命令行刷课，直接用 fuckZHS 更轻；如果你想要一个能看进度、
能管多个账号、能在浏览器里点一点的本地控制台，再看 CoursePilot。

## 功能

- **登录**：扫码登录（推荐）；账号密码登录，手机号通道，或学号 + 学校通道
  （学校列表走平台接口检索，进程内缓存一天）
- **同步**：课程列表、成绩（含权重、排名、历史快照）、学习任务、学习进度 / 掌握度
- **总览**：总分、掌握度均值、学习进度、课程数，近期任务，快捷同步
- **一键执行**：按课程生成任务清单再执行，分三类
  - `study`：视频 / 学习任务，按平台进度接口推进
  - `quiz`：知识点测验，答案只来自你自己提供的本地题库
    （`CP_BANK_DIR`，见下），题库缺失就标“题库缺失”，不猜答案
  - `exam`：考试任务，只做平台 `examStatus` + 时间窗判定为可参加的，
    已完成 / 不可参加的直接跳过并写明原因
- **成绩分析**：平台返回的原始分值、权重与排名，只做展示与历史快照，不改写
- **多账号**：每个账号独立保存登录态，切换账号不覆盖其他账号的 Cookie，
  凭据加密后存本地 SQLite，库里不含明文
- **安全与可恢复**：登录态 24 小时过期预警；401 熔断，登录失效后不再继续派发任务；
  进程被杀时进行中的运行会降级为暂停态；一键备份在数据中心里做
- **运行记录**：登录、同步、执行、接口异常都记日志，WebSocket 实时推到页面

不做的事：不自动识别验证码，不提供题库，不帮你注册账号，
不绕过平台的考试次数与时间窗限制。

## 快速开始

```bat
:: 1. 安装依赖（Python 3.12 / 3.13）
pip install -r requirements.txt

:: 2. 启动（二选一）
start.bat
:: 或
python -m app.main
```

启动后浏览器自动打开 `http://127.0.0.1:8787`。
首次启动会自动建库、建目录、写入平台清单。

### 环境变量（可选）

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `CP_HOST` | `127.0.0.1` | 监听地址，别改成 `0.0.0.0` |
| `CP_PORT` | `8787` | 监听端口 |
| `CP_BANK_DIR` | （空） | 本地题库目录，里面放 `*.json`；不设就用 `data/questions/` |
| `CP_TOKEN_WARN_HOURS` | `2` | 令牌剩余不足这么多小时就提示即将过期 |
| `CP_AUTOLOGIN` | （开启） | 设为 `0` 关闭“保存过密码的账号自动重登”守护 |

## 使用教学

### 1. 添加账号

打开页面点右上角「添加账号」，选「扫码登录」，手机扫二维码确认。
扫码成功后凭据经 DPAPI 加密写入本地数据库，浏览器端拿不到任何 Cookie。

也可以用「账号密码登录」：手机号 + 密码，或切到「学号 + 学校」，
输入学校名搜索出学校再填学号和密码。默认不保存密码；
勾选保存后密码同样 DPAPI 加密，只在令牌过期时自动重登一次，
失败立即停止并提示人工处理。

注意：智慧树令牌只有 24 小时，没有刷新接口。
页面启动时会自检每个账号剩多久，过期就重新扫码，断掉的运行扫码后可继续。

### 2. 同步课程、成绩、任务

进「课程管理」点同步课程，再到「成绩分析」「学习任务」同步成绩和任务。
所有数字都以最近一次成功同步为准，同步失败先看「运行记录」里的接口报错，
别反复点。

### 3. 跑一键执行

1. 在课程页选一门课，点预检（precheck），先看任务清单：
   哪些要做、哪些已达标跳过、哪些题库缺失、哪些考试不可参加，
   原因都会写清楚。
2. 确认清单没问题再点开始。执行中可以暂停 / 恢复 / 取消。
3. 跑完去「运行记录」和成绩页复核：进度、掌握度、成绩快照是不是真的变了。
   考试类任务跑完后还有自动复核，会接着确认成绩是否落库。

### 4. 本地题库（可选，不含在本仓库）

知识点测验的答案只来自你自己的本地题库，二选一：

```bat
:: 方式一：环境变量
set CP_BANK_DIR=D:\your-bank\questions

:: 方式二：放进项目里（该目录在 .gitignore 里，不会提交）
CoursePilot\data\questions\*.json
```

没有题库也能跑视频 / 学习任务，测验类会标成题库缺失，不会瞎猜。

### 5. 备份

「数据中心」里点立即备份，会在 `data/backups/` 留一份数据库副本。
换电脑、重装前先备份，`data/` 整个目录拷走就能恢复。

## Web 化是怎么实现的

```
浏览器 ── HTTP / WebSocket ── FastAPI (app/main.py, 127.0.0.1:8787)
  web/index.html              app/api.py        26 个 REST + 1 个 WebSocket
  web/assets/app.js           app/services.py   账号 / 课程 / 成绩 / 任务 / 进度服务
  web/assets/app.css          app/runner/       planner → executor → review
  （原生 JS，无构建）          app/platforms/    适配器：base.py 契约 + zhihuishu.py
                              app/db.py         SQLite：data/coursepilot.db
                              app/security.py   DPAPI / AES-GCM 凭据加密
                              app/token.py      jt-cas 解析与过期判定（只解析，不验签）
```

- **前端**：`web/index.html` 是单页应用骨架（总览 / 课程管理 / 账号管理 /
  成绩分析 / 学习任务 / 本地工具箱 / 数据中心 / 运行记录 / 设置，
  共 9 个页面区块 + 扫码弹窗），`web/assets/app.js` 做路由、接口调用、
  WebSocket 推送，`app.css` 是整套视觉样式。没有 npm，没有构建，
  改完刷新就能看到。
- **后端**：`app/main.py` 装配 FastAPI，`app.include_router(api.router)`，
  静态资源挂在 `/assets`，首页是 `web/index.html`。
  每次启动先 `ensure_dirs()` + `init_db()`，把上次被杀时还停在 running 的
  运行降级为 paused，再恢复考试复核线程和自动登录守护。
- **接口层**：`app/api.py` 是全部 HTTP 接口，`/api/health`、`/api/system`、
  `/api/platforms`、`/api/accounts*`、`/api/courses*`、`/api/scores*`、
  `/api/tasks*`、`/api/progress*`、`/api/runs*`、`/api/logs`、`/api/backup`，
  加一个 WebSocket `/api/ws` 推运行日志。平台侧业务错误统一由
  `PlatformError` 处理成 400 + `{message, kind}`，前端直接展示。
- **适配器**：`app/platforms/base.py` 定义统一契约（`start_login` /
  `poll_login` / `refresh_session` / `get_account_info` / `get_courses` /
  `get_course_scores` / `get_tasks` / `get_learning_progress`），
  每条接口都显式带该账号自己的 credential，适配器内部不用全局 Cookie。
  新平台 = 新建一个子类 + 在 `app/platforms/__init__.py` 注册，
  不用改 API 层和前端。`app/platforms/zhihuishu.py` 是智慧树实现，
  登录、课程、成绩、任务、进度、知识点、考试 API 都在里面。
- **执行器**：`app/runner/planner.py` 先把一门课规划成任务清单
  （`study` / `quiz` / `exam` 三类，全部知识点都进清单，达标的标 skipped），
  `app/runner/executor.py` 按清单逐条执行，`app/runner/review.py` 事后复核，
  `app/runner/store.py` 落库运行与逐条结果，`app/runner/service.py` 做预检
  与登录态门禁。执行是单线程顺序跑，不并排猛刷。
- **数据**：SQLite 一张库，`accounts` / `courses` / `score_snapshots` /
  `tasks` / `progress` / `runs` / `run_items` / `run_logs` 等表，
  结构与迁移都在 `app/db.py`。原始响应、标准化数据、历史快照、本地备份
  分层放在 `data/` 下，页面「数据中心」能看到分层。

## 目录结构

```
CoursePilot/
├─ app/
│  ├─ config.py            路径常量、监听地址、DPAPI 熵、二维码 TTL、题库目录
│  ├─ security.py          DPAPI 加解密、脱敏、指纹
│  ├─ db.py                SQLite 表结构、迁移与平台清单
│  ├─ events.py            运行日志 + WebSocket 广播
│  ├─ token.py             jt-cas 解析与过期判定（只解析，不验签）
│  ├─ auth_state.py        401 熔断状态（进程内）
│  ├─ services.py          登录会话管理、账号/课程/成绩/任务/进度服务
│  ├─ api.py               HTTP 接口层（REST + WebSocket）
│  ├─ main.py              FastAPI 应用装配、静态资源挂载
│  ├─ platforms/
│  │  ├─ base.py           适配器抽象契约 + 登录状态机常量
│  │  ├─ zhihuishu.py      智慧树 / 知到适配器
│  │  └─ __init__.py       适配器注册表（本版只注册智慧树）
│  └─ runner/
│     ├─ planner.py        任务清单规划（study / quiz / exam）
│     ├─ executor.py       按清单逐条执行
│     ├─ review.py         考试成绩复核
│     ├─ bank.py           本地题库读取
│     ├─ examcheck.py      考试可参加判定
│     ├─ autologin.py      保存过密码的账号自动重登守护
│     ├─ service.py        预检与登录态门禁
│     └─ store.py          运行与逐条结果落库
├─ web/
│  ├─ index.html           单页应用骨架（9 个页面区块 + 扫码弹窗）
│  └─ assets/
│     ├─ app.js            路由、接口调用、WebSocket
│     ├─ app.css           视觉样式
│     └─ favicon.svg
├─ tests/
│  ├─ test_core.py         单元测试：加密、Cookie、身份解析、账号隔离
│  └─ test_login_flow.py   登录闭环测试：扫码成功 → 落库 → 多账号隔离（不触网）
├─ data/                   本地数据（运行时生成，.gitignore 已排除）
│  └─ .gitkeep
├─ requirements.txt
├─ start.bat               Windows 双击启动
├─ LICENSE
└─ README.md
```

## 开发与测试

```bat
:: 单元测试（不触网）
python -m pytest tests/ -q

:: 语法检查
python -m compileall app tests
```

改适配器前先读 `app/platforms/base.py` 的契约；
改执行逻辑前先读 `app/runner/planner.py` 顶上的任务分类注释，
别把“跳过原因”和“失败”混在一起。

## 免责与使用提醒

- 本项目是个人学习与逆向研究用途的本地工具，请只用自己的账号，
  遵守智慧树平台规则与学校规定，不要拿去售卖、不要替别人刷课、
  不要把自己的账号密码发给别人。
- 平台接口随时可能变，登录、课程、成绩接口变了就同步失败，
  先看运行记录里的原始报错，再对着官方前端 bundle 核对，
  不要硬猜、不要反复重试撞限流。
- 令牌、密码、数据库、截图都在你本机 `data/` 里，
  推代码前确认 `.gitignore` 生效，`data/` 永远不要提交。
