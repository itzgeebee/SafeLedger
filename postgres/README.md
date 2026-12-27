# SafeLedger PostgreSQL adapter

Keep an order and its wallet payment in the same PostgreSQL transaction. If saving the order fails, the payment rolls back too. A Python application can use this adapter directly without running an HTTP server for each write.

Use this package when your application can share the ledger database and transaction. For a separate service or a different application database, use [safeledger-client](https://pypi.org/project/safeledger-client/). To try the accounting example without a database, start with [safeledger-engine](https://pypi.org/project/safeledger-engine/).

## Prepare a test database

Use synthetic accounts and funds. Python 3.11+ is required. The adapter installs the matching engine, async SQLAlchemy, asyncpg and Pydantic.

```sh
python -m pip install safeledger-postgres==0.5.0.post1
python -c "from safeledger_postgres import Actor, transaction"
```

1. In a separate provisioning environment, check out [SafeLedger v0.5.0](https://github.com/itzgeebee/SafeLedger/releases/tag/v0.5.0). Follow the [database setup](https://github.com/itzgeebee/SafeLedger/blob/v0.5.0/docs/INTEGRATIONS.md) to apply Alembic migrations to a disposable PostgreSQL database. Verify revision `ce104890ab17` and the tenant binding. Installing the wheel leaves your database untouched.
2. Provision a funded test wallet owned by the caller, another wallet for the shop and a distinct active system fee account in NGN. Use the same currency throughout. The example assumes two fractional digits.
3. Route the authenticated tenant to its own database. Use a trusted server-side URL of the form `postgresql+asyncpg://user:password@host/database`. Keep credentials outside source code. Create one session factory per database and one transaction per request.

```python
import os
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

database = create_async_engine(os.environ["LEDGER_DATABASE_URL"])
sessions = async_sessionmaker(database, expire_on_commit=False)
```

## Save a book order and its payment

This is a host integration example. Supply a new mapped SQLAlchemy order with a writable UUID transaction_id field. Supply the authenticated user UUID, verified scopes, tenant name and wallet UUIDs from your host. Persist the order intent and stable key before the first attempt. The host must enforce unique order IDs as well as ledger idempotency.

```python
from decimal import Decimal
from safeledger_engine import Transfer
from safeledger_postgres import Actor, transaction

def prepare(user_id, scopes, tenant, source, shop, order_key):
    actor = Actor(str(user_id), frozenset(scopes))
    command = Transfer(
        actor=user_id, tenant=tenant, key=order_key,
        source=source, destination=shop, currency="NGN",
        amount=Decimal("10.00"), fee=Decimal("0.25"),
    )
    return actor, command

async def checkout(sessions, actor, tenant, command, order):
    async with transaction(sessions, actor, tenant) as store:
        receipt = await store.post(command)
        order.transaction_id = receipt.transaction_id
        store.db.add(order)
    return receipt

async def recover(sessions, actor, tenant, command):
    async with transaction(sessions, actor, tenant) as store:
        return await store.lookup(command)
```

The caller needs `transfers:write` for posting and `transfers:read` for recovery. Never accept scopes or tenant routing directly from a payment payload. A successful commit reduces the buyer’s wallet by ₦10.25, credits the shop ₦10.00 and records ₦0.25 in fees. Check that the order carries the returned transaction ID.

Let exceptions leave the context so the entire transaction rolls back. Return success only after the context exits. Already inside an async SQLAlchemy transaction? Use `PostgresStore(db, actor, tenant)` with the existing session and let the outer owner commit.

## What if the connection drops at commit?

Call recover in a fresh transaction with the original command. A matching receipt identifies the original posting even if a later entry reversed it. Check the current order state too. A missing result can mean the original request is still running. Keep the order pending, reconcile and retry only the same terms and key. Investigate conflicting terms before any further write.

## Reserve now and collect later

For a **different** order, the shop can reserve ₦10, ship ₦3 of goods and free ₦7. These operations typically occur in separate requests. Persist the hold ID and a unique key for each installment.

```python
async def reserve(sessions, actor, tenant, source, shop):
    async with transaction(sessions, actor, tenant) as store:
        hold = await store.reserve(source, shop, Decimal("10.00"),
                                   "NGN", key="book-18")
    return hold.id

async def ship(sessions, actor, tenant, hold_id):
    async with transaction(sessions, actor, tenant) as store:
        part = await store.capture(hold_id, Decimal("3.00"), key="book-18-1")
        await store.release(hold_id)
    return part
```

Use `await store.receipt("book-18-1", hold_id=hold_id)` for the saved capture response and `await store.hold(hold_id)` for current state. A release frees only the uncaptured amount.

## Operating responsibilities

The host must run maintenance and signed event delivery separately for each tenant. Check worker freshness, reconcile journal entries with balances and deduplicate events by ID at the receiver. A committed payment can still have a pending webhook. Test a forced order failure and verify both writes roll back before integration.

[Host guide](https://github.com/itzgeebee/SafeLedger/blob/v0.5.0/docs/P10.md) · [Operations](https://github.com/itzgeebee/SafeLedger/blob/v0.5.0/docs/OPERATION.md) · [Production readiness](https://github.com/itzgeebee/SafeLedger/issues/65)
