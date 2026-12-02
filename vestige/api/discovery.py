"""PII 发现 API：采样扫描、待裁定列表、确认/驳回。"""

from __future__ import annotations

from fastapi import APIRouter, Body, Depends

from .. import discovery
from ..db import Database
from ..security import Principal
from .deps import get_db, require

router = APIRouter(prefix="/api/discovery", tags=["discovery"])


@router.post("/scan")
def scan(
    payload: dict = Body(default={}),
    db: Database = Depends(get_db),
    principal: Principal = Depends(require("discovery:run")),
):
    field_ids = payload.get("field_ids") or None
    return discovery.run_scan(
        db,
        principal.label,
        field_ids=field_ids,
        dataset_id=payload.get("dataset_id", ""),
        sample_limit=int(payload.get("sample_limit", 60)),
    )


@router.get("/pending")
def pending(db: Database = Depends(get_db), principal: Principal = Depends(require("catalog:read"))):
    return {"items": discovery.pending(db)}


@router.post("/{discovery_id}/decide")
def decide(
    discovery_id: str,
    payload: dict = Body(...),
    db: Database = Depends(get_db),
    principal: Principal = Depends(require("discovery:decide")),
):
    return discovery.decide(
        db,
        discovery_id,
        payload.get("decision", "confirm"),
        principal.label,
        category=payload.get("category", ""),
    )


@router.get("/detectors")
def detectors(principal: Principal = Depends(require("catalog:read"))):
    from ..pii import DETECTORS, DIRECT_CATEGORIES

    return {
        "detectors": [{"name": name, "category": cat} for name, cat in DETECTORS],
        "direct_categories": sorted(DIRECT_CATEGORIES),
    }
