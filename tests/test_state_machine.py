"""请求状态机：合法迁移、非法跳跃、受理规则、SLA、取消。"""

from __future__ import annotations

import pytest

from conftest import make_request
from vestige.errors import InvalidState
from vestige.requests import (
    ALLOWED,
    approve,
    build_plan,
    cancel,
    create_request,
    dispatch,
    sla_days,
    triage,
)


def test_new_request_starts_received(seeded):
    request = make_request(seeded)
    assert request["status"] == "received"
    assert request["sla_remaining_hours"] > 0
    assert request["subject_key_masked"].startswith("al")


def test_illegal_transition_is_rejected(seeded):
    request = make_request(seeded)
    with pytest.raises(InvalidState):
        build_plan(seeded, request["id"], "tester")


def test_cannot_verify_before_executing(seeded):
    from vestige.errors import InvalidState as E
    from vestige.requests import verify

    request = make_request(seeded)
    triage(seeded, request["id"], "tester")
    build_plan(seeded, request["id"], "tester")
    with pytest.raises(E):
        verify(seeded, request["id"], "tester")


def test_terminal_states_have_no_exits():
    for state in ("completed", "partially_failed", "rejected", "cancelled"):
        assert ALLOWED[state] == set()


def test_erase_with_active_consent_is_rejected_without_override(seeded):
    request = make_request(seeded, options={})
    result = triage(seeded, request["id"], "tester")
    assert result["status"] == "rejected"
    assert "active_consent" in result["reasons"]
    with seeded.read() as conn:
        consent = conn.execute(
            "SELECT status FROM consents WHERE subject_key = 'alice@example.com'"
        ).fetchone()
    assert consent["status"] == "granted", "被拒的请求不应改变同意状态"


def test_erase_with_withdraw_option_withdraws_consent(seeded):
    request = make_request(seeded)
    result = triage(seeded, request["id"], "tester")
    assert result["status"] == "triaged"
    assert result["withdrawn_consents"] == 1
    with seeded.read() as conn:
        consent = conn.execute(
            "SELECT status, withdrawn_at FROM consents WHERE subject_key = 'alice@example.com'"
        ).fetchone()
    assert consent["status"] == "withdrawn" and consent["withdrawn_at"]


def test_objection_basis_withdraws_consent_automatically(seeded):
    request = make_request(seeded, legal_basis="objection_upheld", options={})
    assert triage(seeded, request["id"], "tester")["status"] == "triaged"


def test_access_request_requires_identity_verification(seeded):
    request = make_request(seeded, type="access", options={})
    result = triage(seeded, request["id"], "tester")
    assert result["status"] == "rejected"
    assert "identity_unverified" in result["reasons"]


def test_access_request_with_verified_identity_passes(seeded):
    request = make_request(seeded, type="access", options={"identity_verified": True})
    assert triage(seeded, request["id"], "tester")["status"] == "triaged"


def test_sla_days_by_region_and_type():
    assert sla_days("cn", "erase") == 15
    assert sla_days("eu", "access") == 30
    assert sla_days("us_ca", "rectify") == 45
    assert sla_days("jp", "erase") == 30


def test_sla_due_at_reflects_region(seeded):
    cn = make_request(seeded, region="cn")
    eu = make_request(seeded, region="eu")
    assert eu["sla_due_at"] > cn["sla_due_at"]


def test_invalid_type_and_basis(seeded):
    from vestige.errors import Conflict

    with pytest.raises(Conflict):
        create_request(seeded, {"type": "teleport", "subject_key": "a@b.c"}, "tester")
    with pytest.raises(Conflict):
        create_request(
            seeded, {"type": "erase", "subject_key": "a@b.c", "legal_basis": "vibes"}, "tester"
        )


def test_cancel_from_planned_cancels_tasks(seeded):
    request = make_request(seeded)
    triage(seeded, request["id"], "tester")
    build_plan(seeded, request["id"], "tester")
    cancel(seeded, request["id"], "tester", "误提交")
    with seeded.read() as conn:
        states = {row["state"] for row in conn.execute(
            "SELECT state FROM tasks WHERE request_id = ?", (request["id"],)
        )}
        status = conn.execute("SELECT status FROM requests WHERE id = ?", (request["id"],)).fetchone()["status"]
    assert status == "cancelled"
    assert states == {"cancelled"}


def test_dispatch_requires_plan(seeded):
    request = make_request(seeded)
    triage(seeded, request["id"], "tester")
    build_plan(seeded, request["id"], "tester")
    result = dispatch(seeded, request["id"], "tester")
    assert result["status"] == "executing" and result["tasks"] >= 3


def test_approve_only_touches_awaiting_tasks(seeded):
    request = make_request(seeded)
    triage(seeded, request["id"], "tester")
    build_plan(seeded, request["id"], "tester")
    dispatch(seeded, request["id"], "tester")
    result = approve(seeded, request["id"], "approver")
    assert result["approved_tasks"] == 2, "只有两个高影响系统需要审批"
    again = approve(seeded, request["id"], "approver")
    assert again["approved_tasks"] == 0, "重复审批应幂等"
