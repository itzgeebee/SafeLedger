import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import httpx
import pytest
from safeledger import Client, LedgerError
from sqlalchemy import update
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.db.tenants import database_urls
from app.main import create_app
from app.middleware.auth import create_access_token
from app.models import APIKey, OutboxEvent, TenantBinding, User
from app.services.auth_service import hash_password
from app.tests.conftest import migrated_database
from app.tests.test_posting_integrity import funded_accounts

SCOPES = ["accounts:read", "transfers:read", "transfers:write"]
KEYS = "/api/v1/api-keys"
OPS = "/api/v1/operations"


def bearer(token):
    return {"Authorization": "Bearer " + token}


def signed(user, tenant="default", scopes=SCOPES):
    return {
        **bearer(create_access_token(str(user), scopes=scopes, tenant=tenant)),
        "X-Tenant-ID": tenant,
    }


async def issue(http, headers, scopes=SCOPES):
    result = await http.post(
        KEYS, headers=headers, json={"label": "Orders", "scopes": scopes}
    )
    assert result.status_code == 201, result.text
    assert result.headers["cache-control"] == "no-store"
    return result.json()


def test_validate_pool_configuration():
    url = "postgresql+asyncpg://localhost/a"
    assert (
        database_urls('{"west":"postgresql+asyncpg://localhost/b"}', url)["default"]
        == url
    )
    for invalid in [
        {"default": url},
        {"bad/name": url},
        {"west": url},
        {"west": "sqlite:///b"},
    ]:
        with pytest.raises(ValueError):
            database_urls(json.dumps(invalid), url)


@pytest.fixture
async def wallets(isolated_sessions):
    app = create_app()
    app.state.tenants = {"default": isolated_sessions}
    async with isolated_sessions.begin() as db:
        src, dst = await funded_accounts(db)
        for uid in [src, dst]:
            db.add(
                User(
                    id=uid,
                    email=f"{uid}@example.com",
                    password_hash="disabled",
                    is_operator=uid == src,
                )
            )
    transport = httpx.ASGITransport(app=app, client=(uuid4().hex, 443))
    async with httpx.AsyncClient(transport=transport, base_url="https://test") as http:
        yield http, transport, src, dst


async def test_scoped_key_lifecycle(wallets, isolated_sessions):
    http, _, src, dst = wallets
    auth = signed(src)
    key = await issue(http, auth, ["accounts:read"])
    key_auth = bearer(key["secret"])
    path = f"/api/v1/accounts/{src}"
    listing = await http.get(KEYS, headers=auth)
    assert "secret" not in listing.text and "digest" not in listing.text
    assert (await http.get(KEYS, headers=signed(dst))).json() == []
    async with isolated_sessions() as db:
        saved = await db.get(APIKey, UUID(key["id"]))
        assert saved.digest != key["secret"] and len(saved.digest) == 64
    assert (await http.get(path + "/balance", headers=key_auth)).status_code == 200
    assert (
        await http.get(f"/api/v1/accounts/{dst}", headers=key_auth)
    ).status_code == 403
    assert (await http.get(path + "/statement", headers=key_auth)).status_code == 403
    assert (
        await http.post("/api/v1/holds", headers=key_auth, json={})
    ).status_code == 403
    for route in (KEYS, OPS, "/api/v1/auth/me"):
        assert (await http.get(route, headers=key_auth)).status_code == 401
    assert (
        await http.post(f"/api/v1/transfers/{uuid4()}/reversal", headers=key_auth)
    ).status_code == 401
    assert (
        await http.post(KEYS, headers=auth, json={"label": "bad", "scopes": ["admin"]})
    ).status_code == 422
    assert (
        await http.post(
            KEYS,
            headers=signed(src, scopes=["accounts:read"]),
            json={"label": "bad", "scopes": ["transfers:write"]},
        )
    ).status_code == 403
    revoke = KEYS + "/" + key["id"]
    assert (await http.delete(revoke, headers=signed(dst))).status_code == 404
    for _ in range(2):
        assert (await http.delete(revoke, headers=auth)).status_code == 204
    assert (await http.get(path, headers=key_auth)).status_code == 401


@pytest.mark.parametrize("change", ["expired", "disabled"])
async def test_expired_and_disabled(wallets, isolated_sessions, change):
    http, _, src, _ = wallets
    key = await issue(http, signed(src))
    async with isolated_sessions.begin() as db:
        if change == "expired":
            await db.execute(
                update(APIKey).values(
                    expires_at=datetime.now(UTC) - timedelta(seconds=1)
                )
            )
        else:
            await db.execute(update(User).values(is_active=False))
    for token in [key["secret"], "sl_unknown"]:
        assert (
            await http.get(f"/api/v1/accounts/{src}", headers=bearer(token))
        ).status_code == 401


async def test_sdk_round_trip(wallets):
    http, transport, src, dst = wallets
    key = await issue(http, signed(src))
    async with Client("https://test", key["secret"], transport=transport) as api:
        payment = await api.transfer(src, dst, Decimal("1.23"), "NGN", key="order")
        assert await api.transfer(src, dst, "1.23", "NGN", key="order") == payment
        assert payment["amount"] == Decimal("1.23")
        with pytest.raises(LedgerError) as conflict:
            await api.transfer(src, dst, "1.24", "NGN", key="order")
        assert conflict.value.status == 409
        with pytest.raises(TypeError):
            await api.transfer(src, dst, 1.01, "NGN", key="float")
        hold = await api.reserve(src, dst, "2.00", "NGN", key="reserve")
        assert (await api.hold(hold["id"])) == hold
        assert (await api.balance(src))["available_balance"] == Decimal("96.77")
        assert (await api.capture(hold["id"]))["status"] == "captured"
        second = await api.reserve(src, dst, "4", "NGN", key="another")
        assert (await api.release(second["id"]))["status"] == "released"
        page = await api.statement(src, limit=2)
        assert len(page["entries"]) == 2 and page["next_cursor"]
        assert (
            len((await api.statement(src, cursor=page["next_cursor"]))["entries"]) == 1
        )


async def test_operator_views(wallets, isolated_sessions):
    http, transport, src, dst = wallets
    assert (await http.get(OPS)).status_code == 401
    assert (await http.get(OPS, headers=signed(dst))).status_code == 403
    auth = signed(src)
    key = await issue(http, auth)
    async with Client("https://test", key["secret"], transport=transport) as api:
        await api.transfer(src, dst, "5", "NGN", key="one", reference="receipt")
        await api.reserve(src, dst, "6", "NGN", key="two", reference="hold-1")
    async with isolated_sessions.begin() as db:
        db.add(
            OutboxEvent(
                kind="test",
                payload={},
                failed_at=datetime.now(UTC),
                last_error="HTTP 500",
            )
        )
    result = await http.get(OPS, headers=auth)
    assert result.status_code == 200, result.text
    data = result.json()
    assert data["held"] == {"NGN": "6.00"} and data["counts"]["failed"] == 1
    assert data["failures"][0]["error"] == "HTTP 500"
    assert result.headers["cache-control"] == "no-store"
    for term in (
        "receipt",
        next(p["id"] for p in data["postings"] if p["reference"] == "receipt"),
    ):
        match = (await http.get(OPS, headers=auth, params={"q": term})).json()
        assert len(match["postings"]) == 1 and len(match["postings"][0]["entries"]) == 2
    assert not (await http.get(OPS, headers=auth, params={"q": "missing"})).json()[
        "postings"
    ]
    async with isolated_sessions.begin() as db:
        await db.execute(update(User).values(is_operator=False))
    assert (await http.get(OPS, headers=auth)).status_code == 403


async def test_tenant_isolation(isolated_sessions):
    app = create_app()
    password = "LocalFixture!2"
    hashed = hash_password(password)
    ids = [uuid4() for _ in range(4)]
    src, dst = ids[:2]
    async with migrated_database() as engine:
        pools = {
            "default": isolated_sessions,
            "west": async_sessionmaker(engine, expire_on_commit=False),
        }
        app.state.tenants = pools
        transport = httpx.ASGITransport(app=app, client=(uuid4().hex, 443))
        async with httpx.AsyncClient(
            base_url="https://test", transport=transport
        ) as http:
            assert (
                await http.get("/health/ready", headers={"X-Tenant-ID": "west"})
            ).status_code == 503
            assert (
                await http.get("/health/ready", headers={"X-Tenant-ID": "unknown"})
            ).status_code == 400
            assert (
                await http.get(
                    "/health/ready",
                    headers=[("X-Tenant-ID", "default"), ("X-Tenant-ID", "west")],
                )
            ).status_code == 400
            keys = {}
            for name, pool in pools.items():
                async with pool.begin() as db:
                    await db.execute(update(TenantBinding).values(name=name))
                    db.add(
                        User(
                            id=src,
                            email="user@example.com",
                            password_hash=hashed,
                            is_operator=True,
                        )
                    )
                login = await http.post(
                    "/api/v1/auth/login",
                    headers={"X-Tenant-ID": name},
                    json={"email": "user@example.com", "password": password},
                )
                auth = {**bearer(login.json()["access_token"]), "X-Tenant-ID": name}
                assert (await http.get(OPS, headers=auth)).json()["counts"][
                    "posted"
                ] == 0
                async with pool.begin() as db:
                    await funded_accounts(db, ids=ids)
                keys[name] = (await issue(http, auth))["secret"]
                async with Client(
                    "https://test", keys[name], tenant=name, transport=transport
                ) as api:
                    await api.transfer(
                        src,
                        dst,
                        "10" if name == "west" else "20",
                        "NGN",
                        key="identical",
                        reference=name,
                    )
            for name, other in [("west", "default"), ("default", "west")]:
                assert (
                    await http.get(
                        OPS, headers={**signed(src, other), "X-Tenant-ID": name}
                    )
                ).status_code == 401
                data = (await http.get(OPS, headers=signed(src, name))).json()
                assert data["tenant"] == name and {
                    p["reference"] for p in data["postings"]
                } == {None, name}
                async with Client(
                    "https://test", keys[other], tenant=name, transport=transport
                ) as wrong:
                    with pytest.raises(LedgerError) as failure:
                        await wrong.balance(src)
                    assert failure.value.status == 401
                async with Client(
                    "https://test", keys[name], tenant=name, transport=transport
                ) as correct:
                    assert (await correct.balance(src))["balance"] == (
                        90 if name == "west" else 80
                    )


async def test_partial_sdk_and_operator_alerts(wallets, isolated_sessions):
    from app.maintenance import reconcile

    http, transport, src, dst = wallets
    auth = signed(src)
    key = await issue(http, auth)
    assert await reconcile(isolated_sessions, "default") == 2
    async with Client("https://test", key["secret"], transport=transport) as api:
        hold = await api.reserve(
            src, dst, "50", "NGN", key="new", expires_at="2099-01-01T00:00:00Z"
        )
        with pytest.raises(ValueError):
            await api.capture(hold["id"], amount="2")
        receipt = await api.capture(hold["id"], amount="2", key="first")
        assert receipt["remaining_amount"] == 48 and receipt["captured_amount"] == 2
        assert receipt == await api.capture(hold["id"], amount="2.00", key="first")
        await api.capture(hold["id"], amount="3", key="second")
    result = (
        await http.get(OPS, headers=auth, params={"q": receipt["transaction_id"]})
    ).json()
    assert (
        result["held"] == {"NGN": "45.00"}
        and result["holds"][0]["remaining_amount"] == "45.00"
    )
    assert result["counts"]["drift"] == 2 and {
        a["account_id"] for a in result["alerts"]
    } >= {str(src)}
