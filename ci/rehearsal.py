"""Synthetic loopback workload. Launched only by ci/rehearse.sh in a private cluster."""

import asyncio
import hashlib
import hmac
import json
import os
import secrets
import socket
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import UUID

import httpx
import uvicorn
from fastapi import FastAPI, Request, Response
from sqlalchemy import text, update

from ci.recovery import percentiles
from ci.watch import Monitor, snapshot


def compare(expected, actual):
    for key in expected.keys() | actual.keys():
        if key not in expected or key not in actual or expected[key] != actual[key]:
            raise ValueError(f"Recovery mismatch in {key}")


def verify_inbox(expected, received):
    if not expected or expected != received:
        raise ValueError("Missing, foreign or altered delivery")


@asynccontextmanager
async def serve(app):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        server = uvicorn.Server(
            uvicorn.Config(app, access_log=False, log_level="error")
        )
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(15):
                while not server.started:
                    if task.done():
                        await task
                        raise RuntimeError("Startup failed")
                    await asyncio.sleep(0.02)
            yield f"http://127.0.0.1:{sock.getsockname()[1]}"
        finally:
            server.should_exit = True
            await task


async def seed(sessions, tenant, ids):
    from app.models import TenantBinding, User
    from app.tests.test_posting_integrity import funded_accounts
    from app.infrastructure.repositories.balance_repo import BalanceRepository

    async with sessions.begin() as db:
        await db.execute(update(TenantBinding).values(name=tenant))
        db.add(User(id=ids[0], email="pilot@example.com", password_hash="disabled"))
        await funded_accounts(db, ids)
        for account in ids:
            await BalanceRepository(db).initialize(account, "NGN")


async def exercise(origin, tenant, sessions, ids, phase, root, seconds):
    from app.maintenance import run
    from app.outbox import deliver_one
    from app.runtime import heartbeat
    from app.tests.test_integrations import issue, signed
    from safeledger import Client

    secret = secrets.token_bytes(32)
    receiver = FastAPI()
    pager = FastAPI()
    deliveries = []
    received = {}
    slow = tenant == "west"
    alert_log = []

    @receiver.post("/events")
    async def receive(request: Request):
        body = await request.body()
        stamp = request.headers["X-SafeLedger-Timestamp"]
        sig = hmac.digest(secret, stamp.encode() + b"." + body, "sha256").hex()
        if not hmac.compare_digest(sig, request.headers["X-SafeLedger-Signature"]):
            return Response(status_code=403)
        if slow:
            await asyncio.sleep(0.08)
        key = json.loads(body)["id"]
        digest = hashlib.sha256(body).hexdigest()
        if key in received and received[key][0] != digest:
            return Response(status_code=409)
        deliveries.append(key)
        received.setdefault(key, (digest, time.time()))
        # Simulate an acknowledgement lost after the receiver recorded the event.
        if len(deliveries) == 1 and slow:
            return Response(status_code=503)
        return Response(status_code=204)

    @pager.post("/alerts")
    async def alert(request: Request):
        alert_log.append(await request.json())
        return Response(status_code=204)

    done = asyncio.Event()

    async def worker(client, url):
        while True:
            async with sessions.begin() as db:
                await heartbeat(db, "outbox")
            if not await deliver_one(sessions, client, url, secret, tenant=tenant):
                if done.is_set():
                    async with sessions() as db:
                        if not await db.scalar(
                            text(
                                "select count(*) from outbox_events where delivered_at is null"
                            )
                        ):
                            return
                await asyncio.sleep(0.05)

    async def check_alerts(url):
        monitor = Monitor(root / (tenant + ".sqlite"))

        def send(event):
            httpx.post(url + "/alerts", json=event, trust_env=False).raise_for_status()

        async def sample():
            async with sessions() as db:
                result = await snapshot(db, tenant)
            await asyncio.to_thread(monitor.poll, tenant, result["alarms"], send)
            return result

        async with sessions.begin() as db:
            await heartbeat(db, "outbox")
        for clock, reason in [("outbox", "outbox"), ("reconcile", "maintenance")]:
            # Advance one fault at a time without waiting three minutes in CI.
            async with sessions.begin() as db:
                await db.execute(
                    text(
                        "update worker_health set seen_at=now()-interval '4 minutes' where name=:clock"
                    ),
                    {"clock": clock},
                )
            assert (await sample())["alarms"] == [reason]
            await sample()
            assert alert_log[-1]["reason"] == reason
            monitor.ack(alert_log[-1]["id"], "synthetic-responder")
            if clock == "outbox":
                async with sessions.begin() as db:
                    await heartbeat(db, "outbox")
            else:
                await run(sessions, tenant, once=True)
            assert not (await sample())["alarms"]
            assert alert_log[-1]["state"] == "resolved"
            assert alert_log[-1]["responder"] == "synthetic-responder"
        assert len(alert_log) == 4

    a, b = ids[:2]
    delays = []
    errors = []
    acknowledged = []
    async with (
        serve(receiver) as url,
        httpx.AsyncClient(base_url=origin, trust_env=False) as http,
    ):
        token = (await issue(http, signed(a, tenant=tenant)))["secret"]
        other = "default" if slow else "west"
        denied = await http.get(
            f"/api/v1/accounts/{a}/balance",
            headers={"Authorization": "Bearer " + token, "X-Tenant-ID": other},
        )
        assert denied.status_code in (401, 403)
        await run(sessions, tenant, once=True)
        if phase == "initial":
            async with serve(pager) as channel:
                await check_alerts(channel)

        workload_start = time.monotonic()

        async def timed(operation):
            start = time.perf_counter()
            try:
                result = await operation
                if isinstance(result, httpx.Response):
                    result.raise_for_status()
            except Exception as error:
                errors.append(type(error).__name__)
                print(
                    json.dumps(
                        dict(
                            tenant=tenant,
                            phase=phase,
                            api_error=errors[-1],
                            confirmed_requests=len(delays),
                        )
                    ),
                    flush=True,
                )
                raise
            delays.append((time.perf_counter() - start) * 1000)
            if seconds >= 15:
                await asyncio.sleep(1.5)
            return result

        async def submit():
            async with Client(origin, token, tenant=tenant) as api:
                start = time.monotonic()
                i = 0
                while True:
                    key = f"{phase}-{i}"
                    p = await timed(
                        api.transfer(a, b, "0.10", "NGN", key=key, reference=key)
                    )
                    acknowledged.append(p["transaction_id"])
                    async with sessions.begin() as db:
                        await db.execute(
                            text("insert into pilot_orders values (:key,:tx)"),
                            {"key": key, "tx": UUID(p["transaction_id"])},
                        )
                    assert (
                        await timed(
                            api.transfer(a, b, "0.10", "NGN", key=key, reference=key)
                        )
                        == p
                    )
                    assert await timed(api.receipt(key)) == p
                    hold = await timed(
                        api.reserve(a, b, "0.05", "NGN", key=key + "-hold")
                    )
                    part = await timed(
                        api.capture(hold["id"], amount="0.02", key=key + "-part")
                    )
                    await timed(api.release(hold["id"]))
                    assert (
                        await timed(api.capture_receipt(hold["id"], key + "-part"))
                        == part
                    )
                    headers = signed(a, tenant, ["transfers:reverse"])
                    headers["Idempotency-Key"] = key + "-reverse"
                    await timed(
                        http.post(
                            "/api/v1/transfers/" + p["transaction_id"] + "/reversal",
                            headers=headers,
                        )
                    )
                    await timed(api.balance(a))
                    i += 1
                    if time.monotonic() - start >= seconds:
                        break
                    if seconds < 15:
                        await asyncio.sleep(
                            max(0, seconds - (time.monotonic() - start))
                        )
                        break
            done.set()

        async with sessions() as db:
            prior = set(await db.scalars(text("select id from outbox_events")))
        async with asyncio.TaskGroup() as group:
            group.create_task(worker(http, url + "/events"))
            group.create_task(submit())

            async def maintain():
                while not done.is_set():
                    await run(sessions, tenant, once=True)
                    try:
                        await asyncio.wait_for(done.wait(), 5)
                    except TimeoutError:
                        pass

            group.create_task(maintain())
    await run(sessions, tenant, once=True)
    async with sessions() as db:
        sample = await snapshot(db, tenant)
        assert not sample["alarms"] and not sample["queued"]
        rows = await db.execute(
            text("""select o.id,kind,created_at,payload,
            extract(epoch from pg_xact_commit_timestamp(c.xmin))::float
            from outbox_events o join pilot_commit c using(id)
            where o.id != all(cast(:ids as uuid[]))"""),
            {"ids": list(prior) if phase != "initial" else []},
        )
        expected = {}
        lag = []
        for ident, kind, created, payload, stamp in rows:
            event = dict(
                id=str(ident), type=kind, created_at=created.isoformat(), data=payload
            )
            expected[str(ident)] = hashlib.sha256(
                json.dumps(event, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest()
            lag.append((received[str(ident)][1] - stamp) * 1000)
        verify_inbox(expected, {k: v[0] for k, v in received.items()})
        assert len(deliveries) - len(received) == int(slow)
        orders = dict(
            (
                await db.execute(
                    text(
                        "select id,posting::text from pilot_orders where id like :prefix"
                    ),
                    {"prefix": phase + "-%"},
                )
            ).all()
        )
        compare({f"{phase}-{i}": tx for i, tx in enumerate(acknowledged)}, orders)
        assert len(expected) == len(acknowledged) * 6 + int(phase == "initial")
        assert (
            await db.scalar(text("select count(*) from holds where status='reserved'"))
            == 0
        )
        assert await db.scalar(
            text("select count(*) from journal where transaction_id=any(:ids)"),
            {"ids": [UUID(k) for k in acknowledged]},
        ) == len(acknowledged)
    print(
        json.dumps(
            dict(
                phase=phase,
                sample=sample,
                requests=len(delays),
                api_ms=percentiles(delays),
                receipts=len(expected),
                webhook_ms=percentiles(lag),
                alerts=alert_log,
                duplicate_deliveries=len(deliveries) - len(received),
                elapsed_seconds=round(time.monotonic() - workload_start, 3),
                api_errors=len(errors),
                pending=sample["queued"],
            )
        ),
        flush=True,
    )


async def main(phase):
    from app.main import create_app

    root = Path(os.environ["PGHOST"])
    if not (root / "p13-fixture").is_file() or os.environ["ENV"] != "staging":
        raise RuntimeError("Use ci/rehearse.sh")
    app = create_app()
    ids = [UUID(int=i) for i in range(1, 5)]
    seconds = int(os.environ.get("P13_SECONDS", "30")) if phase == "initial" else 0
    if not 0 <= seconds <= 3600:
        raise ValueError("Invalid duration")
    if phase == "initial":
        for tenant, pool in app.state.tenants.items():
            await seed(pool, tenant, ids)
    async with serve(app) as origin, asyncio.timeout(seconds + 90):
        async with asyncio.TaskGroup() as group:
            for tenant, pool in app.state.tenants.items():
                group.create_task(
                    exercise(origin, tenant, pool, ids, phase, root, seconds)
                )


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Assertions required")
    asyncio.run(main(sys.argv[1]))
