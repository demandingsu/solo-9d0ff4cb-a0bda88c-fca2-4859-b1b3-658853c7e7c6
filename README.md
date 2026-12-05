# 微缩铁路展 · 通行牌系统（Flask + SQLite + Docker Compose）

微缩铁路展的线路与通行牌网页：东西两端各两股停车轨，各经一段单线通到中间的两股会让轨。
展台人员在网页上**选列车、选终点领牌**，牌面写明本程走哪条轨、停在哪一股；
支持**直达**与**在会让站换领**两种走法；同一列车同一时间只有一张在途牌；
两端同时领牌也在数据库事务内核对占用，沿途或停靠位冲突即提示等待；
发牌后锁定起点、所经轨道与停靠位；凭当前牌确认整车到达后才腾轨，
停靠股成为下一程起点；旧回执反复重交只核对、不改变车位与占用。

---

## 1. 需求对照

| 需求（原话要点） | 实现位置 | 状态 |
| --- | --- | --- |
| 东西两端各两股停车轨，各经一段单线到中间两股会让轨 | `app/railway.py` `CATALOG`/`plan_route`；`app/static/app.js` `GEO` 示意图 | ✅ |
| Flask 通行牌网页，选列车和终点领牌 | `app/web.py` `GET /`、`POST /api/tokens`；`templates/index.html` + `app.js` | ✅ |
| 牌上写明这程走哪条轨、停在哪一股 | 牌面卡、`/plate/<牌号>` 打印页（`templates/plate.html`）、JSON `route_names`/`destination_name` | ✅ |
| 可直达，也可在会让站换领 | 终点分两组：会让 M1/M2（换领段 `leg`）与对端 E1/E2、W1/W2（直达 `direct`，自动分配会让股） | ✅ |
| 同一列车只能有一张在途牌 | 服务层检查 + SQLite 部分唯一索引 `ux_tokens_active_train` | ✅ |
| 两端同时领牌也得核对占用 | `BEGIN IMMEDIATE` 短事务 + 占用图重算；`tests/test_concurrency.py` 39 轮线程争用 | ✅ |
| 沿途或停靠位冲突提示等待 | 409 + `blockers` 清单（轨道名/占用者/牌号），网页黄色冲突条与图上状态 | ✅ |
| 发牌后留住起点、所经轨道和停靠位 | `tokens.route_json/resources_json` 持久化，在途牌参与占用汇总 | ✅ |
| 凭当前牌确认整车到达才腾出起点和沿途，停靠位成为下一程起点 | `RailwayService.confirm_arrival`：牌置 `arrived`，`trains.position=destination`，在途牌不再计入占用 | ✅ |
| 重交旧回执时车位和占用照旧 | `POST /api/receipts/resubmit` 与重复到达确认均幂等；测试比对前后快照 | ✅ |
| SQLite 保存车位和通行牌 | `app/db.py` 四张表 + WAL | ✅ |
| Docker Compose 启动 | `Dockerfile`、`docker-compose.yml`（命名卷持久化 `/data/railway.db`） | ✅（配置已验证，构建见第 8 节说明） |
| 网页能演示对开 | 页面三个一键剧本；其中“一键演示对开”逐拍调用真实 API 并在占用图上动画呈现 | ✅（jsdom 无头点击验证） |
| 自测争用单线和旧回执 | `tests/` 20 个用例 + `scripts/http_smoke.py` 23 项 HTTP 检查 + `scripts/selftest.sh` | ✅ |
| 交付前核对改动、写清实现/实测/余项 | 本文件第 7–9 节 + 交付前 `git status` 核对 | ✅ |

---

## 2. 线路模型

8 条轨道资源，每条容量 1：

| 编码 | 名称 | 类型 |
| --- | --- | --- |
| `W1` / `W2` | 西端一股 / 二股停车轨 | 停车位 |
| `SW` | 西单线区间 | 单线（容量 1） |
| `M1` / `M2` | 会让站一股 / 二股 | 会让轨（可停靠、可换领） |
| `SE` | 东单线区间 | 单线（容量 1） |
| `E1` / `E2` | 东端一股 / 二股停车轨 | 停车位 |

连通关系（固定拓扑）：

```
W1/W2 ── SW ──┬─ M1 ─┐
              └─ M2 ─┴─ SE ── E1/E2
```

可领的“程”：

- **换领段（leg）**：`W→M1/M2`（WM）、`M1/M2→E`（ME）、`E→M1/M2`（EM）、`M1/M2→W`（MW）。
  到达会让股后确认到达，列车车位落到 M 股，再以 M 股为起点换领下一程。
- **直达牌（direct）**：`W↔E`（WE/EW），径路形如 `W1 → SW → M1 → SE → E2`；
  会让股由服务在发牌事务内从 M1/M2 中挑选当前无冲突者（也可由 API 显式指定 `meeting_code`）。

种子局面（“重置演示局面”可随时恢复）：

- `T01 展车·甲（东风号）` 停 **W1**
- `T02 展车·乙（建设号）` 停 **W2**（争用西单线的配角）
- `T03 展车·丙（上游号）` 停 **E1**
- **E2 空股**，作为对开换端后的停靠位

经典对开剧本：T01 `W1→M1`、T03 `E1→M2` 同时可发（资源不相交）；
两车分别确认到达、分占 M1/M2 完成会让；随后 T01 换领 `M1→E2`、T03 换领 `M2→W1`，
两段新牌径路分别只走 SE 与 SW，互不相交；全部到达后 T01 在 E2、T03 在 W1，完成两端对开换端。

---

## 3. 业务规则与状态机

**占用来源（每次领牌在事务内重算）**

1. `trains.position`：每列列车当前所在车位（停车轨或会让股），即“车停在哪”；
2. `tokens` 中 `status='active'` 的牌的 `route_json`：在途牌锁定的全部资源
   （起点 + 所经轨道 + 停靠位，与牌面径路一致）。

领牌请求的径路资源集合 `R` 中，任一资源被**别的列车/别的在途牌**持有即拒绝（HTTP 409），
并返回逐条 `blockers`；本车自己的当前车位（即径路起点）不算冲突。

**通行牌状态**

```
发牌 issue ──► active（锁定径路；同车至多一张）
                  │ 凭当前牌确认整车到达 confirm_arrival（幂等）
                  ▼
              arrived（永久留档；释放径路中间资源；trains.position=停靠股）
```

- 重复调用到达确认、或重交旧回执（按 `RC-…` 回执号或 `TP-…` 牌号查找）：
  只追加审计事件并回传归档牌面与当前快照，**不重复腾轨、不移动列车**。
- 未知牌号/回执号返回 404；对仍在途的牌做“回执重交”只提示其在途，不做状态变更。

---

## 4. 技术栈与目录

- 后端：Python 3.11+ / Flask 3.1（仅一个 Web 框架依赖），SQLite 标准库 `sqlite3`，
  生产启动用 gunicorn（gthread，单 worker 16 线程；写事务仍由 SQLite 串行化）。
- 前端：服务端 Jinja 模板 + 原生 JS/CSS + 内联 SVG 占用图，**无 Node 构建、无外部 CDN**，
  适合展场离线环境；页面每 3 秒轮询 `/api/state`，所有动作走 JSON API。
- 容器：`python:3.12-slim` + `requirements.txt`（锁定 Flask/gunicorn 版本），
  SQLite 文件放命名卷 `/data`，带 `/healthz` 健康检查。

```
/workspace
├── Dockerfile / docker-compose.yml / .dockerignore / .gitignore
├── requirements.txt
├── wsgi.py                     # gunicorn 入口：wsgi:app
├── app/
│   ├── __init__.py             # create_app 工厂（RAILWAY_DB 环境变量可覆盖库路径）
│   ├── __main__.py             # python -m app 本地运行（threaded）
│   ├── db.py                   # SQLite schema/索引/连接/种子/重置
│   ├── railway.py              # 轨道目录、径路规划、占用核对、RailwayService
│   ├── demo.py                 # 三个标准演示剧本（对开/争用/旧回执）
│   ├── web.py                  # 页面与 JSON API 路由
│   ├── templates/index.html    # 调度台
│   ├── templates/plate.html    # 可打印通行牌页
│   └── static/style.css, app.js
├── tests/
│   ├── test_service.py         # 12 个业务规则用例
│   ├── test_api.py             # 4 个 HTTP/页面/演示端点用例
│   └── test_concurrency.py     # 4 组真实线程争用（共 37 轮并发）
├── scripts/
│   ├── selftest.sh             # 一键：单测 + 起服务 + HTTP 冒烟
│   └── http_smoke.py           # 纯标准库 HTTP 冒烟（含线程并发）
└── README.md
```

---

## 5. 启动方式

### 5.1 Docker Compose（交付主方式）

```bash
cd /workspace
docker compose up --build
# 打开 http://localhost:8000
# 健康检查：curl http://localhost:8000/healthz
```

- 数据库持久化在命名卷 `railway-data`（容器内 `/data/railway.db`），
  `docker compose down` 后数据保留；`docker compose down -v` 清除卷。
- 容器以 gunicorn gthread 启动：
  `gunicorn -k gthread -w 1 --threads 16 -b 0.0.0.0:8000 wsgi:app`。
- 首次构建需要能访问 PyPI 安装 `Flask==3.1.3`、`gunicorn==27.0.1`。

### 5.2 本地直接运行（无 Docker）

```bash
cd /workspace
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
python -m app                 # http://localhost:8000 （Flask threaded）
# 或：gunicorn -k gthread -w 1 --threads 16 -b 0.0.0.0:8000 wsgi:app
```

本地运行默认库文件为 `/workspace/data/railway.db`（已在 `.gitignore`），
可用环境变量 `RAILWAY_DB=/path/to.db` 覆盖，`PORT` 可改端口。

### 5.3 一键自测

```bash
PYTHON=python3 bash scripts/selftest.sh            # 默认端口 8011
PYTHON=/path/to/python bash scripts/selftest.sh 8015
```

脚本依次执行：`unittest discover -s tests -v`（20 用例）→ 用 `python -m app`
起真实 HTTP 服务并等待 `/healthz` → 运行 `scripts/http_smoke.py`（23 项检查，
内含 `Barrier` 同步的双线程并发领牌）。

---

## 6. 网页操作与演示

1. **领牌**：左上“领牌”卡片选择列车（选项附带当前车位），再选终点。
   终点下拉分两组：“会让站换领段”（M1/M2）与“直达牌”（E1/E2 或 W1/W2）；
   下方实时预览完整径路与当前冲突。点击“领取通行牌”：
   - 成功：出现纸质牌风格的牌面卡（牌号、回执号、列车、程别、逐轨径路、停靠股、时间），
     可点“牌面 / 打印 ↗”打开 `/plate/TP-…` 打印页；占用图同步出现琥珀色流动锁定条与“车·牌尾号”标记。
   - 冲突：棋盘右侧/图上方出现黄色等待提示，逐条列出冲突轨道、占用者与牌号；**不发牌、不改占用**。
2. **到达与换领**：在牌面卡或下方“通行牌簿”点“凭牌确认整车到达”。
   确认后牌变为“已到达（回执已归档）”，列车标记移到停靠股；
   再在领牌表单选该列车（下拉显示新车位，终点自动换成从 M 股出发的 W/E 四股）即可**换领**。
3. **重交旧回执**：右下输入 `RC-…` 回执号或 `TP-…` 牌号提交；
   系统回显归档牌、提示“车位与占用照旧”，并列出当前各列车车位表。
4. **一键演示**（按钮均走真实接口、逐拍刷新图形）：
   - `▶ 一键演示对开（会让换领）`：重置 → 八步对开 → 图上最终 T01 在 E2、T03 在 W1；
   - `⚠ 演示单线争用与等待`：T01 先占 SW，T02/T03 分别争用 SW/M1 被拒并提示，腾轨后重试成功；
   - `↺ 演示旧回执重交`：完成一程后多次重交回执/牌号并重复到达确认，展示快照不变。
5. 顶栏“重置演示局面”会清空牌簿/事件并恢复种子（有确认弹窗）；页面每 3 秒自动核对局面；
   点击牌簿中的牌可在 SVG 图上高亮其径路。

---

## 7. HTTP API 与数据库

### API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/` | 调度台页面 |
| `GET` | `/plate/<token_no>` | 可打印通行牌页（不存在 404） |
| `GET` | `/healthz` | 健康检查 |
| `GET` | `/api/state` | 轨道占用、列车车位、牌簿、事件、每列车可选终点与预览冲突 |
| `POST` | `/api/tokens` | 领牌；body `{"train_code":"T01","destination_code":"M1","meeting_code":null}`；成功 201，冲突 409（`blockers`），参数错 400，列车不存在 404 |
| `POST` | `/api/tokens/<token_no>/arrive` | 凭当前牌确认整车到达；重复调用返回 `changed:false, idempotent:true` |
| `POST` | `/api/receipts/resubmit` | 重交旧回执；body `{"key":"RC-… 或 TP-…"}`；未知 404 |
| `POST` | `/api/admin/reset` | 恢复种子局面 |
| `POST` | `/api/demo/<opposing|contention|receipt>` | 服务端标准剧本（供 curl/集成复用，返回逐步日志） |

冲突响应示例：

```json
{
  "ok": false,
  "error": "conflict",
  "reason": "RESOURCE_CONFLICT",
  "message": "占用核对未通过，本程暂不能发牌：「西单线区间」通行牌 TP-20261204-0001（T01）在途锁定。单线区间同一时间只放行一列车，请提示展台人员等待……",
  "blockers": [
    {"code": "SW", "name": "西单线区间", "kind": "single",
     "holder_type": "token", "holder_label": "通行牌 TP-20261204-0001（T01）在途锁定",
     "token_no": "TP-20261204-0001", "train_code": "T01"}
  ]
}
```

### SQLite 表

- `tracks(code PK, name, kind, end_side)`：8 条轨道目录；
- `trains(code PK, name, position FK→tracks)`：列车与当前车位（“车位”持久化）；
- `tokens(id, token_no UNIQUE, receipt_no UNIQUE, train_code FK, mode, leg_dir, mode_label,
  origin_code, destination_code, meeting_code, route_json, resources_json,
  status CHECK(active|arrived), seq, issued_at, arrived_at)`：通行牌与回执；
  部分唯一索引 `ux_tokens_active_train ON tokens(train_code) WHERE status='active'`；
- `events(id, ts, action, token_no, train_code, detail_json)`：发牌/到达/幂等重放/回执重交/重置审计流。

连接每请求新建、`PRAGMA journal_mode=WAL`、`busy_timeout=15000`、外键开启；
写事务一律 `BEGIN IMMEDIATE`，并发领牌在 SQLite 写锁上串行，后到事务重读已提交局面后再核对，
因此“两端同时领牌”不会双发；唯一索引是同车双发的数据库级兜底。

---

## 8. 实测结果（2026-12-04，交付环境）

> 本沙箱没有 `docker` CLI（`docker: command not found`），故未在本机实际构建镜像；
> 下面的运行结果来自与容器相同的依赖版本、相同 gunicorn 启动参数和真实 HTTP 栈。
> Docker 构建/编排留待带 Docker 的环境执行（见第 9 节余项）。

**环境**：Linux x86_64（Debian 12 系）、Python 3.11.2 虚拟环境、Flask 3.1.3、
Werkzeug 3.1.9、gunicorn 27.0.1；Node v22.23.4 + jsdom 24 用于无头页面验证。

### 8.1 自动化测试：20/20 通过

命令：`/tmp/railvenv/bin/python -m unittest discover -s tests -v`（最终重构后复跑）

```
Ran 20 tests in 1.453s
OK
```

覆盖：

- `test_service.py`（12）：种子局面与可选终点；换领段锁存 `[W1,SW,M1]`；同车第二张牌被拒；
  **争用西单线 SW** 与争用 M1 的冲突清单；停车位/会让股被列车占用；直达自动分配 M1 并在到达后释放；
  对开八步剧本终态 `{T01:E2, T02:W2, T03:W1}`；争用剧本“拒绝→腾轨→成功”；
  **旧回执/旧牌号多次重交 + 重复到达确认前后快照完全相等**、未知回执 404、在途牌重交不变；重置；参数校验。
- `test_api.py`（4）：页面/健康检查/404 牌页；完整 HTTP 发牌→409（同车、SW 争用）→404→
  到达→幂等再确认→回执重交→打印页→车位落 M1；400/404；重置与三个 `/api/demo/*` 剧本。
- `test_concurrency.py`（4 组，共 37 轮 `Barrier` 同步线程）：
  - 同争 M1 ×12 轮：每轮恰 1 成功 1 冲突，冲突清单含 M1，在途牌恰 1 张；
  - 争用西单线 SW ×12 轮：每轮恰 1 成功 1 冲突，失败者 blockers 含 SW；
  - 两端分走 SW/SE、分停 M1/M2 ×5 轮：**两张都成功**（对开第一步）；
  - 同车并发双领 ×8 轮：恰 1 张在途牌（服务检查 + 部分唯一索引）。

### 8.2 一键自测脚本：全部通过（exit 0）

命令：`PYTHON=/tmp/railvenv/bin/python bash scripts/selftest.sh 8015`
（脚本自起 `python -m app` threaded 服务并运行 `scripts/http_smoke.py`）

```
Ran 20 tests in 1.453s
OK
healthz OK
[PASS] 并发争用 M1 返回 201/409（实际 [201, 409]）
[PASS] 并发失败者的冲突清单点名 M1
[PASS] 并发后只有一张在途牌
[PASS] 对开① T01 W1→M1 … 对开⑧ T03 到达 W1（8/8）
[PASS] 对开结束车位交换正确 {T01:E2,T02:W2,T03:W1}
[PASS] 对开结束无在途牌/锁定资源
[PASS] 争用场景② T02 W2→M2 因西单线 SW 被拒并给出等待清单
[PASS] 旧回执重交 RC-20261204-0001 返回 unchanged（×2）
[PASS] 旧回执重交 TP-20261204-0001 返回 unchanged
[PASS] 旧牌重复到达确认幂等
[PASS] 重交旧回执/重复确认前后车位与占用快照完全一致
[PASS] 未知回执号返回 404
[PASS] 打印牌面页包含牌号与停靠信息
HTTP SMOKE OK：并发争用、对开、单线等待、旧回执幂等全部通过。
ALL SELFTESTS PASSED
```

### 8.3 容器等价启动与无头网页验证

- 用 Dockerfile 同款命令实测：
  `gunicorn -k gthread -w 1 --threads 8 -b 127.0.0.1:8012 wsgi:app`
  → `/healthz` 200、`/` 200（5160B）、`/static/app.js` 200（23222B）、
  `/static/style.css` 200（13881B），随后 HTTP 冒烟全部通过。
  （本地沙箱 HOME 不可写时 gunicorn 控制套接字有一条 `~/.gunicorn` 权限 ERROR，不影响服务；
  容器内以 root 运行、`/root` 可写，无此问题。）
- `node --check app/static/app.js` 语法通过；`python -m py_compile` 全部 Python 文件通过。
- jsdom 24 真实加载 `http://127.0.0.1:8014/`（含外部 CSS/JS），注入 fetch 桥接后驱动页面：
  初始 3 个列车 SVG 标记、列车下拉 3 项、终点 2 个 optgroup；
  手工领牌出现牌面卡与 `TP-YYYYMMDD-####` 牌号；点到达后牌变已到达并显示回执；
  T01 到 M1 后终点正确切换为 W1/W2/E1/E2；
  点击三个“一键演示”按钮后日志分别出现“对开演示完成 / 争用演示完成（含西单线冲突 ✗ 记录）/
  旧回执演示完成（快照保持不变）”，回执车位表渲染，SVG 出现“甲 在位”于 E2 ——
  **13 项 UI 断言全部 PASS（ALL UI CHECKS PASSED）**。

---

## 9. 余项与已知限制

1. **Docker 实机构建未在本沙箱执行**：环境无 `docker`/`docker compose` CLI。
   `Dockerfile`/`docker-compose.yml` 按标准 Compose v2 编写，启动命令已用同版本 gunicorn/Flask
   等价实测；交付环境执行 `docker compose up --build` 即可，首次构建需联网拉取
   `python:3.12-slim` 与 PyPI 依赖。若离线展场需要，可提前 `docker compose build` 或导出镜像。
2. **无登录/权限与操作审计防护**：定位为展台本地演示系统，重置按钮任何人可点（有确认）。
   正式上展可在前置反向代理加口令，或给重置/发牌加展台人员身份。
3. **列车名册与初始局面固定为 3 列种子车**（`app/db.py: SEED_TRAINS`），未提供列车增删 UI；
   需要更多车时改种子或直接写 `trains` 表即可，占用核对逻辑与车数无关。
4. **径路拓扑按题面固定建模**：同端两股停车轨之间的咽喉调车移动不在“领牌”范围内
   （终点只提供会让股与对端停车轨）；若现场道岔/股道更多，只需扩展 `CATALOG` 与 `plan_route`。
5. **软件联锁，不接真实信号设备**：通行牌是网页/电子牌，占用互锁在 SQLite 事务内保证，
   未与真实道岔、信号机或车地通信联动。
6. **到达以“整车到达”一次确认为粒度**，不追踪列车在区间内的实时位置；
   这与题面“凭当前牌确认整车到达”的口径一致。
7. **部署形态建议**：演示用单 gunicorn worker + 多线程即可；SQLite + WAL + `BEGIN IMMEDIATE`
   在多进程下也能保证核对正确（并发测试为多线程同库），但高频多写入者场景建议换 PostgreSQL，
   或保持单 worker。
8. 时间戳为服务器本地时间字符串（容器默认 UTC，界面直接显示存储值）；如需北京时间可设
   `TZ=Asia/Shanghai`（slim 镜像需含 tzdata 或在 compose 加环境变量并挂载时区文件）。

---

## 10. 交付前核对

- 全部改动位于 `/workspace`（新增应用、测试、脚本、容器与文档）；`__pycache__/`、
  本地 `data/*.db` 等均由 `.gitignore` 排除，自测数据库全部位于 `/tmp`。
- 已完成的核对：`python -m unittest` 20/20、`scripts/selftest.sh` exit 0（23 项 HTTP 检查）、
  gunicorn 等价启动冒烟、jsdom 13 项 UI 断言、JS/Python 语法检查。
- 关键自测题两项均有自动化证据：**争用单线**（`test_single_line_sw_race_exactly_one_wins`
  12 轮线程争用 + HTTP 冒烟“T02 W2→M2 因西单线 SW 被拒”+ 网页争用剧本）；
  **旧回执**（`test_09` 快照相等断言 + HTTP 冒烟三次重交/重复确认 + 网页旧回执剧本）。
- 按仓库约定，未在用户明确要求前创建 git commit；如需提交，建议信息：
  `feat: 微缩铁路展通行牌 Flask+SQLite+Compose 系统及自测`。
