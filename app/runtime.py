"""Runtime checks and tenant-local worker telemetry."""

import asyncio
import math
import os
import sys

from fastapi import HTTPException
from sqlalchemy import text

from app.db.tenants import check_binding

REVISION = "ce104890ab17"
LIMITS = {"outbox": 60, "maintenance": 180}


async def check_schema(db):
    try:
        async with asyncio.timeout(5):
            # Return no revision for an empty or multi-head migration table.
            rev = await db.scalar(
                text("SELECT min(version_num) FROM alembic_version HAVING count(*) = 1")
            )
            if rev != REVISION:
                raise ValueError("Migration required")
            await db.execute(
                text(
                    """SELECT h.id,h.status,h.captured_amount,h.expires_at,
            o.id,o.generation,o.attempts,o.next_attempt,o.delivered_at,o.failed_at,
            o.last_error,o.kind,o.payload,o.created_at,w.name,r.client,r.window_start,
            b.balance,l.amount,w.seen_at,r.hits,a.detected_at,c.request_key
            FROM holds h,outbox_events o,balances b,ledger_entries l,worker_health w,
            request_windows r,balance_alerts a,hold_captures c WHERE false"""
                )
            )
    except Exception as exc:
        raise HTTPException(503, "Database unavailable or incompatible") from exc


async def heartbeat(db, name):
    await db.execute(
        text(
            """INSERT INTO worker_health VALUES (:name,clock_timestamp())
    ON CONFLICT(name) DO UPDATE SET seen_at=excluded.seen_at"""
        ),
        {"name": name},
    )


async def health(db):
    ages = dict(
        (
            await db.execute(
                text(
                    "SELECT name,extract(epoch FROM statement_timestamp()-seen_at) FROM worker_health"
                )
            )
        ).all()
    )
    return {
        k: {
            "age_seconds": math.floor(ages[k]) if k in ages else None,
            "healthy": k in ages and 0 <= ages[k] <= limit,
        }
        for k, limit in LIMITS.items()
    }


async def probe(name):
    from app.db.db import AsyncSessionLocal

    async with AsyncSessionLocal() as db:
        await check_binding(db, os.getenv(name.upper() + "_TENANT", "default"))
        await check_schema(db)
        if not (await health(db))[name]["healthy"]:
            raise SystemExit(1)


if __name__ == "__main__":
    asyncio.run(probe(sys.argv[1]))
