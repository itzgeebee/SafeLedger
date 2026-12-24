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

    class Broken:
        async def lookup(self, c):
            return core.Receipt(uuid4(), replace(c, key="other"))

    with pytest.raises(core.InvalidConfirmation):
        await core.Engine(Broken()).lookup(cmd)


def test_record_contract(core, tmp_path):
    from safeledger_engine.records import decode, encode
    from jsonschema import Draft202012Validator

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
    from safeledger_engine.conformance import exercise_effects
    from app.embedded import PostgresStore
    from app.tests.test_p10 import local
    import sqlite3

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
    from ci.pilot import verify_workers
    from app.tests.test_posting_integrity import funded_accounts

    async with isolated_sessions.begin() as db:
        await funded_accounts(db)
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
