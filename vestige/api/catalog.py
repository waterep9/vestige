"""数据地图 API：系统 / 数据集 / 字段 / 血缘 / 影响面预览。"""

from __future__ import annotations

from fastapi import APIRouter, Body, Depends, Query

from .. import catalog
from ..db import Database
from ..security import Principal
from .deps import get_db, require

router = APIRouter(prefix="/api/catalog", tags=["catalog"])


@router.get("/overview")
def overview(db: Database = Depends(get_db), principal: Principal = Depends(require("catalog:read"))):
    return catalog.overview(db)


@router.get("/map")
def map_snapshot(db: Database = Depends(get_db), principal: Principal = Depends(require("catalog:read"))):
    return catalog.map_snapshot(db)


@router.get("/health")
def health(db: Database = Depends(get_db), principal: Principal = Depends(require("catalog:read"))):
    return catalog.graph_health(db)


@router.get("/locators")
def locators(db: Database = Depends(get_db), principal: Principal = Depends(require("catalog:read"))):
    return {"items": catalog.locator_fields(db)}


@router.get("/impact")
def impact(
    field_ids: str = Query(default="", description="逗号分隔的字段 ID，留空表示全部直接标识字段"),
    db: Database = Depends(get_db),
    principal: Principal = Depends(require("catalog:read")),
):
    seeds = [fid.strip() for fid in field_ids.split(",") if fid.strip()] or None
    return catalog.impact_preview(db, seeds)


@router.post("/systems", status_code=201)
def create_system(
    payload: dict = Body(...),
    db: Database = Depends(get_db),
    principal: Principal = Depends(require("catalog:write")),
):
    return catalog.create_system(db, payload, principal.label)


@router.post("/datasets", status_code=201)
def create_dataset(
    payload: dict = Body(...),
    db: Database = Depends(get_db),
    principal: Principal = Depends(require("catalog:write")),
):
    return catalog.create_dataset(db, payload, principal.label)


@router.post("/fields", status_code=201)
def create_field(
    payload: dict = Body(...),
    db: Database = Depends(get_db),
    principal: Principal = Depends(require("catalog:write")),
):
    return catalog.create_field(db, payload, principal.label)


@router.post("/lineage", status_code=201)
def create_lineage(
    payload: dict = Body(...),
    db: Database = Depends(get_db),
    principal: Principal = Depends(require("catalog:write")),
):
    return catalog.create_lineage(db, payload, principal.label)
