"""闭环验证：残留检测、重开、轮次耗尽后的部分失败。"""

from __future__ import annotations

import pytest

from conftest import make_request
from vestige.db import Database
from vestige.errors import Conflict, InvalidState
from vestige.executor import Executor
from vestige.requests import approve, build_plan, dispatch, triage, verify


def set_fault(db: Database, system_name: str, mode: str) -> None:
    with db.write() as conn:
        conn.execute("UPDATE systems SET fault_mode = ? WHERE name = ?", (mode, system_name))


def prepared(db: Database, **overrides) -> dict:
    request = make_request(db, **overrides)
    triage(db, request["id"], "tester")
    build_plan(db, request["id"], "tester")
    dispatch(db, request["id"], "tester")
    return request


def test_happy_path_completes_in_one_round(seeded):
    request = prepared(seeded)
    worker = Executor(seeded, "w1")
    worker.drain()
    approve(seeded, request["id"], "approver")
    worker.drain()
    result = verify(seeded, request["id"], "tester")
    assert result["status"] == "completed"
    with seeded.read() as conn:
        row = conn.execute("SELECT status, completed_at FROM requests WHERE id = ?", (request["id"],)).fetchone()
        rounds = conn.execute(
            "SELECT COUNT(DISTINCT round) c FROM verifications WHERE request_id = ?", (request["id"],)
        ).fetchone()["c"]
    assert row["status"] == "completed" and row["completed_at"]
    assert rounds == 1


def test_verify_rejects_inflight_tasks(seeded):
    request = prepared(seeded)
    with pytest.raises(InvalidState, match="在途"):
        verify(seeded, request["id"], "tester")


def test_stubborn_system_triggers_reopen_then_partial_failure(seeded):
    set_fault(seeded, "分析数仓", "stubborn")
    request = prepared(seeded)
    worker = Executor(seeded, "w1")
    worker.drain()
    approve(seeded, request["id"], "approver")
    worker.drain()

    first = verify(seeded, request["id"], "tester")
    assert first["status"] == "executing" and first["reopened"] is True
    with seeded.read() as conn:
        reopen = conn.execute(
            "SELECT MAX(reopen_count) c FROM tasks WHERE request_id = ?", (request["id"],)
        ).fetchone()["c"]
    assert reopen == 1

    worker.drain()
    second = verify(seeded, request["id"], "tester")
    assert second["status"] == "executing" and second["round"] == 2

    worker.drain()
    third = verify(seeded, request["id"], "tester")
    assert third["status"] == "partially_failed"
    assert third["reopened"] is False


def test_verification_records_residual_counts(seeded):
    set_fault(seeded, "分析数仓", "stubborn")
    request = prepared(seeded)
    worker = Executor(seeded, "w1")
    worker.drain()
    approve(seeded, request["id"], "approver")
    worker.drain()
    verify(seeded, request["id"], "tester")
    with seeded.read() as conn:
        rows = [
            dict(r)
            for r in conn.execute(
                "SELECT v.residual, v.passed, s.name FROM verifications v"
                " JOIN systems s ON s.id = v.system_id WHERE v.request_id = ?", (request["id"],)
            )
        ]
    by_system = {row["name"]: row for row in rows}
    assert by_system["分析数仓"]["residual"] == 3
    assert by_system["分析数仓"]["passed"] == 0
    assert by_system["客户关系系统"]["passed"] == 1


def test_dead_letter_forces_partial_failure(seeded):
    set_fault(seeded, "导出文件中转", "fail")
    request = prepared(seeded)
    worker = Executor(seeded, "w1")
    worker.drain()
    approve(seeded, request["id"], "approver")
    worker.drain()
    for _ in range(seeded.settings.max_verify_rounds + 1):
        result = verify(seeded, request["id"], "tester")
        if result["status"] != "executing":
            break
        worker.drain()
    assert result["status"] == "partially_failed"
    with seeded.read() as conn:
        dead = conn.execute(
            "SELECT COUNT(*) c FROM tasks t JOIN systems s ON s.id = t.system_id"
            " WHERE t.request_id = ? AND s.name = '导出文件中转' AND t.state = 'dead'",
            (request["id"],),
        ).fetchone()["c"]
    assert dead == 1


def test_access_request_exports_then_completes(seeded):
    request = prepared(seeded, type="access", options={"identity_verified": True})
    worker = Executor(seeded, "w1")
    worker.drain()
    approve(seeded, request["id"], "approver")
    worker.drain()
    result = verify(seeded, request["id"], "tester")
    assert result["status"] == "completed"
    with seeded.read() as conn:
        exports = conn.execute(
            "SELECT COUNT(*) c FROM evidence WHERE request_id = ? AND kind = 'export'",
            (request["id"],),
        ).fetchone()["c"]
    assert exports >= 3


def test_restrict_request_keeps_rows_but_passes(seeded):
    request = prepared(seeded, type="restrict", options={})
    worker = Executor(seeded, "w1")
    worker.drain()
    approve(seeded, request["id"], "approver")
    worker.drain()
    assert verify(seeded, request["id"], "tester")["status"] == "completed"
    with seeded.read() as conn:
        remaining = conn.execute(
            "SELECT COUNT(*) c FROM subject_records WHERE subject_key = 'alice@example.com'"
            " AND system_id = (SELECT id FROM systems WHERE name = '客户关系系统')"
        ).fetchone()["c"]
        restricted = conn.execute(
            "SELECT COUNT(*) c FROM subject_records WHERE subject_key = 'alice@example.com'"
            " AND system_id = (SELECT id FROM systems WHERE name = '客户关系系统') AND restricted = 1"
        ).fetchone()["c"]
    assert remaining == restricted == 2, "限制处理不删除数据，只打标"


def test_rectify_applies_patch_and_verifies(seeded):
    request = prepared(
        seeded,
        type="rectify",
        options={"patch": {"full_name": "张三丰"}},
    )
    worker = Executor(seeded, "w1")
    worker.drain()
    approve(seeded, request["id"], "approver")
    worker.drain()
    assert verify(seeded, request["id"], "tester")["status"] == "completed"


def test_verify_without_tasks_is_rejected(seeded):
    request = prepared(seeded)
    with seeded.write() as conn:
        conn.execute("DELETE FROM task_fields WHERE task_id IN (SELECT id FROM tasks WHERE request_id = ?)", (request["id"],))
        conn.execute("DELETE FROM tasks WHERE request_id = ?", (request["id"],))
    with pytest.raises((Conflict, InvalidState)):
        verify(seeded, request["id"], "tester")


def test_double_verify_on_completed_is_rejected(seeded):
    request = prepared(seeded)
    worker = Executor(seeded, "w1")
    worker.drain()
    approve(seeded, request["id"], "approver")
    worker.drain()
    verify(seeded, request["id"], "tester")
    with pytest.raises(InvalidState):
        verify(seeded, request["id"], "tester")
