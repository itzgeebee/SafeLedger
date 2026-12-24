import json
import os
import subprocess
import tomllib
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import text

from app.domain.exceptions import AccountInactiveError, InvalidTransferError
from app.middleware.auth import CurrentUser
from app.schemas.transfer import TransferRequest
from app.tests.test_integrations import signed, wallets  # noqa: F401
from app.tests.test_p8 import command, import_core


@pytest.fixture
def core(monkeypatch):
    return import_core(monkeypatch)


async def snapshot(sessions):
    async with sessions.begin() as db:
        return (await db.execute(text("""
            select (select count(*) from journal), (select count(*) from ledger_entries),
            (select count(*) from idempotency_keys), (select count(*) from outbox_events),
            (select jsonb_object_agg(account_id,balance) from balances)
        """))).one()


@pytest.fixture
def payment(core, wallets):  # noqa: F811
    http, _, a, b = wallets
    return http, replace(command(core), actor=a, source=a, destination=b)


async def post(sessions, cmd, scope="transfers:write"):
    from app.embedded import PostgresStore

    async with sessions.begin() as db:
        return await PostgresStore(
            db, CurrentUser(user_id=str(cmd.actor), scopes=[scope]), cmd.tenant
        ).post(cmd)


async def test_inactive_fee(payment, isolated_sessions):
    http, cmd = payment
    prior = await post(isolated_sessions, cmd)
    async with isolated_sessions.begin() as db:
        await db.execute(
            text("update accounts set is_active=false where account_type='SYSTEM'")
        )
    before = await snapshot(isolated_sessions)
    assert await post(isolated_sessions, cmd) == prior
    response = await http.post(
        "/api/v1/transfers",
        headers={**signed(cmd.actor), "Idempotency-Key": "new-http"},
        json=dict(
            source_account_id=str(cmd.source),
            destination_account_id=str(cmd.destination),
            amount="1",
            fee_amount="0.01",
            currency="NGN",
        ),
    )
    assert response.status_code == 400
    with pytest.raises(AccountInactiveError):
        await post(isolated_sessions, replace(cmd, key="new-host"))
    assert await snapshot(isolated_sessions) == before


async def test_fee_collision(payment, isolated_sessions):
    _, cmd = payment
    async with isolated_sessions.begin() as db:
        fee = await db.scalar(
            text("select id from accounts where account_type='SYSTEM'")
        )
    before = await snapshot(isolated_sessions)
    for field in ("destination", "source"):
        with pytest.raises(InvalidTransferError):
            await post(isolated_sessions, replace(cmd, **{field: fee}), "admin")
    assert await snapshot(isolated_sessions) == before


def test_money(core):
    cmd = command(core)
    for amount, fee in [
        ("1", "-0.00"),
        ("1.000", "0"),
        ("9999999999999999.99", "0.01"),
        ("1", "0.001"),
    ]:
        with pytest.raises(ValueError):
            replace(cmd, amount=Decimal(amount), fee=Decimal(fee))
        with pytest.raises(ValueError):
            TransferRequest(
                source_account_id=cmd.source,
                destination_account_id=cmd.destination,
                amount=amount,
                fee_amount=fee,
                currency="NGN",
            )


async def test_capabilities(core):
    from app.embedded import PostgresStore

    engine = core.Engine(core.MemoryStore())
    cmd = command(core)
    assert (await engine.post(cmd)).transfer == cmd
    with pytest.raises(core.UnsupportedCapability):
        await engine.lookup(cmd)
    with pytest.raises(core.UnsupportedCapability):
        engine.holds()
    store = PostgresStore(None, None, "default")
    assert isinstance(store, core.RecoveryStore)
    assert core.Engine(store).holds() is store

    class Broken(core.MemoryStore):
        async def lookup(self, c):
            return core.Receipt(uuid4(), replace(c, key="other"))

    with pytest.raises(core.InvalidConfirmation):
        await core.Engine(Broken()).lookup(cmd)


def test_record_contract(core, tmp_path):
    from jsonschema import Draft202012Validator
    from safeledger_engine.records import decode, encode

    cases = json.loads(Path("contracts/transfer-v1.json").read_text())
    schema = json.loads(Path("contracts/transfer-v1.schema.json").read_text())
    Draft202012Validator.check_schema(schema)
    validator = Draft202012Validator(schema)
    for record in cases["valid"]:
        validator.validate(record)
        assert encode(decode(record)) == record
    for patch in cases["invalid"]:
        record = cases["valid"][0] | patch
        assert not validator.is_valid(record)
        with pytest.raises(ValueError):
            decode(record)
    for patch in cases["semantic"]:
        with pytest.raises(ValueError):
            decode(cases["valid"][0] | patch)
    if os.environ.get("P6_NODE"):
        subprocess.run(["bash", "ci/node.sh", str(tmp_path)], check=True)
        subprocess.run(
            [
                "node",
                "--input-type=module",
                "-e",
                """
import assert from 'node:assert/strict'
import {parseTransfer} from 'safeledger-reference'
import fs from 'node:fs'
const {valid,invalid,semantic}=JSON.parse(fs.readFileSync(0,'utf8'))
for(const record of valid) assert.deepEqual(parseTransfer(record),record)
for(const patch of [...invalid,...semantic]) assert.throws(()=>parseTransfer({...valid[0],...patch}))
""",
            ],
            cwd=tmp_path,
            input=json.dumps(cases),
            text=True,
            check=True,
        )


async def test_persisted_effects(core, tmp_path, payment, isolated_sessions):
    import sqlite3

    from safeledger_engine.conformance import exercise_effects

    from app.embedded import PostgresStore
    from app.tests.test_p10 import local

    cmd, store = local(core, tmp_path)

    async def rows():
        with sqlite3.connect(store.path) as db:
            return db.execute(
                "select account,minor from journal order by account"
            ).fetchall()

    await exercise_effects(store.post, store.lookup, cmd, rows, store.fee_account)
    _, cmd = payment
    async with isolated_sessions.begin() as db:
        fee = await db.scalar(
            text("select id from accounts where account_type='SYSTEM'")
        )

    async def entries():
        async with isolated_sessions.begin() as db:
            return (
                await db.execute(
                    text(
                        """select account_id::text, (case when entry_type='DEBIT' then -amount else amount end * 100)::bigint from ledger_entries join journal using(transaction_id) where operation='transfer'"""
                    )
                )
            ).all()

    async def lookup(c):
        async with isolated_sessions.begin() as db:
            return await PostgresStore(
                db,
                CurrentUser(user_id=str(c.actor), scopes=["transfers:read"]),
                "default",
            ).lookup(c)

    await exercise_effects(
        lambda c: post(isolated_sessions, c), lookup, cmd, entries, fee
    )


async def test_host_drill(isolated_sessions):
    from ci.pilot import seed, verify_workers

    await seed(isolated_sessions)
    assert await verify_workers(isolated_sessions) > 0


def test_release_boundary():
    from app.main import app

    versions = [
        tomllib.loads((Path(p) / "pyproject.toml").read_text())["project"]["version"]
        for p in (".", "engine", "postgres", "sdk/python")
    ]
    assert set(versions + [app.version]) == {"0.5.0.dev0"}
    assert (
        json.loads(Path("sdk/typescript/package.json").read_text())["version"]
        == "0.5.0-dev.0"
    )
    subprocess.run(["bash", "-n", "ci/upgrade.sh"], check=True)


async def test_locked_fee_state(payment, isolated_sessions):
    from sqlalchemy import select

    from app.embedded import PostgresStore
    from app.models import Account

    _, cmd = payment
    async with isolated_sessions.begin() as db:
        cached = await db.scalar(select(Account).filter_by(account_type="SYSTEM"))
        assert cached.is_active
        async with isolated_sessions.begin() as writer:
            await writer.execute(
                text("update accounts set is_active=false where account_type='SYSTEM'")
            )
        store = PostgresStore(
            db,
            CurrentUser(user_id=str(cmd.actor), scopes=["transfers:write"]),
            cmd.tenant,
        )
        with pytest.raises(AccountInactiveError):
            await store.post(cmd)


async def test_reversal_and_rollback(core, payment, isolated_sessions):
    from app.embedded import PostgresStore
    from app.services.reversal_services import ReversalService

    _, cmd = payment
    actor = CurrentUser(
        user_id=str(cmd.actor),
        scopes=["transfers:read", "transfers:write", "transfers:reverse"],
    )
    before = await snapshot(isolated_sessions)
    async with isolated_sessions.begin() as db:
        await PostgresStore(db, actor, "default").post(cmd)
        await db.rollback()
    assert await snapshot(isolated_sessions) == before
    first = await post(isolated_sessions, cmd)
    async with isolated_sessions.begin() as db:
        service = ReversalService(db, actor=actor)
        reversed_tx = await service.execute(
            original_transaction_id=first.transaction_id, idempotency_key="reverse"
        )
    after = await snapshot(isolated_sessions)
    async with isolated_sessions.begin() as db:
        assert (
            await ReversalService(db, actor=actor).execute(
                original_transaction_id=first.transaction_id, idempotency_key="reverse"
            )
            == reversed_tx
        )
        engine = core.Engine(PostgresStore(db, actor, "default"))
        assert await engine.lookup(cmd) == await engine.post(cmd) == first
    assert await snapshot(isolated_sessions) == after
    assert after[0] == before[0] + 2 and after[1] == before[1] + 6


async def test_expired_capture(core, payment, isolated_sessions):
    import asyncio
    from datetime import UTC, datetime, timedelta

    from app.domain.exceptions import HoldStateError
    from app.embedded import PostgresStore

    _, cmd = payment
    actor = CurrentUser(
        user_id=str(cmd.actor), scopes=["transfers:write", "transfers:read"]
    )
    async with isolated_sessions.begin() as db:
        holds = core.Engine(PostgresStore(db, actor, "default")).holds()
        hold = await holds.reserve(
            cmd.source,
            cmd.destination,
            cmd.amount,
            cmd.currency,
            key="expires",
            expires_at=datetime.now(UTC) + timedelta(seconds=1),
        )
        part = await holds.capture(hold.id, Decimal("1"), key="part")
    before = await snapshot(isolated_sessions)
    await asyncio.sleep(1.1)
    async with isolated_sessions.begin() as db:
        holds = core.Engine(PostgresStore(db, actor, "default")).holds()
        assert (await holds.hold(hold.id)).status == "expired"
        assert await holds.receipt("part", hold_id=hold.id) == part
        with pytest.raises(HoldStateError):
            await holds.capture(hold.id, Decimal("1"), key="late")
    assert await snapshot(isolated_sessions) == before
