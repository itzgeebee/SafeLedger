# SafeLedger

[![PostgreSQL CI](https://github.com/itzgeebee/SafeLedger/actions/workflows/postgres-tests.yml/badge.svg)](https://github.com/itzgeebee/SafeLedger/actions/workflows/postgres-tests.yml)

SafeLedger is a self-hosted double-entry wallet ledger built with FastAPI and
PostgreSQL. Reserve funds, capture installments, post transfers with fees and
reverse a posting without editing the original journal. Each tenant has its
own database, credentials, event queue and reconciliation history.

**[SafeLedger v0.5.0](https://github.com/itzgeebee/SafeLedger/releases/tag/v0.5.0)**
adds embedded transfer recovery, typed storage capabilities, exact HTTP
money validation and a portable transfer format. Use synthetic funds for evaluation. See the
[release notes](docs/releases/v0.5.0.md) and
[production readiness tracker](https://github.com/itzgeebee/SafeLedger/issues/65).

[P12 release checks](docs/P12.md) document exact HTTP money inputs,
portable record versions and compatibility with published APIs.

[P11 integration guide](docs/P11.md) covers optional adapter capabilities,
the shared transfer schema and a local upgrade and rollback rehearsal.

[P10 host guide](docs/P10.md) covers transfer recovery, async host
transactions, portable records and a SQLite example for adapter authors.
SQLite is an experimental transfer example for synthetic accounts.

### Rehearse a pilot

The [P13 runbook](docs/P13.md) covers a two-tenant synthetic workload,
independent alert delivery, recovery checks and an operator evidence plan.
Keep live funds out of the exercise.

### Embed the ledger in Python

Install the planner with `python -m pip install safeledger-engine==0.5.0`
or install the [PostgreSQL adapter](docs/P10.md) and its matching engine with
`python -m pip install safeledger-postgres==0.5.0`. Commit an order, transfer and event in one host transaction
or manage a hold through partial capture and release. The host controls
authentication and commit. The [standalone planner](engine/README.md)
also supports disposable in-memory replay tests.

### Integrate with the service

Use the [TypeScript merchant example](examples/merchant) to connect MySQL
orders to a PostgreSQL ledger over HTTP.

Applications in any language can call the HTTP API. Download the
[OpenAPI contract](https://github.com/itzgeebee/SafeLedger/releases/download/v0.5.0/openapi.json)
or fetch `/openapi.json` from your deployment. Your application can keep its own
database. SafeLedger itself requires PostgreSQL. The server distribution runs
the service and the Python client calls it over HTTP. You operate the service and workers.

## Try the released v0.5.0 staging stack

With Git, Docker Compose v2, Bash, OpenSSL and curl installed, run a disposable
smoke test from the repository root.

```bash
git clone --branch v0.5.0 https://github.com/itzgeebee/SafeLedger.git
cd SafeLedger
bash ci/stack.sh
```

This builds the runtime image, migrates an isolated PostgreSQL database,
checks API readiness and worker heartbeats, then removes the test containers
and volume. It uses port 51848 by default. For a persistent deployment, follow
the [staging runbook](docs/STAGING.md) and configure a trusted HTTPS receiver.
The single-tenant stack uses the default tenant. See [tenant provisioning](docs/INTEGRATIONS.md)
before adding databases.

## Develop locally

Use Python 3.11 or newer, PostgreSQL 15 or 16 and a fresh development database.
Set `DATABASE_URL` to its SQLAlchemy asyncpg URL and `SECRET_KEY` to a random
secret. Use a separate disposable database for `TEST_DATABASE_URL`.

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -c requirements-runtime.txt -e '.[dev]'
alembic upgrade head
alembic check
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Open [API docs](http://127.0.0.1:8000/docs) or check
[readiness](http://127.0.0.1:8000/health/ready). The [operator console](http://127.0.0.1:8000/ops)
requires an active operator account. For an empty development database,
`app/db/seed_accounts.sql` provisions NGN settlement and system accounts.
Run it with psql against that database. It does not fund user wallets.

Run `python -m app.maintenance` and `python -m app.outbox` as separate processes
per tenant. The delivery worker needs `OUTBOX_URL` and `OUTBOX_SECRET`.
See [event delivery](docs/PAYMENTS.md#deliver-events) for receiver requirements.

## Integrate a wallet

Install the [Python SDK](sdk/python/README.md)
with `python -m pip install safeledger-client==0.5.0`. The release also includes a wheel. Issue an [API key](docs/INTEGRATIONS.md)
with `accounts:read` for this example. Keep credentials outside source control.

```python
import asyncio
import os
from safeledger import Client

async def main():
    async with Client(os.environ["SAFELEDGER_ORIGIN"], os.environ["SAFELEDGER_KEY"],
                      tenant=os.getenv("SAFELEDGER_TENANT", "default")) as api:
        balance = await api.balance(os.environ["ACCOUNT_ID"])
        print(balance["book_balance"], balance["held_balance"], balance["available_balance"])

asyncio.run(main())
```

Use decimal strings or Decimal values with up to two fractional digits.
Save the request terms and idempotency key before sending a transfer.
After a timeout, use `await api.receipt(order_key)` with `transfers:read`
to look up a peer transfer. Compare it with the saved order. Follow the
[recovery procedure](docs/P7.md) before retrying with the original terms and key.
Changing the terms returns HTTP 409. A new key can post a second payment.

## Project guide

| Task | Reference |
| --- | --- |
| Follow a posting from request to journal and webhook | [Architecture](docs/ARCHITECTURE.md) |
| Manage reservations, releases, statements and events | [Payments](docs/PAYMENTS.md) |
| Provision tenants, operators and scoped keys | [Integrations](docs/INTEGRATIONS.md) |
| Investigate drift and stuck requests | [Operations](docs/OPERATION.md) |
| Deploy, restore and redeliver failed events | [Staging](docs/STAGING.md) |
| Build and verify the SDK | [Packaging](docs/PYTHON_RELEASE.md) |
| Review upgrade requirements | [Changelog](CHANGELOG.md) |

## Verification

Run `pytest -q` against a disposable database with schema creation privileges.
CI tests Python 3.11 with PostgreSQL 15 and Python 3.12 with PostgreSQL 16.
The [restore drill](docs/STAGING.md#restore-and-performance-drills) additionally
requires a local role with CREATEDB and matching PostgreSQL client utilities.

See [Contributing](CONTRIBUTING.md). SafeLedger is maintained by Gideon Balogun
and distributed under the [MIT License](LICENSE).
