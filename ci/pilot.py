"""Run a bounded synthetic worker pass against a disposable tenant."""

import asyncio
import hmac
import json
import secrets
import sys
from uuid import UUID

import httpx
from sqlalchemy import text

from app.db.db import AsyncSessionLocal
from app.infrastructure.repositories.balance_repo import BalanceRepository
from app.maintenance import SCAN, run
from app.outbox import deliver_one
from app.runtime import heartbeat


async def seed(sessions):
    from app.tests.test_posting_integrity import funded_accounts

    async with sessions.begin() as db:
        ids = [UUID(int=i) for i in range(1, 5)]
        await funded_accounts(db, ids)
        for uid in ids:
            await BalanceRepository(db).initialize(uid, "NGN")
        await db.execute(
            text(
                "CREATE TABLE pilot_order (id text PRIMARY KEY, posting uuid UNIQUE NOT NULL REFERENCES journal(transaction_id))"
            )
        )


async def verify_workers(sessions):
    secret = secrets.token_bytes(32)
    seen = set()

    def receiver(request):
        stamp = request.headers["X-SafeLedger-Timestamp"]
        expected = hmac.digest(
            secret, stamp.encode() + b"." + request.content, "sha256"
        ).hex()
        if not hmac.compare_digest(expected, request.headers["X-SafeLedger-Signature"]):
            raise ValueError("Invalid signature")
        uid = json.loads(request.content)["id"]
        if uid != request.headers["X-SafeLedger-Id"] or uid in seen:
            raise ValueError("Wrong or duplicate event ID")
        seen.add(uid)
        return httpx.Response(204)

    await run(sessions, "default", once=True)
    async with sessions.begin() as db:
        if (await db.execute(SCAN)).first():
            raise ValueError("Balance drift")
        await heartbeat(db, "outbox")
        pending = set(
            await db.scalars(
                text("select id::text from outbox_events where delivered_at is null")
            )
        )
    async with httpx.AsyncClient(transport=httpx.MockTransport(receiver)) as client:
        for _ in range(len(pending)):
            if not await deliver_one(
                sessions, client, "https://receiver.invalid/events", secret
            ):
                raise ValueError("Undelivered event")
    async with sessions.begin() as db:
        if seen != pending or await db.scalar(
            text(
                "select count(*) from outbox_events where failed_at is not null or delivered_at is null"
            )
        ):
            raise ValueError("Receiver and outbox disagree")
    return len(seen)


async def main():
    from sqlalchemy.engine import make_url

    from app.config import get_settings

    config = make_url(get_settings().DATABASE_URL)
    if config.host != "127.0.0.1" or not (config.database or "").startswith(
        "p11_pilot_"
    ):
        raise SystemExit("Only local disposable pilot databases are permitted")
    if sys.argv[1] == "seed":
        await seed(AsyncSessionLocal)
    else:
        delivered = await verify_workers(AsyncSessionLocal)
        if delivered != int(sys.argv[1]):
            raise ValueError(f"Expected {sys.argv[1]} events, got {delivered}")
        print(f"Reconciled, verified {delivered} new signed events")


if __name__ == "__main__":
    asyncio.run(main())
