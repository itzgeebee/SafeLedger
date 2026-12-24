import asyncio
import os
import subprocess
import sys
from dataclasses import FrozenInstanceError, replace
from decimal import Decimal, localcontext
from uuid import uuid4

import httpx
import pytest
from safeledger import Client
from sqlalchemy import text

from app.tests.test_integrations import wallets  # noqa: F401
from app.tests.test_payments import owner


def test_standalone_core():
    subprocess.run(
        [
            sys.executable,
            "-I",
            "-S",
            "-c",
            "import sys; sys.path.insert(0,'engine'); from safeledger_engine import Engine, Transfer",
        ],
        check=True,
        env={"PATH": os.environ["PATH"]},
    )


def import_core(monkeypatch):
    monkeypatch.syspath_prepend("engine")
    import safeledger_engine

    return safeledger_engine


def command(core):
    return core.Transfer(
        tenant="default",
        actor=uuid4(),
        key="order-1",
        source=uuid4(),
        destination=uuid4(),
        currency="NGN",
        amount=Decimal("8.99"),
        fee=Decimal("1.02"),
    )


def test_plan(monkeypatch):
    core = import_core(monkeypatch)
    cmd = command(core)
    with localcontext() as ctx:
        ctx.prec = 2
        lines = cmd.lines
        assert [(x.account, x.minor) for x in lines] == [
            (cmd.source, -1001),
            (cmd.destination, 899),
            (None, 102),
        ]
    with pytest.raises(FrozenInstanceError):
        lines[0].minor = 0
    for change in (
        dict(source=cmd.destination),
        dict(amount=1.2),
        dict(currency="US1"),
        dict(amount=Decimal("0.001")),
        dict(fee=Decimal("-1")),
        dict(amount=Decimal("NaN")),
        dict(amount=Decimal("9999999999999999.99")),
    ):
        with pytest.raises(ValueError):
            replace(cmd, **change)


async def test_port(monkeypatch):
    core = import_core(monkeypatch)
    cmd = command(core)

    class WrongStore:
        async def post(self, transfer):
            return core.Receipt(uuid4(), replace(transfer, key="other"))

    with pytest.raises(core.InvalidConfirmation):
        await core.Engine(WrongStore()).post(cmd)
    for key in ("", " key", "key\n", "x" * 129):
        with pytest.raises(ValueError):
            replace(cmd, key=key)


async def test_conformance(monkeypatch):
    core = import_core(monkeypatch)
    cmd = command(core)
    engine = core.Engine(core.MemoryStore())
    receipt = await exercise_store(core, engine.post, cmd)
    for change in (dict(actor=uuid4()), dict(tenant="west")):
        assert (
            await engine.post(replace(cmd, **change))
        ).transaction_id != receipt.transaction_id


async def exercise_store(core, submit, cmd):
    receipts = await asyncio.gather(*(submit(cmd) for _ in range(6)))
    assert len(set(receipts)) == 1
    with pytest.raises(core.Conflict):
        await submit(replace(cmd, amount=Decimal("8.98")))
    assert await submit(cmd) == receipts[0]
    return receipts[0]


async def test_postgres_contract(monkeypatch, wallets, isolated_sessions):
    core = import_core(monkeypatch)
    from app.embedded import PostgresStore

    _, _, a, b = wallets
    cmd = replace(command(core), actor=a, source=a, destination=b)

    async def submit(transfer):
        async with isolated_sessions.begin() as db:
            return await core.Engine(PostgresStore(db, owner(a), "default")).post(
                transfer
            )

    receipt = await exercise_store(core, submit, cmd)
    async with isolated_sessions.begin() as db:
        assert await db.scalar(text("select count(*) from journal")) == 2
        assert await db.scalar(text("select count(*) from outbox_events")) == 2
        rows = (
            await db.execute(
                text(
                    "select account_id,currency,entry_type,amount from ledger_entries where transaction_id=:id"
                ),
                {"id": receipt.transaction_id},
            )
        ).all()
        from safeledger_engine.conformance import assert_posting

        fee = await db.scalar(
            text(
                "select id from accounts where account_type='SYSTEM' and currency='NGN'"
            )
        )
        assert_posting(cmd, fee, rows)


async def test_embedded(monkeypatch, wallets, isolated_sessions):
    core = import_core(monkeypatch)
    from app.embedded import PostgresStore

    _, _, a, b = wallets
    cmd = replace(command(core), actor=a, source=a, destination=b, fee=Decimal("0"))
    async with isolated_sessions() as db:
        engine = core.Engine(PostgresStore(db, owner(a), tenant="default"))
        with pytest.raises(RuntimeError):
            await engine.post(cmd)
        async with db.begin():
            for change in (dict(actor=b), dict(tenant="west")):
                with pytest.raises(PermissionError):
                    await engine.post(replace(cmd, **change))
            await db.execute(text("create table p8_order (id int)"))
            await engine.post(cmd)
            await db.rollback()
        async with db.begin():
            assert not await db.scalar(text("select to_regclass('p8_order')"))
            for table, count in (
                ("journal", 1),
                ("outbox_events", 1),
                ("audit_logs", 0),
                ("idempotency_keys", 0),
            ):
                assert await db.scalar(text(f"select count(*) from {table}")) == count
            receipt = await engine.post(cmd)
        async with db.begin():
            assert await engine.post(cmd) == receipt
            assert await db.scalar(text("select count(*) from journal")) == 2


async def test_hold_recovery():
    uid = uuid4()
    data = dict(
        id=str(uid),
        source_account_id=str(uuid4()),
        destination_account_id=str(uuid4()),
        amount="10.00",
        currency="NGN",
        captured_amount="3.00",
        remaining_amount="7.00",
        created_at="2026-01-01T00:00:00Z",
        status="reserved",
    )
    transport = httpx.MockTransport(lambda req: httpx.Response(200, json=data))
    async with Client("https://ledger.test", "sl_test", transport=transport) as client:
        assert (await client.hold(uid))["remaining_amount"] == 7
        for change in (
            dict(id=str(uuid4())),
            dict(remaining_amount="8.00"),
            dict(status="captured", remaining_amount="0"),
        ):
            original = data.copy()
            data.update(change)
            with pytest.raises(ValueError):
                await client.hold(uid)
            data.update(original)


async def test_preflight(isolated_sessions):
    from app.preflight import inspect_tenant

    async with isolated_sessions() as db:
        assert await inspect_tenant(db, "default")
        assert not db.in_transaction()
        assert not await inspect_tenant(db, "other")
        async with db.begin():
            await db.execute(text("update alembic_version set version_num='stale'"))
        assert not await inspect_tenant(db, "default")


async def test_preflight_redaction(monkeypatch, capsys):
    from app.preflight import main

    monkeypatch.setenv(
        "TENANT_DATABASES", '{"West":"postgresql+asyncpg://user:private@host/db"}'
    )
    assert await main() == 2
    assert "private" not in capsys.readouterr().out
