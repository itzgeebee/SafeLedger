import asyncio
import json
from datetime import timedelta
from decimal import Decimal
from uuid import UUID

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import func, select, update

from app.domain.exceptions import IdempotencyKeyConflictError
from app.infrastructure.repositories.balance_repo import BalanceRepository
from app.infrastructure.repositories.idempotency_repo import IdempotencyRepository
from app.maintenance import reconcile, run
from app.middleware.auth import create_access_token
from app.models import Account, AuditLog, Balance, Hold, OutboxEvent
from app.models.ledger_entry import Journal
from app.outbox import deliver_one
from app.schemas.hold import CaptureRequest
from app.services.balance_service import BalanceService
from app.services.holds import HoldService
from app.tests.test_outbox import SECRET, URL
from app.tests.test_payments import owner, terms
from app.tests.test_posting_integrity import funded_accounts
from app.tests.test_release_candidates import wallet as _wallet  # noqa: F401


async def test_self_transfer_rejected_before_posting(wallet, isolated_sessions):
    client, body = wallet
    for fee in ("0", "1"):
        result = await client.post(
            "/api/v1/transfers",
            json=dict(
                body, destination_account_id=body["source_account_id"], fee_amount=fee
            ),
        )
        assert result.status_code == 400
    async with isolated_sessions() as db:
        assert await db.scalar(select(func.count()).select_from(Journal)) == 1
        settlement = await db.scalar(
            select(Account.id).where(Account.account_type == "SETTLEMENT")
        )
    body.pop("destination_account_id")
    result = await client.post("/api/v1/transfers/external", json=body)
    assert result.status_code == 200 and result.json()["destination_account_id"] == str(
        settlement
    )


async def test_legacy_decimal_replay_preserves_terms(db_session):
    repo = IdempotencyRepository(db_session)
    old = dict(amount="60", fee_amount="1.0", reference="a")
    args = dict(key="legacy", scope="transfer:alice")
    await repo.store_new(**args, payload=old, response_body=json.dumps(old))
    current = dict(old, amount="60.00", fee_amount="1.00")
    assert await repo.validate_or_reuse(**args, payload=current)
    for changed in (dict(reference="b"), dict(amount="59.99"), dict(fee_amount="1.01")):
        with pytest.raises(IdempotencyKeyConflictError):
            await repo.validate_or_reuse(**args, payload={**current, **changed})


async def test_replay_audit_and_fee_restoration(wallet, isolated_sessions):
    client, body = wallet
    first = await client.post("/api/v1/transfers", json=body)
    tx = first.json()["transaction_id"]
    assert (await client.post("/api/v1/transfers", json=body)).json() == first.json()
    token = create_access_token("ops", ["transfers:reverse"])
    for _ in range(2):
        result = await client.post(
            f"/api/v1/transfers/{tx}/reversal",
            headers={"Authorization": "Bearer " + token},
        )
        assert result.status_code == 200
    async with isolated_sessions() as db:
        assert sorted(await db.scalars(select(AuditLog.action))) == [
            "REVERSAL",
            "REVERSAL_REPLAY",
            "TRANSFER",
            "TRANSFER_REPLAY",
        ]
        assert await db.scalar(
            select(Journal.reversal_of).where(
                Journal.transaction_id == UUID(result.json()["transaction_id"])
            )
        ) == UUID(tx)
        for account in await db.scalars(select(Account)):
            expected = {"SETTLEMENT": -100}.get(
                account.account_type,
                100 if str(account.id) == body["source_account_id"] else 0,
            )
            assert await BalanceService(db).snapshot(account.id, "NGN") == (expected, 0)


async def test_partial_replay_release_and_limits(wallet, isolated_sessions):
    client, body = wallet
    body.pop("fee_amount")
    hold = (await client.post("/api/v1/holds", json=body)).json()
    path = "/api/v1/holds/" + hold["id"]
    del client.headers["Idempotency-Key"]

    async def capture(amount, key=None):
        return await client.post(
            path + "/capture",
            json={"amount": amount},
            headers={"Idempotency-Key": key} if key else {},
        )

    assert (await capture("10")).status_code == 422
    first = await capture("10", "a")
    assert first.status_code == 200 and Decimal(first.json()["remaining_amount"]) == 50
    assert (await capture("11", "a")).status_code == 409
    assert (
        await client.post(path + "/capture", headers={"Idempotency-Key": "a"})
    ).status_code == 409
    assert (await capture("51", "b")).status_code == 400
    assert (await capture("20", "b")).status_code == 200
    src = UUID(body["source_account_id"])
    async with isolated_sessions() as db:
        assert await BalanceService(db).snapshot(src, "NGN") == (70, 30)
    released = (await client.post(path + "/release")).json()
    assert (
        released["status"] == "released" and Decimal(released["remaining_amount"]) == 0
    )
    assert (await capture("10.00", "a")).json() == first.json()
    assert (await capture("1", "c")).status_code == 409
    async with isolated_sessions() as db:
        assert await BalanceService(db).snapshot(src, "NGN") == (70, 0)


async def test_concurrent_partial_then_full(isolated_sessions):
    async with isolated_sessions.begin() as db:
        src, dst = await funded_accounts(db)
        hold = await HoldService(db, owner(src)).reserve(terms(src, dst), "hold")

    async def partial():
        async with isolated_sessions.begin() as db:
            return await HoldService(db, owner(src)).finish(
                hold.id, capture=True, key="a", request=CaptureRequest(amount="25")
            )

    a, b = await asyncio.gather(partial(), partial())
    assert a == b and a.remaining_amount == 35
    async with isolated_sessions.begin() as db:
        service = HoldService(db, owner(src))
        result = await service.finish(hold.id, capture=True)
        assert result.status == "captured" and result.captured_amount == 60
        assert await service.finish(hold.id, capture=True) == result
        assert await BalanceService(db).snapshot(src, "NGN") == (40, 0)
        assert (
            await db.scalar(
                select(func.count())
                .select_from(Journal)
                .where(Journal.operation == "capture")
            )
            == 2
        )


async def test_expiry_before_sweep_and_delivery(isolated_sessions):
    async with isolated_sessions.begin() as db:
        src, dst = await funded_accounts(db)
        service = HoldService(db, owner(src))
        request = terms(src, dst)
        request.expires_at = await db.scalar(
            select(func.clock_timestamp())
        ) + timedelta(seconds=1)
        hold = await service.reserve(request, "hold")
        await service.finish(
            hold.id, capture=True, key="a", request=CaptureRequest(amount="20")
        )
    async with isolated_sessions.begin() as db:
        await db.execute(select(func.pg_sleep(1.05)))
        service = HoldService(db, owner(src))
        assert await BalanceService(db).snapshot(src, "NGN") == (80, 0)
        assert (await service.reserve(request, "hold")).status == "expired"
        with pytest.raises(IdempotencyKeyConflictError):
            await service.finish(hold.id, capture=True)
    for _ in range(2):
        await run(isolated_sessions, "default", once=True)
    async with isolated_sessions() as db:
        assert (await db.get(Hold, hold.id)).status == "expired"
    events = []

    def receive(request):
        events.append(json.loads(request.content))
        return httpx.Response(204)

    async with httpx.AsyncClient(transport=httpx.MockTransport(receive)) as client:
        while await deliver_one(isolated_sessions, client, URL, SECRET):
            pass
    assert sorted(e["type"] for e in events if e["type"].startswith("hold.")) == [
        "hold.expired",
        "hold.partially_captured",
        "hold.reserved",
    ]
    expired = next(e["data"] for e in events if e["type"] == "hold.expired")
    assert (
        Decimal(expired["captured_amount"]) == 20
        and Decimal(expired["remaining_amount"]) == 0
    )


async def test_tenant_drift_alerts_and_recovery(isolated_sessions):
    async with isolated_sessions.begin() as db:
        src, _ = await funded_accounts(db)
        for account in await db.scalars(select(Account.id).with_for_update()):
            await BalanceRepository(db).initialize(account, "NGN")
        await db.execute(
            update(Balance).where(Balance.account_id == src).values(balance=500)
        )
    with pytest.raises(HTTPException):
        await run(isolated_sessions, "wrong", once=True)
    assert await asyncio.gather(
        *(reconcile(isolated_sessions, "default") for _ in range(2))
    ) == [1, 1]
    async with isolated_sessions.begin() as db:
        assert await BalanceRepository(db).get_balance(src, "NGN") == 500
        alert = (
            await db.scalars(
                select(OutboxEvent).where(OutboxEvent.kind == "balance.drift_detected")
            )
        ).one()
        assert alert.payload == dict(
            tenant="default",
            account_id=str(src),
            currency="NGN",
            ledger_balance="100.00",
            cached_balance="500.00",
        )
        await db.execute(
            update(Balance).where(Balance.account_id == src).values(balance=100)
        )
    assert await reconcile(isolated_sessions, "default") == 0
    assert await reconcile(isolated_sessions, "default") == 0
    async with isolated_sessions() as db:
        assert (
            await db.scalar(
                select(func.count())
                .select_from(OutboxEvent)
                .where(OutboxEvent.kind == "balance.drift_resolved")
            )
            == 1
        )
