"""证据链与删除证明。

每条证据把上一条的 hash 纳入自身 hash（按请求独立成链）。
用途不是"不可伪造的公证"，而是：一旦有人事后修改某条执行回执（比如把 affected 从 0 改成 12），
`verify` 会立刻在最前面被改的那一条上断裂——这足以支撑内部审计与监管问询时的一致性质证。
"""

from __future__ import annotations

import json
import sqlite3

from .db import Database
from .errors import NotFound
from .util import digest_payload, now

GENESIS = "0" * 64


def append_evidence(
    conn: sqlite3.Connection,
    request_id: str,
    task_id: str,
    kind: str,
    payload: dict,
) -> dict:
    row = conn.execute(
        "SELECT seq, hash FROM evidence WHERE request_id = ? ORDER BY seq DESC LIMIT 1",
        (request_id,),
    ).fetchone()
    seq = (row["seq"] + 1) if row else 1
    prev = row["hash"] if row else GENESIS
    ts = now()
    payload_hash = digest_payload(payload)
    material = {
        "prev": prev,
        "payload_hash": payload_hash,
        "kind": kind,
        "seq": seq,
        "task_id": task_id,
        "ts": round(ts, 6),
    }
    digest = digest_payload(material)
    evidence_id = f"evd_{request_id[-6:]}_{seq:04d}"
    conn.execute(
        "INSERT INTO evidence (id, request_id, task_id, kind, seq, payload, payload_hash, prev_hash,"
        " hash, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            evidence_id,
            request_id,
            task_id,
            kind,
            seq,
            json.dumps(payload, ensure_ascii=False, sort_keys=True),
            payload_hash,
            prev,
            digest,
            ts,
        ),
    )
    return {"id": evidence_id, "seq": seq, "kind": kind, "hash": digest}


def verify_chain(conn: sqlite3.Connection, request_id: str) -> dict:
    rows = conn.execute(
        "SELECT * FROM evidence WHERE request_id = ? ORDER BY seq ASC", (request_id,)
    ).fetchall()
    prev = GENESIS
    broken = None
    checked = 0
    for row in rows:
        material = {
            "prev": prev,
            "payload_hash": row["payload_hash"],
            "kind": row["kind"],
            "seq": row["seq"],
            "task_id": row["task_id"],
            "ts": round(row["created_at"], 6),
        }
        recomputed = digest_payload(material)
        if recomputed != row["hash"] or row["prev_hash"] != prev:
            broken = row["seq"]
            break
        if digest_payload(json.loads(row["payload"])) != row["payload_hash"]:
            broken = row["seq"]
            break
        prev = row["hash"]
        checked += 1
    return {"valid": broken is None, "checked": checked, "total": len(rows), "broken_seq": broken}


def list_evidence(db: Database, request_id: str) -> list[dict]:
    with db.read() as conn:
        rows = conn.execute(
            "SELECT id, task_id, kind, seq, payload, hash, prev_hash, created_at"
            "  FROM evidence WHERE request_id = ? ORDER BY seq",
            (request_id,),
        ).fetchall()
    return [dict(r) for r in rows]


def certificate(db: Database, request_id: str) -> dict:
    with db.read() as conn:
        request = conn.execute("SELECT * FROM requests WHERE id = ?", (request_id,)).fetchone()
        if request is None:
            raise NotFound(f"请求 {request_id} 不存在")
        chain = verify_chain(conn, request_id)
        verifications = [
            dict(r)
            for r in conn.execute(
                "SELECT system_id, round, action, before, residual, passed FROM verifications"
                " WHERE request_id = ? ORDER BY round, system_id",
                (request_id,),
            )
        ]
        systems = {
            row["id"]: row["name"]
            for row in conn.execute("SELECT id, name FROM systems")
        }
        tasks = [
            dict(r)
            for r in conn.execute(
                "SELECT id, system_id, action, state, attempts, affected, reopen_count"
                " FROM tasks WHERE request_id = ? ORDER BY system_id",
                (request_id,),
            )
        ]
        evidence_count = conn.execute(
            "SELECT COUNT(*) c FROM evidence WHERE request_id = ?", (request_id,)
        ).fetchone()["c"]
    covered = sorted({systems.get(t["system_id"], t["system_id"]) for t in tasks if t["state"] == "succeeded"})
    failed = sorted({systems.get(t["system_id"], t["system_id"]) for t in tasks if t["state"] in {"failed", "dead"}})
    return {
        "request_id": request_id,
        "type": request["type"],
        "status": request["status"],
        "subject_digest": request["subject_digest"],
        "issued_at": now(),
        "completed_at": request["completed_at"],
        "systems_covered": covered,
        "systems_failed": failed,
        "tasks": tasks,
        "verifications": verifications,
        "evidence_count": evidence_count,
        "evidence_chain": chain,
        "statement": (
            "本文件即删除证明：由 Vestige 在执行完成并通过残留复检后签发，"
            "证据链（哈希前驱链）在本证明签发时校验通过。"
            if chain["valid"] and request["status"] == "completed"
            else "该请求尚未闭环，本文件仅为过程记录，不构成删除证明。"
        ),
    }
