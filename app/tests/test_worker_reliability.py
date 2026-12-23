"""P5 regressions against a separately migrated tenant per test."""

import asyncio
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import text

from app import maintenance, runtime
from app.models import OutboxEvent
from app.outbox import deliver_one
from app.tests.test_outbox import SECRET, URL, seed


async def test_extra_migration_head_fails_readiness(isolated_sessions):
    async with isolated_sessions.begin() as db:
        await runtime.check_schema(db)
        await db.execute(text("INSERT INTO alembic_version VALUES ('unexpected_head')"))
        with pytest.raises(HTTPException) as exc:
            await runtime.check_schema(db)
        assert exc.value.status_code == 503


@pytest.mark.parametrize(
    "ddl",
    [
        "ALTER TABLE outbox_events DROP COLUMN next_attempt",
        "ALTER TABLE request_windows DROP COLUMN window_start",
        "ALTER TABLE holds DROP COLUMN status CASCADE",
    ],
)
async def test_worker_columns_required(isolated_sessions, ddl):
    async with isolated_sessions.begin() as db:
        await db.execute(text(ddl))
    async with isolated_sessions() as db:
        with pytest.raises(HTTPException) as exc:
            await runtime.check_schema(db)
        assert exc.value.status_code == 503
        assert exc.value.detail == "Database unavailable or incompatible"


async def test_heartbeat_has_lower_and_upper_bounds(isolated_sessions):
    async with isolated_sessions.begin() as db:
        assert not (await runtime.health(db))["maintenance"]["healthy"]
        await runtime.heartbeat(db, "outbox")
        assert (await runtime.health(db))["outbox"]["healthy"]
        for seconds in (61, -3600):
            await db.execute(
                text(
                    """UPDATE worker_health SET seen_at =
                clock_timestamp() - make_interval(secs => :seconds)"""
                ),
                {"seconds": seconds},
            )
            assert not (await runtime.health(db))["outbox"]["healthy"]


async def rebind(sessions):
    async with sessions.begin() as db:
        await db.execute(text("UPDATE tenant_binding SET name='west'"))


@pytest.mark.parametrize("during_send", [False, True])
async def test_delivery_checks_binding_on_both_connections(
    isolated_sessions, during_send
):
    sessions = isolated_sessions
    uid = await seed(sessions)
    sent = []
    if not during_send:
        await rebind(sessions)

    async def receiver(request):
        sent.append(request)
        if during_send:
            await rebind(sessions)
        return httpx.Response(204)

    async with httpx.AsyncClient(transport=httpx.MockTransport(receiver)) as client:
        with pytest.raises(HTTPException) as exc:
            await deliver_one(sessions, client, URL, SECRET)
        assert exc.value.status_code == 503
        assert len(sent) == int(during_send)
        async with sessions() as db:
            event = await db.get(OutboxEvent, uid)
            assert event.delivered_at is None and event.attempts == int(during_send)
        if not during_send:
            assert await deliver_one(sessions, client, URL, SECRET, tenant="west")
            assert len(sent) == 1


async def test_superseded_failure_is_not_a_delivery_warning(isolated_sessions):
    uid = await seed(isolated_sessions)

    async def receiver(request):
        async with isolated_sessions.begin() as db:
            event = await db.get(OutboxEvent, uid)
            event.generation += 1
        return httpx.Response(503)

    with patch("app.outbox.logger.warning") as warning:
        async with httpx.AsyncClient(transport=httpx.MockTransport(receiver)) as client:
            await deliver_one(isolated_sessions, client, URL, SECRET)
            warning.assert_not_called()
            await seed(isolated_sessions)
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda request: httpx.Response(503))
        ) as retry_client:
            await deliver_one(isolated_sessions, retry_client, URL, SECRET)
            warning.assert_called_once()
            assert "HTTP 503" in warning.call_args.args


async def seed_windows(sessions, count):
    async with sessions.begin() as db:
        await db.execute(
            text(
                """INSERT INTO request_windows(client, window_start, hits)
            SELECT i::text, now()-interval '1 hour', 1 FROM generate_series(1, CAST(:n AS integer)) i"""
            ),
            {"n": count},
        )
        await db.execute(
            text("INSERT INTO request_windows VALUES ('recent', now(), 1)")
        )


async def clients(sessions):
    async with sessions() as db:
        return set(await db.scalars(text("SELECT client FROM request_windows")))


@pytest.mark.parametrize("value", ["invalid", "0", "-1"])
async def test_retention_errors_precede_cleanup(isolated_sessions, monkeypatch, value):
    await seed_windows(isolated_sessions, 1)
    monkeypatch.setenv("DELIVERED_RETENTION_DAYS", value)
    with pytest.raises(ValueError):
        await maintenance.run(isolated_sessions, "default", once=True)
    assert await clients(isolated_sessions) == {"1", "recent"}


async def test_cleanup_stops_at_batch_limit(isolated_sessions):
    await seed_windows(isolated_sessions, 1001)
    await maintenance.run(isolated_sessions, "default", once=True)
    remaining = await clients(isolated_sessions)
    assert "recent" in remaining and len(remaining) == 2
    await maintenance.run(isolated_sessions, "default", once=True)
    assert await clients(isolated_sessions) == {"recent"}


async def test_cleanup_skips_busy_windows(isolated_sessions):
    await seed_windows(isolated_sessions, 2)
    async with isolated_sessions.begin() as other:
        await other.execute(
            text("SELECT client FROM request_windows WHERE client='1' FOR UPDATE")
        )
        async with asyncio.timeout(3):
            await maintenance.run(isolated_sessions, "default", once=True)
        assert await clients(isolated_sessions) == {"1", "recent"}


async def test_full_expiry_batches_cannot_starve_scan(isolated_sessions, monkeypatch):
    # A finite guard makes the unbounded implementation fail instead of hanging.
    full = AsyncMock(side_effect=[250] * 20 + [AssertionError("scan starved")])
    monkeypatch.setattr(maintenance, "expire_batch", full)
    scan = AsyncMock(wraps=maintenance.reconcile)
    monkeypatch.setattr(maintenance, "reconcile", scan)
    await maintenance.run(isolated_sessions, "default", once=True)
    scan.assert_awaited_once()
    assert 0 < full.await_count <= 20
    async with isolated_sessions() as db:
        assert (await runtime.health(db))["maintenance"]["healthy"]
