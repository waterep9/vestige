"""请求推进编排：派发 → 执行 → 复检 → 重开，直到进入终态或卡在待审批。

放在独立模块是为了让 API 层只负责参数校验：控制台的"一键推进"、脚本里的
端到端演练、以及未来接入的定时巡检，走的都是同一条编排路径。
"""

from __future__ import annotations

from .db import Database
from .executor import Executor
from .requests import build_plan, dispatch, verify


def pursue(db: Database, request_id: str, actor: str, worker: Executor | None = None) -> dict:
    worker = worker or Executor(db, worker_id="orchestrator")
    trace: list[dict] = []
    status = ""
    for _ in range(db.settings.max_verify_rounds + 3):
        with db.read() as conn:
            row = conn.execute("SELECT status FROM requests WHERE id = ?", (request_id,)).fetchone()
        if row is None:
            return {"request_id": request_id, "status": "missing", "trace": trace}
        status = row["status"]
        if status in {"completed", "partially_failed", "rejected", "cancelled"}:
            break
        if status == "received":
            # 受理是人工决策点，编排器不越权代做
            trace.append({"step": "blocked", "reason": "awaiting_triage"})
            break
        if status == "received":
            # 受理是人工决策点，编排器不越权代做
            trace.append({"step": "blocked", "reason": "awaiting_triage"})
            break
        if status == "triaged":
            plan = build_plan(db, request_id, actor)
            trace.append({"step": "plan", **plan})
            continue
        if status == "planned":
            dispatched = dispatch(db, request_id, actor)
            trace.append({"step": "dispatch", **dispatched})
            continue
        if status in {"executing", "verifying"}:
            with db.read() as conn:
                waiting = conn.execute(
                    "SELECT COUNT(*) c FROM tasks WHERE request_id = ? AND state = 'awaiting_approval'",
                    (request_id,),
                ).fetchone()["c"]
            if waiting:
                trace.append({"step": "blocked", "reason": "awaiting_approval", "tasks": waiting})
                break
            drained = worker.drain()
            trace.append({"step": "drain", **drained})
            result = verify(db, request_id, actor)
            trace.append({"step": "verify", **result})
            status = result["status"]
            if status == "executing" and result.get("reopened"):
                continue
            if status in {"completed", "partially_failed"}:
                break
    return {"request_id": request_id, "status": status, "trace": trace}
