"""应用工厂：中间件、异常映射、静态控制台、生命周期初始化。"""

from __future__ import annotations

import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, Response

from . import __version__
from .config import Settings
from .db import Database
from .errors import AppError
from .metrics import Metrics
from .security import RateLimiter, issue_token
from .api import admin, catalog, discovery, execution, rights
from .api.deps import Ctx

BOOTSTRAP_SCOPES = [
    "catalog:read", "catalog:write", "discovery:run", "discovery:decide",
    "rights:read", "rights:write", "rights:approve", "rights:execute",
    "evidence:read", "admin",
]


def bootstrap_token(db: Database, token_file: Path) -> str | None:
    """首次启动签发一枚全权令牌并写入文件（0600 语义由部署侧保证）。

    令牌明文只在文件里出现一次；后续只从库里读摘要，无法反推。
    """
    with db.read() as conn:
        count = conn.execute("SELECT COUNT(*) c FROM api_tokens").fetchone()["c"]
    if count:
        return None
    _, plaintext = issue_token(db, "bootstrap-admin", BOOTSTRAP_SCOPES)
    token_file.parent.mkdir(parents=True, exist_ok=True)
    token_file.write_text(plaintext + "\n", encoding="utf-8")
    return plaintext


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    db = Database(settings)
    metrics = Metrics()
    ctx = Ctx(settings=settings, db=db, metrics=metrics, limiter=RateLimiter(settings), touch_cache={})

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        db.init_schema()
        bootstrap_token(db, settings.token_file)
        yield
        db.close()

    app = FastAPI(
        title="Vestige",
        version=__version__,
        description="数据主体权利（DSAR）编排与可验证删除平台",
        lifespan=lifespan,
    )
    app.state.ctx = ctx

    # -- 中间件 -----------------------------------------------------------
    @app.middleware("http")
    async def instrument(request: Request, call_next):
        started = time.perf_counter()
        length = request.headers.get("content-length")
        if length and length.isdigit() and int(length) > settings.max_body_bytes:
            metrics.inc("vestige_rejected_body_total")
            return JSONResponse(
                {"error": {"code": "payload_too_large", "message": "请求体超过上限"}},
                status_code=413,
            )
        try:
            response = await call_next(request)
        except AppError as exc:  # 依赖里抛出的领域异常也要走统一映射
            metrics.inc("vestige_http_errors_total", {"code": exc.code})
            return JSONResponse(exc.to_dict(), status_code=exc.status_code)
        elapsed = time.perf_counter() - started
        route = request.scope.get("route")
        path = getattr(route, "path", request.url.path)
        metrics.observe("vestige_http_request_duration_seconds", elapsed, {"path": path})
        metrics.inc("vestige_http_requests_total", {"method": request.method, "status": response.status_code})
        response.headers["X-Vestige-Version"] = __version__
        return response

    # -- 异常 -------------------------------------------------------------
    @app.exception_handler(AppError)
    async def handle_app_error(request: Request, exc: AppError):
        return JSONResponse(exc.to_dict(), status_code=exc.status_code)

    # -- 路由 -------------------------------------------------------------
    app.include_router(catalog.router)
    app.include_router(discovery.router)
    app.include_router(rights.router)
    app.include_router(execution.router)
    app.include_router(admin.router)

    @app.get("/healthz")
    def healthz():
        ok = True
        try:
            with db.read() as conn:
                conn.execute("SELECT 1").fetchone()
        except Exception:  # noqa: BLE001
            ok = False
        return {"status": "ok" if ok else "degraded", "version": __version__, "db": str(db.path)}

    @app.get("/metrics")
    def prometheus():
        return PlainTextResponse(metrics.render(), media_type="text/plain; version=0.0.4")

    @app.get("/api/meta")
    def meta():
        return {
            "name": "vestige",
            "version": __version__,
            "scopes": BOOTSTRAP_SCOPES,
            "states": ["received", "triaged", "planned", "executing", "verifying",
                       "completed", "partially_failed", "rejected", "cancelled"],
            "sla": {"default_days": 30},
        }

    # -- 控制台 -----------------------------------------------------------
    index = settings.static_dir / "index.html"
    if index.exists():

        @app.get("/", include_in_schema=False)
        def console():
            return FileResponse(index, headers={"Cache-Control": "no-store"})

        @app.get("/favicon.ico", include_in_schema=False)
        def favicon():
            return Response(status_code=204)

    return app


app = None  # 由 `uvicorn --factory vestige.main:create_app` 使用
