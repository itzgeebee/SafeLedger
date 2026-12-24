import json
import os
import subprocess
from copy import deepcopy
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest
from safeledger import _money
from sqlalchemy import text

from app.schemas.transfer import TransferRequest
from app.tests.test_integrations import signed, wallets  # noqa: F401
from app.tests.test_p8 import import_core
from app.tests.test_p11 import snapshot

cases = json.loads(Path("contracts/p12.json").read_text())


async def effects(sessions):
    async with sessions.begin() as db:
        holds = (
            await db.execute(
                text("select id,status,captured_amount from holds order by id")
            )
        ).all()
    return holds, await snapshot(sessions)


async def test_http_tokens(wallets, isolated_sessions):  # noqa: F811
    http, _, a, b = wallets

    async def send(path, payload, token, key=None):
        return await http.post(
            "/api/v1/" + path,
            headers={
                **signed(a),
                "Idempotency-Key": key or str(uuid4()),
                "Content-Type": "application/json",
            },
            content=json.dumps(payload).replace('"VALUE"', token),
        )

    terms = dict(
        source_account_id=str(a),
        destination_account_id=str(b),
        currency="NGN",
        amount="VALUE",
    )
    hold = await send("holds", terms, "10")
    assert hold.status_code == 201
    capture = f"holds/{hold.json()['id']}/capture"
    before = await effects(isolated_sessions)
    for path, body, value in [
        ("transfers", terms, "1.00000000000000001"),
        ("transfers", terms, "1.000"),
        ("transfers", dict(terms, amount="1", fee_amount="VALUE"), "-0"),
        (
            "transfers/external",
            {k: v for k, v in terms.items() if k != "destination_account_id"},
            "1.230000000000000001",
        ),
        (
            "transfers",
            dict(terms, amount="1", fee_amount="VALUE"),
            "0.10000000000000001",
        ),
        ("holds", terms, "1.000"),
        (capture, {"amount": "VALUE"}, "1.00000000000000001"),
    ]:
        r = await send(path, body, value)
        assert (
            r.status_code == 422 and r.headers["X-SafeLedger-Error"] == "INVALID_INPUT"
        )
    assert await effects(isolated_sessions) == before
    first = await send("transfers", terms, "1.20", "exact")
    replay = await send("transfers", terms, '"1.20"', "exact")
    assert first.status_code == replay.status_code == 200
    assert first.json()["transaction_id"] == replay.json()["transaction_id"]
    assert Decimal(first.json()["amount"]) == Decimal("1.20")


async def test_fixed_point(wallets, isolated_sessions):  # noqa: F811
    http, _, a, b = wallets
    terms = dict(
        source_account_id=str(a),
        destination_account_id=str(b),
        currency="NGN",
        amount="1",
    )
    before = await effects(isolated_sessions)
    for token in ['"1e1"', "1e1", '" 1"', '"1_0"', "true", '"1.000"']:
        response = await http.post(
            "/api/v1/transfers",
            headers={
                **signed(a),
                "Idempotency-Key": str(uuid4()),
                "Content-Type": "application/vnd.ledger+json",
            },
            content=json.dumps(terms).replace('"1"', token),
        )
        assert response.status_code == 422
    assert await effects(isolated_sessions) == before
    for value in cases["invalid"]:
        with pytest.raises(ValueError):
            _money(value)
        with pytest.raises(ValueError):
            TransferRequest(**terms, fee_amount=value)
    for value in cases["valid"][:-1]:
        assert TransferRequest(**terms, fee_amount=value).fee_amount == Decimal(
            _money(value)
        )
    assert TransferRequest(**terms, fee_amount=Decimal("1E+1")).fee_amount == 10


def test_version_interop(monkeypatch, tmp_path):
    import_core(monkeypatch)
    from jsonschema import Draft202012Validator
    from safeledger_engine.records import decode, encode

    validator = Draft202012Validator(
        json.loads(Path("contracts/transfer-v1.schema.json").read_text())
    )
    record = json.loads(Path("contracts/transfer-v1.json").read_text())["valid"][0]
    for decision, values in cases["versions"].items():
        for token in values:
            candidate = record | {"version": json.loads(token)}
            assert validator.is_valid(candidate) == (decision == "accept")
            if decision == "accept":
                assert encode(decode(candidate)) == record
            else:
                with pytest.raises(ValueError):
                    decode(candidate)
    if os.environ.get("P6_NODE"):
        subprocess.run(["bash", "ci/node.sh", str(tmp_path)], check=True)
        subprocess.run(
            [
                "node",
                "--input-type=module",
                "-e",
                """
import fs from 'node:fs'
import assert from 'node:assert/strict'
import {money,parseTransfer} from 'safeledger-reference'
const {cases,record}=JSON.parse(fs.readFileSync(0,'utf8'))
for(const token of cases.versions.accept) assert.deepEqual(parseTransfer({...record,version:JSON.parse(token)}),record)
for(const token of cases.versions.reject) assert.throws(()=>parseTransfer({...record,version:JSON.parse(token)}))
for(const value of cases.valid) assert.equal(money(value),value)
for(const value of cases.invalid) assert.throws(()=>money(value))
""",
            ],
            input=json.dumps(dict(cases=cases, record=record)),
            text=True,
            cwd=tmp_path,
            check=True,
        )


def test_release_guards(tmp_path):
    from app.main import app
    from ci.contract import published_breaks
    from ci.versions import verify_versions

    schema = deepcopy(app.openapi())
    assert not published_breaks(schema)
    del schema["paths"]["/api/v1/holds/receipt"]
    assert "v0.4.0" in published_breaks(schema)
    assert verify_versions(Path(".")) == app.version
    files = [
        "pyproject.toml",
        "engine/pyproject.toml",
        "postgres/pyproject.toml",
        "sdk/python/pyproject.toml",
        "sdk/typescript/package.json",
        "sdk/typescript/package-lock.json",
    ]
    for name in files:
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(Path(name).read_bytes())
    node_version = json.loads((tmp_path / files[-2]).read_text())["version"]
    for name in files:
        target = tmp_path / name
        original = target.read_text()
        target.write_text(
            original.replace(app.version, "8.0.0").replace(node_version, "8.0.0")
        )
        with pytest.raises(ValueError):
            verify_versions(tmp_path)
        target.write_text(original)
    for name in files[1:3]:
        target = tmp_path / name
        original = target.read_text()
        target.write_text(original.replace("==" + app.version, "==8.0.0"))
        with pytest.raises(ValueError):
            verify_versions(tmp_path)
        target.write_text(original)

    # A coordinated final-version change must not require editing this test.
    for name in files:
        target = tmp_path / name
        target.write_text(
            target.read_text().replace(
                node_version if name.endswith(".json") else app.version, "9.8.7"
            )
        )
    assert verify_versions(tmp_path) == "9.8.7"
