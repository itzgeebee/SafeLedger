# Reservations, statements and events

## Upgrade

Back up the database and pause writers. Run `alembic upgrade head` and
`alembic check`. Deploy all API processes together before allowing reservations.
Older processes do not account for held funds. Creating the statement index
may block writes on large histories. The migration publishes only new changes.

The P3 migration backfills captured totals without emitting historical events.
Downgrading P3 refuses to discard expiry terms, partial captures, keyed capture
receipts or open alerts. Plan to restore from backup if needed.

Stop the workers and writers before downgrading. Resolve active holds and all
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
| POST /api/v1/holds/{id}/capture | Capture all remaining funds or a specified amount |
| POST /api/v1/holds/{id}/release | Free the remaining amount without a journal entry |

Omit the capture body to collect the outstanding amount. Release also takes
no body. Repeat either terminal action by hold ID. The opposite action returns
HTTP 409. A deactivated source can still release funds.

For a partial capture send `{"amount":"20.00"}` and a fresh `Idempotency-Key`
for each installment. Retry with the same key and amount to receive the
original receipt even after release or expiry. Changing the request for a
used key returns 409. Amounts must be positive and within the remaining
reservation. Each successful capture posts a separate transaction. Read
the hold for current `captured_amount`, `remaining_amount` and the latest
capture's `transaction_id`. Partial holds stay `reserved`.

Set optional `expires_at` on reservation to a future timestamp with timezone,
such as `2030-01-01T12:00:00Z`. Without it, the hold has no deadline. At
expiry the remaining funds are immediately available and new captures fail.
The [maintenance worker](OPERATION.md#tenant-maintenance) records the terminal
state and queues the expiry event. Earlier captures remain posted.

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
journal leg. A reversal includes `reversal_of`. Only captured installments appear on statements. Optional timezone-aware `start` and `end` timestamps
include the start and exclude the end. Supply `next_cursor` as `cursor` on the
next request with the same account and filters. Stop when it is null.
Limits range from 1 to 100. Time ties use the entry UUID.

## Deliver events

Database triggers enqueue `journal.posted`, `hold.reserved`, `hold.captured`,
`hold.partially_captured`, `hold.expired` and `hold.released` inside the originating transaction. Capture produces both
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

The worker checks `OUTBOX_TENANT` against the database when leasing an
event and again when recording the HTTP result. A mismatch stops the worker.
If the receiver already processed the request, the lease can expire and the
event can arrive again. Check the receiver receipt before intervening.
A superseded response only produces a debug log. Warnings report failures
recorded against the current attempt.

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
storage growth. Delivered-only retention is optional. See [staging operations](STAGING.md#operations).
