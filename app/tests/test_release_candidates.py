"""Proposed behavior for SafeLedger 86143ae, outside the existing 235 tests.

Place in app/tests and run pytest app/tests/test_release_candidates.py against
a disposable PostgreSQL database using the project's migrated test fixtures.
The tests are expected to fail until the proposed contracts are implemented.
"""

import asyncio
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import func, select, text

from app.infrastructure.repositories.accounts_repo import AccountsRepository
from app.main import create_app
from app.middleware.auth import create_access_token
from app.models import AuditLog
from app.models.ledger_entry import Journal
from app.services.balance_service import BalanceService
from app.tests.test_posting_integrity import funded_accounts


@pytest.fixture
async def wallet(isolated_sessions):
    app = create_app()
    app.state.tenants = {"default": isolated_sessions}
    async with isolated_sessions.begin() as db:
        source, dest = await funded_accounts(db)
    token = create_access_token(str(source), ["transfers:write"])
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="https://test",
        headers={"Authorization": "Bearer " + token, "Idempotency-Key": "same"},
    ) as client:
        payload = dict(
            source_account_id=str(source),
            destination_account_id=str(dest),
            amount="60.00",
            fee_amount="1.00",
            currency="NGN",
        )
        yield client, payload


async def test_overlapping_retry_replays_the_winner(
    wallet, isolated_sessions, monkeypatch
):
    client, body = wallet
    # Force both first reads to precede account locking. Real PostgreSQL locks
    # and transactions still run normally after this synchronization point.
    barrier = asyncio.Barrier(2)
    lock = AccountsRepository.get_accounts_for_update

    async def together(self, ids):
        await asyncio.wait_for(barrier.wait(), 5)
        return await lock(self, ids)

    monkeypatch.setattr(AccountsRepository, "get_accounts_for_update", together)
    pair = await asyncio.gather(
        *(client.post("/api/v1/transfers", json=body) for _ in range(2))
    )
    async with isolated_sessions() as db:
        assert (
            await db.scalar(
                select(func.count())
                .select_from(Journal)
                .where(Journal.operation == "transfer")
            )
            == 1
        )
    assert sorted(r.status_code for r in pair) == [200, 200]
    assert pair[0].json()["transaction_id"] == pair[1].json()["transaction_id"]


async def test_numeric_format_is_not_a_payload_change(wallet):
    client, body = wallet
    a = await client.post("/api/v1/transfers", json=body)
    b = await client.post(
        "/api/v1/transfers", json=dict(body, amount="60", fee_amount="1")
    )
    assert a.status_code == b.status_code == 200
    assert a.json()["transaction_id"] == b.json()["transaction_id"]


async def test_retry_is_not_a_second_transfer_audit(wallet, isolated_sessions):
    client, body = wallet
    for _ in range(2):
        assert (await client.post("/api/v1/transfers", json=body)).status_code == 200
    async with isolated_sessions() as db:
        count = await db.scalar(
            select(func.count())
            .select_from(AuditLog)
            .where(AuditLog.action == "TRANSFER")
        )
        assert count == 1  # A separate replay action is fine.


async def test_reversal_preserves_principal_and_fee(wallet):
    client, body = wallet
    tx = (await client.post("/api/v1/transfers", json=body)).json()["transaction_id"]
    token = create_access_token("ops", ["transfers:reverse"])
    reversal = await client.post(
        f"/api/v1/transfers/{tx}/reversal", headers={"Authorization": "Bearer " + token}
    )
    assert reversal.status_code == 200
    data = reversal.json()
    assert (Decimal(data["amount"]), Decimal(data["fee_amount"])) == (60, 1)


async def test_stale_projection_cannot_authorize_an_overdraft(
    wallet, isolated_sessions
):
    from uuid import UUID

    client, body = wallet
    src = UUID(body["source_account_id"])
    async with isolated_sessions.begin() as db:
        assert await BalanceService(db)._calculate_from_ledger(src, "NGN") == 100
        await db.execute(
            text(
                "INSERT INTO balances(id,account_id,currency,balance) VALUES(gen_random_uuid(),:id,'NGN',150)"
            ),
            {"id": src},
        )
    result = await client.post(
        "/api/v1/transfers", json=dict(body, amount="120", fee_amount="0")
    )
    async with isolated_sessions() as db:
        assert await BalanceService(db)._calculate_from_ledger(src, "NGN") == 100
    assert 400 <= result.status_code < 500
