"""证据链与审计链：完整性校验、篡改检测、删除证明内容。"""

from __future__ import annotations

import json

from conftest import make_request
from vestige.audit import verify_audit_chain
from vestige.db import Database
from vestige.evidence import certificate, list_evidence, verify_chain
from vestige.executor import Executor
from vestige.requests import approve, build_plan, dispatch, triage, verify


def completed(db: Database) -> str:
    request = make_request(db)
    triage(db, request["id"], "tester")
    build_plan(db, request["id"], "tester")
    dispatch(db, request["id"], "tester")
    worker = Executor(db, "w1")
    worker.drain()
    approve(db, request["id"], "approver")
    worker.drain()
    verify(db, request["id"], "tester")
    return request["id"]


def test_evidence_chain_is_valid_after_completion(seeded):
    request_id = completed(seeded)
    with seeded.read() as conn:
        result = verify_chain(conn, request_id)
    assert result["valid"] is True
    assert result["checked"] == result["total"] >= 5


def test_evidence_kinds_cover_the_lifecycle(seeded):
    request_id = completed(seeded)
    kinds = [item["kind"] for item in list_evidence(seeded, request_id)]
    for expected in ("intake", "triage", "plan", "verification", "certificate_issued"):
        assert expected in kinds
    assert kinds.count("receipt") >= 3


def test_tampered_payload_breaks_chain(seeded):
    request_id = completed(seeded)
    with seeded.write() as conn:
        row = conn.execute(
            "SELECT id, payload FROM evidence WHERE request_id = ? AND kind = 'receipt' LIMIT 1",
            (request_id,),
        ).fetchone()
        payload = json.loads(row["payload"])
        payload["affected"] = 999
        conn.execute(
            "UPDATE evidence SET payload = ? WHERE id = ?",
            (json.dumps(payload, ensure_ascii=False, sort_keys=True), row["id"]),
        )
    with seeded.read() as conn:
        result = verify_chain(conn, request_id)
    assert result["valid"] is False
    assert result["broken_seq"] is not None


def test_tampered_hash_breaks_chain(seeded):
    request_id = completed(seeded)
    with seeded.write() as conn:
        row = conn.execute(
            "SELECT id FROM evidence WHERE request_id = ? ORDER BY seq LIMIT 1", (request_id,)
        ).fetchone()
        conn.execute("UPDATE evidence SET hash = ? WHERE id = ?", ("f" * 64, row["id"]))
    with seeded.read() as conn:
        assert verify_chain(conn, request_id)["valid"] is False


def test_deleted_middle_evidence_breaks_chain(seeded):
    request_id = completed(seeded)
    with seeded.write() as conn:
        row = conn.execute(
            "SELECT id FROM evidence WHERE request_id = ? AND seq = 3", (request_id,)
        ).fetchone()
        conn.execute("DELETE FROM evidence WHERE id = ?", (row["id"],))
    with seeded.read() as conn:
        assert verify_chain(conn, request_id)["valid"] is False


def test_certificate_lists_covered_systems(seeded):
    request_id = completed(seeded)
    cert = certificate(seeded, request_id)
    assert cert["status"] == "completed"
    assert len(cert["systems_covered"]) == 5
    assert cert["systems_failed"] == []
    assert cert["evidence_chain"]["valid"] is True
    assert "删除证明" in cert["statement"]
    assert cert["subject_digest"] and "alice" not in cert["subject_digest"]


def test_certificate_for_running_request_is_not_a_proof(seeded):
    request = make_request(seeded)
    cert = certificate(seeded, request["id"])
    assert "不构成删除证明" in cert["statement"]
    assert cert["systems_covered"] == []


def test_audit_chain_is_valid_and_detects_tampering(seeded):
    completed(seeded)
    with seeded.read() as conn:
        assert verify_audit_chain(conn)["valid"] is True
    with seeded.write() as conn:
        conn.execute("UPDATE audit SET detail = 'forged' WHERE seq = 2")
    with seeded.read() as conn:
        result = verify_audit_chain(conn)
    assert result["valid"] is False and result["broken_seq"] == 2


def test_evidence_seq_is_per_request(seeded):
    first = completed(seeded)
    second = completed(seeded)
    with seeded.read() as conn:
        seqs_a = [r["seq"] for r in conn.execute(
            "SELECT seq FROM evidence WHERE request_id = ? ORDER BY seq", (first,)
        )]
        seqs_b = [r["seq"] for r in conn.execute(
            "SELECT seq FROM evidence WHERE request_id = ? ORDER BY seq", (second,)
        )]
    assert seqs_a[0] == seqs_b[0] == 1
