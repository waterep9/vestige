"""并发：幂等键竞争、并行受理、任务抢占、并发审批。"""

from __future__ import annotations

import threading

from conftest import make_request
from vestige.db import Database
from vestige.executor import Executor
from vestige.requests import approve, build_plan, dispatch, triage


def run_parallel(fn, count: int) -> list:
    barrier = threading.Barrier(count)
    results: list = [None] * count
    errors: list = []

    def target(index: int) -> None:
        try:
            barrier.wait()
            results[index] = fn(index)
        except Exception as exc:  # noqa: BLE001 - 收集后统一断言
            errors.append(exc)

    threads = [threading.Thread(target=target, args=(i,)) for i in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert not errors, f"并发执行出现异常: {errors[:2]}"
    return results


def test_concurrent_creation_produces_distinct_requests(seeded: Database):
    def create(index: int) -> str:
        return make_request(seeded, subject_key=f"user{index}@example.com")["id"]

    ids = run_parallel(create, 8)
    assert len(set(ids)) == 8
    with seeded.read() as conn:
        count = conn.execute("SELECT COUNT(*) c FROM requests").fetchone()["c"]
    assert count == 8


def test_same_idempotency_key_creates_one_request(seeded: Database):
    from vestige.requests import create_request

    def create(index: int) -> str:
        result = create_request(
            seeded,
            {"type": "erase", "subject_key": "race@example.com", "options": {"withdraw_consents": True}},
            f"worker-{index}",
            "race-key",
        )
        return result["id"]

    ids = run_parallel(create, 8)
    assert len(set(ids)) == 1
    with seeded.read() as conn:
        count = conn.execute(
            "SELECT COUNT(*) c FROM requests WHERE idempotency_key = 'race-key'"
        ).fetchone()["c"]
    assert count == 1


def test_two_workers_never_claim_the_same_task(seeded: Database):
    request = make_request(seeded)
    triage(seeded, request["id"], "tester")
    build_plan(seeded, request["id"], "tester")
    dispatch(seeded, request["id"], "tester")

    workers = [Executor(seeded, "w-a"), Executor(seeded, "w-b")]

    def claim(index: int) -> list[str]:
        return [task["id"] for task in workers[index].claim(limit=10)]

    claimed = run_parallel(claim, 2)
    flat = [task_id for group in claimed for task_id in group]
    assert len(flat) == len(set(flat)), "同一任务不得被两个 worker 同时租到"
    assert len(flat) == 3, "只有 3 个低影响系统任务可被抢"


def test_concurrent_approvals_are_idempotent(seeded: Database):
    request = make_request(seeded)
    triage(seeded, request["id"], "tester")
    build_plan(seeded, request["id"], "tester")
    dispatch(seeded, request["id"], "tester")

    results = run_parallel(lambda i: approve(seeded, request["id"], f"approver-{i}")["approved_tasks"], 6)
    assert sum(results) == 2, "两个待审批任务只能被放行一次"


def test_concurrent_purge_is_idempotent(seeded: Database):
    from vestige.connectors import connector_for

    with seeded.read() as conn:
        system_id = conn.execute("SELECT id FROM systems WHERE name = '分析数仓'").fetchone()["id"]
        datasets = [
            row["id"]
            for row in conn.execute(
                "SELECT id FROM datasets WHERE system_id = ? AND name IN ('dim_customer', 'fact_orders')",
                (system_id,),
            )
        ]

    def purge(index: int) -> int:
        return connector_for(seeded, system_id).purge("alice@example.com", datasets)

    deleted = run_parallel(purge, 6)
    assert sum(deleted) == 3, "并发删除的总影响行数必须等于实际行数"
    assert max(deleted) == 3


def test_concurrent_verification_only_one_succeeds(seeded: Database):
    from vestige.requests import verify

    request = make_request(seeded)
    triage(seeded, request["id"], "tester")
    build_plan(seeded, request["id"], "tester")
    dispatch(seeded, request["id"], "tester")
    worker = Executor(seeded, "w1")
    worker.drain()
    approve(seeded, request["id"], "approver")
    worker.drain()

    outcomes: list[tuple[bool, str]] = []
    lock = threading.Lock()

    def attempt(index: int) -> None:
        try:
            result = verify(seeded, request["id"], f"v-{index}")
            with lock:
                outcomes.append((True, result["status"]))
        except Exception:  # noqa: BLE001
            with lock:
                outcomes.append((False, "rejected"))

    barrier = threading.Barrier(4)

    def wrapped(index: int) -> None:
        barrier.wait()
        attempt(index)

    threads = [threading.Thread(target=wrapped, args=(i,)) for i in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    successes = [item for item in outcomes if item[0]]
    assert len(successes) == 1, "复检是状态迁移，必须串行化，只能有一个成功"
    assert successes[0][1] == "completed"
