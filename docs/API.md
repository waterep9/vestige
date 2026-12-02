# API 文档

Base URL：`http://127.0.0.1:8080`，交互式文档：`/docs`（OpenAPI）。

## 认证

所有 `/api/**` 请求需要 Bearer 令牌，首次启动会生成全权令牌写入 `data/vestige.token`。

```bash
Authorization: Bearer vtg.tk_xxxxxxxx.yyyyyyyyyyyyyyyyyyyyyyy
```

令牌格式 `vtg.<token_id>.<secret>`，库中只存 `sha256(secret)`。
`POST /api/admin/tokens` 可签发限权令牌：

```json
{"label": "catalog-reader", "scopes": ["catalog:read", "rights:read"]}
```

| 作用域 | 说明 |
| --- | --- |
| `catalog:read` / `catalog:write` | 读取 / 登记数据地图 |
| `discovery:run` / `discovery:decide` | 触发扫描 / 裁定发现 |
| `rights:read` / `rights:write` | 查看 / 推进请求 |
| `rights:approve` | 审批高影响系统任务 |
| `rights:execute` | 驱动执行引擎与复检 |
| `evidence:read` | 读取证据链与证明 |
| `admin` | 令牌管理与演示数据（包含全部权限） |

错误统一为：

```json
{"error": {"code": "invalid_state", "message": "只有 received 状态可受理"}}
```

| HTTP | code 示例 | 含义 |
| --- | --- | --- |
| 401 | `missing_token` / `invalid_token` | 未认证 / 令牌无效或吊销 |
| 403 | `missing_scope` / `unknown_scope` | 作用域不足 |
| 404 | `not_found` | 资源不存在 |
| 409 | `invalid_state` / `duplicate_system` / `empty_plan` / `tasks_in_flight` | 状态或唯一性冲突 |
| 413 | `payload_too_large` | 请求体超过 `VESTIGE_MAX_BODY_BYTES` |
| 429 | `rate_limited` | 令牌桶限流 |

---

## 数据地图

### GET /api/catalog/overview

目录与请求概览。

```json
{
  "catalog": {"systems": 7, "datasets": 10, "fields": 26, "lineage_edges": 10,
              "pii_fields": 12, "locators": 6, "pending_discoveries": 0},
  "requests_by_status": {"completed": 3, "partially_failed": 1},
  "tasks_by_state": {"succeeded": 24, "dead": 1},
  "pii_categories": {"email": 7, "phone_cn": 2, "person_name": 2}
}
```

### GET /api/catalog/map

系统 → 数据集 → 字段的完整树，附带 `edges` 与 `cycles`。

### GET /api/catalog/impact?field_ids=fld_a,fld_b

闭包预览。`field_ids` 省略时以全部直接标识字段为种子。

```json
{
  "seed_count": 5,
  "depth": 2,
  "systems": ["分析数仓", "客户关系系统", "导出文件中转", "推荐特征库", "站内搜索索引"],
  "exempt": [{"field": "gmv", "system": "分析数仓", "reason": "aggregate 聚合匿名化，不可定位到个人"}],
  "unconfirmed": [{"field": "customer_email", "system": "BI 报表缓存",
                   "reason": "下游字段未确认 PII 分类，需先完成发现确认"}],
  "nodes": [{"field": "email", "system": "客户关系系统", "role": "locator", "depth": 0}],
  "cycles": [],
  "truncated": []
}
```

### POST /api/catalog/systems

```json
{"name": "客服工单", "owner": "客服", "kind": "oltp", "region": "cn",
 "impact": "low", "approval_needed": false, "fault_mode": "none"}
```

`impact` ∈ `low|medium|high`；`high` 会自动置 `approval_needed`。

### POST /api/catalog/datasets

```json
{"system_id": "sys_xxx", "name": "tickets", "retention_days": 730, "classification": "confidential"}
```

### POST /api/catalog/fields

```json
{"dataset_id": "ds_xxx", "name": "requester_email", "pii_category": "email",
 "confirmed": true, "is_locator": true, "erasable": true, "classification": 3}
```

### POST /api/catalog/lineage

```json
{"from_field": "fld_src", "to_field": "fld_dst", "transform": "aggregate", "note": "按天汇总"}
```

`transform` ∈ `copy|derive|join|aggregate`；`aggregate` 自动 `erasable=0`。

### GET /api/catalog/health

`{"cycles": [], "isolated_fields": 12, "unclassified_fields": 14}`

---

## PII 发现

### POST /api/discovery/scan

```json
{"dataset_id": "", "field_ids": [], "sample_limit": 60}
```

返回每列的裁定建议，超过 60% 命中率才产生 `pending` 发现。

```json
{"scanned": 26,
 "results": [{"field_id": "fld_x", "field": "customer_email", "dataset": "cached_reports",
              "verdict": "pending", "discovery_id": "dsc_x", "detector": "email_v1",
              "category": "email", "confidence": 0.99, "sampled": 3, "matches": 3}]}
```

已有结论（`confirmed`/`rejected`）不会被覆盖，返回 `verdict` 为原状态。

### GET /api/discovery/pending

待裁定列表，按置信度倒序。

### POST /api/discovery/{discovery_id}/decide

```json
{"decision": "confirm", "category": "email"}
```

`confirm` 会写回字段的 `pii_category/confirmed/is_locator/classification`；
重复裁定返回 409 `already_decided`。

---

## 数据主体请求

### POST /api/requests

| Header | 说明 |
| --- | --- |
| `Idempotency-Key` | 可选；相同键返回同一请求并带 `"replayed": true` |

```json
{"type": "erase", "subject_key": "alice@example.com", "region": "eu",
 "legal_basis": "consent_withdrawn", "justification": "",
 "options": {"withdraw_consents": true, "identity_verified": false,
             "patch": {"full_name": "张三丰"}}}
```

| 字段 | 取值 |
| --- | --- |
| `type` | `erase` / `access` / `rectify` / `restrict` |
| `region` | `cn`(15 天) / `eu`(30 天) / `us_ca`(45 天) / 其他(30 天) |
| `legal_basis` | `consent_withdrawn` / `objection_upheld` / `legal_obligation` / `contract_necessity` / `vital_interest` |
| `options.withdraw_consents` | 删除请求遇到有效同意时必须为 true |
| `options.identity_verified` | 访问请求必须为 true |
| `options.patch` | `rectify` 的更正内容（只覆盖已存在字段） |

响应中的 `subject_key` 会被掩码为 `subject_key_masked`（如 `al***`），
完整标识只在创建时落库，查询接口不返回明文。

### GET /api/requests?status=executing&limit=50

列表，含 `task_count` / `succeeded` / `sla_remaining_hours`。

### GET /api/requests/{id}

```json
{"request": {"id": "dsr_xxx", "type": "erase", "status": "executing", "plan_version": 1,
             "sla_due_at": 1797494368.15, "overdue": false, "payload": {"withdraw_consents": true}},
 "tasks": [{"id": "tsk_x", "system_name": "客户关系系统", "action": "erase",
            "state": "awaiting_approval", "attempts": 0, "affected": 2, "approval_needed": 1}],
 "verifications": [{"round": 1, "system_name": "分析数仓", "before": 3, "residual": 0, "passed": 1}],
 "fields": [{"role": "locator", "field": "email", "dataset": "customer_profile", "system": "客户关系系统"}],
 "evidence_count": 7}
```

### 状态推进端点

| 端点 | 前置状态 | 说明 |
| --- | --- | --- |
| `POST /{id}/triage` | `received` | 受理门校验，可能直接 `rejected` |
| `POST /{id}/plan` | `triaged`/`planned`/`executing`/`verifying` | 编译计划，`plan_version+1` |
| `POST /{id}/resync` | 同上 | 语义化别名，用于血缘变更后补任务 |
| `POST /{id}/dispatch` | `planned` | 进入 `executing` |
| `POST /{id}/approve` | 任意 | 放行 `awaiting_approval` 任务；`{"system_id": "sys_x"}` 可只放行一个 |
| `POST /{id}/verify` | `executing`/`verifying` | 残留复检；有在途任务返回 409 |
| `POST /{id}/pursue` | 任意 | 计划→派发→执行→复检；遇审批门或待受理停下并给出 `trace` |
| `POST /{id}/cancel` | 非终态 | 取消请求与在途任务 |

`pursue` 的 `trace` 便于定位卡点：

```json
{"step": "blocked", "reason": "awaiting_approval", "tasks": 2}
```

### 证据与证明

| 端点 | 返回 |
| --- | --- |
| `GET /{id}/evidence` | 证据条目（`payload` 已解析为对象） |
| `GET /{id}/evidence/verify` | `{"valid": true, "checked": 9, "total": 9, "broken_seq": null}` |
| `GET /{id}/certificate` | 删除证明：覆盖系统、复检明细、链校验、条件化结论 |

证据类型：`intake` `triage` `triage_rejected` `plan` `exemption` `risk_unconfirmed`
`approval` `receipt` `export` `task_dead` `verification` `certificate_issued` `closure_failure`。

---

## 执行引擎

### GET /api/execution/queue

```json
{"rollup": {"pending": 3, "succeeded": 20, "awaiting_approval": 2},
 "next_wait": 0.0,
 "items": [{"id": "tsk_x", "state": "pending", "attempts": 0, "system_name": "分析数仓"}]}
```

### POST /api/execution/run

```json
{"drain": true, "limit": 20, "worker_id": "w1"}
```

`drain=true` 会持续领取直到没有可执行任务；否则只跑一批。

### GET /api/execution/tasks?state=dead

任务明细（含 `last_error`、`lease_owner`、`reopen_count`）。

---

## 管理

| 端点 | 作用 |
| --- | --- |
| `GET /api/admin/tokens` | 令牌列表（不含摘要） |
| `POST /api/admin/tokens` | 签发，**明文只返回一次** |
| `DELETE /api/admin/tokens/{id}` | 吊销 |
| `POST /api/admin/seed` | 装载演示数据（幂等） |
| `POST /api/admin/systems/{id}/fault` | 故障注入 `none|fail|flaky|stubborn`，仅用于演练 |
| `GET /api/admin/audit?limit=100` | 审计记录 |
| `GET /api/admin/audit/verify` | 审计链校验 |

---

## 运维端点

| 端点 | 说明 |
| --- | --- |
| `GET /healthz` | `{"status": "ok", "version": "1.0.0", "db": "..."}` |
| `GET /metrics` | Prometheus 文本（请求计数、延迟直方图、任务结果、复检结果） |
| `GET /api/meta` | 版本、状态列表、作用域清单 |
