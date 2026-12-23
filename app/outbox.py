"""Run with python -m app.outbox. One trusted HTTPS receiver per installation."""

import asyncio
import hmac
import json
import logging
import os
import time
from datetime import timedelta

import httpx
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.db.db import AsyncSessionLocal
from app.db.tenants import check_binding
from app.models import OutboxEvent
from app.runtime import check_schema, heartbeat

MAX_ATTEMPTS = 5
LEASE = timedelta(seconds=60)
logger = logging.getLogger(__name__)


async def deliver_one(
    sessions: async_sessionmaker,
    client: httpx.AsyncClient,
    url: str,
    secret: bytes,
    *,
    tenant: str = "default",
) -> bool:
    """Lease one row, release the lock before HTTP, fence stale completions."""
    async with sessions.begin() as db:
        await check_binding(db, tenant)
        item = await db.scalar(
            select(OutboxEvent)
            .where(
                OutboxEvent.failed_at.is_(None),
                OutboxEvent.delivered_at.is_(None),
                OutboxEvent.next_attempt <= func.now(),
            )
            .order_by(OutboxEvent.next_attempt, OutboxEvent.id)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if item is None:
            return False
        if item.attempts >= MAX_ATTEMPTS:
            item.failed_at = func.now()
            item.last_error = "Lease expired after final attempt"
            return True
        item.attempts += 1
        generation = item.generation
        attempt = item.attempts
        item.next_attempt = func.now() + LEASE
        event_id = item.id
        body = json.dumps(
            {
                "id": str(event_id),
                "type": item.kind,
                "created_at": item.created_at.isoformat(),
                "data": item.payload,
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode()

    timestamp = str(int(time.time()))
    signature = hmac.digest(secret, timestamp.encode() + b"." + body, "sha256").hex()
    headers = {
        "Content-Type": "application/json",
        "X-SafeLedger-Id": str(event_id),
        "X-SafeLedger-Timestamp": timestamp,
        "X-SafeLedger-Signature": signature,
    }
    error = None
    try:
        async with asyncio.timeout(15):
            async with client.stream(
                "POST", url, content=body, headers=headers, follow_redirects=False
            ) as response:
                if not response.is_success:
                    error = f"HTTP {response.status_code}"
    except (httpx.HTTPError, TimeoutError) as exc:
        error = type(exc).__name__
    values = {"last_error": error}
    if error is None:
        values["delivered_at"] = func.now()
    elif attempt >= MAX_ATTEMPTS:
        values["failed_at"] = func.now()
    else:
        values["next_attempt"] = func.now() + timedelta(seconds=5 * 2 ** (attempt - 1))
    async with sessions.begin() as db:
        await check_binding(db, tenant)
        result = await db.execute(
            update(OutboxEvent)
            .where(
                OutboxEvent.id == event_id,
                OutboxEvent.attempts == attempt,
                OutboxEvent.generation == generation,
                OutboxEvent.failed_at.is_(None),
                OutboxEvent.delivered_at.is_(None),
            )
            .values(**values)
        )
    if result.rowcount == 0:
        logger.debug("Ignored superseded delivery %s attempt %s", event_id, attempt)
    elif error:
        logger.warning("Delivery %s attempt %s failed (%s)", event_id, attempt, error)
    return True


async def main():
    tenant = os.environ.get("OUTBOX_TENANT", "default")
    async with AsyncSessionLocal() as db:
        await check_binding(db, tenant)
        await check_schema(db)
    url = os.environ["OUTBOX_URL"]
    secret = os.environ["OUTBOX_SECRET"].encode()
    target = httpx.URL(url)
    if (
        target.scheme != "https"
        or not target.host
        or target.userinfo
        or len(secret) < 32
    ):
        raise ValueError(
            "Configure an HTTPS endpoint without userinfo and a secret of at least 32 bytes"
        )
    async with httpx.AsyncClient(timeout=10, trust_env=False) as client:
        last = -60
        while True:
            if time.monotonic() - last >= 10:
                async with AsyncSessionLocal.begin() as db:
                    await check_binding(db, tenant)
                    await heartbeat(db, "outbox")
                last = time.monotonic()
            if not await deliver_one(
                AsyncSessionLocal, client, url, secret, tenant=tenant
            ):
                await asyncio.sleep(1)


if __name__ == "__main__":
    asyncio.run(main())
