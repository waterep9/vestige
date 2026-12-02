"""FastAPI 依赖：应用上下文、认证、作用域、限流。"""

from __future__ import annotations

import time
from dataclasses import dataclass

from fastapi import Depends, Header, Request

from ..config import Settings
from ..db import Database
from ..errors import Forbidden, Unauthorized
from ..metrics import Metrics
from ..security import Principal, RateLimiter, authenticate, touch_token


@dataclass
class Ctx:
    settings: Settings
    db: Database
    metrics: Metrics
    limiter: RateLimiter
    touch_cache: dict[str, float]


def get_ctx(request: Request) -> Ctx:
    return request.app.state.ctx


def current_principal(
    request: Request,
    authorization: str | None = Header(default=None),
) -> Principal:
    ctx = get_ctx(request)
    raw = None
    if authorization:
        parts = authorization.split(" ", 1)
        if len(parts) == 2 and parts[0].lower() == "bearer":
            raw = parts[1].strip()
        elif len(parts) == 1:
            raw = parts[0].strip()
    if not raw:
        raise Unauthorized("缺少 Authorization: Bearer <token>", code="missing_token")
    principal = authenticate(ctx.db, raw)
    ctx.limiter.check(principal.token_id)
    # last_used_at 每请求都写会产生大量无意义写事务，滑动 30s 更新一次即可
    if time.time() - ctx.touch_cache.get(principal.token_id, 0.0) > 30:
        touch_token(ctx.db, principal.token_id)
        ctx.touch_cache[principal.token_id] = time.time()
    request.state.principal_label = principal.label
    return principal


def require(scope: str):
    def factory(principal: Principal = Depends(current_principal)) -> Principal:
        principal.require(scope)
        return principal

    factory.__name__ = f"require_{scope.replace(':', '_')}"
    return factory


def require_any(*scopes: str):
    def factory(principal: Principal = Depends(current_principal)) -> Principal:
        if any(principal.can(scope) for scope in scopes):
            return principal
        raise Forbidden(f"缺少作用域之一: {', '.join(scopes)}", code="missing_scope")

    factory.__name__ = "require_any_" + "_".join(s.replace(":", "_") for s in scopes)
    return factory


def get_db(request: Request) -> Database:
    """路由里直接拿库：比在每个 handler 里翻 app.state 干净。"""
    return request.app.state.ctx.db


def get_metrics(request: Request) -> Metrics:
    return request.app.state.ctx.metrics
