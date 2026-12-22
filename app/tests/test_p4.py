"""Operational contracts on a disposable migrated database."""

from datetime import UTC, datetime
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select, text

from app.config import Settings
from app.main import create_app
from app.models import AuditLog, OutboxEvent, User
from app.tests.test_integrations import OPS, signed


@pytest.fixture
async def operator(isolated_sessions):
    app = create_app()
    app.state.tenants = {"default": isolated_sessions}
    uid = uuid4()
    async with isolated_sessions.begin() as db:
        db.add(
            User(
                id=uid,
                email="ops@example.org",
                password_hash="disabled",
                is_operator=True,
            )
        )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="https://test",
        headers=signed(uid),
    ) as http:
        yield http


async def test_stale_schema_is_unready(operator, isolated_sessions):
    assert (await operator.get("/health/ready")).status_code == 200
    async with isolated_sessions.begin() as db:
        await db.execute(text("UPDATE alembic_version SET version_num='e0f53ac127d4'"))
    assert (await operator.get("/health")).status_code == 200
    assert (await operator.get("/health/ready")).status_code == 503


async def test_missing_hold_column_is_unready(operator, isolated_sessions):
    async with isolated_sessions.begin() as db:
        await db.execute(text("ALTER TABLE holds DROP COLUMN captured_amount CASCADE"))
    assert (await operator.get("/health/ready")).status_code == 503


@pytest.mark.parametrize("flag", ["DEBUG", "DB_ECHO", "ENABLE_SIMULATION"])
def test_production_rejects_unsafe_flags(flag):
    with pytest.raises(ValueError):
        Settings(
            ENV="production",
            SECRET_KEY="x" * 48,
            DATABASE_URL="postgresql+asyncpg://localhost/db",
            **{flag: True},
        )


async def test_worker_visibility(operator, isolated_sessions):
    from app.maintenance import run

    await run(isolated_sessions, "default", once=True)
    data = (await operator.get(OPS)).json()
    assert data["workers"]["maintenance"]["healthy"]
    assert not data["workers"]["outbox"]["healthy"]
    assert "oldest_pending_seconds" in data


async def test_audited_redelivery(operator, isolated_sessions):
    async with isolated_sessions.begin() as db:
        event = OutboxEvent(
            kind="hold.expired",
            payload={"amount": "1.00"},
            attempts=5,
            failed_at=datetime.now(UTC),
        )
        db.add(event)
    path = f"{OPS}/events/{event.id}/redeliver"
    body = {"reason": "Receiver recovered"}
    assert (
        await operator.post(path, json=body, headers=signed(uuid4()))
    ).status_code == 403
    assert (await operator.post(path, json=body)).status_code == 202
    assert (await operator.post(path, json=body)).status_code == 409
    async with isolated_sessions() as db:
        row = await db.get(OutboxEvent, event.id)
        assert (
            row.payload == event.payload and row.failed_at is None and row.attempts == 0
        )
        assert (await db.scalars(select(AuditLog))).one().resource_id == str(event.id)


async def test_shared_limit_and_delivered_retention(isolated_sessions):
    import asyncio
    from datetime import timedelta

    from app.maintenance import prune
    from app.middleware.rate_limit import shared_limit

    assert sorted(
        await asyncio.gather(
            *(shared_limit(isolated_sessions, "default", "test") for _ in range(4))
        )
    ) in (
        [1, 2, 3, 4],
        [1, 1, 2, 3],
        [1, 1, 2, 2],
    )  # Requests may cross a minute boundary.
    past = datetime.now(UTC) - timedelta(days=8)
    async with isolated_sessions.begin() as db:
        for kind, fields in [
            ("pending", {}),
            ("failed", dict(failed_at=past)),
            ("recent", dict(delivered_at=datetime.now(UTC))),
            ("old", dict(delivered_at=past)),
        ]:
            db.add(OutboxEvent(kind=kind, payload={}, **fields))
        await db.flush()
        await prune(db, 7)
        assert set(await db.scalars(select(OutboxEvent.kind))) == {
            "pending",
            "failed",
            "recent",
        }


async def test_unavailable_database_is_sanitized():
    from unittest.mock import MagicMock

    app = create_app()
    pool = MagicMock()
    pool.return_value.__aenter__.return_value.scalar.side_effect = OSError(
        "internal db host"
    )
    app.state.tenants = {"default": pool}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://test"
    ) as client:
        response = await client.get("/health/ready")
        assert response.status_code == 503 and "internal db host" not in response.text


async def test_production_startup_refuses_stale_database(
    isolated_sessions, monkeypatch
):
    from app.main import settings

    monkeypatch.setattr(settings, "ENV", "production")
    app = create_app()
    app.state.tenants = {"default": isolated_sessions}
    async with isolated_sessions.begin() as db:
        await db.execute(text("UPDATE alembic_version SET version_num='ab134a613c21'"))
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as error:
        async with app.router.lifespan_context(app):
            pytest.fail("incompatible application started")
    assert error.value.status_code == 503
