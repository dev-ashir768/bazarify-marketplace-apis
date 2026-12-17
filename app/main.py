from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.v1.health import router as health_router
from app.api.v1.router import api_router
from app.core import openapi
from app.core.config import get_settings
from app.core.db import SessionLocal, engine
from app.core.exceptions import register_exception_handlers
from app.core.logging import configure_logging, get_logger
from app.core.request_context import RequestContextMiddleware
from app.core.security_headers import SecurityHeadersMiddleware
from app.modules.audit.middleware import AuditMiddleware
from app.modules.search.client import close_client as close_search_client

API_VERSION = "1.0.0"  # contract version of /api/v1 (bump on additions; /api/v2 for breaking changes)
API_DESCRIPTION = """
Bazarify marketplace API. Guide: `docs/API.md` (auth, checkout, tracking, errors, rate limits).

* Public endpoints need no auth unless marked; send `X-Session-Id` (a client-generated id) so
  anonymous visitors get recently-viewed, recommendations and tracking.
* Authenticated endpoints: `Authorization: Bearer <access_token>`.
* Errors (every status, every endpoint): `{"error": {"code", "message", "request_id", "fields"?}}`.
  `fields` (422 only) = `[{field, location, message}]`. 429 responses carry `Retry-After`.
  Every response has an `X-Request-ID` header; quote it when reporting a problem.
"""


log = get_logger(__name__)


async def _ensure_orio_source() -> None:
    """Create the Orio vendor source from ORIO_API_TOKEN on first start, and load its directory."""
    from app.modules.sources.service import SourceService
    from app.modules.sources.tasks import REFRESH_TASK
    from app.workers.celery_app import celery_app

    try:
        async with SessionLocal() as s:
            source = await SourceService(s).ensure_orio()
            await s.commit()
        if source is not None:
            celery_app.send_task(REFRESH_TASK, args=[str(source.id)])
            log.info("orio_source_created", source_id=str(source.id))
    except Exception:  # startup must not fail because the DB or broker is briefly unavailable
        log.exception("orio_source_setup_failed")


def create_app() -> FastAPI:
    settings = get_settings()
    configure_logging(json_logs=settings.is_production)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        if settings.app_env != "test":
            await _ensure_orio_source()
        yield
        await close_search_client()
        await engine.dispose()

    app = FastAPI(
        title=settings.app_name,
        version=API_VERSION,
        description=API_DESCRIPTION,
        lifespan=lifespan,
        docs_url=None if settings.is_production else "/docs",
        redoc_url=None,
        openapi_url=None if settings.is_production else "/openapi.json",  # don't hand attackers a route map
    )
    # Innermost first: request id + JSON 500 sit inside CORS so error responses keep CORS headers.
    app.add_middleware(RequestContextMiddleware)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["X-Request-ID", "Retry-After"],
    )
    app.add_middleware(AuditMiddleware)  # records every admin mutation
    app.add_middleware(SecurityHeadersMiddleware, hsts=settings.is_production)
    register_exception_handlers(app)
    openapi.install(app)
    app.include_router(health_router)
    app.include_router(api_router, prefix=settings.api_v1_prefix)
    return app


app = create_app()
