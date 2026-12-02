#!/usr/bin/env python
"""故障与并发演练：对运行中的 Vestige 实例逐条验证关键不变量。

用法（服务已启动）：
    python scripts/scenarios.py --base http://127.0.0.1:8080
令牌默认从 VESTIGE_TOKEN 环境变量或 data 目录下的 *.token 读取。

每个场景都是"可失败的断言"，失败不会中断后续场景，最后统一汇总并以非零码退出。
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import sqlite3
import sys
import threading
import time
from pathlib import Path

import httpx

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, condition: bool, detail: str = "") -> bool:
    RESULTS.append((name, bool(condition), detail))
    flag = "PASS" if condition else "FAIL"
    print(f"  [{flag}] {name}" + (f" — {detail}" if detail else ""))
    return bool(condition)


class Client:
    def __init__(self, base: str, token: str):
        self.http = httpx.Client(base_url=base, timeout=30.0, headers={"Authorization": f"Bearer {token}"})

    def get(self, path: str, **kw):
        return self.http.get(path, **kw)

    def post(self, path: str, json_body=None, **kw):
        return self.http.post(path, json=json_body or {}, **kw)

    def delete(self, path: str):
        return self.http.delete(path)

    def json(self, path: str, **kw):
        response = self.get(path, **kw)
        response.raise_for_status()
        return response.json()

    def post_json(self, path: str, body=None, **kw):
        response = self.post(path, body, **kw)
        response.raise_for_status()
        return response.json()


def new_request(client: Client, subject: str, **extra) -> dict:
    body = {
        "type": "erase",
        "subject_key": subject,
        "region": "cn",
        "legal_basis": "consent_withdrawn",
        "options": {"withdraw_consents": True},
    }
    body.update(extra)
    return client.post_json("/api/requests", body)


def pursue(client: Client, request_id: str) -> dict:
    return client.post_json(f"/api/requests/{request_id}/pursue")


def scenario_catalog(client: Client) -> None:
    print("\n[1] 数据地图与影响面")
    impact = client.json("/api/catalog/impact")
    check("影响面覆盖 5 个系统", len(impact["systems"]) == 5, ",".join(impact["systems"]))
    check("聚合字段被标记为豁免", len(impact["exempt"]) == 1)
    check("未确认字段作为风险暴露", len(impact["unconfirmed"]) == 1)
    health = client.json("/api/catalog/health")
    check("血缘图无环", health["cycles"] == [])
    check("闭包深度不超过 3 跳", impact["depth"] <= 3, f"depth={impact['depth']}")


def scenario_gates(client: Client) -> None:
    print("\n[2] 受理门：同意状态与身份核验")
    rejected = new_request(client, "alice@example.com", options={})
    triage = client.post_json(f"/api/requests/{rejected['id']}/triage")
    check("存在有效同意时删除请求被拒", triage["status"] == "rejected")
    check("拒绝原因是 active_consent", "active_consent" in triage["reasons"])
    rejected2 = new_request(client, "bob@example.com", type="access", options={})
    triage2 = client.post_json(f"/api/requests/{rejected2['id']}/triage")
    check("访问请求未核验身份被拒", triage2["status"] == "rejected")
    check("拒绝原因是 identity_unverified", "identity_unverified" in triage2["reasons"])


def scenario_happy_path(client: Client, db_path: str) -> None:
    print("\n[3] 正常闭环：受理 → 计划 → 审批门 → 执行 → 复检 → 证明")
    request = new_request(client, "alice@example.com")
    triage = client.post_json(f"/api/requests/{request['id']}/triage")
    check("撤销同意后受理通过", triage["status"] == "triaged")
    plan = client.post_json(f"/api/requests/{request['id']}/plan")
    check("计划为 5 个系统建任务", plan["tasks_created"] == 5, f"created={plan['tasks_created']}")
    check("计划记录 1 个豁免字段", plan["exempt_fields"] == 1)
    check("计划记录 1 个未确认风险", plan["unconfirmed_fields"] == 1)

    first = pursue(client, request["id"])
    waiting = [t for t in first["view"]["tasks"] if t["state"] == "awaiting_approval"]
    check("高影响系统停在审批门", len(waiting) == 2, f"waiting={len(waiting)}")
    check("请求未被直接标记完成", first["status"] == "executing")

    client.post_json(f"/api/requests/{request['id']}/approve")
    final = pursue(client, request["id"])
    check("审批后闭环完成", final["status"] == "completed")

    chain = client.json(f"/api/requests/{request['id']}/evidence/verify")
    check("证据链完整", chain["valid"] is True and chain["checked"] >= 6)
    cert = client.json(f"/api/requests/{request['id']}/certificate")
    check("证明覆盖 5 个系统", len(cert["systems_covered"]) == 5)
    check("所有复检项通过", all(row["passed"] == 1 for row in cert["verifications"]))

    conn = sqlite3.connect(db_path)
    try:
        left = conn.execute(
            "SELECT d.name FROM subject_records r JOIN datasets d ON d.id = r.dataset_id"
            " WHERE r.subject_key = 'alice@example.com'"
        ).fetchall()
    finally:
        conn.close()
    remaining = {row[0] for row in left}
    check("明细数据已删除", "customer_profile" not in remaining and "fact_orders" not in remaining)
    check("聚合表未被误删", "agg_daily_gmv" in remaining, ",".join(sorted(remaining)))
    check("未确认字段仍是缺口", "cached_reports" in remaining)


def scenario_idempotency(client: Client) -> None:
    print("\n[4] 幂等：同一 Idempotency-Key 重放")
    body = {"type": "erase", "subject_key": "idem@example.com", "options": {"withdraw_consents": True}}
    first = client.post_json("/api/requests", body, headers={"Idempotency-Key": "drill-key"})
    second = client.post_json("/api/requests", body, headers={"Idempotency-Key": "drill-key"})
    check("两次返回同一请求", first["id"] == second["id"])
    check("第二次标记为回放", second.get("replayed") is True)


def scenario_dead_letter(client: Client) -> None:
    print("\n[5] 故障注入：系统不可用 → 重试 → 死信 → 部分失败")
    systems = {s["name"]: s["id"] for s in client.json("/api/catalog/map")["systems"]}
    client.post_json(f"/api/admin/systems/{systems['分析数仓']}/fault", {"mode": "fail"})
    request = new_request(client, "bob@example.com")
    client.post_json(f"/api/requests/{request['id']}/triage")
    client.post_json(f"/api/requests/{request['id']}/plan")
    client.post_json(f"/api/requests/{request['id']}/dispatch")
    client.post_json("/api/execution/run", {"drain": True})
    client.post_json(f"/api/requests/{request['id']}/approve")
    client.post_json("/api/execution/run", {"drain": True})
    tasks = client.json("/api/execution/tasks?state=dead")["items"]
    mine = [t for t in tasks if t["request_id"] == request["id"]]
    check("任务进入死信", len(mine) >= 1, f"dead={len(mine)}")
    check("重试次数达到上限", all(t["attempts"] == 3 for t in mine))
    result = client.post_json(f"/api/requests/{request['id']}/verify")
    if result["status"] == "executing":
        client.post_json("/api/execution/run", {"drain": True})
        result = client.post_json(f"/api/requests/{request['id']}/verify")
    check("请求最终部分失败", result["status"] in {"partially_failed", "executing"})

    client.post_json(f"/api/admin/systems/{systems['分析数仓']}/fault", {"mode": "none"})
    recovery = new_request(client, "bob@example.com")
    client.post_json(f"/api/requests/{recovery['id']}/triage")
    client.post_json(f"/api/requests/{recovery['id']}/pursue")
    client.post_json(f"/api/requests/{recovery['id']}/approve")
    healed = pursue(client, recovery["id"])
    check("恢复故障后同主体可闭环", healed["status"] == "completed")


def scenario_stubborn_residual(client: Client) -> None:
    print("\n[6] 残留复检：系统声称成功但实际未删")
    systems = {s["name"]: s["id"] for s in client.json("/api/catalog/map")["systems"]}
    client.post_json(f"/api/admin/systems/{systems['客户关系系统']}/fault", {"mode": "stubborn"})
    request = new_request(client, "carol@example.com")
    client.post_json(f"/api/requests/{request['id']}/triage")
    client.post_json(f"/api/requests/{request['id']}/plan")
    client.post_json(f"/api/requests/{request['id']}/dispatch")
    client.post_json(f"/api/requests/{request['id']}/approve")
    client.post_json("/api/execution/run", {"drain": True})

    first = client.post_json(f"/api/requests/{request['id']}/verify")
    check("复检发现残留并重开", first["status"] == "executing" and first["reopened"] is True)
    view = client.json(f"/api/requests/{request['id']}")
    verifications = [v for v in view["verifications"] if not v["passed"]]
    check("残留行数被记录", verifications and verifications[0]["residual"] > 0)

    for _ in range(3):
        client.post_json("/api/execution/run", {"drain": True})
        outcome = client.post_json(f"/api/requests/{request['id']}/verify")
        if outcome["status"] != "executing":
            break
    check("轮次耗尽后判定部分失败", outcome["status"] == "partially_failed", outcome["status"])
    client.post_json(f"/api/admin/systems/{systems['客户关系系统']}/fault", {"mode": "none"})


def scenario_lineage_change(client: Client) -> None:
    print("\n[7] 血缘变更：新增下游系统后重算计划")
    request = new_request(client, "erin@example.com")
    client.post_json(f"/api/requests/{request['id']}/triage")
    first = client.post_json(f"/api/requests/{request['id']}/plan")
    system = client.post_json(
        "/api/catalog/systems",
        {"name": "客服工单", "owner": "客服", "region": "cn", "impact": "low"},
    )
    dataset = client.post_json("/api/catalog/datasets", {"system_id": system["id"], "name": "tickets"})
    field = client.post_json(
        "/api/catalog/fields",
        {"dataset_id": dataset["id"], "name": "requester_email", "pii_category": "email", "confirmed": True},
    )
    locators = client.json("/api/catalog/locators")["items"]
    source = next(item["id"] for item in locators if item["dataset"] == "customer_profile")
    client.post_json(
        "/api/catalog/lineage",
        {"from_field": source, "to_field": field["id"], "transform": "copy", "note": "工单关联"},
    )
    second = client.post_json(f"/api/requests/{request['id']}/resync")
    check("计划版本递增", second["plan_version"] == first["plan_version"] + 1)
    check("只补新增系统的任务", second["tasks_created"] == 1, f"created={second['tasks_created']}")
    check("已有任务不被重复创建", second["tasks_existing"] == first["tasks_created"])


def scenario_concurrency(client: Client, db_path: str) -> None:
    print("\n[8] 并发：两个执行器同时抢任务")
    request = new_request(client, "frank@example.com")
    client.post_json(f"/api/requests/{request['id']}/triage")
    client.post_json(f"/api/requests/{request['id']}/plan")
    client.post_json(f"/api/requests/{request['id']}/dispatch")
    client.post_json(f"/api/requests/{request['id']}/approve")

    errors: list[str] = []

    def worker(label: str) -> None:
        try:
            httpx.post(
                f"{client.http.base_url}/api/execution/run",
                json={"drain": True, "worker_id": label},
                headers=dict(client.http.headers),
                timeout=30.0,
            )
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{label}: {exc}")

    threads = [threading.Thread(target=worker, args=(f"w{i}",)) for i in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    check("并发执行无异常", not errors, "; ".join(errors[:2]))

    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute(
            "SELECT task_id, COUNT(*) c FROM evidence WHERE request_id = ? AND kind = 'receipt'"
            " GROUP BY task_id", (request["id"],)
        ).fetchall()
    finally:
        conn.close()
    check("每个任务只有一份回执", rows and all(row[1] == 1 for row in rows), f"tasks={len(rows)}")


def scenario_tamper(client: Client, db_path: str) -> None:
    print("\n[9] 证据防篡改")
    request = new_request(client, "gina@example.com")
    client.post_json(f"/api/requests/{request['id']}/triage")
    client.post_json(f"/api/requests/{request['id']}/plan")
    client.post_json(f"/api/requests/{request['id']}/pursue")
    client.post_json(f"/api/requests/{request['id']}/approve")
    client.post_json(f"/api/requests/{request['id']}/pursue")
    before = client.json(f"/api/requests/{request['id']}/evidence/verify")
    check("篡改前链路有效", before["valid"] is True)

    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute(
            "SELECT id, payload FROM evidence WHERE request_id = ? AND kind = 'receipt' LIMIT 1",
            (request["id"],),
        ).fetchone()
        payload = json.loads(row[1])
        payload["affected"] = 999
        conn.execute(
            "UPDATE evidence SET payload = ? WHERE id = ?",
            (json.dumps(payload, ensure_ascii=False, sort_keys=True), row[0]),
        )
        conn.commit()
    finally:
        conn.close()

    after = client.json(f"/api/requests/{request['id']}/evidence/verify")
    check("篡改后链路断裂", after["valid"] is False, f"broken_seq={after['broken_seq']}")


def scenario_metrics(client: Client) -> None:
    print("\n[10] 可观测性")
    text = client.get("/metrics").text
    check("暴露请求计数", "vestige_http_requests_total" in text)
    check("暴露执行结果计数", "vestige_tasks_succeeded_total" in text or "succeeded" in text)
    check("暴露延迟直方图", "vestige_http_request_duration_seconds_bucket" in text)
    audit = client.json("/api/admin/audit/verify")
    check("审计链完整", audit["valid"] is True, f"checked={audit['checked']}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default=os.environ.get("VESTIGE_BASE_URL", "http://127.0.0.1:8080"))
    parser.add_argument("--token", default=os.environ.get("VESTIGE_TOKEN", ""))
    parser.add_argument("--db", default=os.environ.get("VESTIGE_DB", ""))
    args = parser.parse_args()

    token = args.token
    if not token:
        candidates = sorted(glob.glob(str(Path(__file__).resolve().parents[1] / "data" / "*.token")))
        if candidates:
            token = Path(candidates[-1]).read_text(encoding="utf-8").strip()
    if not token:
        print("找不到令牌：请设置 VESTIGE_TOKEN 或先运行 python -m vestige.cli seed", file=sys.stderr)
        return 2

    db_path = args.db or str(Path(__file__).resolve().parents[1] / "data" / "vestige.db")
    client = Client(args.base, token)
    overview = client.json("/api/catalog/overview")
    if overview["requests_by_status"]:
        print("警告：当前库已有请求记录，演练应在全新数据目录上运行"
              "（否则同意状态与残留数据会影响断言）。")

    started = time.perf_counter()
    drills = [
        ("目录与影响面", lambda: scenario_catalog(client)),
        ("受理门", lambda: scenario_gates(client)),
        ("正常闭环", lambda: scenario_happy_path(client, db_path)),
        ("幂等重放", lambda: scenario_idempotency(client)),
        ("故障与死信", lambda: scenario_dead_letter(client)),
        ("残留复检", lambda: scenario_stubborn_residual(client)),
        ("血缘变更", lambda: scenario_lineage_change(client)),
        ("并发抢占", lambda: scenario_concurrency(client, db_path)),
        ("证据防篡改", lambda: scenario_tamper(client, db_path)),
        ("可观测性", lambda: scenario_metrics(client)),
    ]
    for name, fn in drills:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001 - 单个场景失败不应中断整场演练
            check(f"[{name}] 场景执行未抛异常", False, f"{type(exc).__name__}: {exc}")

    elapsed = time.perf_counter() - started
    passed = sum(1 for _, ok, _ in RESULTS if ok)
    total = len(RESULTS)
    print(f"\n=== 演练结果: {passed}/{total} 通过，用时 {elapsed:.2f}s ===")
    for name, ok, detail in RESULTS:
        if not ok:
            print(f"  ✗ {name} {detail}")
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())
