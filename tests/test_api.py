"""HTTP 层：认证、作用域、幂等、限流、体积防护、错误映射。"""

from __future__ import annotations

import json

from fastapi.testclient import TestClient

from conftest import make_settings
from vestige.main import create_app


def test_health_and_meta(client):
    assert client.get("/healthz").json()["status"] == "ok"
    meta = client.get("/api/meta").json()
    assert meta["name"] == "vestige" and "rights:write" in meta["scopes"]
    assert "completed" in meta["states"]


def test_missing_token_is_401(client):
    response = client.get("/api/catalog/overview", headers={"Authorization": ""})
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "missing_token"


def test_malformed_token_is_401(client):
    response = client.get("/api/catalog/overview", headers={"Authorization": "Bearer nope"})
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "invalid_token"


def test_scope_is_enforced(client):
    created = client.post(
        "/api/admin/tokens", json={"label": "reader", "scopes": ["catalog:read"]}
    ).json()
    headers = {"Authorization": f"Bearer {created['token']}"}
    assert client.get("/api/catalog/overview", headers=headers).status_code == 200
    denied = client.post("/api/requests", json={"type": "erase", "subject_key": "a@b.c"}, headers=headers)
    assert denied.status_code == 403
    assert denied.json()["error"]["code"] == "missing_scope"


def test_unknown_scope_is_rejected(client):
    response = client.post("/api/admin/tokens", json={"label": "x", "scopes": ["root:all"]})
    assert response.status_code == 403


def test_revoked_token_is_rejected(client):
    created = client.post(
        "/api/admin/tokens", json={"label": "temp", "scopes": ["catalog:read"]}
    ).json()
    headers = {"Authorization": f"Bearer {created['token']}"}
    assert client.get("/api/catalog/overview", headers=headers).status_code == 200
    client.delete(f"/api/admin/tokens/{created['token_id']}")
    assert client.get("/api/catalog/overview", headers=headers).status_code == 401


def test_seed_and_catalog_endpoints(client):
    seeded = client.post("/api/admin/seed").json()
    assert seeded["seeded"] is True
    overview = client.get("/api/catalog/overview").json()
    assert overview["catalog"]["systems"] == 6
    assert overview["catalog"]["lineage_edges"] == 9
    impact = client.get("/api/catalog/impact").json()
    assert "客户关系系统" in impact["systems"]
    health = client.get("/api/catalog/health").json()
    assert health["cycles"] == []


def test_duplicate_system_conflicts(client):
    client.post("/api/admin/seed")
    response = client.post(
        "/api/catalog/systems", json={"name": "客户关系系统", "owner": "x", "region": "cn"}
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "duplicate_system"


def test_invalid_region_rejected(client):
    response = client.post(
        "/api/catalog/systems", json={"name": "新系统", "owner": "x", "region": "mars"}
    )
    assert response.status_code == 409


def test_request_creation_with_idempotency_key(client):
    client.post("/api/admin/seed")
    body = {"type": "erase", "subject_key": "alice@example.com", "region": "cn",
            "options": {"withdraw_consents": True}}
    first = client.post("/api/requests", json=body, headers={"Idempotency-Key": "k-1"})
    second = client.post("/api/requests", json=body, headers={"Idempotency-Key": "k-1"})
    assert first.status_code == 201
    assert second.json()["id"] == first.json()["id"]
    assert second.json()["replayed"] is True


def test_invalid_request_payload(client):
    response = client.post("/api/requests", json={"type": "erase"})
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "invalid_argument"


def test_unknown_request_is_404(client):
    response = client.get("/api/requests/dsr_missing")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


def test_illegal_transition_maps_to_conflict(client):
    client.post("/api/admin/seed")
    request = client.post(
        "/api/requests",
        json={"type": "erase", "subject_key": "alice@example.com", "options": {"withdraw_consents": True}},
    ).json()
    response = client.post(f"/api/requests/{request['id']}/verify")
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "invalid_state"


def test_pursue_blocks_at_approval_gate(client):
    client.post("/api/admin/seed")
    request = client.post(
        "/api/requests",
        json={"type": "erase", "subject_key": "alice@example.com", "options": {"withdraw_consents": True}},
    ).json()
    client.post(f"/api/requests/{request['id']}/triage")
    result = client.post(f"/api/requests/{request['id']}/pursue").json()
    assert result["status"] == "executing"
    blocked = [step for step in result["trace"] if step["step"] == "blocked"]
    assert blocked and blocked[0]["reason"] == "awaiting_approval"


def test_queue_and_tasks_endpoints(client):
    client.post("/api/admin/seed")
    request = client.post(
        "/api/requests",
        json={"type": "erase", "subject_key": "alice@example.com", "options": {"withdraw_consents": True}},
    ).json()
    for step in ("triage", "plan", "dispatch"):
        client.post(f"/api/requests/{request['id']}/{step}")
    queue = client.get("/api/execution/queue").json()
    assert queue["rollup"].get("pending", 0) >= 3
    tasks = client.get("/api/execution/tasks?state=pending").json()
    assert tasks["items"] and tasks["items"][0]["system_name"]


def test_discovery_endpoints(client):
    client.post("/api/admin/seed")
    scan = client.post("/api/discovery/scan", json={"dataset_id": ""}).json()
    assert scan["scanned"] >= 20
    pending = client.get("/api/discovery/pending").json()["items"]
    if pending:
        decided = client.post(
            f"/api/discovery/{pending[0]['id']}/decide", json={"decision": "confirm"}
        ).json()
        assert decided["status"] == "confirmed"
        again = client.post(
            f"/api/discovery/{pending[0]['id']}/decide", json={"decision": "confirm"}
        )
        assert again.status_code == 409


def test_metrics_exposes_counters(client):
    client.post("/api/admin/seed")
    client.get("/api/catalog/overview")
    text = client.get("/metrics").text
    assert "vestige_http_requests_total" in text
    assert "vestige_http_request_duration_seconds_bucket" in text


def test_audit_verify_endpoint(client):
    client.post("/api/admin/seed")
    result = client.get("/api/admin/audit/verify").json()
    assert result["valid"] is True and result["checked"] > 0


def test_rate_limit_returns_429(limited_client):
    limited_client.post("/api/admin/seed")
    codes = [limited_client.get("/api/catalog/overview").status_code for _ in range(60)]
    assert 429 in codes
    assert codes.count(200) >= 20


def test_oversized_body_is_413(tmp_path):
    settings = make_settings(tmp_path, max_body_bytes=256)
    app = create_app(settings)
    with TestClient(app) as client:
        token = settings.token_file.read_text(encoding="utf-8").strip()
        big = {"type": "erase", "subject_key": "a" * 400}
        response = client.post(
            "/api/requests", json=big, headers={"Authorization": f"Bearer {token}"}
        )
        assert response.status_code == 413


def test_console_served_when_present(client):
    response = client.get("/")
    if response.status_code == 404:
        return  # 控制台尚未构建时跳过
    assert response.status_code == 200
    assert "Vestige" in response.text


def test_fault_injection_endpoint(client):
    client.post("/api/admin/seed")
    systems = client.get("/api/catalog/map").json()["systems"]
    target = systems[0]["id"]
    response = client.post(f"/api/admin/systems/{target}/fault", json={"mode": "stubborn"})
    assert response.json()["fault_mode"] == "stubborn"
    bad = client.post(f"/api/admin/systems/{target}/fault", json={"mode": "boom"})
    assert bad.status_code == 409


def test_evidence_endpoints_after_completion(client):
    client.post("/api/admin/seed")
    request = client.post(
        "/api/requests",
        json={"type": "erase", "subject_key": "alice@example.com", "options": {"withdraw_consents": True}},
    ).json()
    client.post(f"/api/requests/{request['id']}/triage")
    client.post(f"/api/requests/{request['id']}/pursue")
    client.post(f"/api/requests/{request['id']}/approve")
    final = client.post(f"/api/requests/{request['id']}/pursue").json()
    assert final["status"] == "completed"
    evidence = client.get(f"/api/requests/{request['id']}/evidence").json()["items"]
    assert isinstance(evidence[0]["payload"], dict)
    assert client.get(f"/api/requests/{request['id']}/evidence/verify").json()["valid"] is True
    cert = client.get(f"/api/requests/{request['id']}/certificate").json()
    assert cert["status"] == "completed"
    assert json.dumps(cert, ensure_ascii=False)
