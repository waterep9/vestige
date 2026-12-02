"""端到端：完整合规闭环、计划重算、工作进程崩溃接管。"""

from __future__ import annotations

import json

from vestige.db import Database
from vestige.executor import Executor
from vestige.requests import build_plan, approve, dispatch, triage, verify


def test_full_lifecycle_over_http(client):
    client.post("/api/admin/seed")

    # 1. 目录与影响面
    impact = client.get("/api/catalog/impact").json()
    assert len(impact["systems"]) == 5
    assert impact["exempt"] and impact["unconfirmed"]

    # 2. 受理（同意状态门 + SLA）
    created = client.post(
        "/api/requests",
        json={
            "type": "erase",
            "subject_key": "alice@example.com",
            "region": "eu",
            "legal_basis": "consent_withdrawn",
            "options": {"withdraw_consents": True},
        },
        headers={"Idempotency-Key": "e2e-1"},
    ).json()
    assert created["status"] == "received"
    triaged = client.post(f"/api/requests/{created['id']}/triage").json()
    assert triaged["status"] == "triaged" and triaged["withdrawn_consents"] == 1

    # 3. 计划：5 个系统、1 个聚合豁免、1 个未确认风险
    planned = client.post(f"/api/requests/{created['id']}/plan").json()
    assert planned["tasks_created"] == 5
    assert planned["exempt_fields"] == 1
    assert planned["unconfirmed_fields"] == 1

    # 4. 执行：高影响系统被审批门拦住
    first_pass = client.post(f"/api/requests/{created['id']}/pursue").json()
    assert first_pass["status"] == "executing"
    view = first_pass["view"]
    waiting = [task for task in view["tasks"] if task["state"] == "awaiting_approval"]
    assert len(waiting) == 2

    # 5. 审批后闭环
    approved = client.post(f"/api/requests/{created['id']}/approve").json()
    assert approved["approved_tasks"] == 2
    final = client.post(f"/api/requests/{created['id']}/pursue").json()
    assert final["status"] == "completed"

    # 6. 证据与证明
    chain = client.get(f"/api/requests/{created['id']}/evidence/verify").json()
    assert chain["valid"] is True and chain["checked"] >= 6
    cert = client.get(f"/api/requests/{created['id']}/certificate").json()
    assert cert["status"] == "completed" and len(cert["systems_covered"]) == 5
    assert cert["verifications"] and all(row["passed"] == 1 for row in cert["verifications"])

    # 7. 数据真的没了，且聚合表未被误删
    with client.app.state.ctx.db.read() as conn:
        remaining = [
            dict(row)
            for row in conn.execute(
                "SELECT d.name AS dataset, s.name AS system FROM subject_records r"
                " JOIN datasets d ON d.id = r.dataset_id JOIN systems s ON s.id = r.system_id"
                " WHERE r.subject_key = 'alice@example.com'"
            )
        ]
    datasets_left = {row["dataset"] for row in remaining}
    assert datasets_left == {"agg_daily_gmv", "cached_reports"}, (
        "只剩聚合表（豁免）与未确认分类的 BI 缓存（已知漏删风险）"
    )

    # 8. 审计链仍然完整
    assert client.get("/api/admin/audit/verify").json()["valid"] is True


def test_plan_resync_picks_up_new_downstream(seeded: Database):
    """血缘新增下游系统后，重算计划应补出新任务而不重复旧任务。"""
    from conftest import make_request
    from vestige.catalog import create_dataset, create_field, create_lineage, create_system

    request = make_request(seeded)
    triage(seeded, request["id"], "tester")
    first = build_plan(seeded, request["id"], "tester")
    assert first["plan_version"] == 1
    dispatch(seeded, request["id"], "tester")

    system = create_system(seeded, {"name": "客服工单", "owner": "客服", "region": "cn", "impact": "low"}, "tester")
    dataset = create_dataset(seeded, {"system_id": system["id"], "name": "tickets"}, "tester")
    field = create_field(
        seeded,
        {"dataset_id": dataset["id"], "name": "requester_email", "pii_category": "email", "confirmed": True},
        "tester",
    )
    with seeded.read() as conn:
        source = conn.execute(
            "SELECT id FROM fields WHERE name = 'email' AND dataset_id ="
            " (SELECT id FROM datasets WHERE name = 'customer_profile')"
        ).fetchone()["id"]
        rows = conn.execute(
            "SELECT COUNT(*) c FROM subject_records WHERE system_id = ?", (system["id"],)
        ).fetchone()["c"]
    assert rows == 0
    create_lineage(
        seeded,
        {"from_field": source, "to_field": field["id"], "transform": "copy", "note": "工单关联邮箱"},
        "tester",
    )

    second = build_plan(seeded, request["id"], "tester")
    assert second["plan_version"] == 2
    assert second["tasks_created"] == 1
    assert second["tasks_existing"] == 5
    with seeded.read() as conn:
        count = conn.execute(
            "SELECT COUNT(*) c FROM tasks WHERE request_id = ?", (request["id"],)
        ).fetchone()["c"]
    assert count == 6


def test_crashed_worker_is_taken_over(seeded: Database):
    """模拟执行器崩溃：租约过期后由另一个执行器接管并完成。"""
    from conftest import make_request

    request = make_request(seeded)
    triage(seeded, request["id"], "tester")
    build_plan(seeded, request["id"], "tester")
    dispatch(seeded, request["id"], "tester")

    doomed = Executor(seeded, "worker-doomed")
    claimed = doomed.claim(limit=2)
    assert len(claimed) == 2
    # 进程"崩溃"：任务停在 running，租约已过期
    with seeded.write() as conn:
        conn.execute("UPDATE tasks SET lease_until = 1 WHERE lease_owner = 'worker-doomed'")

    survivor = Executor(seeded, "worker-survivor")
    assert survivor.reclaim_expired() == 2
    survivor.drain()
    approve(seeded, request["id"], "approver")
    survivor.drain()
    result = verify(seeded, request["id"], "tester")
    assert result["status"] == "completed"


def test_pursue_after_partial_failure_is_stable(seeded: Database):
    from conftest import make_request
    from vestige.orchestrator import pursue

    with seeded.write() as conn:
        conn.execute("UPDATE systems SET fault_mode = 'stubborn' WHERE name = '分析数仓'")
    request = make_request(seeded)
    triage(seeded, request["id"], "tester")
    result = pursue(seeded, request["id"], "tester")
    # 仍需审批，编排在审批门前停下
    assert result["status"] == "executing"
    approve(seeded, request["id"], "approver")
    result = pursue(seeded, request["id"], "tester")
    assert result["status"] == "partially_failed"
    view = json.dumps(result, ensure_ascii=False)
    assert "partially_failed" in view


def test_unconfirmed_field_is_closable_after_confirmation(client):
    """未确认分类的下游字段是可以被治理掉的：确认 → 再提请求 → 清零。"""
    client.post("/api/admin/seed")
    db_client_body = {
        "type": "erase",
        "subject_key": "alice@example.com",
        "options": {"withdraw_consents": True},
    }

    def run_once() -> dict:
        created = client.post("/api/requests", json=db_client_body).json()
        client.post(f"/api/requests/{created['id']}/triage")
        client.post(f"/api/requests/{created['id']}/pursue")
        client.post(f"/api/requests/{created['id']}/approve")
        return client.post(f"/api/requests/{created['id']}/pursue").json()

    first = run_once()
    assert first["status"] == "completed"

    # 确认 BI 缓存里的 customer_email 属于个人信息
    client.post("/api/discovery/scan", json={})
    pending = client.get("/api/discovery/pending").json()["items"]
    target = [item for item in pending if item["field"] == "customer_email"]
    assert target, "扫描应发现未分类的邮箱列"
    client.post(f"/api/discovery/{target[0]['id']}/decide", json={"decision": "confirm"})

    # 同一主体的第二个请求现在会把 BI 缓存纳入范围
    second = run_once()
    assert second["status"] == "completed"
    assert any("BI" in task["system_name"] for task in second["view"]["tasks"])
    with client.app.state.ctx.db.connect() as conn:
        left = conn.execute(
            "SELECT COUNT(*) c FROM subject_records r JOIN datasets d ON d.id = r.dataset_id"
            " WHERE r.subject_key = 'alice@example.com' AND d.name = 'cached_reports'"
        ).fetchone()["c"]
    assert left == 0
