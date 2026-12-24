# Changelog

## 0.5.0 — 2026-12-24

[Portable ledger integrations](docs/releases/v0.5.0.md) includes
[P10](https://github.com/itzgeebee/SafeLedger/pull/98),
[P11](https://github.com/itzgeebee/SafeLedger/pull/107) and
[P12](https://github.com/itzgeebee/SafeLedger/pull/112).

### Added

- Read-only embedded transfer lookup, an async PostgreSQL transaction
  context and optional recovery and hold protocols.
- A v1 transfer schema with Python and TypeScript readers, shared fixtures,
  first-write contention checks and a file-backed SQLite reference example.
- A restored-database adapter upgrade rehearsal, package version checks
  and compatibility checks against both 0.2.1 and 0.4.0.

### Fixed and changed

- Reject inactive fee accounts and fee recipients that overlap a posting
  participant. Retrieve already committed receipts using their original terms.
- Validate HTTP money before numeric rounding. Signed zero, exponent
  notation and excess fractional digits now return 422. Audit callers
  before upgrading. Both fixed-point numbers and strings remain supported.
- Compare retries with the first receipt and validate journal routing.
  No database migration is required from 0.4.0.

## 0.4.0 — 2026-12-24

[Embedded PostgreSQL and payment recovery](docs/releases/v0.4.0.md) includes
[P8](https://github.com/itzgeebee/SafeLedger/pull/77) and
[P9](https://github.com/itzgeebee/SafeLedger/pull/86).

### Added

- A dependency-free transfer planner, typed storage contract, replay simulator
  and conformance checks for account routing and idempotency.
- A standalone PostgreSQL adapter for host-owned transfers, holds, partial
  captures, release and expiry-aware reads. The host controls durability.
- Owner-scoped GET endpoints and Python and TypeScript client methods for
  reservation lookup by key and recovery of a specific capture.
- Read-only tenant preflight and separate wheel and source installation checks.

### Fixed and changed

- Python hold validation now uses explicit decimal precision. A host's
  rounding context can no longer hide an incorrect remaining amount.
- Limits include fees. Use uppercase currency codes and at most two fractional
  digits even when extra digits are zero. Check inputs before upgrading.
- No database migration from v0.3.0. Upgrade the server before depending on
  keyed hold reads. See the [upgrade rehearsal](docs/P9.md).

## 0.3.0 — 2026-12-23

[Developer integration release](docs/releases/v0.3.0.md) covering
[P6](https://github.com/itzgeebee/SafeLedger/pull/57) and
[P7](https://github.com/itzgeebee/SafeLedger/pull/66).
GitHub assets include the server, Python client, private TypeScript reference
package, deployment source and OpenAPI schema.

### Integration changes

- Added a scoped read-only peer transfer receipt lookup and stable payment
  error codes in the `X-SafeLedger-Error` header. Existing detail bodies remain.
- Shared peer-transfer posting and audit logic between HTTP and the internal
  PostgreSQL adapter. The caller retains ownership of the outer transaction.
- Added Python and TypeScript validation for complete transfer receipts,
  fixed-point amounts and matching terms. Padded keys and previously accepted
  loose numeric strings may now fail client validation.
- Added shared payment fixtures, a MySQL merchant recovery example, tenant
  contention checks and a release build that compares two fresh builds.
- A transfer now checks the locked wallet currencies before calculating
  available funds. A mismatched currency returns `CURRENCY_MISMATCH`.
- A reduced transfer limit applies to new commands. Committed requests
  retain their original receipt. The 48-hour key timestamp does not permit reuse.

### Upgrade notes

- The PostgreSQL revision remains `ce104890ab17`. Consult the
  [upgrade and recovery guide](docs/P7.md) before upgrading from v0.2.1.
- Use the v0.3.0 client wheel for the new receipt method. The existing
  v0.2.0 SDK supports the earlier wallet operations.
- [Production readiness](https://github.com/itzgeebee/SafeLedger/issues/65)
  remains open. Use synthetic funds for evaluation.

## 0.2.1 — 2026-12-23

[Eight P5 fixes](https://github.com/itzgeebee/SafeLedger/pull/47) for the server.
The PostgreSQL schema stays at `ce104890ab17`. The
[Python client](https://pypi.org/project/safeledger-client/0.2.0/) stays at 0.2.0.

### Fixed

- Reject ambiguous migration heads and missing worker columns at readiness.
- Mark future worker heartbeats unhealthy and check tenant bindings on both
  sides of webhook delivery. Ignore superseded failure responses in warnings.
- Validate retention before maintenance writes. Bound cleanup and hold expiry
  so that busy rows and large backlogs allow reconciliation to proceed.

### Deployment

Back up each tenant database, run Alembic to head and restart the API and
both workers together. Check readiness, heartbeats and the outstanding queue.
See the [validation report](docs/releases/v0.2.1.md) for the failure drills,
artifact guide and limits of the staging evidence.

## 0.2.0 — 2026-12-22

This release covers 28 issues across five milestones. The server and the
`safeledger-client` distribution share version 0.2.0.

### Added

- [P1 · Payments](https://github.com/itzgeebee/SafeLedger/pull/12) added
  reservations, capture and release, book and available balances, paginated
  statements and a transactional outbox for signed notifications.
- [P2 · Integrations](https://github.com/itzgeebee/SafeLedger/pull/17) added
  database-per-tenant isolation, scoped revocable keys, an asynchronous
  Python client and an operator dashboard.
- [P3 · Reliability](https://github.com/itzgeebee/SafeLedger/pull/26) added
  optional hold deadlines, keyed partial captures, scheduled reconciliation
  and durable alerts for detected and resolved discrepancies.
- [P4 · Operations](https://github.com/itzgeebee/SafeLedger/pull/35) added
  schema-aware startup and readiness, migration-gated staging, worker health,
  shared request limits, audited redelivery, optional retention for delivered
  events, a restore drill and CI package builds.

### Fixed

- [P0 · Integrity](https://github.com/itzgeebee/SafeLedger/pull/7) preserved
  historical balances when projections are missing, enforced account access,
  strengthened immutable and balanced postings, and made schema setup and
  infrastructure account seeding repeatable.
- Overlapping identical transfers replay the winner even when the original
  debit consumes the available funds. Equivalent decimal spellings replay
  consistently. Audit records distinguish retries from new postings.
- Reversals report principal and fees separately. Direct self-transfers are
  rejected. An inconsistent cached balance blocks affected user debits.

### Upgrade notes

1. Stop workers and writers. Back up every tenant and investigate differences
   reported by `app/db/reconcile.sql`. Check historical transactions balance
   by currency and resolve duplicate infrastructure accounts before migrating.
2. Run `alembic upgrade head` and `alembic check` per database. Confirm revision
   `ce104890ab17`, tenant binding and runtime grants. Deploy compatible API and
   worker versions together. Production rejects unsafe debug and simulation flags.
3. Verify readiness, reconciliation, worker heartbeats and receiver receipts
   before reopening traffic. Follow the [runbook](docs/STAGING.md) for recovery.

Legacy global keys can return HTTP 409 and require reconciliation. Existing
holds retain their terms. A bodyless capture collects the outstanding amount.
Each amount-based capture requires its own idempotency key. Some downgrades
refuse to discard active terms or receipts. Preserve the pre-upgrade backup.
