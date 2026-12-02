"""演示数据：一套 6 个系统的真实形态数据地图。

数据刻意包含三类"必须处理得当"的情形：
1. 高影响系统（CRM / 特征库）需要审批才能动；
2. 数仓里有聚合字段（日 GMV），属于匿名化豁免，不能被当成个人数据删除；
3. BI 报表缓存里有一个未确认分类的 `customer_email` 字段，闭包会在此截断——
   这是"漏删风险"，必须在计划里显式暴露，而不是静默跳过。
"""

from __future__ import annotations

import json

from .audit import append_audit
from .catalog import create_dataset, create_field, create_lineage, create_system
from .db import Database
from .util import now

SYSTEMS = [
    ("客户关系系统", "市场部", "oltp", "cn", "high", "none"),
    ("分析数仓", "数据平台", "warehouse", "cn", "medium", "none"),
    ("站内搜索索引", "搜索组", "search", "cn", "medium", "flaky"),
    ("推荐特征库", "算法组", "feature_store", "cn", "high", "none"),
    ("导出文件中转", "数据平台", "object_store", "eu", "medium", "none"),
    ("BI 报表缓存", "经营分析", "cache", "cn", "low", "none"),
]

DATASETS = [
    ("客户关系系统", "customer_profile", {"retention_days": 1095, "classification": "restricted"}),
    ("客户关系系统", "marketing_consent", {"retention_days": 1095, "classification": "confidential"}),
    ("分析数仓", "dim_customer", {"retention_days": 1825, "classification": "confidential"}),
    ("分析数仓", "fact_orders", {"retention_days": 1825, "classification": "confidential"}),
    ("分析数仓", "agg_daily_gmv", {"retention_days": 3650, "classification": "internal"}),
    ("站内搜索索引", "customer_docs", {"retention_days": 180, "classification": "confidential"}),
    ("推荐特征库", "user_features", {"retention_days": 730, "classification": "restricted"}),
    ("导出文件中转", "export_bundles", {"retention_days": 90, "classification": "restricted"}),
    ("BI 报表缓存", "cached_reports", {"retention_days": 30, "classification": "internal"}),
]

# (数据集, 字段名, 类型, pii 类别, 是否已确认, 是否直接标识, 可删除)
FIELDS = [
    ("customer_profile", "email", "string", "email", 1, 1, 1),
    ("customer_profile", "phone", "string", "phone_cn", 1, 1, 1),
    ("customer_profile", "full_name", "string", "person_name", 1, 1, 1),
    ("customer_profile", "city", "string", "", 0, 0, 1),
    ("marketing_consent", "email", "string", "email", 1, 1, 1),
    ("marketing_consent", "purpose", "string", "", 0, 0, 1),
    ("dim_customer", "email_hash", "string", "email", 1, 0, 1),
    ("dim_customer", "phone", "string", "phone_cn", 1, 0, 1),
    ("dim_customer", "city", "string", "", 0, 0, 1),
    ("fact_orders", "order_id", "string", "", 0, 0, 1),
    ("fact_orders", "email", "string", "email", 1, 0, 1),
    ("fact_orders", "amount", "number", "", 0, 0, 1),
    ("agg_daily_gmv", "stat_date", "date", "", 0, 0, 1),
    ("agg_daily_gmv", "gmv", "number", "", 0, 0, 1),
    ("agg_daily_gmv", "orders", "number", "", 0, 0, 1),
    ("customer_docs", "email", "string", "email", 1, 1, 1),
    ("customer_docs", "display_name", "string", "person_name", 1, 0, 1),
    ("customer_docs", "bio", "string", "", 0, 0, 1),
    ("user_features", "email", "string", "email", 1, 0, 1),
    ("user_features", "recency_days", "number", "", 0, 0, 1),
    ("user_features", "lifetime_value", "number", "", 0, 0, 1),
    ("export_bundles", "email", "string", "email", 1, 0, 1),
    ("export_bundles", "object_key", "string", "", 0, 0, 1),
    ("cached_reports", "customer_email", "string", "", 0, 0, 1),
    ("cached_reports", "report_html", "string", "", 0, 0, 1),
]

# (源, 目标, 变换, 说明)
EDGES = [
    ("customer_profile.email", "dim_customer.email_hash", "derive", "邮箱哈希后进入维度表"),
    ("customer_profile.phone", "dim_customer.phone", "copy", "手机号直拷"),
    ("customer_profile.email", "fact_orders.email", "copy", "下单快照"),
    ("customer_profile.email", "customer_docs.email", "copy", "搜索文档同步"),
    ("customer_profile.full_name", "customer_docs.display_name", "copy", "展示名同步"),
    ("customer_profile.email", "user_features.email", "copy", "特征主键"),
    ("customer_profile.email", "export_bundles.email", "copy", "导出包清单"),
    ("fact_orders.email", "agg_daily_gmv.gmv", "aggregate", "按天聚合成交额，不可再定位"),
    ("dim_customer.email_hash", "cached_reports.customer_email", "copy", "报表缓存（未确认分类）"),
]

SUBJECT = "alice@example.com"
OTHER_SUBJECT = "bob@example.com"
THIRD_SUBJECT = "carol@example.com"
THIRD_SUBJECT = "carol@example.com"

RECORDS = [
    ("客户关系系统", "customer_profile", SUBJECT, {"email": SUBJECT, "phone": "13800001111", "full_name": "张三", "city": "上海"}),
    ("客户关系系统", "customer_profile", OTHER_SUBJECT, {"email": OTHER_SUBJECT, "phone": "13900002222", "full_name": "李四", "city": "北京"}),
    ("客户关系系统", "marketing_consent", SUBJECT, {"email": SUBJECT, "purpose": "marketing"}),
    ("分析数仓", "dim_customer", SUBJECT, {"email_hash": "9f2c", "phone": "13800001111", "city": "上海"}),
    ("分析数仓", "dim_customer", OTHER_SUBJECT, {"email_hash": "1a7b", "phone": "13900002222", "city": "北京"}),
    ("分析数仓", "fact_orders", SUBJECT, {"order_id": "o_1001", "email": SUBJECT, "amount": 259.0}),
    ("分析数仓", "fact_orders", SUBJECT, {"order_id": "o_1002", "email": SUBJECT, "amount": 88.0}),
    ("分析数仓", "agg_daily_gmv", SUBJECT, {"stat_date": "2026-11-30", "gmv": 347.0, "orders": 2}),
    ("站内搜索索引", "customer_docs", SUBJECT, {"email": SUBJECT, "display_name": "张三", "bio": "咖啡爱好者"}),
    ("推荐特征库", "user_features", SUBJECT, {"email": SUBJECT, "recency_days": 3, "lifetime_value": 347.0}),
    ("导出文件中转", "export_bundles", SUBJECT, {"email": SUBJECT, "object_key": "exp/2026/11/alice.zip"}),
    ("BI 报表缓存", "cached_reports", SUBJECT, {"customer_email": SUBJECT, "report_html": "<table>..."}),
    ("BI 报表缓存", "cached_reports", OTHER_SUBJECT, {"customer_email": OTHER_SUBJECT, "report_html": "<table>..."}),
    ("客户关系系统", "customer_profile", THIRD_SUBJECT, {"email": THIRD_SUBJECT, "phone": "13700003333", "full_name": "王五", "city": "广州"}),
    ("客户关系系统", "marketing_consent", THIRD_SUBJECT, {"email": THIRD_SUBJECT, "purpose": "marketing"}),
    ("分析数仓", "dim_customer", THIRD_SUBJECT, {"email_hash": "77fa", "phone": "13700003333", "city": "广州"}),
    ("分析数仓", "fact_orders", THIRD_SUBJECT, {"order_id": "o_2001", "email": THIRD_SUBJECT, "amount": 120.0}),
    ("站内搜索索引", "customer_docs", THIRD_SUBJECT, {"email": THIRD_SUBJECT, "display_name": "王五", "bio": "徒步"}),
    ("推荐特征库", "user_features", THIRD_SUBJECT, {"email": THIRD_SUBJECT, "recency_days": 11, "lifetime_value": 120.0}),
    ("导出文件中转", "export_bundles", THIRD_SUBJECT, {"email": THIRD_SUBJECT, "object_key": "exp/2026/11/carol.zip"}),
    ("BI 报表缓存", "cached_reports", THIRD_SUBJECT, {"customer_email": THIRD_SUBJECT, "report_html": "<table>..."}),
]


def seed(db: Database, actor: str = "system") -> dict:
    with db.read() as conn:
        existing = conn.execute("SELECT COUNT(*) c FROM systems").fetchone()["c"]
    if existing:
        with db.read() as conn:
            counts = {
                "systems": conn.execute("SELECT COUNT(*) c FROM systems").fetchone()["c"],
                "fields": conn.execute("SELECT COUNT(*) c FROM fields").fetchone()["c"],
            }
        return {"seeded": False, "reason": "已有数据，跳过", **counts}

    system_ids: dict[str, str] = {}
    for name, owner, kind, region, impact, fault in SYSTEMS:
        system = create_system(
            db,
            {
                "name": name,
                "owner": owner,
                "kind": kind,
                "region": region,
                "impact": impact,
                "approval_needed": impact == "high",
                "fault_mode": fault,
            },
            actor,
        )
        system_ids[name] = system["id"]

    dataset_ids: dict[str, str] = {}
    for system_name, ds_name, extra in DATASETS:
        ds = create_dataset(db, {"system_id": system_ids[system_name], "name": ds_name, **extra}, actor)
        dataset_ids[ds_name] = ds["id"]

    field_ids: dict[str, str] = {}
    for ds_name, field_name, dtype, category, confirmed, locator, erasable in FIELDS:
        field = create_field(
            db,
            {
                "dataset_id": dataset_ids[ds_name],
                "name": field_name,
                "data_type": dtype,
                "pii_category": category,
                "confirmed": bool(confirmed),
                "is_locator": bool(locator),
                "erasable": bool(erasable),
                "classification": 3 if category else 1,
            },
            actor,
        )
        field_ids[f"{ds_name}.{field_name}"] = field["id"]

    for src, dst, transform, note in EDGES:
        create_lineage(
            db,
            {"from_field": field_ids[src], "to_field": field_ids[dst], "transform": transform, "note": note},
            actor,
        )

    with db.write() as conn:
        for idx, (system_name, ds_name, subject, payload) in enumerate(RECORDS):
            conn.execute(
                "INSERT INTO subject_records (id, system_id, dataset_id, subject_key, payload,"
                " restricted, created_at) VALUES (?, ?, ?, ?, ?, 0, ?)",
                (
                    f"rec_{idx:04d}",
                    system_ids[system_name],
                    dataset_ids[ds_name],
                    subject,
                    json.dumps(payload, ensure_ascii=False, sort_keys=True),
                    now(),
                ),
            )
        conn.execute(
            "INSERT INTO consents (id, subject_key, purpose, status, granted_at)"
            " VALUES ('cns_seed01', ?, 'marketing', 'granted', ?)",
            (SUBJECT, now()),
        )
        append_audit(conn, actor, "admin.seed", "demo", f"systems={len(SYSTEMS)} records={len(RECORDS)}")

    return {
        "seeded": True,
        "systems": len(SYSTEMS),
        "datasets": len(DATASETS),
        "fields": len(FIELDS),
        "edges": len(EDGES),
        "records": len(RECORDS),
        "subject": SUBJECT,
    }
