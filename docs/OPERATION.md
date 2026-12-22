# Operational Runbook — Idempotency & Reservations

This short runbook describes what to do if idempotency reservations become stuck or you observe unusual behavior in production.

1. Symptoms

   - Stalled transfers returning 409 / DuplicateTransactionError
   - Long-running transactions waiting on advisory locks
   - Idempotency records present without `response_body` for longer than expected

2. Immediate checks

   - Inspect DB: `SELECT * FROM idempotency_keys WHERE response_body IS NULL ORDER BY created_at DESC LIMIT 50;`
   - Check for long-running transactions: `SELECT * FROM pg_stat_activity WHERE state = 'active' AND query_start < now() - interval '30 seconds';`
   - Check advisory lock contention: query `pg_locks` and `pg_stat_activity` to find waiters.

3. Recovery steps

   - If a transaction is genuinely stuck, first identify if it's a worker or a request; restart the offending process only after confirming it is safe.
   - For idempotency records without response bodies older than a threshold (e.g., 15 minutes), investigate logs; only manually populate `response_body` if you can deterministically reconstruct the original response.
   - Never delete idempotency records as a shortcut — prefer safe reconciliation or reversal flows.

4. Preventive measures
   - Add observability for `idempotency.reserve.attempt`, `idempotency.reserve.result`, and `transfer.idempotency.duplicate_inflight` (already present in codebase's lightweight stubs).
   - Monitor advisory-lock wait durations and alert on high percentiles.
   - Add a reconciliation job to detect and surface long-running reservations.

## Tenant maintenance

Upgrade each database with writers paused. Run one supervised process per
tenant using that database's asyncpg `DATABASE_URL` and the API settings.

```sh
MAINTENANCE_TENANT=default python -m app.maintenance
```

For an external scheduler, add `--once`. The worker verifies the database
binding before every batch. Each pass removes up to 1,000 request windows
older than two minutes, then expires up to ten batches of 250 holds. Both
operations skip locked rows. The worker reconciles balances, applies any
configured retention and records a heartbeat even when expiry work remains.

A full tenth batch shortens the delay before the next pass from 60 seconds
to one second. With `--once`, a pass returns after this same bounded amount
of work. Schedule another pass to process any remaining backlog.
A binding or database failure exits the process. Monitor
process failures, elapsed time, scan cost and delivery backlog. Run the
[delivery worker](PAYMENTS.md#deliver-events) separately for each tenant.

Each scan compares all journal totals against projections. Concurrent scans
serialize per database. New or changed differences enqueue
`balance.drift_detected` in the same transaction as the alert. Unchanged
differences stay open without repeated events. A clean comparison clears
the alert and emits `balance.drift_resolved` with the last discrepant values.
The operator console shows the total and oldest 25 from the last successful
scan. A zero count alone cannot establish that the worker is healthy.

1. Confirm the tenant and run `app/db/reconcile.sql` on the same database.
   Inspect the account, currency, ledger total and cached amount. A missing
   projection appears as null and may reflect historical data.
2. Investigate affected postings and stop affected writers before a reviewed
   repair. The scanner never edits balances. Preserve journal history and
   avoid replaying payments to adjust a projection.
3. Run a fresh pass with `--once`, verify the query returns no differences
   and confirm delivery of the resolution event.
