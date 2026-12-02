"""测试夹具：每个用例一个独立库文件。

内存库在 SQLite 下每个连接一个独立数据库（线程/连接一多就"表不存在"），
所以测试统一用 tmp_path 下的文件库，这与生产部署的形态也更接近。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from vestige.config import Settings  # noqa: E402
from vestige.db import Database  # noqa: E402
from vestige.executor import Executor  # noqa: E402
from vestige.main import create_app  # noqa: E402
from vestige.seed import seed  # noqa: E402


def make_settings(tmp_path: Path, **overrides) -> Settings:
    base = dict(
        db_path=tmp_path / "vestige.db",
        token_file=tmp_path / "vestige.token",
        static_dir=ROOT / "vestige" / "static",
        rate_limit_per_min=60000,
        lease_seconds=5.0,
        task_max_attempts=3,
        backoff_base=0.01,
        max_verify_rounds=2,
        max_body_bytes=1 << 20,
        max_batch=200,
    )
    base.update(overrides)
    return Settings(**base)


@pytest.fixture()
def settings(tmp_path) -> Settings:
    return make_settings(tmp_path)


@pytest.fixture()
def db(settings) -> Database:
    database = Database(settings)
    database.init_schema()
    yield database
    database.close()


@pytest.fixture()
def seeded(db) -> Database:
    seed(db, "fixture")
    return db


@pytest.fixture()
def worker(db) -> Executor:
    return Executor(db, worker_id="test-worker")


@pytest.fixture()
def client(settings):
    app = create_app(settings)
    with TestClient(app) as test_client:
        token = settings.token_file.read_text(encoding="utf-8").strip()
        test_client.headers.update({"Authorization": f"Bearer {token}"})
        test_client.token = token  # type: ignore[attr-defined]
        yield test_client


@pytest.fixture()
def limited_client(tmp_path):
    """低限流客户端，用于验证 429。"""
    settings = make_settings(tmp_path, rate_limit_per_min=60)
    app = create_app(settings)
    with TestClient(app) as test_client:
        token = settings.token_file.read_text(encoding="utf-8").strip()
        test_client.headers.update({"Authorization": f"Bearer {token}"})
        yield test_client


def make_request(db: Database, **overrides) -> dict:
    payload = {
        "type": "erase",
        "subject_key": "alice@example.com",
        "region": "cn",
        "legal_basis": "consent_withdrawn",
        "options": {"withdraw_consents": True},
    }
    payload.update(overrides)
    from vestige.requests import create_request

    return create_request(db, payload, "test")
