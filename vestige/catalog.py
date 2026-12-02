"""数据地图：被治理系统、数据集、字段与字段级血缘的登记与查询。"""

from __future__ import annotations

from .audit import append_audit
from .db import Database
from .errors import Conflict, NotFound
from .graph import ERASABLE_TRANSFORMS, closure, cycles
from .pii import DIRECT_CATEGORIES
from .util import now, sha256_hex

REGIONS = {"cn", "eu", "us_ca", "other"}
IMPACTS = {"low", "medium", "high"}
CLASSIFICATIONS = {"public", "internal", "confidential", "restricted"}


def _require(value, name: str):
    if value is None or (isinstance(value, str) and not value.strip()):
        raise NotFound(f"{name} 不能为空", code="invalid_argument")
    return value


def create_system(db: Database, payload: dict, actor: str) -> dict:
    name = _require(payload.get("name"), "name").strip()
    region = payload.get("region", "cn")
    if region not in REGIONS:
        raise Conflict(f"region 必须是 {sorted(REGIONS)} 之一", code="invalid_region")
    impact = payload.get("impact", "medium")
    if impact not in IMPACTS:
        raise Conflict(f"impact 必须是 {sorted(IMPACTS)} 之一", code="invalid_impact")
    system_id = "sys_" + sha256_hex(name)[:10]
    with db.write() as conn:
        exists = conn.execute("SELECT 1 FROM systems WHERE name = ?", (name,)).fetchone()
        if exists:
            raise Conflict(f"系统 {name} 已存在", code="duplicate_system")
        conn.execute(
            "INSERT INTO systems (id, name, owner, kind, region, impact, approval_needed,"
            " fault_mode, status, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active', ?)",
            (
                system_id,
                name,
                payload.get("owner", "unknown"),
                payload.get("kind", "warehouse"),
                region,
                impact,
                1 if payload.get("approval_needed") or impact == "high" else 0,
                payload.get("fault_mode", "none"),
                now(),
            ),
        )
        append_audit(conn, actor, "catalog.system.create", system_id, name)
    return get_system(db, system_id)


def get_system(db: Database, system_id: str) -> dict:
    with db.read() as conn:
        row = conn.execute("SELECT * FROM systems WHERE id = ?", (system_id,)).fetchone()
    if row is None:
        raise NotFound(f"系统 {system_id} 不存在")
    return dict(row)


def create_dataset(db: Database, payload: dict, actor: str) -> dict:
    system_id = _require(payload.get("system_id"), "system_id")
    name = _require(payload.get("name"), "name").strip()
    classification = payload.get("classification", "internal")
    if classification not in CLASSIFICATIONS:
        raise Conflict("classification 非法", code="invalid_classification")
    dataset_id = "ds_" + sha256_hex(f"{system_id}:{name}")[:10]
    with db.write() as conn:
        if conn.execute("SELECT 1 FROM systems WHERE id = ?", (system_id,)).fetchone() is None:
            raise NotFound(f"系统 {system_id} 不存在")
        if conn.execute(
            "SELECT 1 FROM datasets WHERE system_id = ? AND name = ?", (system_id, name)
        ).fetchone():
            raise Conflict(f"数据集 {name} 已存在", code="duplicate_dataset")
        conn.execute(
            "INSERT INTO datasets (id, system_id, name, retention_days, classification, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (dataset_id, system_id, name, int(payload.get("retention_days", 365)), classification, now()),
        )
        append_audit(conn, actor, "catalog.dataset.create", dataset_id, f"{system_id}/{name}")
    return {"id": dataset_id, "system_id": system_id, "name": name, "classification": classification}


def create_field(db: Database, payload: dict, actor: str) -> dict:
    dataset_id = _require(payload.get("dataset_id"), "dataset_id")
    name = _require(payload.get("name"), "name").strip()
    field_id = "fld_" + sha256_hex(f"{dataset_id}:{name}")[:10]
    category = payload.get("pii_category", "")
    confirmed = 1 if payload.get("confirmed") else 0
    is_locator = 1 if payload.get("is_locator", category in DIRECT_CATEGORIES) else 0
    with db.write() as conn:
        if conn.execute("SELECT 1 FROM datasets WHERE id = ?", (dataset_id,)).fetchone() is None:
            raise NotFound(f"数据集 {dataset_id} 不存在")
        if conn.execute(
            "SELECT 1 FROM fields WHERE dataset_id = ? AND name = ?", (dataset_id, name)
        ).fetchone():
            raise Conflict(f"字段 {name} 已存在", code="duplicate_field")
        conn.execute(
            "INSERT INTO fields (id, dataset_id, name, data_type, pii_category, classification,"
            " is_locator, erasable, confirmed, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                field_id,
                dataset_id,
                name,
                payload.get("data_type", "string"),
                category,
                int(payload.get("classification", 1)),
                is_locator,
                1 if payload.get("erasable", True) else 0,
                confirmed,
                now(),
            ),
        )
        append_audit(conn, actor, "catalog.field.create", field_id, f"{dataset_id}/{name}")
    return {"id": field_id, "dataset_id": dataset_id, "name": name, "pii_category": category}


def create_lineage(db: Database, payload: dict, actor: str) -> dict:
    src = _require(payload.get("from_field"), "from_field")
    dst = _require(payload.get("to_field"), "to_field")
    transform = payload.get("transform", "copy")
    if transform not in ERASABLE_TRANSFORMS and transform != "aggregate":
        raise Conflict("transform 非法", code="invalid_transform")
    if src == dst:
        raise Conflict("血缘边不能指向自身", code="self_loop")
    edge_id = "lin_" + sha256_hex(f"{src}:{dst}")[:10]
    erasable = 0 if transform == "aggregate" else 1
    with db.write() as conn:
        for fid in (src, dst):
            if conn.execute("SELECT 1 FROM fields WHERE id = ?", (fid,)).fetchone() is None:
                raise NotFound(f"字段 {fid} 不存在")
        if conn.execute(
            "SELECT 1 FROM lineage WHERE from_field = ? AND to_field = ?", (src, dst)
        ).fetchone():
            raise Conflict("血缘边已存在", code="duplicate_lineage")
        conn.execute(
            "INSERT INTO lineage (id, from_field, to_field, transform, erasable, note, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (edge_id, src, dst, transform, erasable, payload.get("note", ""), now()),
        )
        append_audit(conn, actor, "catalog.lineage.create", edge_id, f"{src}->{dst}:{transform}")
    return {"id": edge_id, "from_field": src, "to_field": dst, "transform": transform, "erasable": erasable}


def locator_fields(db: Database) -> list[dict]:
    """所有已确认的直接标识字段，闭包种子来源。"""
    with db.read() as conn:
        rows = conn.execute(
            "SELECT f.id, f.name, f.pii_category, d.name AS dataset, s.name AS system, s.id AS system_id"
            "  FROM fields f JOIN datasets d ON d.id = f.dataset_id JOIN systems s ON s.id = d.system_id"
            " WHERE f.confirmed = 1 AND f.is_locator = 1 AND f.pii_category != ''"
            " ORDER BY s.name, d.name, f.name"
        ).fetchall()
    return [dict(r) for r in rows]


def map_snapshot(db: Database) -> dict:
    with db.read() as conn:
        systems = [dict(r) for r in conn.execute("SELECT * FROM systems ORDER BY name")]
        datasets = [dict(r) for r in conn.execute("SELECT * FROM datasets ORDER BY name")]
        fields = [dict(r) for r in conn.execute("SELECT * FROM fields ORDER BY name")]
        edges = [dict(r) for r in conn.execute("SELECT * FROM lineage")]
        discover = [
            dict(r)
            for r in conn.execute(
                "SELECT field_id, detector, confidence, status FROM discoveries ORDER BY created_at DESC"
            )
        ]
    by_ds: dict[str, list[dict]] = {}
    for f in fields:
        by_ds.setdefault(f["dataset_id"], []).append(f)
    by_sys: dict[str, list[dict]] = {}
    for d in datasets:
        by_sys.setdefault(d["system_id"], []).append({**d, "fields": by_ds.get(d["id"], [])})
    discovery_index = {d["field_id"]: d for d in discover}
    for group in by_sys.values():
        for ds in group:
            for f in ds["fields"]:
                f["discovery"] = discovery_index.get(f["id"])
    return {
        "systems": [{**s, "datasets": by_sys.get(s["id"], [])} for s in systems],
        "edges": edges,
        "cycles": cycles(conn) if edges else [],
        "generated_at": now(),
    }


def overview(db: Database) -> dict:
    with db.read() as conn:
        counts = {
            "systems": conn.execute("SELECT COUNT(*) c FROM systems").fetchone()["c"],
            "datasets": conn.execute("SELECT COUNT(*) c FROM datasets").fetchone()["c"],
            "fields": conn.execute("SELECT COUNT(*) c FROM fields").fetchone()["c"],
            "lineage_edges": conn.execute("SELECT COUNT(*) c FROM lineage").fetchone()["c"],
            "pii_fields": conn.execute("SELECT COUNT(*) c FROM fields WHERE pii_category != ''").fetchone()["c"],
            "locators": conn.execute(
                "SELECT COUNT(*) c FROM fields WHERE confirmed = 1 AND is_locator = 1"
            ).fetchone()["c"],
            "pending_discoveries": conn.execute(
                "SELECT COUNT(*) c FROM discoveries WHERE status = 'pending'"
            ).fetchone()["c"],
        }
        requests = {
            row["status"]: row["c"]
            for row in conn.execute("SELECT status, COUNT(*) c FROM requests GROUP BY status")
        }
        tasks = {
            row["state"]: row["c"]
            for row in conn.execute("SELECT state, COUNT(*) c FROM tasks GROUP BY state")
        }
        category_rows = conn.execute(
            "SELECT pii_category, COUNT(*) c FROM fields WHERE pii_category != '' GROUP BY pii_category"
        ).fetchall()
    return {
        "catalog": counts,
        "requests_by_status": requests,
        "tasks_by_state": tasks,
        "pii_categories": {r["pii_category"]: r["c"] for r in category_rows},
    }


def impact_preview(db: Database, field_ids: list[str] | None = None, detector: str = "") -> dict:
    """影响面预览：不建请求，只算闭包。"""
    with db.read() as conn:
        seeds = field_ids or [f["id"] for f in locator_fields(db)]
        result = closure(conn, seeds)
        fields = {row["id"]: dict(row) for row in conn.execute(
            "SELECT f.id, f.name, f.erasable, f.confirmed, d.system_id, d.name AS dataset,"
            " s.name AS system FROM fields f JOIN datasets d ON d.id = f.dataset_id"
            " JOIN systems s ON s.id = d.system_id"
        )}
    nodes = []
    for fid, node in result.nodes.items():
        meta = fields.get(fid, {})
        nodes.append(
            {
                "field_id": fid,
                "field": meta.get("name", fid),
                "dataset": meta.get("dataset", ""),
                "system": meta.get("system", ""),
                "role": node.role,
                "depth": node.depth,
                "reason": node.reason,
            }
        )
    nodes.sort(key=lambda n: (n["depth"], n["system"], n["field"]))
    systems = sorted({n["system"] for n in nodes if n["role"] in {"locator", "derived"}})
    return {
        "seed_count": len(seeds),
        "depth": result.depth,
        "systems": systems,
        "exempt": [n for n in nodes if n["role"] == "exempt"],
        "unconfirmed": [n for n in nodes if n["role"] == "unconfirmed"],
        "nodes": nodes,
        "cycles": result.cycles,
        "truncated": result.truncated,
    }


def graph_health(db: Database) -> dict:
    with db.read() as conn:
        found = cycles(conn)
        orphan_fields = conn.execute("SELECT COUNT(*) c FROM fields WHERE id NOT IN (SELECT from_field FROM lineage)"
                                     " AND id NOT IN (SELECT to_field FROM lineage)").fetchone()["c"]
        unconfirmed = conn.execute(
            "SELECT COUNT(*) c FROM fields WHERE pii_category = '' AND confirmed = 0"
        ).fetchone()["c"]
    return {"cycles": found, "isolated_fields": orphan_fields, "unclassified_fields": unconfirmed}
