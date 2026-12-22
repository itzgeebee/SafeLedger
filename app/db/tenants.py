"""Configured session pools. Request data can select a name, never a URL."""

import json
import re

from fastapi import HTTPException, Request
from sqlalchemy import select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.integrations import TenantBinding

DEFAULT = "default"


def database_urls(raw: str, default_url: str) -> dict[str, str]:
    def unique_pairs(pairs):
        if len(dict(pairs)) != len(pairs):
            raise ValueError("Duplicate tenant name")
        return dict(pairs)

    extra = json.loads(raw, object_pairs_hook=unique_pairs)
    if not isinstance(extra, dict) or DEFAULT in extra:
        raise ValueError(
            "TENANT_DATABASES must map additional tenant names to database URLs"
        )
    urls = {DEFAULT: default_url, **extra}
    seen = set()
    for name, value in urls.items():
        if not re.fullmatch(r"[a-z][a-z0-9_-]{0,47}", name) or not isinstance(
            value, str
        ):
            raise ValueError("Invalid tenant configuration")
        url = make_url(value)
        destination = (url.host, url.port or 5432, url.database)
        if (
            destination in seen
            or url.drivername != "postgresql+asyncpg"
            or not url.database
        ):
            raise ValueError("Each tenant needs a separate PostgreSQL asyncpg database")
        seen.add(destination)
    return urls


async def check_binding(db: AsyncSession, tenant: str):
    if await db.scalar(select(TenantBinding.name)) != tenant:
        raise HTTPException(503, "Tenant database unavailable")
    db.info["tenant"] = tenant


def select_pool(request: Request) -> tuple[str, async_sessionmaker]:
    names = request.headers.getlist("x-tenant-id") or [DEFAULT]
    if len(names) != 1 or names[0] not in request.app.state.tenants:
        raise HTTPException(400, "Invalid tenant")
    return names[0], request.app.state.tenants[names[0]]
