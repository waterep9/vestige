"""SQLite 持久化层：线程局部连接 + 显式事务。

并发模型：写操作统一 `BEGIN IMMEDIATE`，在单进程内把状态迁移串行化，
从而在没有分布式锁的前提下保证"请求状态机 + 任务租约"的线性一致性。
代价是写吞吐被单写者限制；读取走 WAL 快照，不受写锁阻塞。
"""

from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path

from .config import Settings

SCHEMA = """
CREATE TABLE IF NOT EXISTS systems (
    id              TEXT PRIMARY KEY,
    name            TEXT NOT NULL UNIQUE,
    owner           TEXT NOT NULL,
    kind            TEXT NOT NULL,
    region          TEXT NOT NULL,
    impact          TEXT NOT NULL DEFAULT 'medium',
    approval_needed INTEGER NOT NULL DEFAULT 0,
    fault_mode      TEXT NOT NULL DEFAULT 'none',
    status          TEXT NOT NULL DEFAULT 'active',
    created_at      REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS datasets (
    id             TEXT PRIMARY KEY,
    system_id      TEXT NOT NULL REFERENCES systems(id),
    name           TEXT NOT NULL,
    retention_days INTEGER NOT NULL DEFAULT 365,
    classification TEXT NOT NULL DEFAULT 'internal',
    created_at     REAL NOT NULL,
    UNIQUE (system_id, name)
);
CREATE INDEX IF NOT EXISTS idx_datasets_system ON datasets(system_id);

CREATE TABLE IF NOT EXISTS fields (
    id             TEXT PRIMARY KEY,
    dataset_id     TEXT NOT NULL REFERENCES datasets(id),
    name           TEXT NOT NULL,
    data_type      TEXT NOT NULL DEFAULT 'string',
    pii_category   TEXT NOT NULL DEFAULT '',
    classification INTEGER NOT NULL DEFAULT 1,
    is_locator     INTEGER NOT NULL DEFAULT 0,
    erasable       INTEGER NOT NULL DEFAULT 1,
    confirmed      INTEGER NOT NULL DEFAULT 0,
    created_at     REAL NOT NULL,
    UNIQUE (dataset_id, name)
);
CREATE INDEX IF NOT EXISTS idx_fields_dataset ON fields(dataset_id);

CREATE TABLE IF NOT EXISTS lineage (
    id          TEXT PRIMARY KEY,
    from_field  TEXT NOT NULL REFERENCES fields(id),
    to_field    TEXT NOT NULL REFERENCES fields(id),
    transform   TEXT NOT NULL DEFAULT 'copy',
    erasable    INTEGER NOT NULL DEFAULT 1,
    note        TEXT NOT NULL DEFAULT '',
    created_at  REAL NOT NULL,
    UNIQUE (from_field, to_field)
);
CREATE INDEX IF NOT EXISTS idx_lineage_from ON lineage(from_field);

CREATE TABLE IF NOT EXISTS discoveries (
    id          TEXT PRIMARY KEY,
    field_id    TEXT NOT NULL REFERENCES fields(id),
    detector    TEXT NOT NULL,
    confidence  REAL NOT NULL,
    matches     INTEGER NOT NULL,
    sampled     INTEGER NOT NULL,
    sample_hash TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'pending',
    decided_by  TEXT NOT NULL DEFAULT '',
    created_at  REAL NOT NULL,
    decided_at  REAL,
    UNIQUE (field_id, detector)
);

CREATE TABLE IF NOT EXISTS subject_records (
    id           TEXT PRIMARY KEY,
    system_id    TEXT NOT NULL REFERENCES systems(id),
    dataset_id   TEXT NOT NULL REFERENCES datasets(id),
    subject_key  TEXT NOT NULL,
    payload      TEXT NOT NULL DEFAULT '{}',
    restricted   INTEGER NOT NULL DEFAULT 0,
    created_at   REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_records_subject ON subject_records(subject_key, system_id);

CREATE TABLE IF NOT EXISTS consents (
    id           TEXT PRIMARY KEY,
    subject_key  TEXT NOT NULL,
    purpose      TEXT NOT NULL,
    status       TEXT NOT NULL DEFAULT 'granted',
    granted_at   REAL NOT NULL,
    withdrawn_at REAL,
    UNIQUE (subject_key, purpose)
);
CREATE INDEX IF NOT EXISTS idx_consents_subject ON consents(subject_key);

CREATE TABLE IF NOT EXISTS requests (
    id               TEXT PRIMARY KEY,
    type             TEXT NOT NULL,
    subject_key      TEXT NOT NULL,
    subject_digest   TEXT NOT NULL,
    region           TEXT NOT NULL,
    legal_basis      TEXT NOT NULL DEFAULT 'consent_withdrawn',
    justification    TEXT NOT NULL DEFAULT '',
    status           TEXT NOT NULL,
    sla_due_at       REAL NOT NULL,
    plan_version     INTEGER NOT NULL DEFAULT 0,
    approved_by      TEXT NOT NULL DEFAULT '',
    rejection_reason TEXT NOT NULL DEFAULT '',
    created_by       TEXT NOT NULL DEFAULT '',
    payload          TEXT NOT NULL DEFAULT '{}',
    created_at       REAL NOT NULL,
    updated_at       REAL NOT NULL,
    completed_at     REAL,
    idempotency_key  TEXT UNIQUE
);
CREATE INDEX IF NOT EXISTS idx_requests_status ON requests(status);
CREATE INDEX IF NOT EXISTS idx_requests_subject ON requests(subject_digest);

CREATE TABLE IF NOT EXISTS request_fields (
    request_id TEXT NOT NULL REFERENCES requests(id),
    field_id   TEXT NOT NULL REFERENCES fields(id),
    role       TEXT NOT NULL,
    PRIMARY KEY (request_id, field_id)
);

CREATE TABLE IF NOT EXISTS tasks (
    id              TEXT PRIMARY KEY,
    request_id      TEXT NOT NULL REFERENCES requests(id),
    system_id       TEXT NOT NULL REFERENCES systems(id),
    action          TEXT NOT NULL,
    state           TEXT NOT NULL,
    attempts        INTEGER NOT NULL DEFAULT 0,
    max_attempts    INTEGER NOT NULL DEFAULT 3,
    lease_owner     TEXT NOT NULL DEFAULT '',
    lease_until     REAL,
    next_at         REAL NOT NULL DEFAULT 0,
    last_error      TEXT NOT NULL DEFAULT '',
    approval_needed INTEGER NOT NULL DEFAULT 0,
    approved_by     TEXT NOT NULL DEFAULT '',
    reopen_count    INTEGER NOT NULL DEFAULT 0,
    affected        INTEGER NOT NULL DEFAULT 0,
    idempotency_key TEXT NOT NULL UNIQUE,
    created_at      REAL NOT NULL,
    updated_at      REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tasks_state ON tasks(state, next_at);
CREATE INDEX IF NOT EXISTS idx_tasks_request ON tasks(request_id);

CREATE TABLE IF NOT EXISTS task_fields (
    task_id  TEXT NOT NULL REFERENCES tasks(id),
    field_id TEXT NOT NULL REFERENCES fields(id),
    PRIMARY KEY (task_id, field_id)
);

CREATE TABLE IF NOT EXISTS evidence (
    id           TEXT PRIMARY KEY,
    request_id   TEXT NOT NULL REFERENCES requests(id),
    task_id      TEXT NOT NULL DEFAULT '',
    kind         TEXT NOT NULL,
    seq          INTEGER NOT NULL,
    payload      TEXT NOT NULL,
    payload_hash TEXT NOT NULL,
    prev_hash    TEXT NOT NULL,
    hash         TEXT NOT NULL,
    created_at   REAL NOT NULL,
    UNIQUE (request_id, seq)
);

CREATE TABLE IF NOT EXISTS verifications (
    id          TEXT PRIMARY KEY,
    request_id  TEXT NOT NULL REFERENCES requests(id),
    system_id   TEXT NOT NULL,
    round       INTEGER NOT NULL,
    action      TEXT NOT NULL,
    before      INTEGER NOT NULL DEFAULT 0,
    residual    INTEGER NOT NULL DEFAULT 0,
    passed      INTEGER NOT NULL DEFAULT 0,
    created_at  REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_verifications_request ON verifications(request_id);

CREATE TABLE IF NOT EXISTS api_tokens (
    token_id    TEXT PRIMARY KEY,
    label       TEXT NOT NULL,
    digest      TEXT NOT NULL,
    scopes      TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'active',
    created_at  REAL NOT NULL,
    last_used_at REAL,
    revoked_at  REAL
);

CREATE TABLE IF NOT EXISTS audit (
    seq        INTEGER PRIMARY KEY AUTOINCREMENT,
    actor      TEXT NOT NULL,
    action     TEXT NOT NULL,
    target     TEXT NOT NULL DEFAULT '',
    detail     TEXT NOT NULL DEFAULT '',
    prev_hash  TEXT NOT NULL,
    hash       TEXT NOT NULL,
    created_at REAL NOT NULL
);
"""


class Database:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.path = Path(settings.db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        # 进程级写锁：串行化本进程的写事务，避免 SQLite busy handler 的指数退避
        # 把等待放大到秒级（实测 p99 从 ~1s 降到 ~50ms）。多进程部署时仍需数据库层锁。
        self._write_lock = threading.RLock()
        # 进程级写锁：串行化本进程的写事务，避免 SQLite busy handler 的指数退避
        # 把等待放大到秒级（实测 p99 从 ~1s 降到 ~50ms）。多进程部署时仍需数据库层锁。
        self._write_lock = threading.RLock()

    # -- 连接管理 ---------------------------------------------------------
    def connect(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(str(self.path), timeout=30.0, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA busy_timeout = 30000")
            self._local.conn = conn
        return conn

    def close(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            self._local.conn = None

    @contextmanager
    def read(self):
        conn = self.connect()
        try:
            yield conn
        finally:
            pass

    @contextmanager
    def write(self):
        """写事务：BEGIN IMMEDIATE 立刻抢写锁，避免读升级写造成的死锁重试。"""
        conn = self.connect()
        with self._write_lock:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except BaseException:
                conn.rollback()
                raise
            else:
                conn.commit()

    # -- 初始化 -----------------------------------------------------------
    def init_schema(self) -> None:
        conn = self.connect()
        # journal_mode 只在此处设置一次：每次连接都设会触发元数据写，拖慢读接口。
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.executescript(SCHEMA)
        conn.commit()

    def reset(self) -> None:
        """仅测试使用：清空所有业务表。"""
        tables = [
            "task_fields", "tasks", "request_fields", "requests", "verifications",
            "evidence", "discoveries", "lineage", "fields", "datasets", "systems",
            "subject_records", "consents", "api_tokens", "audit",
        ]
        with self.write() as conn:
            for table in tables:
                conn.execute(f"DELETE FROM {table}")
            conn.execute("DELETE FROM sqlite_sequence WHERE name = 'audit'")
