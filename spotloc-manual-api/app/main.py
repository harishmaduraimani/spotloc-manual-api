from __future__ import annotations

import logging
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse

from app import EDITION, __version__
from app.api.admin import router as admin_router
from app.api.auth import router as auth_router
from app.api.manual import router as manual_router
from app.api.places import router as places_router
from app.api.subscriptions import router as subscriptions_router
from app.api.users import router as users_router
from app.core.config import get_settings
from app.core.logging import configure_logging, request_id_ctx, user_id_ctx
from app.database.bootstrap import init_database
from app.database.session import check_database_health

logger = logging.getLogger("spotloc.manual.main")
STATIC_DIR = Path(__file__).resolve().parent / "static"


@asynccontextmanager
async def lifespan(_app: FastAPI):
    configure_logging()
    init_database()
    settings = get_settings()
    logger.info(
        "SpotLoc Manual Launch API v%s started (env=%s, manual_mode=%s, free_limit=%d, apify_enabled=False)",
        __version__,
        settings.env,
        settings.manual_mode,
        settings.free_reel_limit,
    )
    yield


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(
        title="SpotLoc Early Access / Manual Launch API",
        version=__version__,
        lifespan=lifespan,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "X-Idempotency-Key", "X-Request-ID"],
    )

    @app.middleware("http")
    async def security_headers_middleware(request: Request, call_next):
        req_id = request.headers.get("x-request-id") or uuid.uuid4().hex[:16]
        tok_req = request_id_ctx.set(req_id)
        tok_user = user_id_ctx.set(None)
        started = time.monotonic()
        try:
            response: Response = await call_next(request)
        finally:
            logger.info("%s %s (%dms)", request.method, request.url.path, int((time.monotonic() - started) * 1000))
            request_id_ctx.reset(tok_req)
            user_id_ctx.reset(tok_user)

        response.headers["X-Request-ID"] = req_id
        response.headers["X-SpotLoc-Edition"] = EDITION
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        if settings.is_production:
            response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        return response

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "edition": EDITION,
            "version": __version__,
            "manual_mode": True,
            "apify_enabled": False,
        }

    @app.get("/health/ready")
    def readiness() -> Response:
        db_ok = check_database_health()
        return JSONResponse(
            status_code=200 if db_ok else 503,
            content={
                "status": "ready" if db_ok else "degraded",
                "edition": EDITION,
                "version": __version__,
                "database": "ok" if db_ok else "error",
                "manual_mode": True,
                "apify_enabled": False,
            },
        )

    @app.get("/admin", include_in_schema=False)
    def admin_dashboard() -> FileResponse:
        return FileResponse(STATIC_DIR / "admin.html", media_type="text/html")

    app.include_router(auth_router)
    app.include_router(users_router)
    app.include_router(manual_router)
    app.include_router(places_router)
    app.include_router(subscriptions_router)
    app.include_router(admin_router)
    return app


app = create_app()
