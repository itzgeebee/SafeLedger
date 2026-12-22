import os
from contextlib import asynccontextmanager
from typing import AsyncGenerator
from uuid import uuid4

import pytest
from alembic.config import Config
from httpx import ASGITransport, AsyncClient
from sqlalchemy import create_engine, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from alembic import command
from app.config import get_settings
from app.db.db import get_db
from app.main import create_app

# Load settings
settings = get_settings()

# Determine the test database URL
TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")
if not TEST_DATABASE_URL:
    db_url = settings.DATABASE_URL
    if db_url and "postgresql" in db_url:
        # Robustly replace the DB name part of the URL
        # URL format: postgresql+asyncpg://user:pass@host:port/dbname
        if "/" in db_url:
            base_url = db_url.rsplit("/", 1)[0]
            TEST_DATABASE_URL = f"{base_url}/safeledger_test"
        else:
            TEST_DATABASE_URL = db_url + "_test"
    else:
        # Fallback to sqlite for tests if not postgres
        TEST_DATABASE_URL = "sqlite+aiosqlite:///./test.db"


@pytest.fixture(scope="session")
async def db_engine():
    async with migrated_database() as engine:
        yield engine


@pytest.fixture
async def isolated_sessions():
    """Independent commits and worker leases need an isolated event queue."""
    async with migrated_database() as engine:
        yield async_sessionmaker(engine, expire_on_commit=False)


@asynccontextmanager
async def migrated_database():
    if not TEST_DATABASE_URL.startswith("postgresql+asyncpg://"):
        raise RuntimeError(
            "The posting suite requires a disposable PostgreSQL database"
        )
    schema = "test_" + uuid4().hex
    sync_engine = create_engine(
        TEST_DATABASE_URL.replace("postgresql+asyncpg", "postgresql+psycopg2"),
        connect_args={"options": f"-csearch_path={schema}"},
    )
    engine = create_async_engine(
        TEST_DATABASE_URL, connect_args={"server_settings": {"search_path": schema}}
    )
    with sync_engine.begin() as conn:
        conn.execute(text(f"CREATE SCHEMA {schema}"))
    try:
        config = Config("alembic.ini")
        config.attributes["engine"] = sync_engine
        command.upgrade(config, "head")
        command.check(config)
        yield engine
    finally:
        await engine.dispose()
        with sync_engine.begin() as conn:
            conn.execute(text(f"DROP SCHEMA {schema} CASCADE"))
        sync_engine.dispose()


@pytest.fixture
async def db_session(db_engine) -> AsyncGenerator[AsyncSession, None]:
    """
    Function-scoped session that rolls back all changes after each test.
    This ensures test isolation.
    """
    connection = await db_engine.connect()
    transaction = await connection.begin()

    # Create a session bound to the connection
    SessionLocal = async_sessionmaker(
        bind=connection,
        class_=AsyncSession,
        expire_on_commit=False,
    )
    session = SessionLocal()

    yield session

    await session.close()
    await transaction.rollback()
    await connection.close()


@pytest.fixture
async def client(db_session: AsyncSession) -> AsyncGenerator[AsyncClient, None]:
    """
    Async HTTP client for testing API endpoints.
    Automatically overrides:
    - get_db: to use the test session
    """
    app = create_app()

    async def override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = override_get_db

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as ac:
        yield ac

    app.dependency_overrides.clear()


@pytest.fixture
def auth_headers():
    """Returns headers with a dummy JWT token to pass auth middleware."""
    return {"Authorization": "Bearer dummy_token"}


# I'll just update the client fixture in conftest.py to make it easier to override.
