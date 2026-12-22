"""Posting and authorization regressions against the migrated schema."""

from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError

from app.domain.exceptions import IdempotencyKeyConflictError, UnauthorizedActionError
from app.infrastructure.repositories.idempotency_repo import IdempotencyRepository
from app.main import create_app, settings
from app.middleware.auth import CurrentUser, create_access_token
from app.models import Account, LedgerEntry
from app.models.ledger_entry import Journal
from app.schemas.transfer import TransferRequest
from app.services.accounts_service import AccountsService
from app.services.balance_service import BalanceService
from app.services.reversal_services import ReversalService
from app.services.transfer_service import TransferService


async def funded_accounts(session, ids=None):
    sender, recipient, settlement, fees = ids or [uuid4() for _ in range(4)]
    for account_id, kind in [
        (sender, "USER"),
        (recipient, "USER"),
        (settlement, "SETTLEMENT"),
        (fees, "SYSTEM"),
    ]:
        session.add(
            Account(
                id=account_id,
                account_type=kind,
                currency="NGN",
                owner_id=str(account_id) if kind == "USER" else None,
            )
        )
    await session.flush()
    # Simulate a historical balanced posting with no balance cache.
    opening = uuid4()
    session.add(Journal(transaction_id=opening, operation="opening", entry_count=2))
    await session.flush()
    for account_id, side in [(sender, "CREDIT"), (settlement, "DEBIT")]:
        session.add(
            LedgerEntry(
                transaction_id=opening,
                account_id=account_id,
                amount=Decimal("100.00"),
                currency="NGN",
                entry_type=side,
            )
        )
    await session.flush()
    return sender, recipient


@pytest.mark.asyncio
async def test_first_debit_preserves_uncached_opening_balance(db_session):
    sender, recipient = await funded_accounts(db_session)
    balances = BalanceService(db_session)
    assert await balances.get_balance(sender, "NGN") == Decimal("100")
    request = TransferRequest(
        source_account_id=sender,
        destination_account_id=recipient,
        currency="NGN",
        amount="60.00",
    )
    await TransferService(
        db_session, actor=CurrentUser(user_id=str(sender), scopes=["transfers:write"])
    ).execute(payload=request, idempotency_key=str(uuid4()))
    expected = await balances._calculate_from_ledger(sender, "NGN")
    assert expected == Decimal("40")
    assert await balances.get_balance(sender, "NGN") == expected


@pytest.mark.asyncio
async def test_numeric_input_is_rejected_or_posts_balanced_entries(db_session):
    sender, recipient = await funded_accounts(db_session)
    try:
        request = TransferRequest(
            source_account_id=sender,
            destination_account_id=recipient,
            currency="NGN",
            amount=1.005,
            fee_amount=0.005,
        )
    except ValidationError:
        return  # Preferred policy for a two-decimal currency.
    response = await TransferService(
        db_session, actor=CurrentUser(user_id=str(sender), scopes=["transfers:write"])
    ).execute(payload=request, idempotency_key=str(uuid4()))
    rows = (
        await db_session.scalars(
            select(LedgerEntry).where(
                LedgerEntry.transaction_id == response.transaction_id
            )
        )
    ).all()
    debits = sum(row.amount for row in rows if row.entry_type == "DEBIT")
    credits = sum(row.amount for row in rows if row.entry_type == "CREDIT")
    assert debits > 0
    assert debits == credits


@pytest.mark.parametrize("amount", [1.005, "1.005", Decimal("1.005")])
@pytest.mark.parametrize("field", ["amount", "fee_amount"])
def test_reject_subcent_values(field, amount):
    data = dict(
        source_account_id=uuid4(),
        destination_account_id=uuid4(),
        amount=1,
        currency="NGN",
    )
    data[field] = amount
    with pytest.raises(ValidationError):
        TransferRequest(**data)


@pytest.mark.parametrize(
    "env,enabled,visible",
    [("production", True, False), ("development", False, False), ("test", True, True)],
)
async def test_simulation_requires_explicit_local_opt_in(
    monkeypatch, env, enabled, visible, db_engine
):
    monkeypatch.setattr(settings, "ENV", env)
    monkeypatch.setattr(settings, "ENABLE_SIMULATION", enabled)
    from sqlalchemy.ext.asyncio import async_sessionmaker

    app = create_app()
    app.state.tenants = {"default": async_sessionmaker(db_engine)}
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post("/api/v1/webhooks/simulate-pay-in", json={})
    assert response.status_code == (422 if visible else 404)


async def test_owner_boundary_and_replay(db_session):
    src, dst = await funded_accounts(db_session)
    owner = CurrentUser(user_id=str(src), scopes=["transfers:write"])
    other = CurrentUser(user_id=str(dst), scopes=["transfers:write"])
    account_service = AccountsService(db_session, actor=other)
    for attempt in [
        lambda: account_service.get_account(src),
        lambda: account_service.get_account_balance(src, "NGN"),
        lambda: account_service.get_accounts_by_owner(str(src)),
        lambda: account_service.deactivate_account(src),
        lambda: account_service.create_account(
            owner_id=str(src), currency="USD", account_type="USER"
        ),
    ]:
        with pytest.raises(UnauthorizedActionError):
            await attempt()
    request = TransferRequest(
        source_account_id=src,
        destination_account_id=dst,
        amount="10",
        currency="NGN",
        reference="invoice",
    )
    service = TransferService(db_session, actor=owner)
    first = await service.execute(payload=request, idempotency_key="shared")
    assert await service.execute(payload=request, idempotency_key="shared") == first
    with pytest.raises(UnauthorizedActionError):
        await TransferService(db_session, actor=other).execute(
            payload=request, idempotency_key="shared"
        )
    back = request.model_copy(
        update={"source_account_id": dst, "destination_account_id": src}
    )
    second = await TransferService(db_session, actor=other).execute(
        payload=back, idempotency_key="shared"
    )
    assert first.transaction_id != second.transaction_id
    header = await db_session.get(Journal, first.transaction_id)
    assert (header.actor_id, header.reference) == (str(src), "invoice")
    with pytest.raises(UnauthorizedActionError):
        await ReversalService(db_session, actor=owner).execute(
            original_transaction_id=first.transaction_id, idempotency_key="reverse"
        )


async def test_infrastructure_and_legacy_keys(db_session):
    src, dst = await funded_accounts(db_session)
    settlement = await db_session.scalar(
        select(Account.id).where(
            Account.account_type == "SETTLEMENT", Account.currency == "NGN"
        )
    )
    actor = CurrentUser(user_id=str(src), scopes=["transfers:write"])
    service = TransferService(db_session, actor=actor)
    for a, b in [(src, settlement), (settlement, dst)]:
        req = TransferRequest(
            source_account_id=a, destination_account_id=b, amount="1", currency="NGN"
        )
        with pytest.raises(UnauthorizedActionError):
            await service.execute(payload=req, idempotency_key="blocked")
    await IdempotencyRepository(db_session).store_new(
        key="old", scope="transfer", payload={}
    )
    with pytest.raises(IdempotencyKeyConflictError):
        await service.execute(
            payload=TransferRequest(
                source_account_id=src,
                destination_account_id=dst,
                amount="1",
                currency="NGN",
            ),
            idempotency_key="old",
        )


async def test_reversal_and_reconciliation(db_session):
    src, dst = await funded_accounts(db_session)
    admin = CurrentUser(user_id="ops", scopes=["admin"])
    request = TransferRequest(
        source_account_id=src,
        destination_account_id=dst,
        currency="NGN",
        amount=10,
        fee_amount=1,
    )
    result = await TransferService(db_session, actor=admin).execute(
        payload=request, idempotency_key="post"
    )
    reverse = await ReversalService(db_session, actor=admin).execute(
        original_transaction_id=result.transaction_id, idempotency_key="void"
    )
    assert (
        await db_session.get(Journal, reverse.transaction_id)
    ).reversal_of == result.transaction_id
    await db_session.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
    check = text(Path("app/db/reconcile.sql").read_text())
    drift = {r.account_id for r in await db_session.execute(check)}
    assert src not in drift and dst not in drift
    await db_session.execute(
        text("UPDATE balances SET balance=1 WHERE account_id=:a"), dict(a=src)
    )
    assert src in {r.account_id for r in await db_session.execute(check)}


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE ledger_entries SET amount=1",
        "DELETE FROM journal",
        "TRUNCATE ledger_entries",
    ],
)
async def test_history_is_immutable(db_session, statement):
    await funded_accounts(db_session)
    await db_session.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
    with pytest.raises(IntegrityError, match="append-only"):
        await db_session.execute(text(statement))


async def test_deferred_balance_guard(db_session):
    src, dst = await funded_accounts(db_session)
    tx = uuid4()
    db_session.add(Journal(transaction_id=tx, operation="test", entry_count=2))
    await db_session.flush()
    for account, side, value in [(src, "DEBIT", 10), (dst, "CREDIT", 9)]:
        db_session.add(
            LedgerEntry(
                transaction_id=tx,
                account_id=account,
                entry_type=side,
                amount=value,
                currency="NGN",
            )
        )
    await db_session.flush()
    with pytest.raises(IntegrityError, match="unbalanced posting"):
        await db_session.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))


async def test_seed_is_repeatable(db_session):
    for _ in range(2):
        for stmt in Path("app/db/seed_accounts.sql").read_text().split(";"):
            if stmt.strip():
                await db_session.execute(text(stmt))
    assert (
        await db_session.scalar(
            text(
                "SELECT count(*) FROM accounts WHERE owner_id IS NULL AND currency='NGN'"
            )
        )
        == 2
    )


async def test_http_owner_denial(client, db_session):
    src, _ = await funded_accounts(db_session)
    headers = {"Authorization": "Bearer " + create_access_token("another-user")}
    response = await client.get(f"/api/v1/accounts/{src}", headers=headers)
    assert response.status_code == 403
