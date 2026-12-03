"""FastAPI application factory (M1).

Middleware order, outermost first:
RequestContext (request ID, access log, last-resort 500) -> CORS -> body-size limit -> auth
(deny by default; binds the verified tenant scope) -> routes.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app import __version__
from app.api import batches, health, ingest, leads, review, webhooks, workspace
from app.api.auth_middleware import AuthMiddleware, StreamTickets
from app.api.errors import install_error_handlers
from app.api.middleware import BodySizeLimitMiddleware, RequestContextMiddleware
from app.config import Settings, get_settings
from app.observability.logging import configure_logging
from app.orchestration.services import PipelineServices, build_production_services
from app.persistence.db import Database
from app.security.auth import TokenVerifier, supabase_verifier
from app.security.ratelimit import SlidingWindowLimiter

logger = logging.getLogger(__name__)

CORS_ALLOWED_HEADERS = [
    "Content-Type",
    "Authorization",
    "X-Workspace-Id",
    "X-Ingest-Key",
    "X-Operator-Secret",
    "X-Intake-Channel",
    "X-Request-ID",
    "Last-Event-ID",
]


ServicesFactory = Callable[[Settings, Database], Awaitable[PipelineServices]]


def create_app(
    settings: Settings | None = None,
    *,
    services_factory: ServicesFactory | None = None,
    auth_verifier: TokenVerifier | None = None,
) -> FastAPI:
    """``services_factory`` exists for tests; production always uses real providers."""
    settings = settings or get_settings()
    configure_logging(settings.log_level)
    db = (
        Database(
            settings.database_url.get_secret_value(),
            max_size=settings.db_pool_max_size,
            connect_timeout_s=settings.db_connect_timeout_s,
            expected_role=settings.expected_db_role,
        )
        if settings.database_url is not None
        else None
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        services: PipelineServices | None = None
        if db is not None:
            await db.open()
            services = await (services_factory or build_production_services)(settings, db)
        app.state.pipeline = services
        logger.info("api started", extra={"app_env": settings.app_env, "version": __version__})
        try:
            yield
        finally:
            if services is not None:
                await services.aclose()
            if db is not None:
                await db.close()

    app = FastAPI(
        title="Lead Intake & Triage API",
        version=__version__,
        openapi_url="/api/openapi.json",
        docs_url="/api/docs",
        redoc_url=None,
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.db = db
    app.state.pipeline = None
    # No verifier = every protected route answers 503 AUTH_NOT_CONFIGURED (fail closed).
    app.state.auth_verifier = auth_verifier or (
        supabase_verifier(settings.supabase_url, settings.auth_jwt_audience)
        if settings.supabase_url
        else None
    )
    app.state.stream_tickets = StreamTickets()
    # M15.1 public evaluation mode: the workspace id is resolved from the database (kind
    # 'evaluation') on first anonymous use and cached; anonymous traffic is capped per IP.
    app.state.evaluation_workspace_id = None
    app.state.public_limiter = SlidingWindowLimiter(settings.public_requests_per_minute, 60)

    install_error_handlers(app)
    app.add_middleware(AuthMiddleware, get_state=lambda: app.state)
    app.add_middleware(
        BodySizeLimitMiddleware,
        json_limit=settings.max_json_body_bytes,
        upload_limit=settings.max_upload_bytes,
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_methods=["GET", "POST", "PUT", "OPTIONS"],
        allow_headers=CORS_ALLOWED_HEADERS,
        expose_headers=["X-Request-ID", "Retry-After"],
        allow_credentials=False,
        max_age=600,
    )
    app.add_middleware(RequestContextMiddleware)

    app.include_router(health.router)
    app.include_router(ingest.router)
    app.include_router(leads.router)
    app.include_router(batches.router)
    app.include_router(webhooks.router)
    app.include_router(review.router)
    app.include_router(workspace.router)
    return app


app = create_app()
