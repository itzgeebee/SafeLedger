"""Bounded mixed-load and receiver recovery drill for ci.drill's synthetic database."""

import asyncio
from math import ceil
from time import perf_counter

import httpx
from sqlalchemy import text


def percentiles(values):
    ordered = sorted(values)
    return {
        f"p{p}": round(ordered[ceil(len(ordered) * p / 100) - 1], 2)
        for p in (50, 95, 99)
    }


async def exercise(sessions, src, dst, seconds):
    from app.engine import post
    from app.maintenance import reconcile
    from app.outbox import deliver_one
    from app.schemas.transfer import TransferRequest
    from app.services.balance_service import BalanceService
    from app.tests.test_payments import owner

    assert 1 <= seconds <= 3600
    start = perf_counter()
    latency = {"read": [], "write": []}
    seen = set()
    offline = True

    def receiver(request):
        if offline:
            return httpx.Response(503)
        event = request.headers["X-SafeLedger-Id"]
        assert event not in seen
        seen.add(event)
        return httpx.Response(204)

    async def worker(index):
        count = 0
        while perf_counter() - start < seconds:
            before = perf_counter()
            action = "read" if count % 2 else "write"
            async with sessions.begin() as db:
                if action == "write":
                    a, b = (src, dst) if count % 4 == 0 else (dst, src)
                    payload = TransferRequest(
                        source_account_id=a,
                        destination_account_id=b,
                        currency="NGN",
                        amount="0.01",
                    )
                    await post(db, owner(a), payload, f"load-{index}-{count}")
                else:
                    await BalanceService(db).snapshot(src, "NGN")
            latency[action].append(1000 * (perf_counter() - before))
            count += 1
            await asyncio.sleep(0.05)

    async with httpx.AsyncClient(transport=httpx.MockTransport(receiver)) as client:

        async def deliver():
            return await deliver_one(sessions, client, "https://receiver", b"drill")

        async def outage():
            for _ in range(5):
                assert await deliver()

        await asyncio.gather(outage(), *(worker(i) for i in range(4)))
        async with sessions() as db:
            assert (
                await db.scalar(
                    text(
                        "select count(*) from outbox_events where last_error='HTTP 503'"
                    )
                )
                == 5
            )
            backlog = await db.scalar(text("select count(*) from outbox_events"))
        print("Mixed load seconds", round(perf_counter() - start, 2), flush=True)
        for name, times in latency.items():
            print(name, len(times), "ms", percentiles(times), flush=True)
        offline = False
        recovery = perf_counter()
        async with asyncio.timeout(180):
            while len(seen) < backlog:
                if not await deliver():
                    await asyncio.sleep(0.1)
        print(
            "Drained",
            backlog,
            "events in",
            round(perf_counter() - recovery, 3),
            "seconds",
            flush=True,
        )
    async with sessions.begin() as db:
        assert not await db.scalar(
            text("select count(*) from outbox_events where delivered_at is null")
        )
        await db.execute(
            text("update balances set balance=balance+1 where account_id=:id"),
            {"id": src},
        )
    start = perf_counter()
    assert await reconcile(sessions, "default") == 1
    print("On-demand drift detection ms", round(1000 * (perf_counter() - start), 2))
    async with sessions.begin() as db:
        await db.execute(
            text("update balances set balance=balance-1 where account_id=:id"),
            {"id": src},
        )
    assert await reconcile(sessions, "default") == 0
