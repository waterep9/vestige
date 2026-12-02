"""血缘闭包：角色判定、聚合豁免、未确认截断、环检测。"""

from __future__ import annotations

from vestige.catalog import create_field, create_lineage, create_system, create_dataset
from vestige.graph import closure, cycles


def _field(db, dataset_id, name, *, pii="", confirmed=False, locator=False):
    return create_field(
        db,
        {
            "dataset_id": dataset_id,
            "name": name,
            "pii_category": pii,
            "confirmed": confirmed,
            "is_locator": locator,
        },
        "tester",
    )["id"]


def test_closure_reaches_all_erasable_copies(seeded):
    with seeded.read() as conn:
        seed_ids = [
            row["id"]
            for row in conn.execute(
                "SELECT id FROM fields WHERE name = 'email' AND confirmed = 1 AND is_locator = 1"
            )
        ]
        result = closure(conn, seed_ids[:1])
    roles = {node.role for node in result.nodes.values()}
    assert "locator" in roles and "derived" in roles
    assert result.depth >= 2
    assert result.by_role("derived"), "多跳下游应当被纳入"


def test_aggregate_edge_is_exempt_and_stops_traversal(seeded):
    with seeded.read() as conn:
        email_id = conn.execute(
            "SELECT id FROM fields WHERE name = 'email' AND dataset_id ="
            " (SELECT id FROM datasets WHERE name = 'customer_profile')"
        ).fetchone()["id"]
        result = closure(conn, [email_id])
    exempt = result.by_role("exempt")
    assert len(exempt) == 1, "日 GMV 聚合字段应作为豁免且只有一个"
    node = result.nodes[exempt[0]]
    assert "匿名化" in node.reason
    assert all(n.role != "derived" for n in result.nodes.values() if n.depth > node.depth)


def test_unconfirmed_downstream_is_truncated(seeded):
    with seeded.read() as conn:
        email_id = conn.execute(
            "SELECT id FROM fields WHERE name = 'email' AND dataset_id ="
            " (SELECT id FROM datasets WHERE name = 'customer_profile')"
        ).fetchone()["id"]
        result = closure(conn, [email_id])
    unconfirmed = result.by_role("unconfirmed")
    assert unconfirmed, "BI 报表缓存里的未确认字段必须被标记"
    assert result.nodes[unconfirmed[0]].role == "unconfirmed"
    assert unconfirmed[0] in result.truncated


def test_cycle_is_detected_not_infinite(seeded):
    with seeded.read() as conn:
        ds = conn.execute("SELECT id FROM datasets WHERE name = 'customer_profile'").fetchone()["id"]
    a = _field(seeded, ds, "loop_a", pii="email", confirmed=True)
    b = _field(seeded, ds, "loop_b", pii="email", confirmed=True)
    create_lineage(seeded, {"from_field": a, "to_field": b, "transform": "copy"}, "tester")
    create_lineage(seeded, {"from_field": b, "to_field": a, "transform": "copy"}, "tester")
    with seeded.read() as conn:
        result = closure(conn, [a])
        found = cycles(conn)
    assert result.cycles, "闭包应记录环"
    assert any(len(cycle) >= 3 for cycle in found), "全图检测应返回环路径"


def test_seed_graph_has_no_cycle(seeded):
    with seeded.read() as conn:
        assert cycles(conn) == []


def test_impact_preview_matches_closure(seeded):
    from vestige.catalog import impact_preview

    preview = impact_preview(seeded)
    assert preview["seed_count"] >= 3
    assert "客户关系系统" in preview["systems"]
    assert preview["exempt"] and preview["unconfirmed"]
    # 豁免与未确认的字段不应出现在"需要处理"的系统集合里造成误判
    assert all(item["role"] in {"locator", "derived", "exempt", "unconfirmed"} for item in preview["nodes"])


def test_missing_field_in_closure_is_ignored(seeded):
    with seeded.read() as conn:
        result = closure(conn, ["fld_not_exist"])
    assert result.nodes == {}


def test_new_downstream_field_enters_closure_after_confirmation(seeded):
    """演示治理闭环：未确认字段被确认后，闭包才会把它纳入删除范围。"""
    with seeded.read() as conn:
        bi_field = conn.execute(
            "SELECT f.id, f.dataset_id FROM fields f JOIN datasets d ON d.id = f.dataset_id"
            " WHERE d.name = 'cached_reports' AND f.name = 'customer_email'"
        ).fetchone()
        email_id = conn.execute(
            "SELECT id FROM fields WHERE name = 'email' AND dataset_id ="
            " (SELECT id FROM datasets WHERE name = 'customer_profile')"
        ).fetchone()["id"]
        before = closure(conn, [email_id])
    assert bi_field["id"] in before.by_role("unconfirmed")

    from vestige import discovery

    discovery.run_scan(seeded, "tester", dataset_id=bi_field["dataset_id"])
    pending = discovery.pending(seeded)
    target = next(item for item in pending if item["field_id"] == bi_field["id"])
    discovery.decide(seeded, target["id"], "confirm", "tester")

    with seeded.read() as conn:
        after = closure(conn, [email_id])
    assert bi_field["id"] in after.by_role("derived")


def test_isolated_dataset_field_does_not_break_health(seeded):
    system = create_system(seeded, {"name": "孤立系统", "owner": "x", "region": "cn"}, "tester")
    dataset = create_dataset(seeded, {"system_id": system["id"], "name": "lonely"}, "tester")
    _field(seeded, dataset["id"], "note")
    from vestige.catalog import graph_health

    health = graph_health(seeded)
    assert health["isolated_fields"] >= 1
    assert health["cycles"] == []
