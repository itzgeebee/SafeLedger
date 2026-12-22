import asyncio
import hmac
import json
from datetime import timedelta

import httpx
from sqlalchemy import func, update

from app.models import OutboxEvent
from app.outbox import MAX_ATTEMPTS, deliver_one

URL = "https://receiver.invalid/events"
SECRET = b"test-only-signing-material-32-bytes"


async def seed(sessions):
    async with sessions.begin() as db:
        event = OutboxEvent(kind="hold.reserved", payload={"amount": "10.00"})
        db.add(event)
        await db.flush()
        return event.id


async def make_due(sessions, event_id):
    async with sessions.begin() as db:
        await db.execute(
            update(OutboxEvent)
            .where(OutboxEvent.id == event_id)
            .values(next_attempt=func.now() - timedelta(seconds=1))
        )


async def test_retry_preserves_signed_payload(isolated_sessions):
    sessions = isolated_sessions
    event_id = await seed(sessions)
    bodies = []

    def receive(request):
        data = (
            request.headers["X-SafeLedger-Timestamp"].encode() + b"." + request.content
        )
        assert hmac.compare_digest(
            request.headers["X-SafeLedger-Signature"],
            hmac.digest(SECRET, data, "sha256").hex(),
        )
        assert json.loads(request.content)["id"] == str(event_id)
        bodies.append(request.content)
        return httpx.Response(503 if len(bodies) == 1 else 204)

    async with httpx.AsyncClient(transport=httpx.MockTransport(receive)) as client:
        assert await deliver_one(sessions, client, URL, SECRET)
        assert not await deliver_one(sessions, client, URL, SECRET)
        await make_due(sessions, event_id)
        assert await deliver_one(sessions, client, URL, SECRET)
        assert not await deliver_one(sessions, client, URL, SECRET)
    assert bodies[0] == bodies[1]
    async with sessions() as db:
        event = await db.get(OutboxEvent, event_id)
        assert event.delivered_at and event.attempts == 2 and event.last_error is None


async def test_exhausted_attempts_are_visible(isolated_sessions):
    sessions = isolated_sessions
    event_id = await seed(sessions)

    def timeout(request):
        raise httpx.ReadTimeout("unavailable")

    async with httpx.AsyncClient(transport=httpx.MockTransport(timeout)) as client:
        for _ in range(MAX_ATTEMPTS):
            await make_due(sessions, event_id)
            assert await deliver_one(sessions, client, URL, SECRET)
        assert not await deliver_one(sessions, client, URL, SECRET)
    async with sessions() as db:
        item = await db.get(OutboxEvent, event_id)
        assert (
            item.failed_at
            and item.last_error == "ReadTimeout"
            and item.delivered_at is None
        )


async def test_workers_skip_active_leases_and_ignore_stale_results(isolated_sessions):
    sessions = isolated_sessions
    event_id = await seed(sessions)
    started = asyncio.Event()
    resume = asyncio.Event()

    async def receive(request):
        if not started.is_set():
            started.set()
            await resume.wait()
            return httpx.Response(500)
        return httpx.Response(200)

    async with httpx.AsyncClient(transport=httpx.MockTransport(receive)) as client:
        first = asyncio.create_task(deliver_one(sessions, client, URL, SECRET))
        try:
            await asyncio.wait_for(started.wait(), timeout=3)
            assert not await deliver_one(sessions, client, URL, SECRET)
            await make_due(sessions, event_id)
            assert await deliver_one(sessions, client, URL, SECRET)
        finally:
            resume.set()
            await first
    async with sessions() as db:
        item = await db.get(OutboxEvent, event_id)
        assert item.attempts == 2 and item.delivered_at and item.last_error is None
