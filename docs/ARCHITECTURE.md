# 架构说明

本文覆盖 Vestige 的领域模型、状态机、执行模型、一致性与失败语义，以及演进路径。
README 讲「是什么、怎么用」，这里讲「为什么这样拆」。

---

## 1. 领域边界

Vestige 只负责一件事：**把一条数据主体请求，变成一组可证明完成的跨系统操作**。
它不负责：

* 身份核验本身（只接收「已核验」这个事实）；
* 下游系统内部如何删除（由连接器实现）；
* 法律判断（合法性基础由请求方给出，系统只做一致性校验）。

这条边界很重要：一旦把「法律判断」塞进系统，状态机就会变成无法测试的泥潭。
系统能做的是**把判断所需的证据固化下来**（谁在什么时候基于什么依据做了什么）。

---

## 2. 数据模型

### 2.1 数据地图

```
systems ──< datasets ──< fields ──< lineage >── fields
   │                        │
   └── subject_records ─────┘         (模拟下游系统里真实的数据行)
```

| 表 | 关键字段 | 设计说明 |
| --- | --- | --- |
| `systems` | `impact`, `approval_needed`, `fault_mode` | 影响等级决定是否需要人工审批；`fault_mode` 仅用于演练 |
| `datasets` | `retention_days`, `classification` | 保留期与分级是合规台账的最小信息 |
| `fields` | `pii_category`, `is_locator`, `confirmed`, `erasable` | `is_locator` 决定能否作为闭包种子；`confirmed` 决定是否参与闭包 |
| `lineage` | `transform`, `erasable` | `aggregate` → `erasable=0`，闭包在此终止 |
| `subject_records` | `subject_key`, `dataset_id`, `restricted` | 用一张表模拟 6 个系统的数据；`restricted` 支撑「限制处理」 |
| `consents` | `status`, `withdrawn_at` | 受理阶段的一致性校验依据 |

### 2.2 请求与执行

```
requests ──< request_fields >── fields        (本次闭包命中的字段与角色)
    │
    ├──< tasks ──< task_fields >── fields     (按系统分组、带字段范围)
    │       │
    │       └──< evidence                     (回执 / 死信 / 导出包)
    ├──< verifications                        (每轮每系统的残留)
    └──< evidence                             (受理/计划/审批/复检/证明)
```

`tasks.idempotency_key = "{request_id}:{system_id}:{action}"` 唯一，
保证「重算计划」不会重复建任务，也保证同一个请求对同一系统的同一动作只有一条执行记录。

`task_fields` 不只是装饰：执行器据此推导出**数据集范围**，连接器只在该范围内操作。

---

## 3. 请求状态机

```
received ──triage──► triaged ──plan──► planned ──dispatch──► executing
   │                   │                                        │
   ├──reject──► rejected│                                        ├──verify(全通过)──► completed
   │                    └──cancel──► cancelled ◄──cancel────────┤
   └──cancel──► cancelled                                       ├──verify(有残留, 轮次未耗尽)──┐
                                                                │                              │
                                                                └──verify(轮到耗尽)──► partially_failed
                                          executing ◄───────────────────────────────────────────┘
```

约束（`requests.ALLOWED`）：

| 当前 | 允许迁移 |
| --- | --- |
| `received` | `triaged` / `rejected` / `cancelled` |
| `triaged` | `planned` / `rejected` / `cancelled` |
| `planned` | `executing` / `cancelled` |
| `executing` | `verifying` / `partially_failed` / `cancelled` |
| `verifying` | `completed` / `executing` / `partially_failed` / `cancelled` |
| 终态 | 无 |

**为什么终态不可逆**：`completed` 之后又回到 `executing` 会让「删除证明」失去意义。
需要追加处理时应当新建请求，让证据链各自独立——审计要的是可追溯，不是可修改。

### 3.1 受理门（triage）

两个不对称的门，对应两类真实风险：

| 请求类型 | 条件 | 结果 |
| --- | --- | --- |
| `erase` | 主体存在 `granted` 同意且未选择「同时撤销」且依据是 `consent_withdrawn` | 拒绝 `active_consent` |
| `access` | 未声明 `identity_verified` | 拒绝 `identity_unverified` |

删除的门防的是「依据自相矛盾」（声称撤回同意，但同意仍然有效）；
访问的门防的是**数据泄露**——访问请求会把个人数据复制给请求方，身份未核验时拒绝是唯一正确选择。

受理通过后如果存在有效同意，会一并撤销并写证据（`withdrawn_consents`）。

### 3.2 SLA

`SLA_DAYS[(region, type)]`：中国 15 天、欧盟 30 天、美国加州 45 天，缺省 30 天。
`due_at` 在创建时确定，`overdue` 在读取时计算（不落库，避免需要定时任务刷新）。

---

## 4. 影响面闭包

`graph.closure(conn, seeds)` 的规则：

1. 种子字段 `role=locator`、`depth=0`；
2. 边的 `erasable=0`（aggregate）→ 目标记 `exempt`，**不继续向下**；
3. 目标字段 `confirmed=0` → 记 `unconfirmed`，**不继续向下**，并加入 `truncated`；
4. 环用祖先链检测（BFS 中维护 parent），记录 `cycles` 后跳过；
5. `max_depth=12`、`max_nodes=4000` 作为防御性上限。

复杂度：字段数 `F`、边数 `E`，单次闭包 `O(F + E)`。实测 25 字段 / 9 边时进程内 **0.17ms**。

**为什么用内存图而不是递归 SQL**：字段级血缘的查询是「一次闭包、多次判角色」，
递归 CTE 在 SQLite 上需要多次往返，且难以做环检测与截断语义。代价是每次请求多做一次全表读；
字段规模到十万级时应改为「按主体标识字段预计算 + 缓存」，或迁移到图数据库。

---

## 5. 执行模型

### 5.1 计划编译（plan）

```
seeds(全部已确认的直接标识字段)
   └─► closure ─┬─► locator/derived ─► 按 system 分组 ─► tasks(action)
                ├─► exempt          ─► evidence: exemption
                └─► unconfirmed     ─► evidence: risk_unconfirmed
```

`plan_version` 每次重算 +1，写入 `plan` 证据。`resync` 允许在 `planned/executing/verifying` 调用，
只补新增系统的任务——血缘变更后不需要重跑已完成的回执。

### 5.2 租约（lease）

```
claim:  UPDATE tasks SET state='running', lease_owner=?, lease_until=now+lease
        WHERE state='pending' AND next_at<=now
reclaim: SELECT ... WHERE state='running' AND lease_until < now
         → attempts+1；超过上限则 dead，否则回 pending
```

为什么不是简单的 `running` 标记：执行器可能被 kill -9，任务会永远卡在 `running`。
租约让「崩溃」变成可恢复状态，同时 `attempts` 防止毒任务反复被接管。

`heartbeat` 只对持有租约的 worker 生效（`WHERE lease_owner=?`），避免 A 续 B 的租约。

### 5.3 失败语义

| 失败类型 | 处理 | 证据 |
| --- | --- | --- |
| 连接器抛 `ConnectorError` | `attempts+1`，指数退避重排 | 无（中间失败只写审计） |
| 达到 `max_attempts` | `dead` | `task_dead` |
| 未知异常 | 同 `ConnectorError`，但记录 `type: msg` | 同上 |
| 租约过期 | `attempts+1` 后重排或 `dead` | 审计 `executor.reclaim` |
| 系统「假成功」（残留>0） | 复检捕获 → 重开 | `verification` + `closure_failure` |

### 5.4 复检

```python
residual = connector.residual(subject, action, datasets_for_task(task))
passed   = residual == 0
```

对 `erase` 数剩余行；对 `restrict` 数未打标的行；对 `rectify` 数未打补丁的行；
对 `export` 检查是否已产生导出证据。**只有全部 passed 才 `completed`**。

重开轮次上限 `max_verify_rounds=2`：第 1、2 轮失败重开，第 3 轮仍失败则 `partially_failed`。
设上限是因为「无限重试」在合规场景下等价于「永远不闭环」，反而不如显式失败交给人工。

---

## 6. 证据与审计

两条独立的链：

| 链 | 粒度 | 用途 | 校验入口 |
| --- | --- | --- | --- |
| `evidence` | 每请求一条链 | 单个请求的完整过程与删除证明 | `GET /api/requests/{id}/evidence/verify` |
| `audit` | 全局一条链 | 所有写操作（谁改了什么） | `GET /api/admin/audit/verify` |

两者都是 `hash = sha256(canonical_json({prev, payload_hash, kind/target, ts}))`。
校验时同时重算 `payload`，所以「改 payload」和「改 hash」都会被发现。

删除证明（certificate）包含：主体摘要、覆盖系统、失败系统、每轮复检结果、证据条数、链校验结果、
以及一段**条件化结论**——未完成时明确写「不构成删除证明」。

---

## 7. 一致性、并发与容量

### 7.1 并发控制

| 场景 | 机制 |
| --- | --- |
| 并发创建同一 `Idempotency-Key` | 先查后插 + `UNIQUE(idempotency_key)` 兜底，捕获 `IntegrityError` 回放 |
| 多 worker 抢任务 | `UPDATE ... WHERE state='pending'` 的行级判断 + 写锁保证线性化 |
| 并发复检 | 状态迁移在写事务内校验，只有一个能成功，其余 409 |
| 审计链并发追加 | 写事务内「读上一条 hash → 插入」，由写锁串行化 |

### 7.2 为什么是单进程写锁

SQLite 的 `busy_timeout` 在写竞争时指数退避，8 并发下把 `POST` 的 p99 推到 **993ms**。
改成进程内 `RLock` + `BEGIN IMMEDIATE` 后：p99 **42ms**，吞吐 71 → **314 rps**。

代价：写吞吐被单写者封顶，且多进程部署时锁失效（会退回 SQLite 的 busy handler）。
多节点方案见第 8 节。

### 7.3 容量画像（Windows 单进程、8 并发）

| 端点 | 吞吐 | p50 | p99 |
| --- | --- | --- | --- |
| `GET /api/catalog/impact` | 265 rps | 29.7ms | 50.0ms |
| `POST /api/requests` | 314 rps | 24.1ms | 42.1ms |

进程内闭包 0.17ms、单请求 curl 3.3ms——说明 **30ms 的 p50 由 HTTP 运行时（Windows asyncio + 线程池）造成**，
不是业务算法。因此扩容应优先「加进程/加节点 + 读多副本」，而不是优化图遍历。

---

## 8. 演进路径

1. **存储**：PostgreSQL 替代 SQLite；`tasks` 用 `SELECT ... FOR UPDATE SKIP LOCKED` 直接做多节点抢占，
   去掉自建租约表；`evidence` 用追加表 + 分区，便于按年归档。
2. **连接器**：定义 `Connector` 协议（`describe/count/purge/restrict/rectify/export/verify`），
   按系统实现；增加「分页 + 断点续删」以支持百万行主体。
3. **证据锚定**：每日把各请求链尾聚合为根哈希，写入 WORM 对象存储或 RFC 3161 时间戳。
4. **多租户**：`tenant_id` 下沉到所有表，令牌绑定租户；审批门按租户策略配置。
5. **血缘来源**：从 SQL 解析/数据目录（DataHub、OpenMetadata）自动导入，而不是手工登记。
6. **可观测性**：接入 OpenTelemetry，把 `request_id` 贯穿 API→executor→connector。

---

## 9. 设计对照：如果换成别的做法会怎样

| 备选方案 | 为什么不选 |
| --- | --- |
| 每条请求一个后台线程跑完 | 无法应对进程重启；进度不可见；审批门无处安放 |
| 用 Celery/Redis 队列 | 本地一键运行的成本变高，且本项目的关键不是队列本身而是「残留复检 + 证据」 |
| 表级血缘 | 过度删除（把聚合表也删了），合规上同样不可接受 |
| 复检只看任务状态 | 「假删除」类事故无法发现——这是本项目最核心的一条不变量 |
| 用区块链存证 | 复杂度与运维成本远超收益；哈希链已能覆盖内部审计与监管问询 |
