"""数据主体请求（DSAR）状态机、影响面计划与闭环验证。

状态机是整个系统的"业务不变量守卫"：任何跳跃（例如 received 直接到 completed）都会被拒绝，
因为合规场景下"过程可追溯"和"结果正确"同等重要——审计要看的是每一次状态迁移是谁、在什么时候做的。
"""

from __future__ import annotations

import json
import secrets
import sqlite3

from .audit import append_audit
from .catalog import locator_fields
from .config import ACTIONS, DEFAULT_SLA_DAYS, SLA_DAYS
from .connectors import connector_for, datasets_for_task
from .db import Database
from .errors import Conflict, InvalidState, NotFound
from .evidence import GENESIS, append_evidence
from .graph import closure
from .util import digest_payload, new_id, now, subject_digest

STATES = [
    "received",
    "triaged",
    "planned",
    "executing",
    "verifying",
    "completed",
    "partially_failed",
    "rejected",
    "cancelled",
]

ALLOWED: dict[str, set[str]] = {
    "received": {"triaged", "rejected", "cancelled"},
    "triaged": {"planned", "rejected", "cancelled"},
    "planned": {"executing", "cancelled"},
    "executing": {"verifying", "partially_failed", "cancelled"},
    "verifying": {"completed", "executing", "partially_failed", "cancelled"},
    "completed": set(),
    "partially_failed": set(),
    "rejected": set(),
    "cancelled": set(),
}

TERMINAL = {"completed", "partially_failed", "rejected", "cancelled"}

LEGAL_BASES = {
    "consent_withdrawn",
    "objection_upheld",
    "legal_obligation",
    "contract_necessity",
    "vital_interest",
}

TASK_TERMINAL = {"succeeded", "failed", "dead"}


def _row(conn, request_id: str):
    row = conn.execute("SELECT * FROM requests WHERE id = ?", (request_id,)).fetchone()
    if row is None:
        raise NotFound(f"请求 {request_id} 不存在")
    return row


def _transition(conn, request: dict, target: str, actor: str, note: str = "") -> None:
    if target not in ALLOWED.get(request["status"], set()):
        raise InvalidState(
            f"不允许的状态迁移 {request['status']} → {target}", code="invalid_transition"
        )
    conn.execute(
        "UPDATE requests SET status = ?, updated_at = ? WHERE id = ?",
        (target, now(), request["id"]),
    )
    append_audit(conn, actor, f"request.transition.{target}", request["id"], note or request["status"])


def sla_days(region: str, request_type: str) -> int:
    return SLA_DAYS.get((region, request_type), DEFAULT_SLA_DAYS)


def create_request(db: Database, payload: dict, actor: str, idempotency_key: str | None = None) -> dict:
    request_type = payload.get("type", "erase")
    if request_type not in ACTIONS:
        raise Conflict(f"type 必须是 {sorted(ACTIONS)} 之一", code="invalid_type")
    subject_key = (payload.get("subject_key") or "").strip()
    if not subject_key:
        raise Conflict("subject_key 不能为空", code="invalid_argument")
    region = payload.get("region", "cn")
    legal_basis = payload.get("legal_basis", "consent_withdrawn")
    if legal_basis not in LEGAL_BASES:
        raise Conflict(f"legal_basis 必须是 {sorted(LEGAL_BASES)} 之一", code="invalid_legal_basis")

    request_id = f"dsr_{subject_digest(subject_key)[:8]}_{secrets.token_hex(3)}"
    digest = subject_digest(subject_key)
    created = now()
    due = created + sla_days(region, request_type) * 86400

    if idempotency_key:
        with db.read() as conn:
            existing = conn.execute(
                "SELECT id FROM requests WHERE idempotency_key = ?", (idempotency_key,)
            ).fetchone()
        if existing:
            return {**get_request(db, existing["id"]), "replayed": True}

    try:
        _insert_request(
            db, request_id, request_type, subject_key, digest, region, legal_basis,
            payload, actor, due, created, idempotency_key,
        )
    except sqlite3.IntegrityError:
        # 并发同 Key：唯一索引兜底，查出已存在的那一条按幂等回放返回
        if idempotency_key:
            with db.read() as conn:
                existing = conn.execute(
                    "SELECT id FROM requests WHERE idempotency_key = ?", (idempotency_key,)
                ).fetchone()
            if existing:
                return {**get_request(db, existing['id']), "replayed": True}
        raise
    return get_request(db, request_id)


def _insert_request(
    db, request_id, request_type, subject_key, digest, region, legal_basis,
    payload, actor, due, created, idempotency_key,
) -> None:
    with db.write() as conn:
        conn.execute(
            "INSERT INTO requests (id, type, subject_key, subject_digest, region, legal_basis,"
            " justification, status, sla_due_at, plan_version, created_by, payload, created_at,"
            " updated_at, idempotency_key) VALUES (?, ?, ?, ?, ?, ?, ?, 'received', ?, 0, ?, ?, ?, ?, ?)",
            (
                request_id,
                request_type,
                subject_key,
                digest,
                region,
                legal_basis,
                payload.get("justification", ""),
                due,
                actor,
                json.dumps(payload.get("options", {}), ensure_ascii=False, sort_keys=True),
                created,
                created,
                idempotency_key,
            ),
        )
        append_audit(conn, actor, "request.create", request_id, f"{request_type}/{region}/{legal_basis}")
        append_evidence(
            conn,
            request_id,
            "",
            "intake",
            {
                "type": request_type,
                "subject_digest": digest,
                "region": region,
                "legal_basis": legal_basis,
                "sla_due_at": round(due, 3),
                "sla_days": sla_days(region, request_type),
            },
        )


def get_request(db: Database, request_id: str) -> dict:
    with db.read() as conn:
        row = dict(_row(conn, request_id))
    key = row.pop("subject_key")
    row["subject_key_masked"] = (key[:2] + "***") if len(key) > 2 else "***"
    try:
        row["payload"] = json.loads(row.get("payload") or "{}")
    except ValueError:
        row["payload"] = {}
    row["sla_remaining_hours"] = round((row["sla_due_at"] - now()) / 3600, 2)
    row["overdue"] = row["sla_due_at"] < now() and row["status"] not in TERMINAL
    return row


def request_view(db: Database, request_id: str) -> dict:
    with db.read() as conn:
        request = dict(_row(conn, request_id))
        tasks = [
            dict(r)
            for r in conn.execute(
                "SELECT t.*, s.name AS system_name, s.impact FROM tasks t"
                " JOIN systems s ON s.id = t.system_id WHERE t.request_id = ?"
                " ORDER BY s.name",
                (request_id,),
            )
        ]
        verifications = [
            dict(r)
            for r in conn.execute(
                "SELECT v.*, s.name AS system_name FROM verifications v"
                " LEFT JOIN systems s ON s.id = v.system_id"
                " WHERE v.request_id = ? ORDER BY v.round, s.name",
                (request_id,),
            )
        ]
        fields = [
            dict(r)
            for r in conn.execute(
                "SELECT rf.role, f.name AS field, d.name AS dataset, s.name AS system, f.id"
                "  FROM request_fields rf JOIN fields f ON f.id = rf.field_id"
                "  JOIN datasets d ON d.id = f.dataset_id JOIN systems s ON s.id = d.system_id"
                " WHERE rf.request_id = ? ORDER BY rf.role, s.name, f.name",
                (request_id,),
            )
        ]
        evidence_count = conn.execute(
            "SELECT COUNT(*) c FROM evidence WHERE request_id = ?", (request_id,)
        ).fetchone()["c"]
    key = request.pop("subject_key")
    request["subject_key_masked"] = (key[:2] + "***") if len(key) > 2 else "***"
    try:
        request["payload"] = json.loads(request.get("payload") or "{}")
    except ValueError:
        request["payload"] = {}
    return {
        "request": request,
        "tasks": tasks,
        "verifications": verifications,
        "fields": fields,
        "evidence_count": evidence_count,
    }


def triage(db: Database, request_id: str, actor: str) -> dict:
    """受理：合法性基础校验 + 同意状态处理 + SLA 确认。"""
    with db.write() as conn:
        request = dict(_row(conn, request_id))
        if request["status"] != "received":
            raise InvalidState("只有 received 状态可受理", code="invalid_state")
        options = json.loads(request["payload"] or "{}")
        consents = conn.execute(
            "SELECT id, purpose FROM consents WHERE subject_key = ? AND status = 'granted'",
            (request["subject_key"],),
        ).fetchall()
        reasons: list[str] = []

        if request["type"] == "access" and not options.get("identity_verified"):
            # 访问请求会把个人数据复制给请求方，必须先完成身份核验，否则等于数据泄露
            reasons.append("identity_unverified")
        if request["type"] == "erase" and consents:
            if request["legal_basis"] == "consent_withdrawn" and not options.get("withdraw_consents"):
                reasons.append("active_consent")

        if reasons:
            conn.execute(
                "UPDATE requests SET rejection_reason = ?, updated_at = ? WHERE id = ?",
                (",".join(reasons), now(), request_id),
            )
            _transition(conn, request, "rejected", actor, ",".join(reasons))
            append_evidence(
                conn, request_id, "", "triage_rejected",
                {"reasons": reasons, "active_consents": [c["purpose"] for c in consents]},
            )
            return {"request_id": request_id, "status": "rejected", "reasons": reasons}

        withdrawn = 0
        if request["type"] == "erase" and consents:
            withdrawn = len(consents)
            conn.execute(
                "UPDATE consents SET status = 'withdrawn', withdrawn_at = ?"
                " WHERE subject_key = ? AND status = 'granted'",
                (now(), request["subject_key"]),
            )
        _transition(conn, request, "triaged", actor, f"withdrawn_consents={withdrawn}")
        append_evidence(
            conn, request_id, "", "triage",
            {"legal_basis": request["legal_basis"], "withdrawn_consents": withdrawn,
             "sla_due_at": round(request["sla_due_at"], 3)},
        )
    return {"request_id": request_id, "status": "triaged", "withdrawn_consents": withdrawn}


def build_plan(db: Database, request_id: str, actor: str) -> dict:
    """生成执行计划：闭包 → 按系统分组成任务 → 记录豁免与风险。"""
    with db.write() as conn:
        request = dict(_row(conn, request_id))
        if request["status"] not in {"triaged", "planned", "executing", "verifying"}:
            raise InvalidState("只有 triaged / planned / executing / verifying 可生成计划", code="invalid_state")
        action = ACTIONS[request["type"]]
        seeds = [f["id"] for f in locator_fields(db)]
        result = closure(conn, seeds)

        roles: dict[str, str] = {}
        for fid, node in result.nodes.items():
            if node.role in {"locator", "derived"}:
                roles[fid] = node.role
        conn.execute("DELETE FROM request_fields WHERE request_id = ?", (request_id,))
        for fid, role in roles.items():
            conn.execute(
                "INSERT OR REPLACE INTO request_fields (request_id, field_id, role) VALUES (?, ?, ?)",
                (request_id, fid, role),
            )

        field_systems: dict[str, list[str]] = {}
        for fid in roles:
            row = conn.execute(
                "SELECT d.system_id FROM fields f JOIN datasets d ON d.id = f.dataset_id WHERE f.id = ?",
                (fid,),
            ).fetchone()
            if row:
                field_systems.setdefault(row["system_id"], []).append(fid)

        created, existing = [], []
        for system_id, field_ids in sorted(field_systems.items()):
            key = f"{request_id}:{system_id}:{action}"
            row = conn.execute("SELECT id FROM tasks WHERE idempotency_key = ?", (key,)).fetchone()
            if row:
                existing.append(row["id"])
                continue
            system = conn.execute("SELECT * FROM systems WHERE id = ?", (system_id,)).fetchone()
            task_id = new_id("tsk")
            placeholders = ",".join("?" * len(field_ids))
            count = conn.execute(
                "SELECT COUNT(*) c FROM subject_records WHERE system_id = ? AND subject_key = ?"
                f" AND dataset_id IN (SELECT dataset_id FROM fields WHERE id IN ({placeholders}))",
                [system_id, request["subject_key"], *field_ids],
            ).fetchone()["c"]
            conn.execute(
                "INSERT INTO tasks (id, request_id, system_id, action, state, attempts, max_attempts,"
                " next_at, approval_needed, idempotency_key, created_at, updated_at, affected)"
                " VALUES (?, ?, ?, ?, ?, 0, ?, 0, ?, ?, ?, ?, ?)",
                (
                    task_id,
                    request_id,
                    system_id,
                    action,
                    "awaiting_approval" if system["approval_needed"] else "pending",
                    db.settings.task_max_attempts,
                    1 if system["approval_needed"] else 0,
                    key,
                    now(),
                    now(),
                    count,
                ),
            )
            for fid in field_ids:
                conn.execute(
                    "INSERT OR IGNORE INTO task_fields (task_id, field_id) VALUES (?, ?)", (task_id, fid)
                )
            created.append(task_id)

        plan_version = request["plan_version"] + 1
        conn.execute(
            "UPDATE requests SET plan_version = ?, updated_at = ? WHERE id = ?",
            (plan_version, now(), request_id),
        )
        append_evidence(
            conn,
            request_id,
            "",
            "plan",
            {
                "plan_version": plan_version,
                "action": action,
                "systems": sorted(field_systems),
                "new_tasks": len(created),
                "existing_tasks": len(existing),
                "exempt": len(result.by_role("exempt")),
                "unconfirmed": len(result.by_role("unconfirmed")),
                "closure_depth": result.depth,
                "cycles": result.cycles,
            },
        )
        if result.by_role("exempt"):
            append_evidence(
                conn,
                request_id,
                "",
                "exemption",
                {
                    "fields": [
                        {
                            "field_id": fid,
                            "reason": result.nodes[fid].reason,
                        }
                        for fid in result.by_role("exempt")
                    ]
                },
            )
        if result.by_role("unconfirmed"):
            append_evidence(
                conn,
                request_id,
                "",
                "risk_unconfirmed",
                {"fields": result.by_role("unconfirmed"),
                 "note": "下游字段未确认 PII 分类，闭包在此截断，存在漏删风险"},
            )
        if request["status"] == "triaged":
            _transition(conn, request, "planned", actor, f"plan_version={plan_version}")
        append_audit(conn, actor, "request.plan", request_id, f"v{plan_version} tasks+{len(created)}")

    return {
        "request_id": request_id,
        "plan_version": plan_version,
        "action": action,
        "systems": len(field_systems),
        "tasks_created": len(created),
        "tasks_existing": len(existing),
        "exempt_fields": len(result.by_role("exempt")),
        "unconfirmed_fields": len(result.by_role("unconfirmed")),
        "status": "planned" if request["status"] == "triaged" else request["status"],
    }


def dispatch(db: Database, request_id: str, actor: str) -> dict:
    with db.write() as conn:
        request = dict(_row(conn, request_id))
        tasks = conn.execute(
            "SELECT COUNT(*) c FROM tasks WHERE request_id = ?", (request_id,)
        ).fetchone()["c"]
        if tasks == 0:
            raise Conflict("计划为空，无法派发", code="empty_plan")
        _transition(conn, request, "executing", actor, f"tasks={tasks}")
    return {"request_id": request_id, "status": "executing", "tasks": tasks}


def approve(db: Database, request_id: str, actor: str, system_id: str = "") -> dict:
    with db.write() as conn:
        _row(conn, request_id)
        sql = "UPDATE tasks SET state = 'pending', approved_by = ?, updated_at = ? WHERE request_id = ? AND state = 'awaiting_approval'"
        params: list = [actor, now(), request_id]
        if system_id:
            sql += " AND system_id = ?"
            params.append(system_id)
        cur = conn.execute(sql, params)
        approved = cur.rowcount
        conn.execute(
            "UPDATE requests SET approved_by = ?, updated_at = ? WHERE id = ?",
            (actor, now(), request_id),
        )
        append_audit(conn, actor, "request.approve", request_id, f"tasks={approved}")
        append_evidence(conn, request_id, "", "approval", {"approved_tasks": approved, "actor": actor})
    return {"request_id": request_id, "approved_tasks": approved}


def _task_rollup(conn, request_id: str) -> dict[str, int]:
    rows = conn.execute(
        "SELECT state, COUNT(*) c FROM tasks WHERE request_id = ? GROUP BY state", (request_id,)
    ).fetchall()
    return {r["state"]: r["c"] for r in rows}


def verify(db: Database, request_id: str, actor: str) -> dict:
    """残留复检：只有复检通过才算闭环；残留未清零则重开任务，轮次耗尽则部分失败。"""
    with db.write() as conn:
        request = dict(_row(conn, request_id))
        if request["status"] not in {"executing", "verifying"}:
            raise InvalidState("只有 executing / verifying 状态可复检", code="invalid_state")
        if conn.execute("SELECT COUNT(*) c FROM tasks WHERE request_id = ?", (request_id,)).fetchone()["c"] == 0:
            raise Conflict("没有可复检的任务", code="empty_plan")
        rollup = _task_rollup(conn, request_id)
        inflight = sum(rollup.get(s, 0) for s in ("pending", "awaiting_approval", "running"))
        if inflight:
            raise InvalidState(f"仍有 {inflight} 个任务在途，不能复检", code="tasks_in_flight")

        action = ACTIONS[request["type"]]
        tasks = [dict(r) for r in conn.execute(
            "SELECT * FROM tasks WHERE request_id = ?", (request_id,)
        )]
        round_no = (
            conn.execute(
                "SELECT COALESCE(MAX(round), 0) c FROM verifications WHERE request_id = ?",
                (request_id,),
            ).fetchone()["c"]
            + 1
        )
        failing: list[str] = []
        details = []
        for task in tasks:
            connector = connector_for(db, task["system_id"], task["attempts"])
            if action == "export":
                exports = conn.execute(
                    "SELECT COUNT(*) c FROM evidence WHERE request_id = ? AND task_id = ? AND kind = 'export'",
                    (request_id, task["id"]),
                ).fetchone()["c"]
                residual = 0 if exports else 1
                passed = exports > 0
            else:
                datasets = datasets_for_task(conn, task["id"])
                residual = connector.residual(request["subject_key"], action, datasets)
                passed = residual == 0
            conn.execute(
                "INSERT INTO verifications (id, request_id, system_id, round, action, before,"
                " residual, passed, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    f"vrf_{request_id[-6:]}_{round_no}_{task['system_id'][-4:]}",
                    request_id,
                    task["system_id"],
                    round_no,
                    action,
                    task["affected"],
                    residual,
                    1 if passed else 0,
                    now(),
                ),
            )
            if not passed:
                failing.append(task["system_id"])
            details.append({"system_id": task["system_id"], "residual": residual, "passed": passed})

        append_evidence(
            conn,
            request_id,
            "",
            "verification",
            {"round": round_no, "action": action, "results": details, "failing": failing},
        )

        if not failing:
            conn.execute(
                "UPDATE requests SET status = 'completed', completed_at = ?, updated_at = ? WHERE id = ?",
                (now(), now(), request_id),
            )
            append_audit(conn, actor, "request.completed", request_id, f"round={round_no}")
            append_evidence(
                conn, request_id, "", "certificate_issued",
                {"round": round_no, "systems": sorted({t["system_id"] for t in tasks})},
            )
            return {"request_id": request_id, "status": "completed", "round": round_no, "failing": []}

        if round_no <= db.settings.max_verify_rounds:
            for system_id in failing:
                conn.execute(
                    "UPDATE tasks SET state = 'pending', attempts = 0, next_at = 0,"
                    " reopen_count = reopen_count + 1, updated_at = ?"
                    " WHERE request_id = ? AND system_id = ?",
                    (now(), request_id, system_id),
                )
            conn.execute(
                "UPDATE requests SET status = 'executing', updated_at = ? WHERE id = ?",
                (now(), request_id),
            )
            append_audit(conn, actor, "request.reopen", request_id, ",".join(failing))
            return {
                "request_id": request_id,
                "status": "executing",
                "round": round_no,
                "failing": failing,
                "reopened": True,
            }

        conn.execute(
            "UPDATE requests SET status = 'partially_failed', updated_at = ? WHERE id = ?",
            (now(), request_id),
        )
        append_evidence(
            conn, request_id, "", "closure_failure",
            {"round": round_no, "failing": failing, "note": "复检轮次耗尽仍有残留"},
        )
        append_audit(conn, actor, "request.partially_failed", request_id, ",".join(failing))
        return {
            "request_id": request_id,
            "status": "partially_failed",
            "round": round_no,
            "failing": failing,
            "reopened": False,
        }


def cancel(db: Database, request_id: str, actor: str, reason: str = "") -> dict:
    with db.write() as conn:
        request = dict(_row(conn, request_id))
        _transition(conn, request, "cancelled", actor, reason)
        conn.execute(
            "UPDATE tasks SET state = 'cancelled', updated_at = ? WHERE request_id = ?"
            " AND state IN ('pending', 'awaiting_approval', 'running')",
            (now(), request_id),
        )
    return {"request_id": request_id, "status": "cancelled"}


def list_requests(db: Database, status: str = "", limit: int = 50) -> list[dict]:
    sql = (
        "SELECT r.id, r.type, r.status, r.region, r.sla_due_at, r.plan_version, r.created_at,"
        " r.completed_at, r.subject_digest,"
        " (SELECT COUNT(*) FROM tasks t WHERE t.request_id = r.id) AS task_count,"
        " (SELECT COUNT(*) FROM tasks t WHERE t.request_id = r.id AND t.state = 'succeeded') AS succeeded"
        " FROM requests r"
    )
    params: list = []
    if status:
        sql += " WHERE r.status = ?"
        params.append(status)
    sql += " ORDER BY r.created_at DESC LIMIT ?"
    params.append(limit)
    with db.read() as conn:
        rows = [dict(r) for r in conn.execute(sql, params)]
    for row in rows:
        row["sla_remaining_hours"] = round((row["sla_due_at"] - now()) / 3600, 2)
    return rows


def fingerprint(db: Database, request_id: str) -> str:
    """请求级指纹：用于幂等与外部对账。"""
    view = request_view(db, request_id)
    return digest_payload(
        {
            "request": view["request"]["id"],
            "status": view["request"]["status"],
            "tasks": [(t["id"], t["state"], t["attempts"]) for t in view["tasks"]],
            "evidence": view["evidence_count"],
        }
    )


__all__ = [
    "STATES", "ALLOWED", "TERMINAL", "LEGAL_BASES", "GENESIS",
    "create_request", "get_request", "request_view", "triage", "build_plan",
    "dispatch", "approve", "verify", "cancel", "list_requests", "sla_days", "fingerprint",
]
