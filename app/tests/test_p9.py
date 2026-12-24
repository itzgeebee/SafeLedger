import asyncio
import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal, localcontext
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from safeledger import Client
from sqlalchemy import text

from app.middleware.auth import CurrentUser
from app.schemas.transfer import TransferRequest
from app.tests.test_integrations import signed, wallets  # noqa: F401
from app.tests.test_p8 import import_core


async def test_precision():
    data = dict(
        id=str(uuid4()),
        source_account_id=str(uuid4()),
        destination_account_id=str(uuid4()),
        currency="NGN",
        amount="100.00",
        captured_amount="0.01",
        created_at="2026-01-01T00:00:00Z",
        status="reserved",
    )
    async with Client(
        "https://ledger.test",
        "sl_test",
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json=data)),
    ) as client:
        for precision in (3, 28):
            with localcontext() as ctx:
                ctx.prec = precision
                data.update(status="reserved", remaining_amount="99.99")
                assert (await client.hold(data["id"]))["remaining_amount"] == Decimal(
                    "99.99"
                )
                data["remaining_amount"] = "100.00"
                with pytest.raises(ValueError):
                    await client.hold(data["id"])
                data.update(status="released", remaining_amount="0")
                assert (await client.hold(data["id"]))["remaining_amount"] == 0


async def test_terms(monkeypatch):
    core = import_core(monkeypatch)
    a, b = uuid4(), uuid4()
    async with Client(
        "https://ledger.test",
        "sl_test",
        transport=httpx.MockTransport(lambda r: pytest.fail("unexpected submission")),
    ) as client:
        for terms in json.loads(Path("contracts/scenario.json").read_text())[
            "invalidPayments"
        ]:
            with pytest.raises(ValueError):
                TransferRequest(source_account_id=a, destination_account_id=b, **terms)
            with pytest.raises(ValueError):
                core.Transfer(
                    actor=a,
                    tenant="default",
                    key="order",
                    source=a,
                    destination=b,
                    amount=Decimal(terms["amount"]),
                    currency=terms["currency"],
                    fee=Decimal(terms["fee_amount"]),
                )
            with pytest.raises(ValueError):
                await client.transfer(
                    a,
                    b,
                    terms["amount"],
                    terms["currency"],
                    key="order",
                    fee=terms["fee_amount"],
                )


def test_adapter(tmp_path):
    subprocess.run(
        [sys.executable, "ci/adapter.py", str(tmp_path / "dist")], check=True
    )
    subprocess.run(
        [
            sys.executable,
            "-c",
            "from safeledger_postgres import Actor,PostgresStore; import sys; assert 'fastapi' not in sys.modules",
        ],
        env={
            "PATH": os.environ["PATH"],
            "PYTHONPATH": os.pathsep.join(
                [str(tmp_path / "dist"), str(Path("engine").resolve())]
            ),
        },
        cwd=tmp_path,
        check=True,
    )


def test_misdirected_fee(monkeypatch):
    core = import_core(monkeypatch)
    from safeledger_engine.conformance import assert_posting

    from app.tests.test_p8 import command

    cmd = command(core)
    fee = uuid4()
    rows = [
        (cmd.source, "NGN", "DEBIT", Decimal("10.01")),
        (fee, "NGN", "CREDIT", cmd.amount),
        (cmd.destination, "NGN", "CREDIT", cmd.fee),
    ]
    with pytest.raises(AssertionError):
        assert_posting(cmd, fee, rows)


async def test_embedded_holds(wallets, isolated_sessions, monkeypatch):  # noqa: F811
    import_core(monkeypatch)
    from app.embedded import PostgresStore

    _, _, a, b = wallets
    async with isolated_sessions.begin() as db:
        store = PostgresStore(
            db,
            CurrentUser(user_id=str(a), scopes=["transfers:read", "transfers:write"]),
            "default",
        )
        hold = await store.reserve(a, b, Decimal("10"), "NGN", key="order")
        part = await store.capture(hold.id, Decimal("3"), key="part")
        assert part.remaining_amount == 7
        assert (await store.release(hold.id)).status == "released"
        assert await store.capture(hold.id, Decimal("3"), key="part") == part
        exp = await store.reserve(
            a,
            b,
            Decimal("1"),
            "NGN",
            key="expiry",
            expires_at=datetime.now(UTC) + timedelta(seconds=1),
        )
        await asyncio.sleep(1.1)
        assert (await store.hold(exp.id)).status == "expired"
        await db.rollback()
    async with isolated_sessions.begin() as db:
        assert await db.scalar(text("select count(*) from holds")) == 0
        assert await db.scalar(text("select count(*) from journal")) == 1


async def test_keyed_recovery(wallets, isolated_sessions):  # noqa: F811
    http, _, a, b = wallets
    path = "/api/v1/holds"

    def auth(key, user=a):
        return {**signed(user), "Idempotency-Key": key}

    res = await http.post(
        path,
        headers=auth("order"),
        json=dict(
            source_account_id=str(a),
            destination_account_id=str(b),
            currency="NGN",
            amount="10",
        ),
    )
    uid = res.json()["id"]
    capture = path + "/" + uid + "/capture"
    first = await http.post(capture, headers=auth("first"), json={"amount": "3"})
    assert first.status_code == 200
    await http.post(capture, headers=auth("second"), json={"amount": "2"})
    for url, key, remaining in [
        (path + "/receipt", "order", 5),
        (capture + "/receipt", "first", 7),
    ]:
        recovered = await http.get(url, headers=auth(key))
        assert recovered.status_code == 200
        assert recovered.headers["cache-control"] == "no-store"
        assert Decimal(recovered.json()["remaining_amount"]) == remaining
        for headers in [auth(key, b), auth("unknown")]:
            assert (await http.get(url, headers=headers)).status_code == 404
        assert (
            await http.get(
                url,
                headers={
                    **signed(a, scopes=["transfers:write"]),
                    "Idempotency-Key": key,
                },
            )
        ).status_code == 403
    assert (
        await http.post(capture, headers=auth("first"), json={"amount": "3"})
    ).json() == first.json()
    async with isolated_sessions.begin() as db:
        assert await db.scalar(text("select count(*) from journal")) == 3


def test_preview_clients():
    assert callable(Client.hold_receipt) and callable(Client.capture_receipt)


def test_upgrade_surface():
    from app.main import app
    from ci.versions import verify_versions

    assert app.version == verify_versions(Path("."))
    assert "/api/v1/holds/{hold_id}/capture/receipt" in app.openapi()["paths"]


async def test_adapter_reconnect_and_contention(
    wallets, isolated_sessions, monkeypatch, tmp_path  # noqa: F811
):
    core = import_core(monkeypatch)
    from dataclasses import replace

    from safeledger_engine.conformance import exercise_replay

    from ci.adapter import build

    build(tmp_path / "adapter")
    monkeypatch.syspath_prepend(str(tmp_path / "adapter"))
    from safeledger_postgres import Actor, InsufficientFundsError, PostgresStore

    _, _, a, b = wallets
    actor = Actor(str(a), frozenset(["transfers:write", "transfers:read"]))
    cmd = core.Transfer(
        actor=a,
        tenant="default",
        source=a,
        destination=b,
        amount=Decimal("1"),
        currency="NGN",
        key="p9",
    )

    async def submit(terms):
        async with isolated_sessions.begin() as db:
            return await core.Engine(PostgresStore(db, actor, "default")).post(terms)

    receipt = await exercise_replay(submit, cmd)
    await isolated_sessions.kw["bind"].dispose()
    assert await submit(cmd) == receipt
    with pytest.raises(PermissionError):
        await submit(replace(cmd, tenant="other"))
    results = await asyncio.gather(
        *(submit(replace(cmd, key=k, amount=Decimal("60"))) for k in ("a", "b")),
        return_exceptions=True,
    )
    assert sum(isinstance(x, InsufficientFundsError) for x in results) == 1
    assert sum(isinstance(x, core.Receipt) for x in results) == 1
    async with isolated_sessions.begin() as db:
        assert await db.scalar(text("select count(*) from journal")) == 3
        store = PostgresStore(db, actor, "default")
        hold = await store.reserve(a, b, Decimal("1"), "NGN", key="hold")
        assert await store.receipt("hold") == hold
        part = await store.capture(hold.id, Decimal("0.50"), key="part")
        await store.release(hold.id)
        assert await store.receipt("part", hold_id=hold.id) == part
