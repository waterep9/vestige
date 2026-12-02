"""执行引擎：审批门、重试、退避、死信、租约接管、幂等回执。"""

from __future__ import annotations

import json

from conftest import make_request
from vestige.connectors import connector_for
from vestige.db import Database
from vestige.executor import Executor
from vestige.requests import approve, build_plan, dispatch, triage


def prepared(db: Database) -> dict:
    request = make_request(db)
    triage(db, request["id"], "tester")
    build_plan(db, request["id"], "tester")
    dispatch(db, request["id"], "tester")
    return request


def set_fault(db: Database, system_name: str, mode: str) -> None:
    with db.write() as conn:
        conn.execute("UPDATE systems SET fault_mode = ? WHERE name = ?", (mode, system_name))


def test_high_impact_systems_wait_for_approval(seeded):
    request = prepared(seeded)
    worker = Executor(seeded, "w1")
    worker.drain()
    with seeded.read() as conn:
        states = {
            row["system_name"]: row["state"]
            for row in conn.execute(
                "SELECT t.state, s.name AS system_name FROM tasks t JOIN systems s ON s.id = t.system_id"
                " WHERE t.request_id = ?",
                (request["id"],),
            )
        }
    assert states["客户关系系统"] == "awaiting_approval"
    assert states["推荐特征库"] == "awaiting_approval"
    assert states["分析数仓"] == "succeeded"


def test_approval_releases_tasks(seeded):
    request = prepared(seeded)
    worker = Executor(seeded, "w1")
    worker.drain()
    approve(seeded, request["id"], "approver")
    worker.drain()
    with seeded.read() as conn:
        left = conn.execute(
            "SELECT COUNT(*) c FROM tasks WHERE request_id = ? AND state != 'succeeded'",
            (request["id"],),
        ).fetchone()["c"]
    assert left == 0


def test_flaky_system_is_retried_then_succeeds(seeded):
    set_fault(seeded, "站内搜索索引", "flaky")
    request = prepared(seeded)
    worker = Executor(seeded, "w1")
    worker.drain()
    approve(seeded, request["id"], "approver")
    worker.drain()
    with seeded.read() as conn:
        row = conn.execute(
            "SELECT t.state, t.attempts FROM tasks t JOIN systems s ON s.id = t.system_id"
            " WHERE t.request_id = ? AND s.name = '站内搜索索引'",
            (request["id"],),
        ).fetchone()
    assert row["state"] == "succeeded"
    assert row["attempts"] == 1, "第一次失败计一次尝试"


def test_permanent_failure_goes_to_dead_letter(seeded):
    set_fault(seeded, "分析数仓", "fail")
    request = prepared(seeded)
    worker = Executor(seeded, "w1")
    worker.drain()
    with seeded.read() as conn:
        row = conn.execute(
            "SELECT t.state, t.attempts FROM tasks t JOIN systems s ON s.id = t.system_id"
            " WHERE t.request_id = ? AND s.name = '分析数仓'",
            (request["id"],),
        ).fetchone()
        dead_evidence = conn.execute(
            "SELECT COUNT(*) c FROM evidence WHERE request_id = ? AND kind = 'task_dead'",
            (request["id"],),
        ).fetchone()["c"]
    assert row["state"] == "dead"
    assert row["attempts"] == 3
    assert dead_evidence == 1


def test_backoff_grows_exponentially(seeded):
    set_fault(seeded, "分析数仓", "fail")
    prepared(seeded)
    worker = Executor(seeded, "w1")
    worker.reclaim_expired()
    claimed = worker.claim(limit=5)
    target_id = _system_id(seeded, "分析数仓")
    target = next(task for task in claimed if task["system_id"] == target_id)
    first = worker.execute_task(target)
    assert first["state"] == "pending" and first["attempts"] == 1
    second = worker.execute_task({**target, "attempts": 1})
    assert second["retry_in"] > first["retry_in"]


def test_lease_expiry_allows_takeover(seeded):
    request = prepared(seeded)
    worker = Executor(seeded, "w1")
    with seeded.write() as conn:
        conn.execute(
            "UPDATE tasks SET state = 'running', lease_owner = 'dead-worker',"
            " lease_until = 1, attempts = 0 WHERE request_id = ?",
            (request["id"],),
        )
    reclaimed = worker.reclaim_expired()
    assert reclaimed >= 3
    with seeded.read() as conn:
        states = {row["state"] for row in conn.execute(
            "SELECT state FROM tasks WHERE request_id = ?", (request["id"],)
        )}
    assert "running" not in states


def test_lease_expiry_exhausts_attempts(seeded):
    request = prepared(seeded)
    worker = Executor(seeded, "w1")
    with seeded.write() as conn:
        conn.execute(
            "UPDATE tasks SET state = 'running', lease_owner = 'dead-worker',"
            " lease_until = 1, attempts = 2 WHERE request_id = ?",
            (request["id"],),
        )
    worker.reclaim_expired()
    with seeded.read() as conn:
        states = {row["state"] for row in conn.execute(
            "SELECT state FROM tasks WHERE request_id = ?", (request["id"],)
        )}
    assert "dead" in states


def test_heartbeat_only_for_own_lease(seeded):
    prepared(seeded)
    worker = Executor(seeded, "w1")
    claimed = worker.claim(limit=1)
    assert worker.heartbeat(claimed[0]["id"]) is True
    other = Executor(seeded, "w2")
    assert other.heartbeat(claimed[0]["id"]) is False


def test_receipt_is_unique_per_task(seeded):
    request = prepared(seeded)
    worker = Executor(seeded, "w1")
    worker.drain()
    with seeded.read() as conn:
        rows = conn.execute(
            "SELECT task_id, COUNT(*) c FROM evidence WHERE request_id = ? AND kind = 'receipt'"
            " GROUP BY task_id", (request["id"],)
        ).fetchall()
    assert rows and all(row["c"] == 1 for row in rows)


def test_erase_honours_dataset_scope(seeded):
    """按数据集范围删除：聚合表里的记录不应被按系统级删除连带清掉。"""
    connector = connector_for(seeded, _system_id(seeded, "分析数仓"))
    assert connector.count("alice@example.com") == 4
    scope = _datasets(seeded, "分析数仓", ["dim_customer", "fact_orders"])
    assert connector.purge("alice@example.com", scope) == 3
    assert connector.residual("alice@example.com", "erase", scope) == 0
    assert connector.count("alice@example.com") == 1, "聚合表记录保留"
    assert connector.count("bob@example.com") == 1


def test_restrict_keeps_rows_but_marks_them(seeded):
    connector = connector_for(seeded, _system_id(seeded, "分析数仓"))
    scope = _datasets(seeded, "分析数仓", ["dim_customer", "fact_orders"])
    assert connector.restrict("alice@example.com", scope) == 3
    assert connector.residual("alice@example.com", "restrict", scope) == 0
    assert connector.count("alice@example.com") == 4


def test_rectify_patches_payload(seeded):
    connector = connector_for(seeded, _system_id(seeded, "客户关系系统"))
    touched = connector.rectify("alice@example.com", {"full_name": "张三丰"})
    assert touched >= 1
    with seeded.read() as conn:
        payload = json.loads(conn.execute(
            "SELECT payload FROM subject_records WHERE subject_key = 'alice@example.com'"
            " AND system_id = ? LIMIT 1", (connector.system_id,)
        ).fetchone()["payload"])
    assert payload["full_name"] == "张三丰" and payload["_rectified"] is True


def test_export_bundle_digest_is_stable(seeded):
    connector = connector_for(seeded, _system_id(seeded, "分析数仓"))
    scope = _datasets(seeded, "分析数仓", ["dim_customer", "fact_orders"])
    first = connector.export("alice@example.com", scope)
    second = connector.export("alice@example.com", scope)
    assert first["records"] == second["records"] == 3
    assert first["digest"] == second["digest"]


def test_purge_is_idempotent(seeded):
    connector = connector_for(seeded, _system_id(seeded, "分析数仓"))
    scope = _datasets(seeded, "分析数仓", ["dim_customer", "fact_orders"])
    assert connector.purge("alice@example.com", scope) == 3
    assert connector.purge("alice@example.com", scope) == 0


def _datasets(db, system_name, names):
    placeholders = ",".join("?" * len(names))
    with db.read() as conn:
        rows = conn.execute(
            "SELECT d.id FROM datasets d JOIN systems s ON s.id = d.system_id"
            " WHERE s.name = ? AND d.name IN (" + placeholders + ")",
            [system_name, *names],
        ).fetchall()
    return [row["id"] for row in rows]


def _system_id(db: Database, name: str) -> str:
    with db.read() as conn:
        return conn.execute("SELECT id FROM systems WHERE name = ?", (name,)).fetchone()["id"]

