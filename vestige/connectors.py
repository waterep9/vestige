"""被治理系统的连接器（内置模拟数据仓库）。

真实落地时每个连接器对应一个下游系统（数仓 / 业务库 / 对象存储 / 缓存），
通过各自的 API 执行"删除 / 导出 / 限制处理 / 更正"。

关键点：连接器方法都接收 **数据集范围**（`datasets`）。计划阶段算出的字段闭包
会落成"这个系统里哪几个数据集需要动"，执行时只在这些数据集里操作。
否则一旦系统里同时有个人明细表和聚合表，按系统整表删除就会把匿名化的聚合数据也删掉——
这正是字段级血缘要解决的问题，不能只在图上算出来、执行时又退回系统级。
"""

from __future__ import annotations

import json
import sqlite3

from .db import Database
from .util import digest_payload, now


class ConnectorError(Exception):
    """连接器层错误：可重试（上游超时 / 限流 / 临时不可用）。"""


def datasets_for_task(conn: sqlite3.Connection, task_id: str) -> list[str]:
    rows = conn.execute(
        "SELECT DISTINCT f.dataset_id FROM task_fields tf JOIN fields f ON f.id = tf.field_id"
        " WHERE tf.task_id = ?",
        (task_id,),
    ).fetchall()
    return [row["dataset_id"] for row in rows]


def _scope(datasets: list[str] | None) -> tuple[str, list]:
    if not datasets:
        return "", []
    placeholders = ",".join("?" * len(datasets))
    return f" AND dataset_id IN ({placeholders})", list(datasets)


class SimulatedConnector:
    def __init__(self, db: Database, system: dict, attempts: int = 0):
        self.db = db
        self.system = system
        self.system_id = system["id"]
        self.fault_mode = system.get("fault_mode", "none")
        self.attempts = attempts

    # -- 故障注入 ---------------------------------------------------------
    def _maybe_fail(self) -> None:
        if self.fault_mode == "fail":
            raise ConnectorError(f"{self.system['name']} 连接超时（注入故障）")
        if self.fault_mode == "flaky" and self.attempts < 1:
            raise ConnectorError(f"{self.system['name']} 首次调用失败（注入抖动）")

    # -- 查询 -------------------------------------------------------------
    def count(self, subject_key: str, datasets: list[str] | None = None) -> int:
        clause, params = _scope(datasets)
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT COUNT(*) c FROM subject_records WHERE system_id = ? AND subject_key = ?"
                + clause,
                [self.system_id, subject_key, *params],
            ).fetchone()
        return row["c"]

    def residual(self, subject_key: str, action: str, datasets: list[str] | None = None) -> int:
        clause, params = _scope(datasets)
        with self.db.read() as conn:
            if action == "erase":
                row = conn.execute(
                    "SELECT COUNT(*) c FROM subject_records WHERE system_id = ? AND subject_key = ?"
                    + clause,
                    [self.system_id, subject_key, *params],
                ).fetchone()
                return row["c"]
            if action == "restrict":
                row = conn.execute(
                    "SELECT COUNT(*) c FROM subject_records WHERE system_id = ? AND subject_key = ?"
                    " AND restricted = 0" + clause,
                    [self.system_id, subject_key, *params],
                ).fetchone()
                return row["c"]
            if action == "rectify":
                rows = conn.execute(
                    "SELECT payload FROM subject_records WHERE system_id = ? AND subject_key = ?"
                    + clause,
                    [self.system_id, subject_key, *params],
                ).fetchall()
                return sum(1 for r in rows if not json.loads(r["payload"]).get("_rectified"))
            return 0

    # -- 动作 -------------------------------------------------------------
    def export(self, subject_key: str, datasets: list[str] | None = None) -> dict:
        self._maybe_fail()
        clause, params = _scope(datasets)
        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT id, dataset_id, payload, restricted FROM subject_records"
                " WHERE system_id = ? AND subject_key = ?" + clause + " ORDER BY id",
                [self.system_id, subject_key, *params],
            ).fetchall()
        bundle = [dict(r) for r in rows]
        return {
            "records": len(bundle),
            "datasets": sorted({r["dataset_id"] for r in bundle}),
            "digest": digest_payload([r["payload"] for r in bundle]),
        }

    def purge(self, subject_key: str, datasets: list[str] | None = None) -> int:
        self._maybe_fail()
        if self.fault_mode == "stubborn":
            # 声称成功但实际未删除：模拟下游"软删除仍可查"的典型事故
            return 0
        clause, params = _scope(datasets)
        with self.db.write() as conn:
            cur = conn.execute(
                "DELETE FROM subject_records WHERE system_id = ? AND subject_key = ?" + clause,
                [self.system_id, subject_key, *params],
            )
            return cur.rowcount

    def restrict(self, subject_key: str, datasets: list[str] | None = None) -> int:
        self._maybe_fail()
        if self.fault_mode == "stubborn":
            return 0
        clause, params = _scope(datasets)
        with self.db.write() as conn:
            cur = conn.execute(
                "UPDATE subject_records SET restricted = 1 WHERE system_id = ? AND subject_key = ?"
                " AND restricted = 0" + clause,
                [self.system_id, subject_key, *params],
            )
            return cur.rowcount

    def rectify(self, subject_key: str, patch: dict, datasets: list[str] | None = None) -> int:
        self._maybe_fail()
        if self.fault_mode == "stubborn":
            return 0
        clause, params = _scope(datasets)
        marker = {"_rectified": True, "_at": round(now(), 3)}
        with self.db.write() as conn:
            rows = conn.execute(
                "SELECT id, payload FROM subject_records WHERE system_id = ? AND subject_key = ?"
                + clause,
                [self.system_id, subject_key, *params],
            ).fetchall()
            touched = 0
            for row in rows:
                payload = json.loads(row["payload"])
                if payload.get("_rectified"):
                    continue
                payload.update({k: v for k, v in patch.items() if k in payload})
                payload.update(marker)
                conn.execute(
                    "UPDATE subject_records SET payload = ? WHERE id = ?",
                    (json.dumps(payload, ensure_ascii=False, sort_keys=True), row["id"]),
                )
                touched += 1
        return touched


def connector_for(db: Database, system_id: str, attempts: int = 0) -> SimulatedConnector:
    with db.read() as conn:
        row = conn.execute("SELECT * FROM systems WHERE id = ?", (system_id,)).fetchone()
    if row is None:
        raise ConnectorError(f"系统 {system_id} 不存在")
    return SimulatedConnector(db, dict(row), attempts)
