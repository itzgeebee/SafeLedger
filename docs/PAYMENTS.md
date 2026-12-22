# Reservations, statements and events

## Upgrade

Back up the database and pause writers. Run `alembic upgrade head` and
`alembic check`. Deploy all API processes together before allowing reservations.
Older processes do not account for held funds. Creating the statement index
may block writes on large histories. The migration publishes only new changes.

Stop the worker and writers before downgrading. Resolve active holds and all
undelivered events first. The downgrade checks both conditions and removes
hold history and delivery receipts. Archive them before downgrading.

## Reserve funds

Use a bearer token belonging to the source account owner with the
`transfers:write` scope. Both accounts must be distinct, active user accounts
in the requested currency. Send `POST /api/v1/holds` with an
`Idempotency-Key` header, for example `order-42`, and a JSON body.

```json
{
  "source_account_id": "8bac90b6-59fe-4c88-8211-51d16ed06e14",
  "destination_account_id": "3403a4c5-2df3-4e60-9530-437584d9d015",
  "amount": "60.00",
  "currency": "NGN",
  "reference": "order-42"
}
```

The response includes the hold ID and starts in `reserved`. Retrying with
the same owner, key and terms returns the same hold in its current state.
Changed terms return HTTP 409. The key remains reserved for the life of the record.

| Request | Result |
| --- | --- |
| GET /api/v1/holds/{id} | Read the owner's hold |
| POST /api/v1/holds/{id}/capture | Post the full transfer and return its transaction ID |
| POST /api/v1/holds/{id}/release | Free the full amount without a journal entry |

Transition requests have no body. Retry the same action by hold ID. Repeating
the winning action returns its result. The opposite action returns HTTP 409.
Holds require explicit resolution. This version has no automatic expiry,
partial capture or hold fees. A deactivated source can still release funds.

## Read balances and statements

`GET /api/v1/accounts/{id}/balance` uses the account currency by default.
An explicit currency must match. The original `balance` field equals
`book_balance`. All amounts are decimal strings. For a wallet starting with 100:

| Action | Book | Held | Available |
| --- | ---: | ---: | ---: |
| Reserve 60 | 100 | 60 | 40 |
| Capture that hold | 40 | 0 | 40 |
| Alternatively release it | 100 | 0 | 100 |

Available funds limit user debits including fees and reversals.

`GET /api/v1/accounts/{id}/statement?limit=50` returns the owner's posted
entries newest first. Administrators may also read statements. Each row is one
journal leg. A reversal includes `reversal_of`. Pending and released holds
have no statement entries. Optional timezone-aware `start` and `end` timestamps
include the start and exclude the end. Supply `next_cursor` as `cursor` on the
next request with the same account and filters. Stop when it is null.
Limits range from 1 to 100. Time ties use the entry UUID.

## Deliver events

Database triggers enqueue `journal.posted`, `hold.reserved`, `hold.captured`
and `hold.released` inside the originating transaction. Capture produces both
a journal event and a hold event. Events accumulate even with no worker running.

For one trusted receiver covering this entire installation, supply `DATABASE_URL`,
`OUTBOX_URL` (HTTPS) and `OUTBOX_SECRET` (at least 32 random bytes encoded as
text) through the worker environment. Run `python -m app.outbox` separately.
All workers must use the same destination. Do not configure a customer-specific
endpoint. Before changing receivers, review the backlog.

Each POST contains `id`, `type`, `created_at` and `data`. Journal events include
the transaction ID, operation and reversal link. Hold events include hold ID,
transaction ID when captured, amount and currency. No ordering guarantee applies.
Deduplicate by event ID, including after a timeout. The ID is also sent in
`X-SafeLedger-Id`.

Verify `X-SafeLedger-Signature` in constant time against the lowercase hex
HMAC-SHA256 using the UTF-8 secret over the ASCII `X-SafeLedger-Timestamp`
(Unix seconds), a literal dot and the exact request bytes. Reject stale timestamps.
Acknowledge with a 2xx response after durable processing. Redirects are disabled.

A worker leases an event for 60 seconds and bounds each request to 15 seconds.
Failed attempts retry after 5, 10, 20 and 40 seconds. After five attempts the
event is marked failed. A crash can cause redelivery when the lease expires.
Inspect pending and failed deliveries with this read-only query.

```sql
SELECT id, kind, created_at, attempts, next_attempt, failed_at, last_error
FROM outbox_events
WHERE delivered_at IS NULL
ORDER BY created_at;
```

Investigate failed deliveries against receiver receipts by event ID. Never
repost the financial transaction to repair delivery. Monitor queue age and
storage growth. There is no automatic deletion of delivery records.
