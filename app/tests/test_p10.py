import asyncio
import json
import sqlite3
from dataclasses import replace
from decimal import Decimal, localcontext
from uuid import uuid4

import pytest
from sqlalchemy import text

from app.tests.test_integrations import wallets  # noqa: F401
from app.tests.test_p8 import command, import_core


@pytest.fixture
def core(monkeypatch):
    return import_core(monkeypatch)


async def test_original_receipt(core):
    from safeledger_engine.conformance import exercise_replay

    cmd = command(core)
    for first in (core.Receipt(uuid4(), cmd), core.Receipt(None, cmd), None):
        replies = [first]
        stable = core.Receipt(uuid4(), cmd)

        async def submit(c):
            if c != cmd:
                raise core.Conflict()
            return replies.pop() if replies else stable

        with pytest.raises(AssertionError):
            await exercise_replay(submit, cmd)


def test_fee_route(core):
    from safeledger_engine.conformance import assert_posting

    cmd = command(core)
    for fee in (cmd.source, cmd.destination, None):
        rows = [
            (
                line.account or fee,
                "NGN",
                "DEBIT" if line.minor < 0 else "CREDIT",
                Decimal(abs(line.minor)) / 100,
            )
            for line in cmd.lines
        ]
        with pytest.raises(AssertionError):
            assert_posting(cmd, fee, rows)
    assert_posting(
        replace(cmd, fee=Decimal(0)),
        None,
        [
            (cmd.source, "NGN", "DEBIT", cmd.amount),
            (cmd.destination, "NGN", "CREDIT", cmd.amount),
        ],
    )


def test_record(core):
    from safeledger_engine.records import decode, encode

    cmd = replace(
        command(core),
        amount=Decimal("9999999999999999.99"),
        fee=Decimal(0),
        reference="order £",
    )
    with localcontext() as ctx:
        ctx.prec = 3
        data = json.loads(json.dumps(encode(cmd)))
        assert data["amount_minor"] == "999999999999999999"
        assert decode(data) == cmd
    for patch in [
        dict(version=True),
        dict(version=2),
        dict(extra=None),
        dict(actor="bad"),
        dict(fee_minor="1"),
        *(dict(amount_minor=v) for v in (1, 1.1, "01", "1e2", "-1", "１", None)),
    ]:
        with pytest.raises(ValueError):
            decode(data | patch)
    with pytest.raises(ValueError):
        encode(replace(cmd, fee=Decimal("-0")))


def local(core, tmp_path):
    from examples.sqlite_store import SQLiteStore

    cmd = command(core)
    fee = uuid4()
    path = tmp_path / "ledger.db"
    store = SQLiteStore(path, cmd.tenant, cmd.actor, fee)
    store.initialize(
        {
            cmd.source: (cmd.actor, "NGN", 1500),
            cmd.destination: (uuid4(), "NGN", 0),
            fee: (uuid4(), "NGN", 0),
        }
    )
    return cmd, store


async def test_persistent_replay(core, tmp_path):
    cmd, store = local(core, tmp_path)
    result = await store.post(cmd)
    again = replace(store)
    assert await again.lookup(cmd) == await again.post(cmd) == result
    with pytest.raises(core.Conflict):
        await again.post(replace(cmd, reference="changed"))
    with pytest.raises(PermissionError):
        await replace(store, tenant="elsewhere").lookup(cmd)
    other = uuid4()
    assert await replace(store, actor=other).lookup(replace(cmd, actor=other)) is None
    with sqlite3.connect(store.path) as db:
        assert db.execute("select count(*) from journal").fetchone() == (3,)


async def test_atomic_balances(core, tmp_path):
    cmd, store = local(core, tmp_path)
    other = uuid4()
    with pytest.raises(PermissionError):
        await replace(store, actor=other).post(replace(cmd, actor=other))
    with pytest.raises(ValueError):
        await store.post(replace(cmd, currency="USD"))
    with pytest.raises(ValueError):
        await replace(store, fee_account=cmd.destination).post(cmd)
    with sqlite3.connect(store.path) as db:
        db.execute(
            "CREATE TRIGGER fail BEFORE INSERT ON journal BEGIN SELECT RAISE(ABORT,'fail'); END"
        )
        with pytest.raises(sqlite3.IntegrityError):
            await store.post(cmd)
        assert await store.lookup(cmd) is None
        db.execute("DROP TRIGGER fail")
        results = await asyncio.gather(
            store.post(cmd),
            store.post(replace(cmd, key="other")),
            return_exceptions=True,
        )
        assert sum(isinstance(r, core.Receipt) for r in results) == 1
        assert sum(isinstance(r, ValueError) for r in results) == 1
        assert sorted(db.execute("select balance from accounts")) == [
            (102,),
            (499,),
            (899,),
        ]
        assert db.execute("select count(*) from receipts").fetchone() == (1,)


@pytest.fixture
def pg(core, wallets, tmp_path, monkeypatch):  # noqa: F811
    from ci.adapter import build

    build(tmp_path / "package")
    monkeypatch.syspath_prepend(str(tmp_path / "package"))
    import safeledger_postgres as adapter

    a, b = wallets[2:]
    actor = adapter.Actor(str(a), frozenset(["transfers:read", "transfers:write"]))
    return (
        adapter,
        actor,
        replace(command(core), actor=a, source=a, destination=b, fee=Decimal(0)),
    )


async def test_transfer_lookup(pg, isolated_sessions, core):
    adapter, actor, cmd = pg
    async with isolated_sessions.begin() as db:
        store = adapter.PostgresStore(db, actor, "default")
        assert await store.lookup(cmd) is None
        receipt = await store.post(cmd)
    async with isolated_sessions.begin() as db:
        await db.execute(text("SET TRANSACTION READ ONLY"))
        store = adapter.PostgresStore(
            db, replace(actor, scopes=frozenset(["transfers:read"])), "default"
        )
        assert await store.lookup(cmd) == receipt
        with pytest.raises(core.Conflict):
            await store.lookup(replace(cmd, reference="other"))
        with pytest.raises(PermissionError):
            await replace(store, actor=replace(actor, scopes=frozenset())).lookup(cmd)
        with pytest.raises(PermissionError):
            await store.lookup(replace(cmd, actor=uuid4()))
        with pytest.raises(PermissionError):
            await replace(store, tenant="other").lookup(replace(cmd, tenant="other"))
        assert await db.scalar(text("select count(*) from journal")) == 2
        assert (
            await db.scalar(
                text("select count(*) from idempotency_keys where key='order-1'")
            )
            == 1
        )

    async with isolated_sessions.begin() as db:
        for value in (None, "{}", "invalid"):
            await db.execute(
                text(
                    "update idempotency_keys set response_body=:value where key='order-1'"
                ),
                {"value": value},
            )
            with pytest.raises(core.InvalidConfirmation):
                await adapter.PostgresStore(db, actor, "default").lookup(cmd)


async def test_host_transaction(pg, isolated_sessions):
    adapter, actor, cmd = pg
    async with isolated_sessions.begin() as db:
        await db.execute(text("create table orders (id uuid)"))
    for fail in [True, False]:
        try:
            async with adapter.transaction(
                isolated_sessions, actor, "default"
            ) as store:
                receipt = await store.post(cmd)
                await store.db.execute(
                    text("insert into orders values (:id)"),
                    {"id": receipt.transaction_id},
                )
                if fail:
                    raise LookupError()
        except LookupError:
            assert fail
        async with isolated_sessions.begin() as db:
            assert await db.scalar(text("select id from orders")) == (
                None if fail else receipt.transaction_id
            )
            assert await db.scalar(text("select count(*) from journal")) == (
                1 if fail else 2
            )


async def test_first_write_race(pg, isolated_sessions, core, tmp_path):
    from safeledger_engine.conformance import exercise_contention

    adapter, actor, cmd = pg

    async def submit(c):
        async with isolated_sessions.begin() as db:
            return await adapter.PostgresStore(db, actor, "default").post(c)

    async def lookup(c):
        async with isolated_sessions.begin() as db:
            return await adapter.PostgresStore(db, actor, "default").lookup(c)

    await exercise_contention(submit, lookup, cmd)
    async with isolated_sessions.begin() as db:
        assert await db.scalar(text("select count(*) from journal")) == 2
    cmd, store = local(core, tmp_path)
    await exercise_contention(store.post, store.lookup, cmd)
    with sqlite3.connect(store.path) as db:
        assert db.execute("select count(*) from journal").fetchone() == (3,)
