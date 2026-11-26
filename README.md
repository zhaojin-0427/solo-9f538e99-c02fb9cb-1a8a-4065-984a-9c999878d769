# 会场字幕投屏系统 —— 含「上屏核对」

会场投屏掉线场景的字幕导播系统：导播页录入字幕并开播，独立投屏页预取字幕、按许可播出，支持断线续播、撤下字幕与重连；**会后补字幕前，导播可开始/结束一次「核对」，按开播后的时间查看一块投屏的实播文字、已确认空屏与待查时段**。

## 启动（Docker Compose）

```bash
docker compose up --build
# 导播页  http://localhost:8000/
# 投屏页  http://localhost:8000/screen
```

本地开发（无 Docker）：

```bash
pip install -r app/requirements.txt
python app/app.py          # 或 gunicorn --workers 1 --threads 16 --chdir app app:app
```

> 状态保存在单进程内存中，必须单 worker 运行（compose 的镜像默认 `--workers 1`）。

## 上屏核对（本次新增）

### 它如何记录

- 投屏页每 100ms 渲染一次，**每次渲染即一次绘制**。记录器只在「同一次打开投屏页」内配对两次相邻绘制：第二次绘制 `t2` 时，把区间 `[t1, t2)` 记成一条画面，**内容以前一次绘制时实际显示的文字为准**；前一次是空屏就记为「已确认空屏」（`text=null, blank=true`）。
- 每次打开/刷新页面生成新的 `page_id` 与空 outbox；**绝不跨页面实例配对**。刷新前尚未上报的积压随旧页面丢弃，刷新卸载到新页首次绘制之间没有任何记录，时间线上永久保留为「待查时段」。
- **在线时每秒上报** `POST /api/records`；模拟掉线后请求停止，记录在页面 outbox 中继续累积；点「模拟重连」立即把积压整批补报，服务端 ack 后才清 outbox。请求失败/重传不删 outbox。
- 服务端把全部记录按**到达顺序**做「只填空洞」的区间合并：先到的记录先确认画面，重叠的后到记录（含乱序、重传、同 cid 重发）**不能覆盖已确认画面**，只能补未覆盖的待查区间。
- 核对由导播在开播后「开始核对 / 结束核对」（`/api/checks/start`、`/api/checks/end`）。结束不依赖投屏在线：服务端立即按已收到的记录出结果，未覆盖区间即待查。**核对结束后晚到的记录仍会补入该核对起止之间的待查时段**，窗口外部分被裁剪。

### 导播页怎么看

「上屏核对」面板提供：

- 统计：核对区间、总时长、**实播文字**秒数/段数、**已确认空屏**秒数、**待查时段**秒数、确认覆盖率；
- 比例条 + 明细表：每一段的开播后时间、判定徽标（实播文字 / 已确认空屏 / 待查时段）与画面原文；
- 「台词上屏对照」：按录入文本逐条标记 ✓ 已上屏 / ✗ 未见记录；
- 每秒自动刷新；核对结束后仍继续轮询，重连补报会自动把红色斜纹待查块替换为绿/蓝确认块；
- 「历史核对」下拉可回看历次核对，晚到记录同样会补进所选核对。

### 推荐试演流程（掉线结束 → 重连补报 → 刷新）

1. 导播页录入一条宽时段字幕（如 `0–180s`），点「开播」；投屏页随即显示台词。
2. 导播页「开始核对」，等 2–3 秒，可见绿色实播文字段。
3. 投屏页点「模拟掉线」：右下角 HUD 显示「待报 N（掉线记录中）」，N 持续增长；约 5 秒许可到期后投屏清屏（HUD 仍在记录空屏）。
4. 导播页直接点「结束核对」：**无需投屏在线**，立刻看到结果——已上报部分为实播文字，掉线后未补报部分是红色「待查时段」。
5. 投屏页点「模拟重连」：积压立即补报，1–2 秒内导播页待查被填满，时间线变成「实播文字 + 已确认空屏」，覆盖率 100%。
6. 再开始一次核对：先在投屏页「模拟掉线」攒 2 秒未报记录，然后 **F5/刷新投屏页**。刷新后是新 `page_id`（右下角或调试面板可见），新页从首次绘制重新记录；结束核对后可见一段始终无法补填的「待查时段」，对应刷新间隙与旧页丢失的 outbox。

### 核对相关 HTTP 接口

| 方法/路径 | 说明 |
| --- | --- |
| `POST /api/checks/start` | 开播后开始一次核对（重复开始 → 409）。body 可空 |
| `POST /api/checks/end` · `/api/checks/<id>/end` | 结束核对并立即返回时间线；无 id 时结束当前核对，重复 end 幂等返回最近一次 |
| `GET /api/checks/current` · `/api/check/result` | 当前核对，否则最近一次已结束核对；从未有过则 `{check:null}` |
| `GET /api/checks/<id>` · `GET /api/checks/<id>/result` | 某次核对的完整时间线/统计/台词对照 |
| `GET /api/checks` | 核对历史摘要 |
| `POST /api/checks` | REST 风格建核对；body 同时给 `start`+`end`（开播相对秒）时直接建为已结束的显式窗口核对，便于确定性集成测试 |
| `POST /api/records` | 投屏上报，支持单对象、`{records:[...]}` 或裸数组；兼容 `start/end`（开播相对秒）与 `t0/t1`（epoch）、`blank:true`/`text:null`、`cid`、`page_id`，以及 `at+duration`、`range:[a,b]`、位置数组 |
| `GET /api/records?check_id=N` | 查看已接收的归一化记录 |
| `GET /api/timeline?start=A&end=B` | 不绑定核对会话的任意窗口时间线 |

为便于对接，另提供常见命名别名：`/api/check/start|end|current`、`/api/review/*`、`/api/verify/*`、`/api/audit/*`，记录上报 `/api/record(s)`、`/api/frame(s)`、`/api/report`、`/api/screen/record(s|frames|report)`。时间线段同时给 `kind` 与 `type`、中文 `label`，非文字段也带 `text:null`。

## 原有字幕/许可规则（保持不变）

- **录入**：导播按开播后的起止秒录入字幕，服务端校验互不重叠（首尾相接允许；已撤下字幕的时段可复用）。录完后点「开播」。
- **预取与许可**：投屏页在线时每秒 `GET /api/prefetch`，服务端返回窗口 `[elapsed, elapsed+5s)` 内的字幕，每条附带 `license_expiry = now + 5s`（同时给 camelCase `licenseExpiry`）。
- **断线续播**：投屏页用缓存字幕按原时段续播；许可到期即丢弃并清屏。网页右上角「模拟掉线/模拟重连」按钮可演示。
- **撤下**：导播 `POST /api/subtitles/<id>/revoke`，受理后立即停发该条许可，状态转「撤下中」；预取响应的 `revoked` 列表通知在线投屏清除该条。
- **确认**：投屏清除后 `POST /api/subtitles/<id>/ack`，服务端收到确认即转「已撤下」；若无确认（投屏掉线），旧许可全部到期后自动转「已撤下」（惰性结算）。
- **不复播**：「撤下中/已撤下」字幕永不再发许可；投屏端用墓碑集合拦截晚到的旧响应；重连只会在许可未到期时收到清除通知，不会复活字幕。重复确认幂等。

> 修复了一处基线前后端键名错配：服务端只发 `license_expiry`，而投屏逻辑读 `licenseExpiry`，会导致真实浏览器里许可永不过期。现投屏端两种键名都识别，服务端两个都下发。

## 测试

```bash
# 1) 服务端协议冒烟测试（约 25 秒，模拟导播+投屏全流程，基线功能）
python3 tests/smoke_test.py http://localhost:8000

# 2) 上屏核对 API 测试（秒级，显式时间坐标，覆盖乱序/重传/晚到/刷新缺口）
python3 tests/check_test.py http://localhost:8000

# 3) 投屏端纯逻辑测试
node tests/screen_logic_test.js   # 缓存/许可/撤下
node tests/record_logic_test.js   # 绘制记录/空洞合并/时间线统计

# 容器内跑：
docker compose --profile test up --build --abort-on-container-exit smoke
docker compose --profile test up --build --abort-on-container-exit check
docker compose --profile test run --rm node-check
```

## 目录

```
app/app.py                      Flask 后端（字幕状态机 + 核对/记录合并 + 全部 API）
app/templates/director.html     导播页（字幕管理 + 核对面板/时间线）
app/templates/screen.html       投屏页（预取/许可 + 绘制记录/掉线积压/重连补报）
app/static/screen_logic.js      投屏端缓存/许可 + 绘制记录纯逻辑（页面与 node 测试共用）
app/static/record_logic.js      记录器 + 与服务端同构的时间线合并纯逻辑（node 测试/可选引用）
tests/smoke_test.py             基线服务端端到端冒烟测试
tests/check_test.py             核对功能 API 端到端测试
tests/screen_logic_test.js      缓存/许可逻辑测试
tests/record_logic_test.js      记录/合并逻辑测试
```

## 已知限制 / 未完成

- 状态在内存中，重启即丢失（含核对结果与记录）；单进程单 worker，未做水平扩展。
- 未做鉴权与多会场/多投屏页隔离：多块投屏同时上报时按到达顺序合并、先到先得，`page_id` 仅作展示与实例计数。
- 记录时间依赖投屏页用预取响应对齐的服务器时钟（误差通常远小于 0.1s 级绘制粒度），未做 NTP 级校准。
- 刷新会丢弃旧页内存 outbox，这是「刷新后从新页面首次绘制重新记」的既定语义，因此刷新间隙必然留待查；未用 localStorage 跨刷新续传。
- 本环境没有 Docker 守护进程，`docker compose up --build` 未能在此处实跑；已用本机 Python(Flask/gunicorn) + Node + 真实 Chromium 完成等价验证，compose YAML 已解析校验。
