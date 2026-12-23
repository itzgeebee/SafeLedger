"""Read-only checks for each configured tenant. Exit nonzero on any failure."""

import asyncio
import os

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.config import get_settings
from app.db.tenants import database_urls
from app.runtime import check_schema


async def inspect_tenant(db: AsyncSession, tenant: str) -> bool:
    if db.in_transaction():
        raise RuntimeError("Preflight requires a fresh session")
    try:
        async with asyncio.timeout(10), db.begin():
            await db.execute(text("SET TRANSACTION READ ONLY"))
            await check_schema(db)
            return (
                await db.execute(text("SELECT name FROM tenant_binding"))
            ).scalar_one() == tenant
    except Exception:
        return False


async def main() -> int:
    try:
        urls = database_urls(
            os.getenv("TENANT_DATABASES", "{}"), get_settings().DATABASE_URL
        )
    except Exception:
        print("Invalid service or tenant configuration")
        return 2
    failed = False
    for name, url in urls.items():
        try:
            engine = create_async_engine(url)
            try:
                async with AsyncSession(engine) as db:
                    ok = await inspect_tenant(db, name)
            finally:
                await engine.dispose()
        except Exception:
            ok = False
        print(name, "OK" if ok else "FAILED")
        failed |= not ok
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
