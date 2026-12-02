"""管理 API：令牌签发/吊销、审计链校验、演示数据装载。"""

from __future__ import annotations

from fastapi import APIRouter, Body, Depends, Query

from ..audit import verify_audit_chain
from ..db import Database
from ..errors import Conflict, NotFound
from ..security import SCOPES, issue_token, revoke_token
from ..seed import seed
from ..util import now
from .deps import get_db, require

router = APIRouter(prefix="/api/admin", tags=["admin"])


@router.get("/scopes")
def scopes(principal=Depends(require("catalog:read"))):
    return {"items": [{"scope": k, "description": v} for k, v in SCOPES.items()]}


@router.get("/tokens")
def tokens(db: Database = Depends(get_db), principal=Depends(require("admin"))):
    with db.read() as conn:
        rows = [
            {
                k: row[k]
                for k in ("token_id", "label", "scopes", "status", "created_at", "last_used_at")
            }
            for row in conn.execute("SELECT * FROM api_tokens ORDER BY created_at DESC")
        ]
    return {"items": rows}


@router.post("/tokens", status_code=201)
def create_token(
    payload: dict = Body(...),
    db: Database = Depends(get_db),
    principal=Depends(require("admin")),
):
    token_id, plaintext = issue_token(
        db, payload.get("label", "unnamed"), payload.get("scopes", [])
    )
    return {
        "token_id": token_id,
        "token": plaintext,
        "warning": "明文令牌只返回一次，请立即保存",
        "scopes": payload.get("scopes", []),
    }


@router.delete("/tokens/{token_id}")
def delete_token(
    token_id: str,
    db: Database = Depends(get_db),
    principal=Depends(require("admin")),
):
    revoke_token(db, token_id)
    return {"token_id": token_id, "status": "revoked"}


@router.post("/seed")
def load_demo(db: Database = Depends(get_db), principal=Depends(require("admin"))):
    return seed(db, principal.label)


@router.get("/audit")
def audit(
    limit: int = Query(default=100, ge=1, le=500),
    db: Database = Depends(get_db),
    principal=Depends(require("admin")),
):
    with db.read() as conn:
        rows = [
            dict(r)
            for r in conn.execute("SELECT * FROM audit ORDER BY seq DESC LIMIT ?", (limit,))
        ]
    return {"items": rows}


@router.get("/audit/verify")
def audit_verify(db: Database = Depends(get_db), principal=Depends(require("admin"))):
    with db.read() as conn:
        result = verify_audit_chain(conn)
    result["checked_at"] = now()
    return result


@router.post("/systems/{system_id}/fault")
def set_fault(
    system_id: str,
    payload: dict = Body(...),
    db: Database = Depends(get_db),
    principal=Depends(require("admin")),
):
    """故障注入开关：只用于演练与端到端验证，会写审计。"""
    from ..audit import append_audit

    mode = payload.get("mode", "none")
    if mode not in {"none", "fail", "flaky", "stubborn"}:
        raise Conflict("mode 必须是 none/fail/flaky/stubborn 之一", code="invalid_mode")
    with db.write() as conn:
        row = conn.execute("SELECT name FROM systems WHERE id = ?", (system_id,)).fetchone()
        if row is None:
            raise NotFound(f"系统 {system_id} 不存在")
        conn.execute("UPDATE systems SET fault_mode = ? WHERE id = ?", (mode, system_id))
        append_audit(conn, principal.label, "admin.fault_mode", system_id, mode)
    return {"system_id": system_id, "fault_mode": mode}
