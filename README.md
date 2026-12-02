# Vestige · 数据主体权利编排与可验证删除平台

> 当一位用户要求「删除我的数据」时，真正难的不是 `DELETE FROM users`，
> 而是回答三个问题：**数据散落在哪几个系统、删到什么程度算删干净、凭什么证明删干净了。**

Vestige 是围绕这三个问题构建的一个可运行系统：它维护**字段级数据地图与血缘**，
把一条数据主体请求（DSAR）编译成**跨系统执行计划**，
用带租约与审批门的执行器落地，再通过**残留复检 + 证据哈希链**签发删除证明。

---

## 1. 业务问题

GDPR 第 17 条、《个人信息保护法》第 47 条都要求「删除个人数据」，但工程现实是：

| 现实 | Vestige 的应对 |
| --- | --- |
| 同一份个人数据在 CRM、数仓、搜索索引、特征库、导出文件、报表缓存里各有一份 | 字段级血缘闭包，从标识字段推到全部下游副本 |
| 一个订单表里既有手机号也有金额，表级血缘会误伤 | 字段级 + 边语义（`copy/derive/join` vs `aggregate`） |
| 聚合报表是匿名化的，删了反而破坏合规所需的统计 | 聚合边标记为「豁免」，闭包穿透终止，并在计划中存证 |
| 下游有一列邮箱没人确认过是不是 PII | 未确认字段**不进删除范围**但作为「缺口」暴露，形成治理闭环 |
| 下游系统会超时、会抖动、会「声称删了其实没删」 | 租约 + 退避重试 + 死信 + 残留复检 + 重开 |
| 高影响系统不能由机器人直接删 | 审批门，任务停在 `awaiting_approval` |
| 监管会问「你怎么证明」 | 每步证据成链（哈希前驱链），篡改即断链 |

---

## 2. 架构

```
                        ┌──────────────────────────────────────────┐
   浏览器控制台 ───────► │  API 层 (FastAPI)                        │
   curl / SDK     ───────► │  认证(摘要令牌) · 作用域 · 令牌桶 · 体积防护 │
                        └───────┬──────────────────────────────────┘
                                │
        ┌───────────────────────┼─────────────────────────┐
        │                       │                         │
┌───────▼────────┐   ┌──────────▼─────────┐   ┌───────────▼──────────┐
│ catalog        │   │ rights             │   │ evidence             │
│ 系统/数据集/字段 │   │ 请求状态机          │   │ 证据哈希链            │
│ 字段级血缘      │   │ 计划编译            │   │ 删除证明              │
└───────┬────────┘   │ 复检与重开          │   └───────────┬──────────┘
        │            └──────────┬─────────┘               │
┌───────▼────────┐   ┌──────────▼─────────┐   ┌───────────▼──────────┐
│ graph          │   │ orchestrator       │   │ audit                │
│ 闭包 / 环检测   │   │ 派发→执行→复检      │   │ 全局审计链            │
└───────┬────────┘   └──────────┬─────────┘   └──────────────────────┘
        │                       │
┌───────▼────────┐   ┌──────────▼─────────┐
│ discovery      │   │ executor           │
│ 采样 + PII 探测 │   │ 租约/心跳/退避/死信  │
└───────┬────────┘   └──────────┬─────────┘
        │                       │
┌───────▼───────────────────────▼─────────────────────────────────────┐
│ connectors：被治理系统适配层（本仓库用同一张表模拟 6 个系统 + 故障语义）│
└───────────────────────────────┬─────────────────────────────────────┘
                                │
                     ┌──────────▼──────────┐
                     │ SQLite (WAL)         │
                     │ 线程局部连接 + 写锁   │
                     └─────────────────────┘
```

**分层原则**：领域逻辑（catalog / graph / requests / executor）不依赖 HTTP，
API 层只做参数校验与鉴权；`connectors` 是唯一与「外部系统」耦合的地方，
换成真实的下游（数仓 JDBC、对象存储 API、ES bulk delete）只需替换这一层。

目录：

```
vestige/
  config.py      运行期配置（环境变量）与 SLA 表
  db.py          SQLite 连接管理、建表、写锁
  catalog.py     数据地图登记与查询、影响面预览
  graph.py       字段级血缘闭包、环检测
  pii.py         PII 探测器（正则 + 校验位 + 启发式）
  discovery.py   采样扫描与人工裁定
  connectors.py  被治理系统适配层（含故障注入）
  requests.py    请求状态机、计划编译、复检
  executor.py    任务租约、重试、死信
  orchestrator.py 派发→执行→复检的编排
  evidence.py    证据哈希链、删除证明
  audit.py       操作审计链
  security.py    令牌签发/校验、作用域、限流
  metrics.py     Prometheus 文本指标
  api/           REST 路由（catalog/discovery/rights/execution/admin）
  static/        单页控制台（原生 JS，无构建步骤）
```

---

## 3. 关键设计取舍

### 3.1 字段级血缘，而不是表级

表级血缘会把「只做金额汇总」的下游拖进删除范围。Vestige 把血缘建模到字段，
并给边加上**语义**：

| transform | 含义 | 闭包行为 |
| --- | --- | --- |
| `copy` | 原样复制 | 继续向下、纳入删除范围 |
| `derive` | 派生（如邮箱哈希） | 继续向下、纳入删除范围 |
| `join` | 关联扩宽 | 继续向下、纳入删除范围 |
| `aggregate` | 聚合/匿名化 | 记为**豁免**并终止穿透 |

并且这个判断在执行时同样生效：任务携带「本系统里哪几个数据集在范围内」，
连接器只在这些数据集上删除。**图算出来的精度不会在执行时退回系统级**——
否则演示里的 `agg_daily_gmv`（按天聚合的 GMV）就会被连带删除。

### 3.2 未确认字段：宁可暴露缺口，也不静默漏删

闭包遇到「未确认 PII 分类」的字段会**截断**并记录为 `unconfirmed`：

* 不纳入删除（避免误删业务字段）；
* 写入 `risk_unconfirmed` 证据，在计划里显式暴露；
* 一旦人工确认该字段是 PII，后续请求自动把它纳入范围。

端到端测试里有一条专门验证这个闭环：第一次删除后 `cached_reports.customer_email` 仍然残留，
确认分类后第二次请求清零（`tests/test_e2e.py::test_unconfirmed_field_is_closable_after_confirmation`）。

### 3.3 执行引擎：租约、退避、死信

* 任务被领取时写入 `lease_owner/lease_until`，进程崩溃后租约过期可被其他 worker 接管，
  接管次数计入 `attempts`，避免毒任务无限重放；
* 失败按 `backoff_base × 2^(attempts-1)` 退避，超过 `max_attempts` 落死信并写证据；
* 回执以 `task_id` 唯一，重复执行不会产生两份回执；
* 高影响系统（CRM、特征库）在计划阶段就置为 `awaiting_approval`，
  执行器**看不到**这些任务，审批后才会变 `pending`。

### 3.4 复检与重开：只有残留为 0 才算闭环

`verify` 不看「任务是否成功」，只看**每个系统范围内的残留行数**：

```
残留 = 0                → completed（签发证明）
残留 > 0 且轮次未耗尽    → 重开失败系统的任务（reopen_count+1），回到 executing
残留 > 0 且轮次耗尽      → partially_failed（写 closure_failure 证据）
```

这正是「系统声称删了其实没删」（`stubborn` 故障）能被抓住的原因：
连接器返回 `affected=0` 但任务成功，复检依然发现 3 行残留。

### 3.5 确定性约束：单进程写锁 + 显式事务

写操作统一 `BEGIN IMMEDIATE`，并在进程内加一把写锁。原因：

* SQLite 的 busy handler 在竞争时会指数退避，实测 8 并发下 `POST` 的 p99 被放大到 **993ms**；
* 换成进程级写锁后，等待变成公平排队，p99 降到 **42ms**，吞吐从 71 提升到 314 rps。

代价是**写吞吐上限被单写者锁死**，多进程/多节点部署必须换成 PostgreSQL 或按主体分片。
这是有意识的取舍，不是没做。详见 `docs/ARCHITECTURE.md`。

### 3.6 证据链不是区块链

每条证据把上一条的 hash 纳入自身 hash，按请求独立成链。它防的是**事后篡改**：

```python
material = {"prev": prev_hash, "payload_hash": ..., "kind": ..., "seq": ..., "ts": ...}
hash = sha256(canonical_json(material))
```

把某条回执的 `affected` 从 3 改成 999，`/evidence/verify` 立刻在那一节点断裂。
它不防「有写权限的人重算整条链」——那需要外部时间戳/HSM 签名，属于下一阶段演进。

---

## 4. 快速开始

### 4.1 本地运行

```bash
python -m venv .venv
.venv/Scripts/activate            # Windows
# source .venv/bin/activate       # macOS / Linux
pip install -e ".[dev]"

python -m vestige.cli seed        # 建库 + 装载演示数据 + 生成引导令牌
python -m vestige.cli serve --port 8080
```

打开 <http://127.0.0.1:8080>，把 `data/vestige.token` 里的令牌粘到右上角即可。

也可以用 `uvicorn` 直接起：

```bash
uvicorn vestige.main:create_app --factory --host 127.0.0.1 --port 8080
```

### 4.2 Docker

```bash
docker compose up --build
# 控制台 http://localhost:8080 ，令牌在容器日志或挂载的 data/vestige.token
```

### 4.3 一条请求的完整生命周期（curl）

```bash
TOKEN=$(cat data/vestige.token)
H="Authorization: Bearer $TOKEN"

# 1. 看影响面：从全部直接标识字段算闭包
curl -s -H "$H" localhost:8080/api/catalog/impact | jq '.systems, .exempt, .unconfirmed'

# 2. 创建请求（删除）
REQ=$(curl -s -H "$H" -H 'Content-Type: application/json' -H 'Idempotency-Key: demo-1' \
  -d '{"type":"erase","subject_key":"alice@example.com","region":"eu",
       "legal_basis":"consent_withdrawn","options":{"withdraw_consents":true}}' \
  localhost:8080/api/requests | jq -r .id)

# 3. 受理 → 计划 → 派发 → 执行（高影响系统停在审批门）
curl -s -X POST -H "$H" localhost:8080/api/requests/$REQ/triage
curl -s -X POST -H "$H" localhost:8080/api/requests/$REQ/plan
curl -s -X POST -H "$H" localhost:8080/api/requests/$REQ/pursue | jq '.status, .view.tasks[].state'

# 4. 审批后一键闭环
curl -s -X POST -H "$H" localhost:8080/api/requests/$REQ/approve
curl -s -X POST -H "$H" localhost:8080/api/requests/$REQ/pursue | jq .status

# 5. 证据与证明
curl -s -H "$H" localhost:8080/api/requests/$REQ/evidence/verify | jq
curl -s -H "$H" localhost:8080/api/requests/$REQ/certificate | jq '.systems_covered, .statement'
```

完整端点见 [`docs/API.md`](docs/API.md)，交互式文档在 `/docs`。

### 4.4 验证

```bash
pytest                              # 111 项，含并发与端到端
python scripts/scenarios.py         # 42 项故障/并发演练（需全新数据目录）
python scripts/bench.py             # 基础压测
```

---

## 5. 测试、演练与压测结果

### 5.1 单元 / 集成 / 端到端

```
111 passed in 9.12s
```

覆盖：血缘闭包（多跳、豁免、缺口、环）、PII 探测器与发现裁定闭环、
状态机非法迁移、SLA 计算、审批门、退避与死信、租约接管、复检重开、
证据链与审计链篡改检测、权限与限流、体积防护、并发（幂等键竞争、任务抢占、并发复检）、
端到端闭环与计划重算。

### 5.2 故障与并发演练 `scripts/scenarios.py`

```
=== 演练结果: 42/42 通过，用时 6.03s ===
```

10 组场景：影响面与目录健康、两条受理门（有效同意 / 未核验身份）、
正常闭环（含证明与数据核验：明细清零、聚合保留、缺口残留）、幂等重放、
系统不可用→死信→部分失败→故障恢复后可闭环、系统「假删除」→残留→重开→部分失败、
血缘新增→计划重算只补新任务、三执行器并发抢占、证据篡改断链、指标与审计链。

### 5.3 压测 `scripts/bench.py`（Windows / 单 uvicorn 进程 / 8 并发）

| 场景 | 吞吐 | p50 | p99 | 错误 |
| --- | --- | --- | --- | --- |
| 血缘闭包 `GET /api/catalog/impact` | 265 rps | 29.7ms | 50.0ms | 0 |
| 请求受理 `POST /api/requests` | 314 rps | 24.1ms | 42.1ms | 0 |
| 端到端删除编排（40 主体 / 400 行） | 251 行/s（25 请求/s） | — | — | 0 |

值得注意的是：**进程内调用 `impact_preview` 只要 0.17ms**（p50，50 次采样）。
也就是说 30ms 的 p50 全部来自 HTTP 运行时（Windows + 单进程 asyncio + 线程池），
不是闭包算法本身——这决定了扩容方向应该是「加进程/加节点」而不是「优化图算法」。
端到端 25 请求/s 也是 5 次串行 HTTP 往返 × SQLite 单写者叠加的结果，属于部署形态限制。

---

## 6. 界面

控制台是原生 JS 单页（无构建步骤），四个面板对应四类工作：

**影响面** —— 从种子标识出发的闭包，按角色分组（种子 / 下游副本 / 豁免 / 缺口）：

![影响面](docs/screenshots/impact.png)

**请求工作台** —— 状态机进度、任务表（含审批标记与尝试次数）、每轮复检结果：

![请求工作台](docs/screenshots/requests.png)

**证据与审计** —— 按请求独立成链的过程证据，链校验结果实时显示：

![证据链](docs/screenshots/evidence.png)

**PII 发现** —— 采样得到的候选列，必须人工确认才会进入闭包：

![PII 发现](docs/screenshots/discovery.png)

---

## 7. API 速览

| 方法 | 路径 | 作用域 | 说明 |
| --- | --- | --- | --- |
| GET | `/api/catalog/overview` | `catalog:read` | 目录与请求概览 |
| GET | `/api/catalog/map` | `catalog:read` | 系统/数据集/字段/血缘全图 |
| GET | `/api/catalog/impact` | `catalog:read` | 影响面闭包（可只算指定字段） |
| POST | `/api/catalog/systems` · `datasets` · `fields` · `lineage` | `catalog:write` | 登记数据地图 |
| POST | `/api/discovery/scan` | `discovery:run` | 采样扫描 PII |
| POST | `/api/discovery/{id}/decide` | `discovery:decide` | 确认 / 驳回 |
| POST | `/api/requests` | `rights:write` | 创建 DSAR（支持 `Idempotency-Key`） |
| POST | `/api/requests/{id}/triage` | `rights:write` | 受理（同意状态 / 身份核验门） |
| POST | `/api/requests/{id}/plan` · `resync` | `rights:write` | 生成 / 重算计划 |
| POST | `/api/requests/{id}/approve` | `rights:approve` | 放行高影响系统任务 |
| POST | `/api/requests/{id}/pursue` | `rights:execute` | 派发→执行→复检一键推进 |
| POST | `/api/requests/{id}/verify` | `rights:execute` | 残留复检 |
| GET | `/api/requests/{id}/evidence` · `/verify` · `/certificate` | `evidence:read` | 证据链与删除证明 |
| GET | `/metrics` · `/healthz` | — | 指标与健康检查 |

作用域清单与令牌签发见 `GET /api/meta`、`POST /api/admin/tokens`。

---

## 8. 已知边界与下一步

* **单写者**：SQLite + 进程写锁只适合单节点。多节点需要把 `requests/tasks` 迁到 PostgreSQL，
  用 `SELECT ... FOR UPDATE SKIP LOCKED` 替代租约表。
* **连接器是模拟的**：真实接入需要按系统实现 `count/purge/restrict/rectify/export`，
  并处理分页、限流、部分失败（当前 `affected` 是全量成功才写入）。
* **证据链没有外部锚定**：可加每日根哈希写入 WORM 存储/时间戳服务。
* **PII 探测器是规则型**：生产可接命名实体识别模型，但人工裁定环节不应省。
* **没有真正的多租户**：当前按「令牌 + 作用域」做管理边界，若要做 SaaS 化需要引入租户维度到所有表。

---

## 9. 许可

MIT
