"""PII 发现闭环：扫描 → 候选 → 裁定 → 写回字段 → 不再重复候选。"""

from __future__ import annotations

import pytest

from vestige import discovery
from vestige.db import Database
from vestige.errors import Conflict
from vestige.seed import seed


def _dataset(db: Database, name: str) -> str:
    with db.read() as conn:
        return conn.execute("SELECT id FROM datasets WHERE name = ?", (name,)).fetchone()["id"]


def _field(db: Database, dataset: str, field: str) -> dict:
    with db.read() as conn:
        row = conn.execute(
            "SELECT f.* FROM fields f JOIN datasets d ON d.id = f.dataset_id"
            " WHERE d.name = ? AND f.name = ?",
            (dataset, field),
        ).fetchone()
    return dict(row)


def test_scan_finds_unclassified_email_column(seeded: Database):
    dataset_id = _dataset(seeded, "cached_reports")
    result = discovery.run_scan(seeded, "tester", dataset_id=dataset_id)
    hits = [item for item in result["results"] if item["verdict"] == "pending"]
    assert hits and hits[0]["field"] == "customer_email"
    assert hits[0]["category"] == "email"
    assert hits[0]["confidence"] > 0.9


def test_scan_skips_already_classified_fields(seeded: Database):
    dataset_id = _dataset(seeded, "customer_profile")
    result = discovery.run_scan(seeded, "tester", dataset_id=dataset_id)
    verdicts = {item["field"]: item["verdict"] for item in result["results"]}
    assert verdicts["email"] == "already_classified"
    assert verdicts["phone"] == "already_classified"
    assert verdicts["city"] == "no_match"
    pending = [item for item in discovery.pending(seeded) if "customer_profile" in str(item["dataset"])]
    assert pending == []


def test_confirm_writes_back_field_classification(seeded: Database):
    dataset_id = _dataset(seeded, "cached_reports")
    discovery.run_scan(seeded, "tester", dataset_id=dataset_id)
    target = next(item for item in discovery.pending(seeded) if item["field"] == "customer_email")
    result = discovery.decide(seeded, target["id"], "confirm", "dpo")
    assert result["status"] == "confirmed"
    field = _field(seeded, "cached_reports", "customer_email")
    assert field["confirmed"] == 1
    assert field["pii_category"] == "email"
    assert field["is_locator"] == 0, "派生字段不应被当作主体标识"
    assert field["classification"] >= 2


def test_rescan_after_confirm_does_not_rediscover(seeded: Database):
    dataset_id = _dataset(seeded, "cached_reports")
    discovery.run_scan(seeded, "tester", dataset_id=dataset_id)
    target = next(item for item in discovery.pending(seeded) if item["field"] == "customer_email")
    discovery.decide(seeded, target["id"], "confirm", "tester")
    again = discovery.run_scan(seeded, "tester", dataset_id=dataset_id)
    verdicts = {item["field"]: item["verdict"] for item in again["results"]}
    assert verdicts["customer_email"] == "already_classified"
    assert discovery.pending(seeded) == []


def test_reject_keeps_field_unconfirmed(seeded: Database):
    dataset_id = _dataset(seeded, "cached_reports")
    discovery.run_scan(seeded, "tester", dataset_id=dataset_id)
    target = next(item for item in discovery.pending(seeded) if item["field"] == "customer_email")
    discovery.decide(seeded, target["id"], "reject", "tester")
    field = _field(seeded, "cached_reports", "customer_email")
    assert field["confirmed"] == 0 and field["pii_category"] == ""
    # 被驳回的结论不会在下一次扫描里被重新提出
    again = discovery.run_scan(seeded, "tester", dataset_id=dataset_id)
    verdicts = {item["field"]: item["verdict"] for item in again["results"]}
    assert verdicts.get("customer_email") == "rejected"


def test_double_decide_is_rejected(seeded: Database):
    dataset_id = _dataset(seeded, "cached_reports")
    discovery.run_scan(seeded, "tester", dataset_id=dataset_id)
    target = next(item for item in discovery.pending(seeded) if item["field"] == "customer_email")
    discovery.decide(seeded, target["id"], "confirm", "tester")
    with pytest.raises(Conflict):
        discovery.decide(seeded, target["id"], "confirm", "tester")


def test_scan_is_idempotent_on_pending(seeded: Database):
    dataset_id = _dataset(seeded, "cached_reports")
    discovery.run_scan(seeded, "tester", dataset_id=dataset_id)
    first = len(discovery.pending(seeded))
    discovery.run_scan(seeded, "tester", dataset_id=dataset_id)
    assert len(discovery.pending(seeded)) == first


def test_seed_then_scan_whole_catalog(seeded: Database):
    result = discovery.run_scan(seeded, "tester")
    assert result["scanned"] >= 20
    verdicts = {item["verdict"] for item in result["results"]}
    assert "already_classified" in verdicts and "no_match" in verdicts


def test_scan_unknown_field_returns_empty(seeded: Database):
    result = discovery.run_scan(seeded, "tester", field_ids=["fld_missing"])
    assert result["scanned"] == 0


def test_seed_helper_is_idempotent(seeded: Database):
    second = seed(seeded, "tester")
    assert second["seeded"] is False
