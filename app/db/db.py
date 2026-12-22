import asyncio

from fastapi import HTTPException, Request
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.config import get_settings
from app.db.tenants import check_binding, select_pool

settings = get_settings()

# -------------------------
# Engine Factory
# -------------------------


def create_db_engine(url: str, echo: bool = False) -> AsyncEngine:
    return create_async_engine(
        url,
        echo=echo,
        pool_pre_ping=True,
        pool_size=10,
        max_overflow=20,
    )


# -------------------------
# Main Engine
# -------------------------

engine: AsyncEngine = create_db_engine(settings.DATABASE_URL, settings.DB_ECHO)

# -------------------------
# Session factory
# -------------------------

AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
)

# -------------------------
# Dependency (FastAPI)
# -------------------------


async def get_db(request: Request):
    tenant, pool = select_pool(request)
    async with pool() as session:
        try:
            async with asyncio.timeout(5):
                await check_binding(session, tenant)
        except Exception as exc:
            raise HTTPException(503, "Tenant database unavailable") from exc
        yield session
