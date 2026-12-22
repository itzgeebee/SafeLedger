import asyncio
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from app.domain.exceptions import IdempotencyKeyConflictError, InsufficientFundsError
from app.middleware.auth import CurrentUser, create_access_token
from app.models import Hold, LedgerEntry, OutboxEvent
from app.schemas.hold import HoldRequest
from app.schemas.transfer import TransferRequest
from app.services.holds import HoldService
from app.services.reversal_services import ReversalService
from app.services.transfer_service import TransferService
from app.tests.test_posting_integrity import funded_accounts


def owner(src):
    return CurrentUser(user_id=str(src), scopes=["transfers:write"])


def headers(src, key="reserve"):
    token = create_access_token(str(src), scopes=["transfers:write"])
    return {"Authorization": f"Bearer {token}", "Idempotency-Key": key}


def terms(src, dst, amount="60.00"):
    return HoldRequest(
        source_account_id=src,
        destination_account_id=dst,
        amount=amount,
        currency="NGN",
        reference="order-42",
    )


async def test_reserve_capture_and_statement(client, db_session):
    src, dst = await funded_accounts(db_session)
    auth = headers(src)
    body = terms(src, dst).model_dump(mode="json")
    prefix = f"/api/v1/accounts/{src}"

    async def balances():
        response = await client.get(prefix + "/balance", headers=auth)
        assert response.status_code == 200, response.text
        data = response.json()
        return tuple(
            Decimal(data[k])
            for k in ("balance", "book_balance", "held_balance", "available_balance")
        )

    assert await balances() == (100, 100, 0, 100)
    first = await client.post("/api/v1/holds", headers=auth, json=body)
    assert first.status_code == 201, first.text
    path = "/api/v1/holds/" + first.json()["id"]
    assert (
        await client.post("/api/v1/holds", headers=auth, json=body)
    ).json() == first.json()
    assert (
        await client.post("/api/v1/holds", headers=auth, json={**body, "amount": "30"})
    ).status_code == 409
    assert (await client.get(path, headers=headers(dst))).status_code == 404
    assert (
        await client.post(path + "/capture", headers=headers(dst))
    ).status_code == 404
    assert await balances() == (100, 100, 60, 40)
    assert (
        len((await client.get(prefix + "/statement", headers=auth)).json()["entries"])
        == 1
    )
    captured = await client.post(path + "/capture", headers=auth)
    assert captured.status_code == 200, captured.text
    assert (
        await client.post(path + "/capture", headers=auth)
    ).json() == captured.json()
    assert (await client.post(path + "/release", headers=auth)).status_code == 409
    assert await balances() == (40, 40, 0, 40)
    assert (
        await client.get(prefix + "/statement", headers=headers(dst))
    ).status_code == 403
    page = (
        await client.get(prefix + "/statement", params={"limit": 1}, headers=auth)
    ).json()
    second = (
        await client.get(
            prefix + "/statement",
            params={"limit": 1, "cursor": page["next_cursor"]},
            headers=auth,
        )
    ).json()
    rows = page["entries"] + second["entries"]
    assert second["next_cursor"] is None and len({r["id"] for r in rows}) == 2
    debit = next(r for r in rows if r["entry_type"] == "DEBIT")
    assert debit["transaction_id"] == captured.json()["transaction_id"]
    assert debit["reference"] == "order-42" and debit["operation"] == "capture"
    assert (
        await client.get(
            prefix + "/statement", headers=auth, params={"end": "2000-01-01T00:00:00Z"}
        )
    ).json()["entries"] == []
    assert (
        await client.get(
            prefix + "/statement",
            headers=auth,
            params={"start": "2050-01-01T00:00:00Z"},
        )
    ).json()["entries"] == []
    assert (
        await client.get(
            f"/api/v1/accounts/{dst}/statement",
            headers=headers(dst),
            params={"cursor": debit["id"]},
        )
    ).status_code == 400
    events = list(
        await db_session.scalars(
            select(OutboxEvent).where(
                OutboxEvent.payload["hold_id"].astext == first.json()["id"]
            )
        )
    )
    assert sorted(e.kind for e in events) == ["hold.captured", "hold.reserved"]
    assert (
        await db_session.scalar(
            select(func.count())
            .select_from(OutboxEvent)
            .where(
                OutboxEvent.kind == "journal.posted",
                OutboxEvent.payload["transaction_id"].astext == debit["transaction_id"],
            )
        )
        == 1
    )


async def test_release_preserves_book_and_unblocks_fees(db_session):
    src, dst = await funded_accounts(db_session)
    service = HoldService(db_session, owner(src))
    hold = await service.reserve(terms(src, dst), "one")
    transfer = TransferService(db_session, actor=owner(src))
    payment = TransferRequest(**terms(src, dst, "40").model_dump(), fee_amount="1")
    with pytest.raises(InsufficientFundsError):
        await transfer.execute(payload=payment, idempotency_key="payment")
    result = await service.finish(hold.id, capture=False)
    assert result.status == "released" and result.transaction_id is None
    assert await service.finish(hold.id, capture=False) == result
    with pytest.raises(IdempotencyKeyConflictError):
        await service.finish(hold.id, capture=True)
    assert await service.balances.snapshot(src, "NGN") == (100, 0)
    await transfer.execute(payload=payment, idempotency_key="payment")
    assert await service.balances.snapshot(src, "NGN") == (59, 0)


async def test_reversal_respects_reserved_funds(db_session, client):
    src, dst = await funded_accounts(db_session)
    posted = await TransferService(db_session, actor=owner(src)).execute(
        payload=TransferRequest(**terms(src, dst).model_dump()),
        idempotency_key="original",
    )
    holds = HoldService(db_session, owner(dst))
    hold = await holds.reserve(terms(dst, src), "reserve")
    reversals = ReversalService(
        db_session, actor=CurrentUser(user_id="ops", scopes=["transfers:reverse"])
    )
    with pytest.raises(InsufficientFundsError):
        await reversals.execute(
            original_transaction_id=posted.transaction_id, idempotency_key="reverse"
        )
    await holds.finish(hold.id, capture=False)
    reversed_tx = await reversals.execute(
        original_transaction_id=posted.transaction_id, idempotency_key="reverse"
    )
    assert reversed_tx.status == "REVERSED"
    admin = {"Authorization": "Bearer " + create_access_token("ops", scopes=["admin"])}
    page = await client.get(f"/api/v1/accounts/{src}/statement", headers=admin)
    reversal = next(e for e in page.json()["entries"] if e["operation"] == "reversal")
    assert reversal["reversal_of"] == str(posted.transaction_id)
    assert reversal["transaction_id"] == str(reversed_tx.transaction_id)


async def test_competing_holds_and_capture(isolated_sessions):
    sessions = isolated_sessions
    async with sessions.begin() as db:
        src, dst = await funded_accounts(db)

    async def reserve(key):
        async with sessions.begin() as db:
            return await HoldService(db, owner(src)).reserve(terms(src, dst), key)

    results = await asyncio.gather(reserve("a"), reserve("b"), return_exceptions=True)
    assert sum(isinstance(r, InsufficientFundsError) for r in results) == 1
    hold = next(r for r in results if not isinstance(r, Exception))

    async def capture():
        async with sessions.begin() as db:
            return await HoldService(db, owner(src)).finish(hold.id, capture=True)

    a, b = await asyncio.gather(capture(), capture())
    assert a.transaction_id == b.transaction_id
    async with sessions.begin() as db:
        assert (
            await db.scalar(
                select(func.count())
                .select_from(LedgerEntry)
                .where(LedgerEntry.transaction_id == a.transaction_id)
            )
            == 2
        )


async def test_rollback_loses_hold_and_event(isolated_sessions):
    sessions = isolated_sessions
    async with sessions() as db:
        src, dst = await funded_accounts(db)
        await HoldService(db, owner(src)).reserve(terms(src, dst), "rollback")
        await db.rollback()
    async with sessions() as db:
        assert not await db.scalar(select(Hold))
        assert not await db.scalar(select(OutboxEvent))


async def test_direct_spend_races_reservation(isolated_sessions):
    sessions = isolated_sessions
    async with sessions.begin() as db:
        src, dst = await funded_accounts(db)

    async def run(reserve):
        async with sessions.begin() as db:
            if reserve:
                return await HoldService(db, owner(src)).reserve(
                    terms(src, dst), "hold"
                )
            return await TransferService(db, actor=owner(src)).execute(
                payload=TransferRequest(**terms(src, dst).model_dump()),
                idempotency_key="payment",
            )

    results = await asyncio.gather(run(True), run(False), return_exceptions=True)
    assert sum(isinstance(r, InsufficientFundsError) for r in results) == 1
    assert sum(isinstance(r, Exception) for r in results) == 1
    async with sessions() as db:
        book, held = await HoldService(db, owner(src)).balances.snapshot(src, "NGN")
        assert book - held == 40


async def test_capture_rollback_and_release_race(isolated_sessions):
    sessions = isolated_sessions
    async with sessions.begin() as db:
        src, dst = await funded_accounts(db)
        hold = await HoldService(db, owner(src)).reserve(terms(src, dst), "hold")
    async with sessions() as db:
        await HoldService(db, owner(src)).finish(hold.id, capture=True)
        await db.rollback()
    async with sessions() as db:
        assert (await db.get(Hold, hold.id)).status == "reserved"
        assert await db.scalar(select(func.count()).select_from(OutboxEvent)) == 2
        assert await HoldService(db, owner(src)).balances.snapshot(src, "NGN") == (
            100,
            60,
        )

    async def finish(capture):
        async with sessions.begin() as db:
            return await HoldService(db, owner(src)).finish(hold.id, capture=capture)

    results = await asyncio.gather(finish(True), finish(False), return_exceptions=True)
    assert sum(isinstance(r, IdempotencyKeyConflictError) for r in results) == 1
    winner = next(r for r in results if not isinstance(r, Exception))
    async with sessions() as db:
        expected = 40 if winner.status == "captured" else 100
        assert await HoldService(db, owner(src)).balances.snapshot(src, "NGN") == (
            expected,
            0,
        )


async def test_invalid_hold_requests(client, db_session):
    src, dst = await funded_accounts(db_session)
    payload = terms(src, dst).model_dump(mode="json")
    for changes, status in [
        ({"amount": "0.001"}, 422),
        ({"amount": "101"}, 400),
        ({"currency": "USD"}, 400),
        ({"destination_account_id": str(src)}, 400),
    ]:
        result = await client.post(
            "/api/v1/holds", json={**payload, **changes}, headers=headers(src)
        )
        assert result.status_code == status
    assert (
        await client.post("/api/v1/holds", json=payload, headers=headers(dst))
    ).status_code == 403
    assert not await db_session.scalar(
        select(Hold).where(Hold.source_account_id == src)
    )
