"""运行期配置：全部来自环境变量，便于容器化部署。"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
PROJECT_DIR = BASE_DIR.parent


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


@dataclass(frozen=True)
class Settings:
    db_path: Path
    token_file: Path
    static_dir: Path
    # 令牌桶：每分钟允许的请求数（按令牌维度）
    rate_limit_per_min: int = 6000
    # 执行引擎
    lease_seconds: float = 20.0
    task_max_attempts: int = 3
    backoff_base: float = 0.4
    # 验证轮次：残留未清零时最多重开几轮
    max_verify_rounds: int = 2
    # 请求体防护
    max_body_bytes: int = 1 << 20
    max_batch: int = 200

    @classmethod
    def from_env(cls) -> "Settings":
        data_dir = Path(os.environ.get("VESTIGE_DATA_DIR", PROJECT_DIR / "data"))
        db_path = Path(os.environ.get("VESTIGE_DB", data_dir / "vestige.db"))
        return cls(
            db_path=db_path,
            token_file=Path(
                os.environ.get("VESTIGE_TOKEN_FILE", db_path.with_suffix(".token"))
            ),
            static_dir=Path(os.environ.get("VESTIGE_STATIC_DIR", BASE_DIR / "static")),
            rate_limit_per_min=_env_int("VESTIGE_RATE_LIMIT_PER_MIN", 6000),
            lease_seconds=_env_float("VESTIGE_LEASE_SECONDS", 20.0),
            task_max_attempts=_env_int("VESTIGE_TASK_MAX_ATTEMPTS", 3),
            backoff_base=_env_float("VESTIGE_BACKOFF_BASE", 0.4),
            max_verify_rounds=_env_int("VESTIGE_MAX_VERIFY_ROUNDS", 2),
            max_body_bytes=_env_int("VESTIGE_MAX_BODY_BYTES", 1 << 20),
            max_batch=_env_int("VESTIGE_MAX_BATCH", 200),
        )


# 法定响应期限（天），按请求类型与数据主体所在区域取值。
SLA_DAYS = {
    ("cn", "erase"): 15,
    ("cn", "access"): 15,
    ("cn", "rectify"): 15,
    ("cn", "restrict"): 15,
    ("eu", "erase"): 30,
    ("eu", "access"): 30,
    ("eu", "rectify"): 30,
    ("eu", "restrict"): 30,
    ("us_ca", "erase"): 45,
    ("us_ca", "access"): 45,
    ("us_ca", "rectify"): 45,
    ("us_ca", "restrict"): 45,
}
DEFAULT_SLA_DAYS = 30

ACTIONS = {
    "access": "export",
    "erase": "erase",
    "rectify": "rectify",
    "restrict": "restrict",
}
