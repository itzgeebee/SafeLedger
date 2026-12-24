# SafeLedger architecture

## Runtime boundaries

```mermaid
flowchart LR
    Client[Python SDK or HTTP client] --> API[FastAPI]
    Host[Authenticated Python host] --> Adapter[PostgreSQL adapter]
    Adapter -->|Host transaction| DB
    Operator[Operator console] --> API
    API --> Pool[Configured tenant pool]
    Pool --> DB[(Tenant PostgreSQL)]
    Migration[Alembic migration job] --> DB
    Maintenance[Maintenance worker] --> DB
    Delivery[Outbox worker] --> DB
    Delivery -->|Signed HTTPS| Receiver[Tenant receiver]
```

The diagram shows one tenant. Each additional tenant gets a separate database
and worker pair. The API resolves a single `X-Tenant-ID` header through a
configured pool map, defaulting to `default`. A database binding check guards
against selecting the wrong tenant. The caller supplies no database URL.
See [pool selection](../app/db/tenants.py) and [credential scopes](INTEGRATIONS.md).

## Integration boundaries

The API authenticates the owner, selects the tenant and passes its session,
actor and amount limit to [the shared peer transfer operation](../app/engine.py).
The operation checks tenant binding inside a savepoint, posts through the
transfer service and records the audit entry before returning. The enclosing
transaction controls durability. A committed receipt remains replayable when
the limit is reduced. A new command must satisfy today's limit.

The [TypeScript merchant](../examples/merchant/merchant.ts) uses an independent
MySQL database. Its durable order key and webhook inbox allow recovery across
separate commits. PostgreSQL remains the ledger database. See the
[recovery contract](P7.md) for unknown outcomes and retention.

The [embedded adapter](P9.md) packages the posting and hold services under
safeledger_postgres. The host supplies its session and trusted actor. Each
operation checks tenant binding in a savepoint. A receipt is provisional
until the outer transaction commits. The planner calculates signed minor
units and the adapter conformance checks compare account, currency, direction
and amount against actual journal lines. PostgreSQL is the supported ledger database. SQLite demonstrates a durable
transfer subset. MemoryStore provides process-local replay tests.

## v0.5.0 adapter contract

The engine requires only post. RecoveryStore adds lookup and HoldStore
adds the reservation lifecycle. A PostgreSQL lookup checks read scope,
actor, tenant binding and the original request hash before returning a
receipt. A missing result can mean the original request is still in flight.
The host owns commit and rollback through [transaction](P10.md).

Payment routes preserve numeric tokens until fixed-point validation.
Portable v1 records use integer strings for minor units. Both representations
use two fractional digits. See [input compatibility](P12.md).

## What commits together

1. The [transfer service](../app/services/transfer_service.py) scopes the
   request key to the actor and operation. It normalizes amounts and fees,
   checks for a previous response and resolves infrastructure accounts.
2. Writers acquire account locks in deterministic order. The service checks
   ownership, claims the key or replays a concurrent winner, then verifies
   spendable funds. A failed posting rolls back its new key reservation.
3. The journal records a header and positive debit and credit legs. PostgreSQL
   enforces balanced postings and append-only history. Balance projections,
   the response and transactional outbox records commit with the posting.
4. The HTTP handler records the financial action or replay. A retry with
   changed terms conflicts. A reversal creates a linked compensating posting.

For a transfer of 10 with a fee of 1, the source debit is 11, the recipient
credit is 10 and the system credit is 1. All legs use the same currency.

## Balance and reservation model

[Balance snapshots](../app/services/balance_service.py) read journal totals,
the cached projection and open reservations in one statement. A missing
projection can be initialized under lock from history. An existing mismatch
returns a conflict. Summing account history adds work on high-volume wallets.

| Quantity | Definition |
| --- | --- |
| Book | Posted credits minus posted debits |
| Held | Uncaptured amounts on unexpired reserved holds |
| Available | Book minus held |

A reservation changes held funds without posting to the journal. Capture
locks the hold and affected accounts. Each successful installment creates a
posting and reduces the amount held. Keyed receipts survive later transitions.
Release or expiry frees only the outstanding amount. Deadline checks apply
before the maintenance sweep records the expiry. See [hold semantics](PAYMENTS.md).

## Failure and recovery

| Failure | Behavior | Operator response |
| --- | --- | --- |
| Client loses a response | The committed receipt can be replayed | Reuse the original terms and key |
| Worker crashes after sending | An expired lease can cause redelivery | Deduplicate by event ID |
| Receiver repeatedly fails | Delivery stops after five attempts | Verify receipt, resolve the cause and request audited redelivery |
| Cached balance differs | Affected debit checks fail and maintenance records drift | Investigate the journal before any repair |
| Old schema is deployed | Production startup or readiness fails | Verify migration head and binding before routing traffic |

The [delivery worker](../app/outbox.py) releases database locks before HTTP.
Attempt and generation checks prevent an old completion from overwriting a
new delivery cycle. Delivery is at least once. Receivers must durably record
the event before acknowledging it.

[Maintenance](../app/maintenance.py) expires holds in batches, compares
projections with journal totals and emits alerts when discrepancies change.
It never repairs balances automatically. Worker heartbeats measure freshness
per worker kind. Monitor each replica separately. See [recovery and alerts](STAGING.md).
