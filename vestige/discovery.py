"""PII 发现：采样 → 探测 → 人工确认 → 写回字段分类。

为什么必须有人工确认环节：探测器只能给出概率结论，而两类误判的代价不对称——
误判为 PII 会导致过度删除（破坏业务数据完整性），漏判会导致删除不彻底（合规风险）。
所以系统里 `discoveries.status` 是独立状态，字段的 `confirmed` 只能由确认动作点亮。
"""

from __future__ import annotations

import json

from .audit import append_audit
from .db import Database
from .errors import Conflict, NotFound
from .pii import DIRECT_CATEGORIES, scan_values
from .util import canonical_json, now, new_id, sha256_hex


def _sample_values(db: Database, dataset_id: str, field_name: str, limit: int) -> list[str]:
    with db.read() as conn:
        rows = conn.execute(
            "SELECT payload FROM subject_records WHERE dataset_id = ? LIMIT ?", (dataset_id, limit)
        ).fetchall()
    values: list[str] = []
    for row in rows:
        try:
            payload = json.loads(row["payload"])
        except (ValueError, TypeError):
            continue
        value = payload.get(field_name)
        if isinstance(value, (int, float)):
            value = str(value)
        if isinstance(value, str):
            values.append(value)
    return values


def run_scan(
    db: Database,
    actor: str,
    *,
    field_ids: list[str] | None = None,
    dataset_id: str = "",
    sample_limit: int = 60,
) -> dict:
    with db.read() as conn:
        sql = (
            "SELECT f.id, f.name, f.dataset_id, f.pii_category, f.confirmed, d.name AS dataset"
            "  FROM fields f JOIN datasets d ON d.id = f.dataset_id WHERE 1=1"
        )
        params: list = []
        if field_ids:
            sql += " AND f.id IN (%s)" % ",".join("?" * len(field_ids))
            params.extend(field_ids)
        if dataset_id:
            sql += " AND f.dataset_id = ?"
            params.append(dataset_id)
        sql += " ORDER BY f.name"
        fields = [dict(r) for r in conn.execute(sql, params)]

    results = []
    with db.write() as conn:
        for field in fields:
            if field["confirmed"] and field["pii_category"]:
                # 已确认分类的字段不再进入候选队列，避免把已裁定的结论"退回待定"
                results.append(
                    {
                        "field_id": field["id"],
                        "field": field["name"],
                        "dataset": field["dataset"],
                        "verdict": "already_classified",
                        "category": field["pii_category"],
                    }
                )
                continue
            values = _sample_values(db, field["dataset_id"], field["name"], sample_limit)
            detections = scan_values(values)
            top = detections[0] if detections else None
            sample_hash = sha256_hex(canonical_json(sorted(values)[:40]))
            if top is None:
                results.append(
                    {
                        "field_id": field["id"],
                        "field": field["name"],
                        "dataset": field["dataset"],
                        "verdict": "no_match",
                        "sampled": len(values),
                    }
                )
                continue
            existing = conn.execute(
                "SELECT id, status FROM discoveries WHERE field_id = ? AND detector = ?",
                (field["id"], top.detector),
            ).fetchone()
            if existing and existing["status"] in {"confirmed", "rejected"}:
                results.append(
                    {
                        "field_id": field["id"],
                        "field": field["name"],
                        "dataset": field["dataset"],
                        "verdict": existing["status"],
                        "detector": top.detector,
                        "confidence": top.confidence,
                        "sampled": top.sampled,
                        "matches": top.matches,
                        "note": "已有结论，跳过（保持人工裁定不被覆盖）",
                    }
                )
                continue
            discovery_id = existing["id"] if existing else new_id("dsc")
            if existing:
                conn.execute(
                    "UPDATE discoveries SET confidence = ?, matches = ?, sampled = ?, sample_hash = ?,"
                    " status = 'pending' WHERE id = ?",
                    (top.confidence, top.matches, top.sampled, sample_hash, discovery_id),
                )
            else:
                conn.execute(
                    "INSERT INTO discoveries (id, field_id, detector, confidence, matches, sampled,"
                    " sample_hash, status, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?)",
                    (
                        discovery_id,
                        field["id"],
                        top.detector,
                        top.confidence,
                        top.matches,
                        top.sampled,
                        sample_hash,
                        now(),
                    ),
                )
            append_audit(
                conn,
                actor,
                "discovery.scan",
                field["id"],
                f"{top.detector} conf={top.confidence} {top.matches}/{top.sampled}",
            )
            results.append(
                {
                    "field_id": field["id"],
                    "field": field["name"],
                    "dataset": field["dataset"],
                    "verdict": "pending",
                    "discovery_id": discovery_id,
                    "detector": top.detector,
                    "category": top.category,
                    "confidence": top.confidence,
                    "sampled": top.sampled,
                    "matches": top.matches,
                }
            )
    return {"scanned": len(fields), "results": results}


def decide(db: Database, discovery_id: str, decision: str, actor: str, *, category: str = "") -> dict:
    if decision not in {"confirm", "reject"}:
        raise Conflict("decision 必须是 confirm 或 reject", code="invalid_decision")
    with db.write() as conn:
        row = conn.execute("SELECT * FROM discoveries WHERE id = ?", (discovery_id,)).fetchone()
        if row is None:
            raise NotFound(f"发现 {discovery_id} 不存在")
        if row["status"] != "pending":
            raise Conflict(f"发现已处于 {row['status']} 状态", code="already_decided")
        field = conn.execute("SELECT * FROM fields WHERE id = ?", (row["field_id"],)).fetchone()
        resolved_category = category or row["detector"].rsplit("_v", 1)[0]
        # 只有"血缘上游为空"的字段才能当主体标识：报表缓存里的 customer_email 是副本，
        # 把它当种子会让闭包从副本重新出发，掩盖真正的数据源头。
        incoming = conn.execute(
            "SELECT 1 FROM lineage WHERE to_field = ? LIMIT 1", (row["field_id"],)
        ).fetchone()
        is_entry_point = 1 if (resolved_category in DIRECT_CATEGORIES and incoming is None) else 0
        if decision == "confirm":
            conn.execute(
                "UPDATE discoveries SET status = 'confirmed', decided_by = ?, decided_at = ? WHERE id = ?",
                (actor, now(), discovery_id),
            )
            conn.execute(
                "UPDATE fields SET pii_category = ?, confirmed = 1, is_locator = ?, classification = ?"
                " WHERE id = ?",
                (
                    resolved_category,
                    is_entry_point,
                    max(field["classification"], 3),
                    row["field_id"],
                ),
            )
            action = "discovery.confirm"
        else:
            conn.execute(
                "UPDATE discoveries SET status = 'rejected', decided_by = ?, decided_at = ? WHERE id = ?",
                (actor, now(), discovery_id),
            )
            action = "discovery.reject"
        append_audit(conn, actor, action, row["field_id"], f"{row['detector']} -> {resolved_category}")
    return {
        "discovery_id": discovery_id,
        "field_id": row["field_id"],
        "status": "confirmed" if decision == "confirm" else "rejected",
        "pii_category": resolved_category if decision == "confirm" else "",
    }


def pending(db: Database) -> list[dict]:
    with db.read() as conn:
        rows = conn.execute(
            "SELECT dv.*, f.name AS field, d.name AS dataset, s.name AS system"
            "  FROM discoveries dv JOIN fields f ON f.id = dv.field_id"
            "  JOIN datasets d ON d.id = f.dataset_id JOIN systems s ON s.id = d.system_id"
            " WHERE dv.status = 'pending' ORDER BY dv.confidence DESC"
        ).fetchall()
    return [dict(r) for r in rows]
