"""执行引擎 API：队列、批量推进、任务明细。"""

from __future__ import annotations

from fastapi import APIRouter, Body, Depends, Query

from ..db import Database
from ..executor import Executor
from ..security import Principal
from .deps import get_db, get_metrics, require

router = APIRouter(prefix="/api/execution", tags=["execution"])


@router.get("/queue")
def queue(db: Database = Depends(get_db), principal: Principal = Depends(require("rights:read"))):
    worker = Executor(db, worker_id="api-inspect")
    rollup = worker.rollup()
    with db.read() as conn:
        rows = [
            dict(r)
            for r in conn.execute(
                "SELECT t.id, t.request_id, t.system_id, t.action, t.state, t.attempts,"
                " t.next_at, t.lease_owner, t.lease_until, t.last_error, s.name AS system_name"
                "  FROM tasks t JOIN systems s ON s.id = t.system_id"
                " WHERE t.state != 'succeeded' ORDER BY t.state, t.next_at LIMIT 100"
            )
        ]
    return {"rollup": rollup, "next_wait": worker.next_wait(), "items": rows}


@router.post("/run")
def run(
    payload: dict = Body(default={}),
    db: Database = Depends(get_db),
    metrics=Depends(get_metrics),
    principal: Principal = Depends(require("rights:execute")),
):
    worker = Executor(db, worker_id=payload.get("worker_id", "api-runner"))
    if payload.get("drain", False):
        result = worker.drain(max_rounds=int(payload.get("max_rounds", 40)))
    else:
        result = worker.run_once(limit=int(payload.get("limit", 20)))
    for key in ("succeeded", "retrying", "dead"):
        if result.get(key):
            metrics.inc(f"vestige_tasks_{key}_total", {}, result[key])
    return result


@router.get("/tasks")
def tasks(
    state: str = Query(default=""),
    limit: int = Query(default=100, ge=1, le=500),
    db: Database = Depends(get_db),
    principal: Principal = Depends(require("rights:read")),
):
    sql = (
        "SELECT t.*, s.name AS system_name, s.impact FROM tasks t"
        " JOIN systems s ON s.id = t.system_id"
    )
    params: list = []
    if state:
        sql += " WHERE t.state = ?"
        params.append(state)
    sql += " ORDER BY t.updated_at DESC LIMIT ?"
    params.append(limit)
    with db.read() as conn:
        return {"items": [dict(r) for r in conn.execute(sql, params)]}
