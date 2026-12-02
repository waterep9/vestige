"""数据主体请求 API：受理、计划、派发、审批、复检、证明。"""

from __future__ import annotations

import json

from fastapi import APIRouter, Body, Depends, Header, Query

from .. import evidence as evidence_mod
from .. import requests as rights
from ..db import Database
from ..errors import Conflict
from ..executor import Executor
from ..orchestrator import pursue
from ..security import Principal
from .deps import get_db, get_metrics, require

router = APIRouter(prefix="/api/requests", tags=["rights"])


@router.post("", status_code=201)
def create(
    payload: dict = Body(...),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    db: Database = Depends(get_db),
    metrics=Depends(get_metrics),
    principal: Principal = Depends(require("rights:write")),
):
    if idempotency_key and len(idempotency_key) > 120:
        raise Conflict("Idempotency-Key 过长", code="invalid_idempotency_key")
    result = rights.create_request(db, payload, principal.label, idempotency_key)
    if not result.get("replayed"):
        metrics.inc("vestige_requests_created_total", {"type": result["type"]})
    return result


@router.get("")
def index(
    status: str = Query(default=""),
    limit: int = Query(default=50, ge=1, le=200),
    db: Database = Depends(get_db),
    principal: Principal = Depends(require("rights:read")),
):
    return {"items": rights.list_requests(db, status, limit)}


@router.get("/{request_id}")
def detail(
    request_id: str,
    db: Database = Depends(get_db),
    principal: Principal = Depends(require("rights:read")),
):
    return rights.request_view(db, request_id)


@router.post("/{request_id}/triage")
def triage(
    request_id: str,
    db: Database = Depends(get_db),
    metrics=Depends(get_metrics),
    principal: Principal = Depends(require("rights:write")),
):
    result = rights.triage(db, request_id, principal.label)
    metrics.inc("vestige_requests_triaged_total", {"result": result["status"]})
    return result


@router.post("/{request_id}/plan")
def plan(
    request_id: str,
    db: Database = Depends(get_db),
    principal: Principal = Depends(require("rights:write")),
):
    return rights.build_plan(db, request_id, principal.label)


@router.post("/{request_id}/resync")
def resync(
    request_id: str,
    db: Database = Depends(get_db),
    principal: Principal = Depends(require("rights:write")),
):
    """血缘/目录变更后重算计划：只补新增系统的任务，不动已完成的回执。"""
    return rights.build_plan(db, request_id, principal.label)


@router.post("/{request_id}/dispatch")
def dispatch(
    request_id: str,
    db: Database = Depends(get_db),
    principal: Principal = Depends(require("rights:write")),
):
    return rights.dispatch(db, request_id, principal.label)


@router.post("/{request_id}/approve")
def approve(
    request_id: str,
    payload: dict = Body(default={}),
    db: Database = Depends(get_db),
    principal: Principal = Depends(require("rights:approve")),
):
    return rights.approve(db, request_id, principal.label, payload.get("system_id", ""))


@router.post("/{request_id}/verify")
def verify(
    request_id: str,
    db: Database = Depends(get_db),
    metrics=Depends(get_metrics),
    principal: Principal = Depends(require("rights:execute")),
):
    result = rights.verify(db, request_id, principal.label)
    metrics.inc("vestige_verify_total", {"result": result["status"]})
    return result


@router.post("/{request_id}/pursue")
def run_to_end(
    request_id: str,
    db: Database = Depends(get_db),
    metrics=Depends(get_metrics),
    principal: Principal = Depends(require("rights:execute")),
):
    """一键推进：计划 → 派发 → 执行 → 复检（遇审批门自动停下）。"""
    result = pursue(db, request_id, principal.label, Executor(db, worker_id="api-pursue"))
    metrics.inc("vestige_pursue_total", {"status": result["status"]})
    return {**result, "view": rights.request_view(db, request_id)}


@router.post("/{request_id}/cancel")
def cancel(
    request_id: str,
    payload: dict = Body(default={}),
    db: Database = Depends(get_db),
    principal: Principal = Depends(require("rights:write")),
):
    return rights.cancel(db, request_id, principal.label, payload.get("reason", ""))


@router.get("/{request_id}/evidence")
def evidence_list(
    request_id: str,
    db: Database = Depends(get_db),
    principal: Principal = Depends(require("evidence:read")),
):
    items = evidence_mod.list_evidence(db, request_id)
    for item in items:
        item["payload"] = json.loads(item["payload"])
    return {"items": items}


@router.get("/{request_id}/evidence/verify")
def evidence_verify(
    request_id: str,
    db: Database = Depends(get_db),
    principal: Principal = Depends(require("evidence:read")),
):
    with db.read() as conn:
        return evidence_mod.verify_chain(conn, request_id)


@router.get("/{request_id}/certificate")
def certificate(
    request_id: str,
    db: Database = Depends(get_db),
    principal: Principal = Depends(require("evidence:read")),
):
    return evidence_mod.certificate(db, request_id)
