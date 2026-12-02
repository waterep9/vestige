"""审计哈希链：每条记录把前一条的 hash 纳入自己的 hash。

这不是区块链，只是一条防篡改的单链：任何一条被改写，后续全部校验失败。
`verify_chain` 与 `evidence.verify` 一起构成"删除可证明"的两条证据线。
"""

from __future__ import annotations

import sqlite3

from .util import digest_payload, now

GENESIS = "0" * 64


def append_audit(conn: sqlite3.Connection, actor: str, action: str, target: str = "", detail: str = "") -> str:
    row = conn.execute("SELECT hash FROM audit ORDER BY seq DESC LIMIT 1").fetchone()
    prev = row["hash"] if row else GENESIS
    ts = now()
    material = {
        "actor": actor,
        "action": action,
        "target": target,
        "detail": detail,
        "prev": prev,
        "ts": round(ts, 6),
    }
    digest = digest_payload(material)
    conn.execute(
        "INSERT INTO audit (actor, action, target, detail, prev_hash, hash, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (actor, action, target, detail, prev, digest, ts),
    )
    return digest


def verify_audit_chain(conn: sqlite3.Connection, limit: int = 0) -> dict:
    rows = conn.execute("SELECT * FROM audit ORDER BY seq ASC").fetchall()
    prev = GENESIS
    broken = None
    checked = 0
    for row in rows:
        material = {
            "actor": row["actor"],
            "action": row["action"],
            "target": row["target"],
            "detail": row["detail"],
            "prev": prev,
            "ts": round(row["created_at"], 6),
        }
        if digest_payload(material) != row["hash"] or row["prev_hash"] != prev:
            broken = row["seq"]
            break
        prev = row["hash"]
        checked += 1
    return {"valid": broken is None, "checked": checked, "total": len(rows), "broken_seq": broken}
