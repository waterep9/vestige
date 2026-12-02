"""令牌认证与授权：摘要存储、作用域校验、令牌桶限流。

令牌明文只在签发瞬间返回一次，库里只存 SHA-256 摘要——
即使拿到数据库也无法还原凭据（与 cipherkeep 的密钥管理结论一致）。
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass, field

from .config import Settings
from .db import Database
from .errors import Forbidden, RateLimited, Unauthorized
from .util import TokenBucket, constant_time_eq, now, sha256_hex

SCOPES = {
    "catalog:read": "读取数据地图、字段与血缘",
    "catalog:write": "登记系统、数据集、字段与血缘边",
    "discovery:run": "触发 PII 采样扫描",
    "discovery:decide": "确认或驳回 PII 发现",
    "rights:read": "查看数据主体请求与执行进度",
    "rights:write": "受理/推进/取消数据主体请求",
    "rights:approve": "审批高影响系统的执行任务",
    "rights:execute": "驱动执行引擎推进任务",
    "evidence:read": "读取证据链与删除证明",
    "admin": "签发/吊销令牌、初始化演示数据",
}

READ_SCOPES = {"catalog:read", "rights:read", "evidence:read"}


@dataclass
class Principal:
    token_id: str
    label: str
    scopes: set[str] = field(default_factory=set)
    raw_scopes: list[str] = field(default_factory=list)

    def require(self, scope: str) -> None:
        if "admin" in self.scopes or scope in self.scopes:
            return
        raise Forbidden(f"缺少作用域 {scope}", code="missing_scope")

    def can(self, scope: str) -> bool:
        return "admin" in self.scopes or scope in self.scopes


def issue_token(db: Database, label: str, scopes: list[str]) -> tuple[str, str]:
    """返回 (token_id, 明文令牌)。明文不落库。"""
    unknown = [s for s in scopes if s not in SCOPES]
    if unknown:
        raise Forbidden(f"未知作用域: {', '.join(unknown)}", code="unknown_scope")
    token_id = "tk_" + secrets.token_hex(5)
    secret = secrets.token_urlsafe(24)
    plaintext = f"vtg.{token_id}.{secret}"
    with db.write() as conn:
        conn.execute(
            "INSERT INTO api_tokens (token_id, label, digest, scopes, status, created_at)"
            " VALUES (?, ?, ?, ?, 'active', ?)",
            (token_id, label, sha256_hex(secret), ",".join(sorted(scopes)), now()),
        )
    return token_id, plaintext


def revoke_token(db: Database, token_id: str) -> None:
    with db.write() as conn:
        conn.execute(
            "UPDATE api_tokens SET status = 'revoked', revoked_at = ? WHERE token_id = ?",
            (now(), token_id),
        )


def parse_token(raw: str) -> tuple[str, str]:
    parts = raw.split(".")
    if len(parts) != 3 or parts[0] != "vtg":
        raise Unauthorized("令牌格式非法", code="invalid_token")
    return parts[1], parts[2]


def authenticate(db: Database, raw: str | None) -> Principal:
    if not raw:
        raise Unauthorized("缺少令牌", code="missing_token")
    token_id, secret = parse_token(raw)
    with db.read() as conn:
        row = conn.execute(
            "SELECT token_id, label, digest, scopes, status FROM api_tokens WHERE token_id = ?",
            (token_id,),
        ).fetchone()
    if row is None or row["status"] != "active":
        raise Unauthorized("令牌不存在或已吊销", code="invalid_token")
    if not constant_time_eq(sha256_hex(secret), row["digest"]):
        raise Unauthorized("令牌校验失败", code="invalid_token")
    scopes = [s for s in row["scopes"].split(",") if s]
    return Principal(token_id=row["token_id"], label=row["label"], scopes=set(scopes), raw_scopes=scopes)


def touch_token(db: Database, token_id: str) -> None:
    with db.write() as conn:
        conn.execute("UPDATE api_tokens SET last_used_at = ? WHERE token_id = ?", (now(), token_id))


class RateLimiter:
    def __init__(self, settings: Settings):
        self.bucket = TokenBucket(
            capacity=max(30, settings.rate_limit_per_min // 10),
            refill_per_second=settings.rate_limit_per_min / 60.0,
        )

    def check(self, key: str) -> None:
        allowed, wait = self.bucket.allow(key)
        if not allowed:
            raise RateLimited(f"请求过于频繁，请 {wait:.2f}s 后重试", code="rate_limited")
