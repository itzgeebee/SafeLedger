import os
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from opentelemetry.trace import get_current_span
from sqlalchemy import event
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.api.v1.accounts import router as accounts_router
from app.api.v1.auth import router as auth_router
from app.api.v1.health import router as health_router
from app.api.v1.holds import router as holds_router
from app.api.v1.keys import router as keys_router
from app.api.v1.operations import router as operations_router
from app.api.v1.transfers import router as transfers_router
from app.api.v1.webhooks import router as webhooks_router
from app.config import get_settings
from app.db.db import AsyncSessionLocal, create_db_engine, engine
from app.db.tenants import DEFAULT, check_binding, database_urls
from app.instrumentation import init_instrumentation, instrument_app_and_db
from app.middleware.request_logging import RequestLoggingMiddleware
from app.middleware.security_headers import SecurityHeadersMiddleware
from app.runtime import check_schema

settings = get_settings()


@asynccontextmanager
async def lifespan(app: FastAPI):
    await _startup_instrumentation(app)
    try:
        if settings.ENV in {"production", "staging"}:
            for name, pool in app.state.tenants.items():
                async with pool() as db:
                    await check_binding(db, name)
                    await check_schema(db)
        yield
    finally:
        for pool in app.state.tenants.values():
            await pool.kw["bind"].dispose()


def create_app() -> FastAPI:
    app = FastAPI(
        lifespan=lifespan,
        title=settings.APP_NAME,
        debug=settings.DEBUG,
        version="0.5.0.dev0",
        description="A secure, double-entry ledger system for fintech applications.",
    )

    # --------------------
    # Middleware (order matters: first added = last executed)
    # --------------------

    urls = database_urls(os.getenv("TENANT_DATABASES", "{}"), settings.DATABASE_URL)
    app.state.tenants = {
        name: (
            AsyncSessionLocal
            if name == DEFAULT
            else async_sessionmaker(create_db_engine(url), expire_on_commit=False)
        )
        for name, url in urls.items()
    }

    # Keep v1 response bodies intact while making error handling deterministic.
    @app.middleware("http")
    async def payment_headers(request, call_next):
        response = await call_next(request)
        if request.url.path.startswith(("/api/v1/transfers", "/api/v1/holds")):
            response.headers["Cache-Control"] = "no-store"
            default = {
                401: "AUTHENTICATION_REQUIRED",
                403: "ACCESS_DENIED",
                422: "INVALID_INPUT",
                429: "RATE_LIMITED",
                503: "UNAVAILABLE",
            }.get(response.status_code)
            if default:
                response.headers.setdefault("X-SafeLedger-Error", default)
        return response

    # Same-origin unless explicitly configured
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.CORS_ORIGINS,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["X-SafeLedger-Error", "X-Request-ID"],
    )

    # Security headers
    app.add_middleware(SecurityHeadersMiddleware)

    # Request logging with correlation ID
    app.add_middleware(RequestLoggingMiddleware)

    # --------------------
    # Routers
    # --------------------
    app.include_router(health_router)
    app.include_router(operations_router)
    app.include_router(keys_router, prefix="/api/v1")
    app.include_router(holds_router, prefix="/api/v1")
    app.include_router(auth_router, prefix="/api/v1")
    app.include_router(transfers_router, prefix="/api/v1")
    if settings.ENV in {"development", "test"} and settings.ENABLE_SIMULATION:
        app.include_router(webhooks_router, prefix="/api/v1")
    app.include_router(accounts_router, prefix="/api/v1")

    return app


app = create_app()


async def _startup_instrumentation(app: FastAPI) -> None:
    # Initialize Prometheus / OpenTelemetry exporters (best-effort)
    init_instrumentation()

    # Auto-instrument FastAPI and SQLAlchemy (best-effort)
    try:
        instrument_app_and_db(app=app, engine=engine)
    except Exception:
        # keep startup resilient if instrumentation fails
        pass

    # Attach SQL listeners to annotate spans with query metadata. Use the
    # engine's sync_engine when available (works for AsyncEngine).
    try:
        sync_engine = getattr(engine, "sync_engine", engine)

        def _before_cursor_execute(
            conn, cursor, statement, parameters, context, executemany
        ):
            span = get_current_span()
            if span is None:
                return
            # Truncate statement for safety and length
            stmt = (statement or "")[:200]
            span.set_attribute("db.statement", stmt)
            # Do not attach full parameter values to avoid leaking secrets; attach count
            try:
                param_count = len(parameters) if hasattr(parameters, "__len__") else 0
            except Exception:
                param_count = 0
            span.set_attribute("db.params.count", int(param_count))

        def _after_cursor_execute(
            conn, cursor, statement, parameters, context, executemany
        ):
            span = get_current_span()
            if span is None:
                return
            try:
                rowcount = int(cursor.rowcount)
            except Exception:
                rowcount = -1
            span.set_attribute("db.rowcount", rowcount)

        event.listen(sync_engine, "before_cursor_execute", _before_cursor_execute)
        event.listen(sync_engine, "after_cursor_execute", _after_cursor_execute)
    except Exception:
        # Non-fatal: instrumentation is best-effort
        pass
