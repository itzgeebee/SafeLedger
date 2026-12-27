"""Run once per tenant database. No automatic balance repairs."""

import argparse
import asyncio
import logging
import os
from pathlib import Path

from sqlalchemy import func, select, text

from app.db.db import AsyncSessionLocal
from app.db.tenants import check_binding
from app.infrastructure.advisory_lock import pg_advisory_lock
from app.models import Hold, OutboxEvent
from app.models.payments import BalanceAlert
from app.runtime import check_schema, heartbeat

EXPIRY_BATCH_SIZE = 250
MAX_EXPIRY_BATCHES = 10
SCAN = text((Path(__file__).parent / "db/reconcile.sql").read_text())


async def expire_batch(sessions, tenant, limit=EXPIRY_BATCH_SIZE):
    async with sessions.begin() as db:
        await check_binding(db, tenant)
        holds = (
            await db.scalars(
                select(Hold)
                .where(
                    Hold.status == "reserved",
                    Hold.expires_at <= func.statement_timestamp(),
                )
                .order_by(Hold.expires_at, Hold.id)
                .limit(limit)
                .with_for_update(skip_locked=True)
            )
        ).all()
        for hold in holds:
            hold.status = "expired"
        return len(holds)


async def reconcile(sessions, tenant):
    async with sessions.begin() as db:
        await check_binding(db, tenant)
        await pg_advisory_lock(db, ["maintenance:reconcile"])
        previous = {
            (a.account_id, a.currency): a
            for a in await db.scalars(select(BalanceAlert))
        }

        def notify(alert, kind):
            db.add(
                OutboxEvent(
                    kind="balance.drift_" + kind,
                    payload={
                        "tenant": tenant,
                        "account_id": str(alert.account_id),
                        "currency": alert.currency,
                        "ledger_balance": str(alert.ledger_balance),
                        "cached_balance": (
                            str(alert.cached_balance)
                            if alert.cached_balance is not None
                            else None
                        ),
                    },
                )
            )

        rows = (await db.execute(SCAN)).all()
        for account, currency, book, cached in rows:
            alert = previous.pop((account, currency), None)
            if alert is None:
                alert = BalanceAlert(account_id=account, currency=currency)
                db.add(alert)
            elif (alert.ledger_balance, alert.cached_balance) == (book, cached):
                continue
            alert.ledger_balance, alert.cached_balance = book, cached
            notify(alert, "detected")
        for resolved in previous.values():
            notify(resolved, "resolved")
            await db.delete(resolved)
        await heartbeat(db, "reconcile")
        return len(rows)


async def prune(db, days):
    """Opt-in delivered-only retention. Limit locks and work per pass."""
    if days < 1:
        raise ValueError("Retention must be positive")
    return await db.execute(
        text(
            """DELETE FROM outbox_events WHERE id IN (
    SELECT id FROM outbox_events WHERE delivered_at IS NOT NULL AND failed_at IS NULL
    AND delivered_at < now()-make_interval(days=>:days)
    ORDER BY delivered_at LIMIT 1000 FOR UPDATE SKIP LOCKED)"""
        ),
        {"days": days},
    )


async def run(sessions, tenant, once=False):
    configured = os.getenv("DELIVERED_RETENTION_DAYS")
    days = int(configured) if configured else None
    if days is not None and days < 1:
        raise ValueError("Retention must be positive")
    while True:
        async with sessions.begin() as db:
            await check_binding(db, tenant)
            await check_schema(db)
            await db.execute(
                text(
                    """DELETE FROM request_windows WHERE client IN (
                    SELECT client FROM request_windows
                    WHERE window_start < now() - interval '2 minutes'
                    ORDER BY window_start, client
                    LIMIT 1000 FOR UPDATE SKIP LOCKED
                )"""
                )
            )
        # Make time for reconciliation even when expiry work never runs out.
        for _ in range(MAX_EXPIRY_BATCHES):
            expired = await expire_batch(sessions, tenant)
            if expired < EXPIRY_BATCH_SIZE:
                break
        count = await reconcile(sessions, tenant)
        async with sessions.begin() as db:
            await check_binding(db, tenant)
            if days is not None:
                await prune(db, days)
            await heartbeat(db, "maintenance")
        if count:
            logging.warning("Tenant %s has %d balance discrepancies", tenant, count)
        if once:
            return
        await asyncio.sleep(1 if expired == EXPIRY_BATCH_SIZE else 60)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true")
    asyncio.run(
        run(
            AsyncSessionLocal,
            os.getenv("MAINTENANCE_TENANT", "default"),
            parser.parse_args().once,
        )
    )
