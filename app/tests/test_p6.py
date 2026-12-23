import asyncio
import os
import socket
import subprocess
import json
from collections import Counter
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
import safeledger as sdk
from sqlalchemy import text

from app.domain.exceptions import InsufficientFundsError
from app.schemas.transfer import TransferRequest
from app.tests.test_integrations import issue, signed, wallets  # noqa: F401
from app.tests.test_payments import owner

case = json.loads(Path("contracts/scenario.json").read_text())


def test_wire_amounts():
    for value in case["valid"]:
        assert sdk._money(value) == value
    for value in case["invalid"]:
        with pytest.raises(ValueError):
            sdk._money(value)


def test_contract_breaks():
    from ci.contract import breaks

    old = {
        "paths": {"/pay": {"post": {"security": [{"Bearer": []}]}}},
        "components": {
            "schemas": {"Money": {"properties": {"value": {"enum": ["a", "b"]}}}}
        },
    }
    for mutation in ("path", "security", "field", "enum", "required"):
        new = json.loads(json.dumps(old))
        schema = new["components"]["schemas"]["Money"]
        if mutation == "path":
            new["paths"].clear()
        elif mutation == "security":
            new["paths"]["/pay"]["post"]["security"] = []
        elif mutation == "field":
            schema["properties"].clear()
        elif mutation == "required":
            schema["required"] = ["value"]
        else:
            schema["properties"]["value"]["enum"].pop()
        assert breaks(old, new), mutation
    assert not breaks(old, {**old, "paths": {**old["paths"], "/extra": {}}})


async def test_unknown_after_commit(wallets, isolated_sessions):
    http, transport, a, b = wallets
    token = (await issue(http, signed(a)))["secret"]
    original = []

    async def lose(request):
        response = await transport.handle_async_request(request)
        await response.aread()
        if not original:
            original.append(response.json())
            raise httpx.ReadTimeout("lost", request=request)
        return response

    async with sdk.Client(
        "https://test", token, transport=httpx.MockTransport(lose)
    ) as api:
        with pytest.raises(httpx.TransportError) as exc:
            await api.transfer(a, b, "10", "NGN", key="order")
        assert exc.value.category == "unknown_outcome"
        receipt = await api.transfer(a, b, "10", "NGN", key="order")
        assert receipt["transaction_id"] == original[0]["transaction_id"]
        with pytest.raises(sdk.LedgerError) as conflict:
            await api.transfer(a, b, "11", "NGN", key="order")
        assert conflict.value.category == "conflict"
    async with isolated_sessions() as db:
        assert await db.scalar(text("select count(*) from journal")) == 2


async def test_financial_scenario(wallets, isolated_sessions):
    http, transport, a, b = wallets
    token = (await issue(http, signed(a)))["secret"]
    async with sdk.Client("https://test", token, transport=transport) as api:

        async def check(i):
            assert (await api.balance(a))["available_balance"] == Decimal(
                case["available"][i]
            )

        args = (a, b, case["amount"], case["currency"])
        receipt = await api.transfer(*args, key="pay", fee=case["fee"])
        assert receipt == await api.transfer(*args, key="pay", fee=case["fee"])
        await check(0)
        hold = await api.reserve(a, b, case["reserve"], case["currency"], key="hold")
        await check(1)
        await api.capture(hold["id"], amount=case["capture"], key="part")
        await check(2)
        await api.release(hold["id"])
        await check(3)
        for _ in range(2):
            result = await http.post(
                f"/api/v1/transfers/{receipt['transaction_id']}/reversal",
                headers={
                    **signed(a, scopes=["transfers:reverse"]),
                    "Idempotency-Key": "reverse",
                },
            )
            assert result.status_code == 200, result.text
        await check(4)
    await verify_history(isolated_sessions)


async def verify_history(sessions):
    async with sessions() as db:
        assert (
            sorted(
                await db.scalars(
                    text("select count(*) from ledger_entries group by transaction_id")
                )
            )
            == case["legs"]
        )
        assert (
            Counter(await db.scalars(text("select kind from outbox_events")))
            == case["events"]
        )


async def test_host_rollback_and_competing_debits(wallets, isolated_sessions):
    from app.engine import post

    _, _, a, b = wallets
    payload = TransferRequest(
        source_account_id=a, destination_account_id=b, amount="60", currency="NGN"
    )
    async with isolated_sessions() as db:
        with pytest.raises(RuntimeError):
            await post(db, owner(a), payload, "left")
        async with db.begin():
            await db.execute(text("create table order_marker (id int)"))
            await post(db, owner(a), payload, "left")
            await db.rollback()
    async with isolated_sessions() as db:
        assert not await db.scalar(text("select to_regclass('order_marker')"))
        for table, expected in {
            "journal": 1,
            "ledger_entries": 2,
            "balances": 0,
            "outbox_events": 1,
            "idempotency_keys": 0,
            "audit_logs": 0,
        }.items():
            assert await db.scalar(text(f"select count(*) from {table}")) == expected

    async def debit(key):
        async with isolated_sessions.begin() as db:
            return await post(db, owner(a), payload, key)

    results = await asyncio.gather(
        debit("left"), debit("right"), return_exceptions=True
    )
    assert sum(isinstance(x, InsufficientFundsError) for x in results) == 1
    winner = next(i for i, x in enumerate(results) if not isinstance(x, Exception))
    assert await debit(["left", "right"][winner]) == results[winner]


def test_latency_report():
    from ci.recovery import percentiles

    assert percentiles(range(1, 101)) == {"p50": 50, "p95": 95, "p99": 99}


@pytest.mark.skipif(not os.getenv("P6_MYSQL_PORT"), reason="Requires disposable MySQL")
@pytest.mark.parametrize("early", [False, True])
async def test_order_recovery(wallets, isolated_sessions, early):
    import pymysql
    from examples.orders import Orders

    from app.outbox import deliver_one

    http, transport, a, b = wallets
    token = (await issue(http, signed(a)))["secret"]
    connection = dict(
        host="127.0.0.1",
        port=int(os.environ["P6_MYSQL_PORT"]),
        user="p6",
        password="test_p6",
        database="orders",
        autocommit=True,
    )
    with pymysql.connect(**connection) as conn:
        store = Orders(conn)
        order = store.create(str(a), str(b), "10.00", "NGN")
        async with sdk.Client("https://test", token, transport=transport) as api:
            first = await store.send(api, order)
            # Process stops before recording the response.
    with pymysql.connect(**connection) as conn, conn.cursor() as cursor:
        store = Orders(conn)
        async with sdk.Client("https://test", token, transport=transport) as api:
            retry = await store.send(api, order)
            assert first == retry
            if not early:
                store.attach(order, retry["transaction_id"])
        deliveries = []

        def receive(request):
            deliveries.append(request)
            return httpx.Response(204)

        async with httpx.AsyncClient(transport=httpx.MockTransport(receive)) as client:
            while await deliver_one(
                isolated_sessions, client, "https://orders", b"secret"
            ):
                pass
        assert len(deliveries) == 2
        assert sum(
            store.receive(r.content, r.headers, b"secret") for r in deliveries * 2
        ) == (0 if early else 1)
        if early:
            assert store.attach(order, retry["transaction_id"])
            assert not store.attach(order, retry["transaction_id"])
        cursor.execute("select state from orders where id=%s", (order,))
        assert cursor.fetchone() == ("paid",)
        with pytest.raises(ValueError):
            store.receive(b"{}", deliveries[0].headers, b"secret")


@pytest.mark.skipif(not os.getenv("P6_NODE"), reason="Requires Node and tsc")
async def test_packaged_node(wallets, isolated_sessions, tmp_path):
    import uvicorn

    http, transport, a, b = wallets
    token = (await issue(http, signed(a)))["secret"]
    subprocess.run(["bash", "ci/node.sh", str(tmp_path)], check=True)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        server = uvicorn.Server(
            uvicorn.Config(transport.app, lifespan="off", access_log=False)
        )
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(30):
                while not server.started:
                    await asyncio.sleep(0.02)
                proc = await asyncio.create_subprocess_exec(
                    "node",
                    "scenario.mjs",
                    cwd=tmp_path,
                    env={
                        "PATH": os.environ["PATH"],
                        "ORIGIN": f"http://127.0.0.1:{sock.getsockname()[1]}",
                        "KEY": token,
                        "SRC": str(a),
                        "DST": str(b),
                    },
                    stdout=asyncio.subprocess.PIPE,
                )
                output, _ = await proc.communicate()
                assert proc.returncode == 0
            result = await http.post(
                f"/api/v1/transfers/{output.decode().strip()}/reversal",
                headers={
                    **signed(a, scopes=["transfers:reverse"]),
                    "Idempotency-Key": "reverse",
                },
            )
            assert result.status_code == 200
            await verify_history(isolated_sessions)
        finally:
            server.should_exit = True
            await task


@pytest.mark.parametrize(
    "status,expected",
    [
        (401, "authorization"),
        (403, "authorization"),
        (422, "validation"),
        (409, "conflict"),
        (503, "unknown_outcome"),
    ],
)
def test_error_categories(status, expected):
    assert sdk.LedgerError(httpx.Response(status)).category == expected


async def test_host_and_http_share_receipt(wallets, isolated_sessions):
    from app.engine import post

    http, transport, a, b = wallets
    token = (await issue(http, signed(a)))["secret"]
    payload = TransferRequest(
        source_account_id=a,
        destination_account_id=b,
        amount=case["amount"],
        fee_amount=case["fee"],
        currency=case["currency"],
    )
    async with isolated_sessions.begin() as db:
        direct = await post(db, owner(a), payload, "shared")
    async with sdk.Client("https://test", token, transport=transport) as api:
        replay = await api.transfer(
            a, b, case["amount"], case["currency"], fee=case["fee"], key="shared"
        )
        assert replay["transaction_id"] == str(direct.transaction_id)
        assert (
            replay["amount"] == direct.amount
            and replay["fee_amount"] == direct.fee_amount
        )
        assert (await api.balance(a))["available_balance"] == Decimal(
            case["available"][0]
        )
    async with isolated_sessions() as db:
        for table, count in {
            "journal": 2,
            "outbox_events": 2,
            "idempotency_keys": 1,
        }.items():
            assert await db.scalar(text(f"select count(*) from {table}")) == count
        assert sorted(
            await db.scalars(
                text("select action from audit_logs where action like 'TRANSFER%'")
            )
        ) == ["TRANSFER", "TRANSFER_REPLAY"]
