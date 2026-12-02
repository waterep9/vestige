"""跨系统执行引擎：租约、心跳续期、指数退避、死信、幂等回执。

为什么用"租约"而不是简单的状态标记：执行器可能在中途挂掉（进程被杀 / 容器被驱逐），
如果没有租约，任务会永远停在 running；有了租约，其他执行器在租约过期后可以接管，
并且接管次数计入 attempts，避免一个毒任务被无限重放。
"""

from __future__ import annotations

import time
import traceback
from dataclasses import dataclass

from .audit import append_audit
from .connectors import ConnectorError, connector_for, datasets_for_task
from .db import Database
from .errors import NotFound
from .evidence import append_evidence
from .util import digest_payload, new_id, now

CLAIMABLE = ("pending",)


@dataclass
class Executor:
    db: Database
    worker_id: str = "worker-1"

    def __post_init__(self):
        self.settings = self.db.settings

    # -- 租约 -------------------------------------------------------------
    def reclaim_expired(self) -> int:
        ts = now()
        with self.db.write() as conn:
            rows = conn.execute(
                "SELECT id, attempts FROM tasks WHERE state = 'running' AND lease_until IS NOT NULL"
                " AND lease_until < ?",
                (ts,),
            ).fetchall()
            for row in rows:
                attempts = row["attempts"] + 1
                if attempts >= self.settings.task_max_attempts:
                    conn.execute(
                        "UPDATE tasks SET state = 'dead', attempts = ?, lease_owner = '',"
                        " last_error = 'lease_expired', updated_at = ? WHERE id = ?",
                        (attempts, ts, row["id"]),
                    )
                else:
                    conn.execute(
                        "UPDATE tasks SET state = 'pending', attempts = ?, lease_owner = '',"
                        " lease_until = NULL, next_at = ?, last_error = 'lease_expired',"
                        " updated_at = ? WHERE id = ?",
                        (attempts, ts, ts, row["id"]),
                    )
            if rows:
                append_audit(conn, self.worker_id, "executor.reclaim", "", f"tasks={len(rows)}")
        return len(rows)

    def claim(self, limit: int = 20) -> list[dict]:
        ts = now()
        with self.db.write() as conn:
            rows = conn.execute(
                "SELECT id FROM tasks WHERE state = 'pending' AND next_at <= ?"
                " ORDER BY next_at, created_at LIMIT ?",
                (ts, limit),
            ).fetchall()
            claimed = []
            for row in rows:
                conn.execute(
                    "UPDATE tasks SET state = 'running', lease_owner = ?, lease_until = ?,"
                    " updated_at = ? WHERE id = ? AND state = 'pending'",
                    (self.worker_id, ts + self.settings.lease_seconds, ts, row["id"]),
                )
                task = conn.execute("SELECT * FROM tasks WHERE id = ?", (row["id"],)).fetchone()
                if task and task["lease_owner"] == self.worker_id:
                    claimed.append(dict(task))
        return claimed

    def heartbeat(self, task_id: str) -> bool:
        with self.db.write() as conn:
            cur = conn.execute(
                "UPDATE tasks SET lease_until = ?, updated_at = ? WHERE id = ? AND state = 'running'"
                " AND lease_owner = ?",
                (now() + self.settings.lease_seconds, now(), task_id, self.worker_id),
            )
            return cur.rowcount == 1

    # -- 执行 -------------------------------------------------------------
    def execute_task(self, task: dict) -> dict:
        with self.db.read() as conn:
            request = conn.execute(
                "SELECT * FROM requests WHERE id = ?", (task["request_id"],)
            ).fetchone()
            if request is None:
                raise NotFound(f"请求 {task['request_id']} 不存在")
            datasets = datasets_for_task(conn, task["id"])
        action = task["action"]
        subject = request["subject_key"]
        connector = connector_for(self.db, task["system_id"], task["attempts"])
        patch = {}
        if action == "rectify":
            import json

            patch = json.loads(request["payload"] or "{}").get("patch", {})

        try:
            if action == "export":
                outcome = connector.export(subject, datasets)
                affected = outcome["records"]
                detail = outcome
            elif action == "erase":
                affected = connector.purge(subject, datasets)
                detail = {"deleted": affected}
            elif action == "restrict":
                affected = connector.restrict(subject, datasets)
                detail = {"restricted": affected}
            elif action == "rectify":
                affected = connector.rectify(subject, patch, datasets)
                detail = {"rectified": affected, "patch_keys": sorted(patch)}
            else:  # pragma: no cover - 计划阶段已约束
                raise ConnectorError(f"未知动作 {action}")
        except ConnectorError as exc:
            return self._fail(task, str(exc), retryable=True)
        except Exception as exc:  # noqa: BLE001 - 执行器必须吞掉未知异常并落到死信
            trace = traceback.format_exc(limit=3)
            return self._fail(task, f"{type(exc).__name__}: {exc}", retryable=True, trace=trace)

        with self.db.write() as conn:
            conn.execute(
                "UPDATE tasks SET state = 'succeeded', lease_owner = '', lease_until = NULL,"
                " last_error = '', affected = ?, updated_at = ? WHERE id = ?",
                (affected, now(), task["id"]),
            )
            evidence = append_evidence(
                conn,
                task["request_id"],
                task["id"],
                "receipt" if action != "export" else "export",
                {
                    "system_id": task["system_id"],
                    "action": action,
                    "affected": affected,
                    "detail": detail,
                    "digest": digest_payload(detail),
                    "attempt": task["attempts"] + 1,
                },
            )
            append_audit(
                conn, self.worker_id, f"task.{action}.ok", task["id"], f"affected={affected}"
            )
        return {"task_id": task["id"], "state": "succeeded", "affected": affected, "evidence": evidence}

    def _fail(self, task: dict, error: str, *, retryable: bool, trace: str = "") -> dict:
        attempts = task["attempts"] + 1
        retry = retryable and attempts < task["max_attempts"]
        delay = self.settings.backoff_base * (2 ** (attempts - 1))
        with self.db.write() as conn:
            if retry:
                conn.execute(
                    "UPDATE tasks SET state = 'pending', attempts = ?, next_at = ?,"
                    " lease_owner = '', lease_until = NULL, last_error = ?, updated_at = ?"
                    " WHERE id = ?",
                    (attempts, now() + delay, error[:400], now(), task["id"]),
                )
            else:
                conn.execute(
                    "UPDATE tasks SET state = 'dead', attempts = ?, lease_owner = '',"
                    " lease_until = NULL, last_error = ?, updated_at = ? WHERE id = ?",
                    (attempts, error[:400], now(), task["id"]),
                )
                append_evidence(
                    conn,
                    task["request_id"],
                    task["id"],
                    "task_dead",
                    {"system_id": task["system_id"], "error": error[:400], "attempts": attempts},
                )
            append_audit(
                conn,
                self.worker_id,
                "task.retry" if retry else "task.dead",
                task["id"],
                f"attempt={attempts} {error[:120]}",
            )
        return {
            "task_id": task["id"],
            "state": "pending" if retry else "dead",
            "attempts": attempts,
            "retry_in": round(delay, 3) if retry else None,
            "error": error,
            "trace": trace,
        }

    # -- 批量推进 ---------------------------------------------------------
    def run_once(self, limit: int = 20) -> dict:
        self.reclaim_expired()
        claimed = self.claim(limit)
        results = [self.execute_task(task) for task in claimed]
        return {
            "claimed": len(claimed),
            "succeeded": sum(1 for r in results if r["state"] == "succeeded"),
            "retrying": sum(1 for r in results if r["state"] == "pending"),
            "dead": sum(1 for r in results if r["state"] == "dead"),
            "results": results,
        }

    def drain(self, *, max_rounds: int = 200, sleep: bool = True, timeout: float = 20.0) -> dict:
        """把可执行任务全部推进到终态（或在超时/无进展处停下）。

        循环以"是否有进展"为准，而不是固定的轮次：退避等待期间 run_once 会空转，
        如果按轮次计数，密集空转会提前耗尽预算，把任务留在 pending。
        """
        started = time.time()
        total = {"claimed": 0, "succeeded": 0, "retrying": 0, "dead": 0}
        rounds = 0
        stalled = 0
        while rounds < max_rounds:
            rounds += 1
            rollup = self.rollup()
            if rollup.get("pending", 0) == 0 and rollup.get("running", 0) == 0:
                break
            if time.time() - started > timeout:
                break
            beat = self.run_once()
            for key in total:
                total[key] += beat[key]
            if beat["claimed"] == 0:
                wait = self.next_wait()
                if wait is None:
                    break
                stalled += 1
                if stalled > 60:
                    break
                if not sleep:
                    break
                time.sleep(min(max(wait, 0.002), 0.2))
            else:
                stalled = 0
        total["rounds"] = rounds
        return total

    def rollup(self) -> dict[str, int]:
        with self.db.read() as conn:
            rows = conn.execute("SELECT state, COUNT(*) c FROM tasks GROUP BY state").fetchall()
        return {r["state"]: r["c"] for r in rows}

    def next_wait(self) -> float | None:
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT MIN(next_at) m FROM tasks WHERE state = 'pending'"
            ).fetchone()
        if not row or row["m"] is None:
            return None
        return max(0.0, row["m"] - now())


def new_worker(db: Database, label: str = "") -> Executor:
    return Executor(db, worker_id=label or new_id("wk"))
