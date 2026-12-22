# SafeLedger
A fintech backend system built with FastAPI (Python) that explores the hard parts of financial systems — correctness, consistency, and failure handling. Designed to reflect real-world fintech constraints rather than idealized CRUD applications.

<!-- CI badges -->
[![CI - Postgres tests](https://github.com/itzgeebee/SafeLedger/actions/workflows/postgres-tests.yml/badge.svg)](https://github.com/itzgeebee/SafeLedger/actions/workflows/postgres-tests.yml)

## Overview

This project is a **production-oriented fintech backend** built with **FastAPI (Python)**. It demonstrates how to design and operate **money-moving systems safely**, with a strong focus on correctness, consistency, and failure handling.

Rather than optimizing for feature breadth, this system prioritizes the *hard parts* of financial software: **ledger design, idempotency, reversals, auditability, and operational safety**.

This repository is intended as an educational and reference implementation of real-world fintech backend principles.

## Core Design Principles

*   **Correctness over cleverness** — boring, explicit logic is preferred.
*   **Consistency over availability** for financial state.
*   **Every operation is auditable**.
*   **Failures are expected**, not exceptional.
*   **Money is never stored as floats** (Uses `Decimal`).
*   **Hermetic test isolation** for deterministic validation.

## Key Features

-   **Double-Entry Ledger**: Immutable source of truth for all financial movements.
-   **Atomic Transfers**: Guaranteed all-or-nothing transactions using ACID properties.
-   **Idempotency Engine**: persistent reservation system to prevent duplicate side effects.
-   **Token Revocation**: full-featured logout mechanism using JWT blacklisting.
-   **Rate Limiting**: Integrated middleware for defense-in-depth protection.
-   **Audit Logging**: Detailed trail for all state-changing operations including actor IP and Request ID.
-   **Modular Monolith**: Clean separation of concerns (Routers, Services, Schemas, Repositories).

## Architecture

This system follows a clean architecture pattern, deliberately avoiding premature microservices while enforcing clear boundaries between concerns.

```
┌────────────────────┐
│      Clients       │
│  (Web / API / Jobs)│
└─────────┬──────────┘
          │
          ▼
┌────────────────────┐
│    API Layer       │
│  FastAPI Routes    │
│  Validation        │
│  Idempotency       │
└─────────┬──────────┘
          │
          ▼
┌────────────────────┐
│   Service Layer    │
│  Orchestration     │
│  Transactions      │
└─────────┬──────────┘
          │
          ▼
┌────────────────────┐
│   Domain Layer     │
│  Ledger Logic      │
│  Invariants        │
└─────────┬──────────┘
          │
          ▼
┌────────────────────┐
│ Persistence Layer  │
│  PostgreSQL        │
│  Transactions      │
│  Constraints       │
└────────────────────┘
```

## Getting Started

### Prerequisites
-   **Python 3.11+**
-   **PostgreSQL 15+**
-   **Docker** (optional, for local DB)

### Installation

1.  **Clone the repository**:
    ```bash
    git clone https://github.com/itzgeebee/safeLedger.git
    cd safeLedger
    ```

2.  **Create and activate virtual environment**:
    ```bash
    python -m venv .venv
    source .venv/bin/activate  # Mac/Linux
    # .venv\Scripts\activate  # Windows
    ```

3.  **Install dependencies**:
    ```bash
    pip install -e ".[dev]"
    ```

4.  **Set up environment variables**:
    ```bash
    cp .env.example .env
    # Update DATABASE_URL in .env if needed
    ```

5.  **Run migrations**:
    ```bash
    alembic upgrade head
    alembic check
    # Using psql configured for the same PostgreSQL database
    psql -v ON_ERROR_STOP=1 -f app/db/seed_accounts.sql
    ```

### Running Locally

```bash
uvicorn app.main:app --reload
```
The swagger UI will be available at [http://localhost:8000/docs](http://localhost:8000/docs).

## Quality & Verification

### Automated Tests
The suite uses a **Hermetic Isolation** pattern:
-   **Session Isolation**: Every test run uses a dedicated schema/database.
-   **Transaction Isolation**: Every individual test case is wrapped in a transaction that rolls back.

Run tests with:
```bash
pytest app/tests/
```

### Pre-commit Hooks
We maintain high standards for code quality and security. Hooks run automatically on every commit:
-   **Formatting**: `Black`
-   **Linting**: `Ruff`
-   **Security**: `Bandit` (Statical analysis for vulnerabilities)

Install hooks manually:
```bash
pre-commit install
```

### E2E Testing
A comprehensive **Postman Collection** is provided at `safeledger_e2e_collection.json`. It includes:
-   Automated JWT extraction and request chaining.
-   Variables for easy testing of transfers, account creation, and health checks.

## Technology Stack

-   **Framework**: [FastAPI](https://fastapi.tiangolo.com/)
-   **ORM**: [SQLAlchemy 2.0](https://www.sqlalchemy.org/) (Async)
-   **Migrations**: [Alembic](https://alembic.sqlalchemy.org/)
-   **Validation**: [Pydantic v2](https://docs.pydantic.dev/)
-   **Database**: [PostgreSQL](https://www.postgresql.org/)
-   **Security**: `BCrypt` for hashing, `python-jose` for JWT tokens.

## License
MIT License - See the [LICENSE](LICENSE) file for details.

## Author
Built and maintained by **Gideon Balogun** (itzgeebee).

### Journal upgrade and access policy

Run migrations with writers stopped. The journal revision takes an exclusive lock
on ledger entries. It checks historical totals by transaction and currency and
requires one infrastructure account per type and currency at most. Resolve any
discrepancies before retrying a failed upgrade. Existing entries receive a
`legacy` header without inferred actor or reversal details. Downgrading discards
journal metadata. Back up the database before upgrading.

Run `psql -v ON_ERROR_STOP=1 -f app/db/reconcile.sql` against the target database
before reopening writes and periodically thereafter. Review every returned row
against the journal. The report never changes balances. A missing projection
is initialized under the account lock on the next posting. A pre-existing
incorrect projection requires separate reconciliation. Run the
[tenant maintenance worker](docs/OPERATION.md#tenant-maintenance) for expiry
events and drift alerts. Balance snapshots and user debit checks sum account
history alongside the projection and active reservations. Mismatches return
HTTP 409. Benchmark high-volume accounts before rollout.

- Account services require the owner or an administrator. Supply the authenticated
  actor explicitly when constructing account, transfer and reversal services.
- Ordinary transfers require `transfers:write` and an owned user source. Use the
  external route for settlement. Reversals require `transfers:reverse` or `admin`.
- Reuse an idempotency key only for the same actor and operation. A legacy global
  key returns HTTP 409. Reconcile the original transaction before any retry.
- Amounts and fees must fit two decimal places. Equivalent decimal spellings
  replay the same transaction. Direct self-transfers are rejected. Audit
  actions distinguish TRANSFER_REPLAY and REVERSAL_REPLAY from originals.
  Corrections use new journal
  entries. Direct updates, deletes and truncation of history are rejected.
- Simulated deposits are disabled by default. For local testing only, set
  `ENABLE_SIMULATION=true` with `ENV=development` or `ENV=test`.

Tests require a disposable PostgreSQL database with schema creation privileges.
Set `TEST_DATABASE_URL` to a `postgresql+asyncpg://` URL. The suite applies
Alembic migrations and checks for model drift in an isolated schema.

### Reservations, statements and events

See [Payments guide](docs/PAYMENTS.md) for the hold lifecycle, balance fields,
statement pagination, signed event delivery and upgrade instructions.

### Business integrations and operations

SafeLedger supports an isolated PostgreSQL database per tenant. Existing
installations use `default`. Apply the latest migrations before starting
the API or worker. See [tenant and key setup](docs/INTEGRATIONS.md) for
provisioning, operator access at `/ops` and rollout. Install the
[async Python SDK](sdk/python/README.md) with `pip install ./sdk/python`.

### Staging and recovery

See the [0.2.0 staging runbook](docs/STAGING.md) for deployment, readiness, operator alerts, failed event redelivery and the restore drill.
