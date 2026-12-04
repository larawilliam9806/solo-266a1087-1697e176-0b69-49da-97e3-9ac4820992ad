# 交付说明：门店订单合库台

> 任务：门店停用独立 SQLite 订单库后，用 Flask 做合库页，上传仅含订单/明细两张表的分库；
> 只给与中心重号的旧单换号、明细随原单迁入；孤儿明细整批不生效；合库期间可网页开单且可排队、
> 页面显示实际等待时长；按入库先后判定重号；同店同文件重传返回首次对照；提供 Docker Compose
> 与演示样例；交付前自测并发开单、合库失败、重传并说明实现/实测/未完成项。

## 一、实现内容

### 1. 应用与页面（Flask + 原生 SQLite + 少量原生 JS，无外部 CDN 依赖）

- `app/routes.py`：合库上传页 `/`、批次页 `/batches/<id>`（统计 + 对照表分页/搜索 + 轮询 JSON）、
  客服查单页 `/lookup` 与 JSON `/api/lookup`、中心开单页 `/orders/new` 与提交 `POST /orders`、
  任务页 `/jobs/<uuid>`（实时计时）、订单列表/详情、`/api/health`、`/api/queue`、友好 404/413 页。
- `app/templates/`（9 个中文模板）+ `app/static/style.css`、`app/static/app.js`
  （明细行动态增删与合计、任务/批次状态轮询、等待秒数实时跳动与终态实际时长）。

### 2. 合库核心规则（`app/services.py`）

- **严格分库校验** `inspect_branch`：以 `mode=ro` 只读打开上传文件；识别 `orders`/`order_items`
  （兼容 `order/订单`、`items/order_details/明细` 等别名与常见列名）；要求用户表恰好两张
  （多出表拒绝）、必需单号/关联列存在、订单内原单号唯一；
  做**孤儿明细检查**：任一明细的 `order_no` 不在订单原单号集合中即抛 `OrphanDetailError`，
  并列出缺失单号与数量。非 SQLite 文件给友好 schema 错误。
- **原子合库** `run_merge`：校验全部在事务外完成；写入在单个 `BEGIN IMMEDIATE` 事务内完成
  （订单 → 明细 → 单号对照 → 批次统计），任何异常 `ROLLBACK`，订单/明细/对照三类数据均不生效；
  批次自身状态落为 `failed` 并记录 `error_kind` 与中文原因。
- **重号换号**：事务开始时快照中心全部 `order_no`；遍历分库订单（文件顺序）：
  - 原号不与中心（含本批已分配）撞号 → **保留原号**作为中心单号；
  - 撞号 → 换为 `原单号-门店编码`，仍撞则追加 `-2/-3`；
  - 每张迁入单（含未换号）都写一条 `number_mappings(store_code, original_order_no → central_order_no)`，
    这是客服“门店+原单号”查单的依据；明细按 `order_no` 分组随单插入。
- **入库先后**：重号判定只认合库时刻中心库已提交的单号；网页先开的中心单、更早成功批次的单号
  在先保留，后来的旧单换号。网页显式指定已存在单号开单会失败回滚并提示“已存在（更早入库）”，
  留空则按 `C+yyyyMMdd+6 位序列` 自动生成。
- **幂等重传**：`merge_batches` 上 `UNIQUE(store_code, file_sha256)`；上传先算 SHA-256，
  同门店同字节文件直接 302 到**首次批次**并带 `?reused=1`，页面显示“首次记录·重复上传”；
  并发重传撞唯一约束时回查首次批次跳转；重复上传的临时文件会清理。
- 额外稳健性：同一门店同一原单若已被更早的**不同文件**批次迁入，按入库在先跳过并计
  `skipped_existing`，不产生重复对照。

### 3. 排队与实际等待（`app/queue.py`）

- `jobs` 表持久化任务（`create_order` / `merge`），提交即落库；单 worker 线程按 FIFO 串行执行，
  与合库大事务天然互斥，SQLite 写路径无锁竞争报错（WAL + `busy_timeout=60s`）。
- 记录 `enqueued_ms/started_ms/finished_ms` 与 `queue_wait_ms`（排队）、`process_ms`（处理）、
  `total_wait_ms`（提交→完成，即页面展示的“实际等待时长”）；任务页 JS 在终态前按提交时间戳
  每 100ms 刷新计时，终态显示实测秒数与排队/处理分解。
- 任务领取用 `UPDATE ... WHERE status='queued'` 原子占位；进程重启把残留 `running` 重置为
  `queued` 并恢复队列（合库/开单均事务化，重跑安全）。

### 4. 部署与样例

- `Dockerfile`（python:3.12-slim，安装 requirements，CMD 即自测所用的
  `gunicorn -w 1 -k gthread --threads 8 -b 0.0.0.0:8000 wsgi:app`）；
- `docker-compose.yml`（端口 8000、`./data:/app/data` 持久化、`SEED_DEMO=1`、健康检查、
  `restart: unless-stopped`）；
- `samples/` 三个随仓库分发的分库（由 `app/samplegen.py` + `scripts/make_samples.py` 确定性生成）：
  `branch_store_01.db`（ST01，21 单/37 明细，含与种子中心单重号的 `SO-1001`）、
  `branch_store_02.db`（ST02，16 单/37 明细，含 `SO-1002`）、
  `branch_bad_orphan.db`（ST03，3 单 7 明细，含孤儿单号 `ST03-GHOST-9`）；
  另有 `samples/README.md` 演示脚本。
- 自测资产：`tests/`（15 个 pytest）、`scripts/selftest.py`（自动拉起 gunicorn 的 27 项 E2E）、
  `scripts/smoke_demo.py`（提交样例 + 种子演示路径冒烟）、`requirements-dev.txt`。

## 二、改动核对（交付前自查）

- 全部 Python 代码通过 `python -m compileall app scripts tests`；
- 路由/模板/静态资源经测试客户端与真实 HTTP 双重渲染验证（9 个页面均 200，未知任务/订单 404 页正常）；
- `docker-compose.yml` 通过 YAML 解析（服务 `web`、端口 `8000:8000`、build `.`）；
  `Dockerfile` 关键指令（基础镜像、依赖层、COPY、gunicorn CMD、EXPOSE）核对无误；
- 样例库结构复核：三个文件用户表均恰为 `orders/order_items`；坏样例孤儿单号 1 个；
- `.gitignore` 忽略运行时 `data/` 与 `*.db`，但用 `!samples/*.db` 保留演示样例
  （`git check-ignore` 已确认样例库不被忽略）；
- 当前仓库基线提交 `fba427c` 为空提交，所有交付文件均为工作区新增、**尚未 git commit**
  （按约定仅在用户明确要求时提交）；运行时数据目录 `data/` 为空且被忽略，自测数据全部在 `/tmp`。

## 三、实测结果（本环境真实执行）

环境：Linux 容器（Python 3.11.2、SQLite 3.40.1），独立虚拟环境安装
Flask 3.1.3 / Werkzeug 3.1.9 / gunicorn 27.0.1 / pytest 9.2.0 / requests 2.34.2 / PyYAML。
**本沙箱没有 docker 二进制、没有 `/var/run/docker.sock`、无 root/sudo，因此未能实际执行
`docker compose up`**；改为用与 Dockerfile 完全相同的 gunicorn 命令（同参数、同 `wsgi:app`）
启动真实进程做 E2E，等价覆盖容器启动入口。

### 1. 单元/集成测试：`python -m pytest tests/` → **15 passed**

覆盖：无重号保留原号与明细迁移；中心在先 DUP-1/DUP-2 导致旧单换号且中心单不被覆盖；
孤儿明细整批回滚（计数不变、API 404、无残留）；同店同文件重传回到首次批次且对照不变；
同文件不同门店各自成批；额外表/非 SQLite 文件拒绝；哈希幂等辅助；
开单表单→任务→订单详情；自动单号唯一连续；显式重号开单失败且无部分写入；
24 线程并发入队后串行 drain 全部成功；健康/队列 API；参数校验；404 页。

### 2. 端到端自测：`python scripts/selftest.py` → **27/27 checks PASSED，退出码 0**

脚本自动拉起 gunicorn（最终一次工作目录 `/tmp/merge-selftest-n1ttycw7`，端口 41283），
关键实测输出：

- 健康检查 `worker_alive=true`；前置中心单 `DUP-001` 开单成功（wait=22ms）；
- 上传含 `DUP-001/A-1001/A-1002` 的 ST-A 分库：批次成功，`renumbered=1, inserted_orders=3`，
  API 查 `ST-A/DUP-001` → `DUP-001-ST-A`（renumbered=1），`A-1001` 保留原号；
  订单列表同时可见 `DUP-001` 与 `DUP-001-ST-A`。
- **并发开单**：先上传 30000 单 / 60000 明细的压测分库（文件 8.85 MB；
  单独计时合库约 **2.1s**），批次进入 processing 后用 12 线程并发提交 12 个网页开单：
  - `succeeded=12/12`，无任何错误/锁异常；
  - 页面字段实测 `total_wait_ms` = 1908…2049 ms，`queue_wait_ms` = 1898…2039 ms，
    呈清晰 FIFO 排队梯度（第 1 单约 1.91s、第 12 单约 2.05s），证明开单确实排在合库之后；
  - 并发段中心库新增订单数 = 12 + 30000，与预期精确一致。
- **合库失败**：上传 `branch_bad_orphan.db`（脚本另生成同款孤儿文件）：
  批次 `status=failed, error_kind=orphan_detail`，消息为
  “发现 1 个明细单号在订单表中找不到原单（如 ST03-GHOST-9）；本批 3 张订单、7 条明细及
  单号对照全部不生效。”；失败前后计数
  `orders=30016 / items=60019 / mappings=30003` **完全不变**，仅 `batches 2→3、jobs 15→16`
  （失败批次/任务自身留痕）；`/api/lookup ST03/ST03-0001` → 404；库内无 ST03 订单/对照；
  对应 job 为 failed 且错误一致。
- **重传**：ST-R 首次上传 3 单成功（R-1→R-1）；同文件再传返回
  `302 /batches/4?reused=1`（即首次批次），落地页含“首次”；
  库内 ST-R 批次=1、对照=3、订单=3，`R-1` 对照号不变；场景 1 的 ST-A 文件重传同样回到 `/batches/1?reused=1`。
- 收尾完整性：`PRAGMA integrity_check=ok`；孤儿明细 0、悬空对照 0、重复中心单号 0。

### 3. 提交样例 + Compose 默认种子路径冒烟：`python scripts/smoke_demo.py` → **DEMO SMOKE PASSED**

以 `SEED_DEMO=1`、全新临时库启动同款 gunicorn：种子 `SO-1001/SO-1002` 写入；
上传仓库自带 `samples/branch_store_01.db`（ST01）→ 成功 21 单、**换号恰好 1 张**，
查 `ST01/SO-1001` → `SO-1001-ST01`；`branch_store_02.db`（ST02）→ 16 单、换号 1；
`branch_bad_orphan.db`（ST03）→ orphan_detail 失败、查单 404；
重传 store_01 → 回到批次 #1；`/`、`/lookup`、`/orders/new`、`/orders`、批次页均 200，
`/jobs/nonexistent` 404；种子库上网页开单成功，自动单号 `C20261204000001`（wait=19ms）。

### 4. 入口与静态资源

- `python run.py`（Flask 开发服务器）实际启动，`/api/health`、`/`、`/lookup` 均 200，worker 线程存活；
- gunicorn 入口 `wsgi:app` 在 selftest/smoke 中被反复启动验证；
- `/static/style.css`（200, 9336B）、`/static/app.js`（200, 9619B）正常；
- 所有模板经测试客户端/HTTP 渲染无 Jinja 异常。

### 5. 交付前静态检查与最终回归

- `ruff check app scripts tests run.py wsgi.py` → **All checks passed!**（已清理未用导入/变量、
  统一导入排序、脚本加可执行位；对刻意保留的宽异常与长生命周期日志句柄加了 noqa 说明）；
- lint 清理后重新执行全部验证：`pytest` → **15 passed**；`scripts/smoke_demo.py` → **DEMO SMOKE PASSED**；
  `scripts/selftest.py` → **27/27 checks PASSED，退出码 0**（最终一次
  `/tmp/merge-selftest-*`：12 并发单 `total_wait_ms` 1850–2003、`queue_wait_ms` 1840–1993，
  失败回滚计数与重传幂等断言依旧全部通过）。上文第 2、3 节的详细数字来自清理前同构代码的真实运行，
  清理仅涉及导入排序、未用变量与注释，不改变运行行为，且清理后已全量重跑确认。

## 四、未完成项与已知限制

1. **未在真实 Docker 守护进程中 `docker compose up`**：本沙箱无 Docker/容器运行时且无权限安装；
   Dockerfile/compose 已做静态校验，容器内运行命令与已通过 E2E 的 gunicorn 命令一致。
   在有 Docker 的机器上首次构建需拉取 `python:3.12-slim` 与 PyPI 依赖（网络可用时约 1–2 分钟）。
2. **单进程队列假设**：队列是进程内 FIFO + SQLite `jobs` 持久化/恢复；Compose 固定
   `gunicorn -w 1`（多线程）。已加任务原子领取以防重复，但未做跨进程/多副本分布式队列；
   如需水平扩展，应把队列改为外部 broker 或用 SQLite 行锁抢占的独立 worker 容器。
3. **无认证/授权/CSRF/审计**：定位为内网客服工具，未做登录与权限；表单未启用 CSRF 令牌。
   若暴露到公网，需要在前置网关加鉴权或补 Flask-Login/CSRF。
4. **合库采用单事务且整文件读入内存校验**：3 万单/6 万明细约 2 秒、内存占用可控；
   百万级超大分库建议改流式读取与分批（但孤儿校验仍需先收集单号集合）。
5. **重叠快照的明细级合并未做**：不同文件含同一门店同一原单号时，按“入库在先”跳过整单
   （计入 `skipped_existing`），不会把新文件的额外明细合并进已迁入订单；同文件重传由哈希幂等覆盖。
6. **分库 schema 为约定 + 别名兼容**：支持常见列名与“恰好两张表”约束；高度自定义的列名/
   带触发器/视图的库需要按错误提示调整（样例生成器即标准模板）。
7. **未做浏览器视觉/截图回归**：UI 为响应式原生 CSS，功能与渲染经 HTTP 状态、页面文案断言和
   测试客户端覆盖；建议人工按 `samples/README.md` 走一遍界面。
8. **Git 提交未执行**：交付物在工作区（14 个新增顶层条目），按“仅在用户要求时提交”的约定未 commit；
   需要的话可在 `main` 上整理一次提交（含 Co-Authored-By 署名）。

## 五、复现命令

```bash
# 安装运行依赖（Docker 方式无需本机安装）
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt

# 测试
python -m pytest tests/
python scripts/selftest.py
python scripts/smoke_demo.py
python scripts/crash_recovery_demo.py   # 开单崩溃恢复演示（见第六节）

# Docker 演示
docker compose up --build
# 打开 http://localhost:8000，按 samples/README.md 上传 samples/ 下三个样例
```

---

# 追加交付：开单崩溃恢复修复（2026-12-04）

> 问题：从网页提交中心订单后，若服务在“订单已入库、任务回执尚未写好”时退出，
> 重启会让自动编号多开一单，也会让手填单号的任务误报重号。

## 六、问题根因与修复方案

### 根因

开单链路有两个独立事务：① `create_central_order` 的订单事务（orders + order_items，COMMIT）；
② 队列 worker 的回执事务（`_finish_succeeded` 把结果写回 `jobs` 表）。进程在两者之间退出时，
订单已落库而任务停在 `running`；重启恢复（`_recover_pending`）把它重置为 `queued` 重放，
handler 无法识别“这单我开过了”：

- **自动编号**：重放再次取号 → 同一提交开出第二张单（复现：`C…0001` 与 `C…0002` 两张）；
- **手填单号**：重放撞见自己上次写入的单号 → `OrderNoConflictError`，任务误报“已存在（更早入库）”。

### 修复：以任务 UUID 为幂等键的开单恢复

- `orders` 表新增 `job_uuid` 列（`schema.sql` + `db.py::_migrate` 对老库 `ALTER TABLE` 补列），
  并建唯一索引 `idx_orders_job_uuid`：同一开单任务最多对应一张订单（合库/种子单为 NULL，不受影响）。
- `create_central_order(..., job_uuid=...)`：进入 `BEGIN IMMEDIATE` 后先按 `job_uuid` 查已入库订单——
  命中则直接 COMMIT 并回执**首次结果**（`order_id/order_no/total_amount/item_count`，附 `recovered: 1`），
  不再取号、不再插单；未命中走原流程，插入时把 `job_uuid` 写进订单行。
  `handle_create_order` 从队列任务行取 `job_uuid` 传入；无任务的直接调用退化为普通开单。
- 任务页（`job.html` 服务端渲染与 `app.js` 轮询渲染）在 `recovered` 结果上追加提示
  “服务曾在开单后重启：该订单在重启前已入库，保留原单号与明细，未重复开单”。
- `queue.py` 增加仅自测用的故障注入点 `QUEUE_CRASH_POINT=before_handler|after_handler`
  （`os._exit` 模拟掉电，正常部署不设置）。

### 修好的行为（与需求逐条对应）

| 需求 | 行为 |
| --- | --- |
| 重启后仍从原任务页查看结果 | `jobs` 行持久化，原 `/jobs/<uuid>` 页恢复后显示成功、原单号、详情链接与恢复提示 |
| 同一次提交只产生一张含完整明细的订单 | 重放凭 `job_uuid` 命中首次订单直接回执；唯一索引兜底；明细随首次事务完整入库 |
| 已入库的保留原单号和详情链接 | 回执返回首次 `order_no/order_id`（含自动编号原号码），任务页链接到原订单详情 |
| 尚未入库的继续开单 | 查不到 `job_uuid` 对应订单 → 走正常开单流程（排队中/已领取未提交两种中断均覆盖） |
| 相同内容分两次提交各开一单 | 两次提交是两个任务（两个 `job_uuid`），各自正常开单、单号不同 |
| 手填单号确实被占用仍提示重号 | 只有 `job_uuid` 命中本任务订单才恢复；被其他任务/迁入单占用的单号仍 `OrderNoConflictError` |

## 七、本次改动核对（交付前自查）

改动文件（均未 git commit，工作区交付）：

- `app/schema.sql`：`orders.job_uuid` 列 + `idx_orders_job_uuid` 唯一索引；
- `app/db.py`：`init_db` 增加 `_migrate`（老库补列，先于建索引）；
- `app/services.py`：`create_central_order` 幂等恢复与 `job_uuid` 落库；`handle_create_order` 传任务 UUID；
- `app/queue.py`：故障注入点 + 注释更新（恢复语义）；
- `app/templates/job.html`、`app/static/app.js`：恢复提示；
- `tests/test_order_recovery.py`（新增 9 项）、`scripts/crash_recovery_demo.py`（新增 12 项 E2E）；
- `README.md`、本文件。
- 核对：`ruff check app scripts tests run.py wsgi.py` → All checks passed；
  `python -m compileall app scripts tests` 通过；`create_central_order` 唯一其它调用点
  （`tests/test_merge.py`）不受签名变化影响（`job_uuid` 为追加默认参数）；
  合库（merge）恢复原本即幂等（`number_mappings` 唯一 + 已入库跳过），本次未改动。

## 八、验证结果（本环境真实执行）

1. **复现**：修复前用脚本模拟“订单提交后、回执写入前退出”→ 自动编号开出
   `C…0001`/`C…0002` 两张、手填单号任务 failed 误报“已存在”；修复后同脚本：
   两种场景均只有 1 张订单、任务 succeeded、`recovered=1`、保留原单号。
2. **pytest**：`python -m pytest tests/` → **24 passed**（原 15 项 + 新增 9 项恢复测试：
   入库后中断自动编号/手填单号、排队中中断、领取后提交前中断、相同内容两次提交、
   真实重号（任务单与迁入单占用）、终态任务重放 no-op、老库迁移、新库 schema）。
3. **真实进程掉电 E2E**：`python scripts/crash_recovery_demo.py` → **12/12 PASSED**。
   用真实 gunicorn 进程：A. 任务 queued 时 SIGKILL → 重启后成功且只开一单；
   B1. `after_handler` 掉电（实测掉电瞬间订单已入库、任务停 `running`）→ 重启后原任务页
   成功、原单号 `C…0002`、`recovered=1`、明细 2 条完整、页面含恢复提示与详情链接；
   B2. 手填 `CRASH-M1` 同场景 → 成功不误报；C. `before_handler` 掉电 → 继续开单只一张；
   D. 相同内容两次提交 → 两单两号；E. 再提交 `CRASH-M1` → failed 提示“已存在”且未写入；
   收尾 `integrity_check=ok`、无重复单号。
4. **回归**：`scripts/selftest.py` → **27/27 PASSED**；`scripts/smoke_demo.py` → **DEMO SMOKE PASSED**。
5. **Docker Compose 演示**：本沙箱仍无 docker/容器运行时（无 `docker` 二进制、无
   `/var/run/docker.sock`、无 root），未能实际 `docker compose up`。已静态校验
   `docker-compose.yml`（YAML 解析、端口/环境/卷）与 `Dockerfile`；并用**与 Dockerfile CMD
   逐字相同的 gunicorn 命令 + compose 的环境变量**（`SEED_DEMO=1`、端口 8000）做实机演示：
   原开单页 `/orders/new` 200 → 提交自动编号单 → 302 到任务页 → 订单落库后整组 SIGKILL
   → 重启 → 原任务页 `/jobs/<uuid>` 显示成功、原单号 `C20261205000001`、`recovered=1`、
   详情链接与完整明细，库中仅 1 单；手填 `COMPOSE-M9` 同场景恢复成功、库中仅 1 张。
   在有 Docker 的机器上 `docker compose up --build` 后操作路径完全相同
   （compose 的 `restart: unless-stopped` 即演示中的“重启”）。

## 九、未完成项与已知限制（本次修复新增）

1. **仍未在真实 Docker 守护进程内验证**：同第五节原因；容器入口命令与已通过掉电 E2E 的
   gunicorn 命令逐字一致，compose 配置已静态校验。
2. **升级前遗留的受损任务不追溯**：若旧版本运行期间已有“订单已入库、回执未写”的任务
   （订单行无 `job_uuid`），升级到本版后该任务重放仍会多开一单/报重号一次；
   升级后新提交的任务全部受幂等保护。如需清理遗留，可按 `jobs` 表 `running` 任务与
   订单创建时间人工核对（未提供自动迁移，因无法可靠区分“自己开的单”与“真实重号”）。
3. **故障注入点留在生产代码中**：`QUEUE_CRASH_POINT` 环境变量未设置时零影响；
   设置后会让 worker 进程 `os._exit`——仅用于崩溃恢复自测，部署时不要设置。
4. **浏览器双击/重复提交不做去重**：两次 POST 是两个任务、按需求各开一单；
   如需“同一浏览器表单只开一单”，需另加表单令牌/客户端幂等键（未做）。
5. 其余限制（单进程队列、无认证等）同第四节，不变。
