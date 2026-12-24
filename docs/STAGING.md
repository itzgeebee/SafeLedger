# SafeLedger staging runbook

See the [v0.4.0 release notes](releases/v0.4.0.md) and [upgrade and rollback procedure](P9.md#compatibility-and-upgrade-rehearsal). Run `python -m app.preflight` before routing traffic.

## Starting a single tenant

Use an empty Compose project and a private host. Supply distinct random
hex values of at least 32 bytes each for `SECRET_KEY`, `POSTGRES_PASSWORD`,
`LEDGER_PASSWORD` and `OUTBOX_SECRET` through a secret manager. Set
`OUTBOX_URL` to the tenant's trusted HTTPS receiver. Optional `CORS_ORIGINS`
takes comma-separated HTTPS origins without trailing slashes. Browser access
defaults to same origin. Terminate TLS at a trusted proxy. Forward client IP
only from trusted proxies. Check the client address seen by Uvicorn before
load testing. Staging and production limit each tenant and peer IP to 60
requests per fixed minute across replicas. A shared proxy IP shares a quota.
The maintenance process expires old request windows.

```sh
export COMPOSE_FILE=compose.staging.yml
docker compose build migrate
docker compose up --no-build --wait
curl --fail http://127.0.0.1:8000/health/ready
docker compose ps -a
```

The migration job owns the schema. The API and workers use a separate
non-superuser login. The PostgreSQL initialization script runs only on new
volumes. Existing deployments need equivalent grants before migration.
The API listens on loopback. Use separate database credentials and one worker
pair per tenant. Follow [tenant provisioning](INTEGRATIONS.md) for additional
databases. Set OUTBOX_TENANT and MAINTENANCE_TENANT on their respective workers.
Provision managed durable storage, a secret manager and failover before live use.

Stop all writers and workers before upgrading. Snapshot each database. Run
`alembic upgrade head` and `alembic check` against each one. Keep
`app.runtime.REVISION` synchronized with the migration head. Readiness checks
the selected binding, exactly one matching migration head and required columns,
including the fields used for event leases, hold expiry and request cleanup. Production and
staging also check all configured pools at startup. Liveness is independent.
Check each tenant's readiness before routing traffic. Stop workers before
rolling back. Downgrading the runtime revision discards request windows,
heartbeats and delivery generations. Reconcile in-flight deliveries first.

## Operations

Poll the authenticated operator endpoint `GET /api/v1/operations` and surface
these initial thresholds in your monitoring system. The console shows the
same signals. Run a separate liveness monitor for each process. Heartbeats
are shared by worker kind within a database and cannot identify a failed
replica. Missing or future heartbeats are unhealthy. Check the database clock
and restore timeline if the reported age is negative. Compose restarts exited processes. It does not restart a running
process solely because its health check fails.

| Signal | Initial action |
| --- | --- |
| workers.outbox unhealthy after 60 s or maintenance after 180 s | Check process, database and tenant binding |
| counts.drift above zero | Investigate with the [reconciliation procedure](OPERATION.md) immediately |
| counts.failed above zero or oldest_pending_seconds above 120 | Inspect receiver receipts, backlog and retry state |
| longest_lock_wait_seconds above 2 on consecutive polls | Inspect current database lock waiters and blocking sessions |

For a failed event, verify the receiver's durable receipt by event ID and
resolve the cause. With an active operator JWT send
`POST /api/v1/operations/events/{event_id}/redeliver` with JSON
`{"reason":"Receiver recovered after maintenance"}`. HTTP 202 queues the
original ID and payload with a fresh attempt budget. HTTP 409 means the row
is no longer eligible. Recheck state before retrying. Audit records retain
the actor, reason, generation, attempt count and last failure. Consumers must
deduplicate by event ID. Never repeat a payment to redeliver a notification.

Retention is off by default. After archiving receipts and reviewing tenant
retention obligations, set `DELIVERED_RETENTION_DAYS` to a positive integer on
the maintenance worker. It validates this setting at startup before cleanup
or reconciliation. Restart the worker to pick up changes. Each pass removes up to 1,000 delivered events older
than that interval. Pending and failed events remain. Deletion is irreversible.

## Restore and performance drills

Run `python -m ci.drill` from a development install with PostgreSQL client
tools matching the server major version and a disposable loopback DATABASE_URL. The role needs CREATEDB.
The drill creates two randomly named databases and drops only those it
created. It upgrades through P3, runs 100 committed transfers from eight
clients on the same source, checks balances, and measures 15 warm snapshots
at three synthetic history sizes. It uses pg_dump and pg_restore, compares
nine tables including partial captures and pending events, and requires zero
reconciliation differences. Run `bash ci/stack.sh` for a separate disposable
container drill with no live receiver. It removes its own volumes on exit.

Provisional investigation thresholds on a comparable idle runner are 50
postings/s minimum, p95 under 500 ms and median snapshot under 50 ms for
100,000 entries. These are diagnostic targets. Repeat under expected tenant
load before committing to a service level.

For a real recovery, maintain encrypted off-host backups and continuous WAL
archiving. Agree recovery point and time objectives with the tenant. Restore
into a separate isolated database with delivery disabled. Verify bindings,
schema, journal totals, balances, holds, idempotency receipts and outbox
against a consistent source snapshot. Confirm receiver receipts for events
after the recovery point before enabling workers. Fence the previous writers,
switch routing, verify readiness, and monitor discrepancies and queue age.
Record measured recovery time and data loss. A local logical restore does
not qualify a production point-in-time recovery strategy.
