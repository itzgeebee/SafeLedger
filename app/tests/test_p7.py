import asyncio
import os
import socket
import subprocess
from uuid import uuid4

import httpx
import pytest
import safeledger as sdk
from sqlalchemy import text

from app.tests.test_integrations import bearer, issue, signed, wallets  # noqa: F401


@pytest.mark.parametrize(
    "delta",
    [
        {"currency": "USD"},
        {"amount": "11.00"},
        {"fee_amount": "0.01"},
        {"status": "FAILED"},
        {"created_at": "yesterday"},
        {"destination_account_id": str(uuid4())},
        {"transaction_id": "not-a-uuid"},
        {"amount": "10.000"},
        {},
    ],
)
async def test_uncertain_receipt(delta):
    a, b = str(uuid4()), str(uuid4())
    receipt = dict(
        transaction_id=str(uuid4()),
        source_account_id=a,
        destination_account_id=b,
        amount="10.00",
        fee_amount="0",
        currency="NGN",
        status="SUCCESS",
        created_at="2026-12-23T00:00:00Z",
    )
    if delta:
        receipt.update(delta)
    else:
        receipt = {"transaction_id": receipt["transaction_id"], "amount": "10.00"}
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json=receipt))
    async with sdk.Client("https://test", "sl_test", transport=transport) as api:
        with pytest.raises(sdk.UnknownOutcome):
            await api.transfer(a, b, "10", "NGN", key="one")


async def test_insufficient_funds_code(wallets):
    http, transport, a, b = wallets
    token = (await issue(http, signed(a)))["secret"]
    async with sdk.Client("https://test", token, transport=transport) as api:
        with pytest.raises(sdk.LedgerError) as e:
            await api.transfer(a, b, "101", "NGN", key="too-much")
        assert e.value.code == "INSUFFICIENT_FUNDS" and e.value.category == "funds"
        with pytest.raises(ValueError):
            await api.transfer(a, b, "1", "NGN", key=" padded ")


@pytest.mark.parametrize("age", [47, 49])
async def test_durable_receipt_lookup_and_rotation(wallets, isolated_sessions, age):
    http, transport, a, b = wallets
    token = await issue(http, signed(a))
    async with sdk.Client("https://test", token["secret"], transport=transport) as api:
        original = await api.transfer(a, b, "10", "NGN", key="durable")
    await http.delete("/api/v1/api-keys/" + token["id"], headers=signed(a))
    async with isolated_sessions.begin() as db:
        await db.execute(
            text(
                "update idempotency_keys set created_at=now()-:age*interval '1 hour',expires_at=now()+(48-:age)*interval '1 hour'"
            ),
            {"age": age},
        )
    path = "/api/v1/transfers/receipt"
    key = {"Idempotency-Key": "durable"}
    assert (await http.get(path, headers={**signed(b), **key})).status_code == 404
    rotated = (await issue(http, signed(a)))["secret"]
    headers = {**bearer(rotated), **key}
    found = await http.get(path, headers=headers)
    assert (
        found.status_code == 200
        and found.json()["transaction_id"] == original["transaction_id"]
    )
    async with sdk.Client("https://test", rotated, transport=transport) as api:

        assert await api.receipt("durable") == original

        async def retry():
            return await api.transfer(a, b, "10.00", "NGN", key="durable")

        assert await asyncio.gather(retry(), retry()) == [original, original]
        with pytest.raises(sdk.LedgerError) as error:
            await api.transfer(a, b, "11", "NGN", key="durable")
        assert error.value.code == "IDEMPOTENCY_CONFLICT"
        async with isolated_sessions.begin() as db:
            await db.execute(text("update idempotency_keys set response_body=null"))
        assert (await http.get(path, headers=headers)).status_code == 409
        with pytest.raises(sdk.LedgerError) as archived:
            await retry()
        assert archived.value.status == 409
    async with isolated_sessions() as db:
        assert await db.scalar(text("select count(*) from journal")) == 2


async def test_http_delegates_posting(wallets, monkeypatch):
    from app import engine

    http, _, a, b = wallets
    calls = []
    original = engine.post

    async def observe(*args, **kwargs):
        calls.append(kwargs)
        return await original(*args, **kwargs)

    monkeypatch.setattr(engine, "post", observe)
    r = await http.post(
        "/api/v1/transfers",
        headers={**signed(a), "Idempotency-Key": "shared"},
        json=dict(
            source_account_id=str(a),
            destination_account_id=str(b),
            amount="1",
            currency="NGN",
        ),
    )
    assert r.status_code == 200 and len(calls) == 1


def test_live_gate_incomplete():
    from ci.readiness import gaps

    assert "independent_review" in gaps({})
    assert "failover" in gaps({"failover": {"passed": True}})


@pytest.mark.skipif(
    not (os.getenv("P6_NODE") and os.getenv("P6_MYSQL_PORT")),
    reason="Node and MySQL required",
)
async def test_merchant_restart(wallets, isolated_sessions, tmp_path):
    import uvicorn

    from app.outbox import deliver_one

    http, transport, a, b = wallets
    token = (await issue(http, signed(a)))["secret"]
    subprocess.run(["bash", "ci/merchant.sh", str(tmp_path)], check=True)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        server = uvicorn.Server(
            uvicorn.Config(transport.app, lifespan="off", access_log=False)
        )
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(40):
                while not server.started:
                    await asyncio.sleep(0.02)

                async def run(action, expect=0):
                    proc = await asyncio.create_subprocess_exec(
                        "node",
                        "dist/merchant.js",
                        action,
                        cwd=tmp_path,
                        env={
                            "PATH": os.environ["PATH"],
                            "ORIGIN": f"http://127.0.0.1:{sock.getsockname()[1]}",
                            "KEY": token,
                            "SRC": str(a),
                            "DST": str(b),
                            "MYSQL_PORT": os.environ["P6_MYSQL_PORT"],
                            "MYSQL_USER": "p6",
                            "MYSQL_PASSWORD": "test_p6",
                            "MYSQL_DATABASE": "orders",
                            "WEBHOOK_SECRET": "local-test",
                        },
                    )
                    assert await proc.wait() == expect

                await run("crash", 75)
                deliveries = []

                def receive(r):
                    deliveries.append(
                        {"body": r.content.decode(), "headers": dict(r.headers)}
                    )
                    return httpx.Response(204)

                async with httpx.AsyncClient(
                    transport=httpx.MockTransport(receive)
                ) as receiver:
                    while await deliver_one(
                        isolated_sessions, receiver, "https://test", b"local-test"
                    ):
                        pass
                import json

                (tmp_path / "events.json").write_text(json.dumps(deliveries * 2))
                await run("recover")
                await run("verify")
                async with isolated_sessions() as db:
                    assert await db.scalar(text("select count(*) from journal")) == 2
                    assert (
                        await db.scalar(text("select count(*) from ledger_entries"))
                        == 4
                    )
                    assert len(deliveries) == 2
        finally:
            server.should_exit = True
            await task


async def test_policy_after_commit_and_failed_audit(
    wallets, isolated_sessions, monkeypatch
):
    from decimal import Decimal
    from app.engine import post
    from app.domain.exceptions import InvalidTransferError
    from app.schemas.transfer import TransferRequest
    from app.services.audit_service import AuditService
    from app.tests.test_payments import owner
    from fastapi import HTTPException

    http, _, a, b = wallets
    payload = TransferRequest(
        source_account_id=a, destination_account_id=b, currency="NGN", amount="10"
    )
    async with isolated_sessions.begin() as db:
        receipt = await post(db, owner(a), payload, "policy")
    async with isolated_sessions.begin() as db:
        assert (
            await post(db, owner(a), payload, "policy", max_amount=Decimal("5"))
            == receipt
        )
        with pytest.raises(InvalidTransferError):
            await post(db, owner(a), payload, "new", max_amount=Decimal("5"))
        with pytest.raises(HTTPException) as mismatch:
            await post(db, owner(a), payload, "tenant", tenant="other")
        assert mismatch.value.status_code == 503
    original = AuditService.log_transfer

    async def fail(*args, **kwargs):
        await original(*args, **kwargs)
        raise RuntimeError("audit unavailable")

    monkeypatch.setattr(AuditService, "log_transfer", fail)
    async with isolated_sessions.begin() as db:
        with pytest.raises(RuntimeError):
            await post(db, owner(a), payload, "fail")
    result = await http.post(
        "/api/v1/transfers",
        headers={**signed(a), "Idempotency-Key": "fail-http"},
        json=payload.model_dump(mode="json"),
    )
    assert result.status_code == 500
    async with isolated_sessions() as db:
        for table, count in {
            "journal": 2,
            "outbox_events": 2,
            "idempotency_keys": 1,
            "audit_logs": 2,
        }.items():
            assert await db.scalar(text(f"select count(*) from {table}")) == count


def test_readiness_measures_against_agreed_objectives():
    from ci.readiness import METRICS, REVIEWS, gaps

    proof = {"evidence": "synthetic fixture", "reviewer": "test"}
    record = {k: dict(proof, passed=True) for k in REVIEWS}
    record.update({k: dict(proof, observed=1, maximum=2) for k in METRICS})
    assert gaps(record) == []
    for bad in (3, True, None, -1, float("nan")):
        record["data_loss_seconds"]["observed"] = bad
        assert gaps(record) == ["data_loss_seconds"]
