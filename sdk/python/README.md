# SafeLedger Python client

Connect a Python backend to a self-hosted SafeLedger service over HTTP. Read a wallet, pay a merchant, reserve funds and check what happened after a timeout. Your application can keep its own database. SafeLedger runs its ledger on PostgreSQL.

The client is asynchronous. It gives you access to a server you operate or have permission to use. You still need a service URL, an API key and test accounts. For a first example that runs entirely on your laptop without a server, try [safeledger-engine](https://pypi.org/project/safeledger-engine/). To share a PostgreSQL transaction with an order, use [safeledger-postgres](https://pypi.org/project/safeledger-postgres/).

## Connect to a test wallet

Use Python 3.11+ and synthetic funds. Start with the [staging runbook](https://github.com/itzgeebee/SafeLedger/blob/v0.5.0/docs/STAGING.md) if you need a persistent server. The disposable smoke test removes its containers when it finishes.

```sh
python -m pip install safeledger-client==0.5.0.post1
```

Use the account owner's login to [issue a scoped API key](https://github.com/itzgeebee/SafeLedger/blob/v0.5.0/docs/INTEGRATIONS.md#issue-and-revoke-keys). Set the following environment variables in your backend. Keep the secret out of browser code, logs and Git.

- `SAFELEDGER_ORIGIN` is the HTTPS origin without an API path. Plain HTTP works only on loopback.
- `SAFELEDGER_KEY` is the returned secret. Grant `accounts:read` for balances and `transfers:read` for statements, holds and receipt lookups.
- `SAFELEDGER_TENANT` selects the configured business database and defaults to `default`. Use the tenant where the key was issued.
- `ACCOUNT_ID` is the UUID of a wallet the key owner can read.

Save this as `wallet.py` and run `python wallet.py`.

```python
import asyncio
import os
from safeledger import Client, LedgerError, UnknownOutcome

async def main():
    async with Client(
        os.environ["SAFELEDGER_ORIGIN"],
        os.environ["SAFELEDGER_KEY"],
        tenant=os.getenv("SAFELEDGER_TENANT", "default"),
    ) as api:
        account = os.environ["ACCOUNT_ID"]
        try:
            wallet = await api.balance(account)
            print(wallet["book_balance"], wallet["held_balance"],
                  wallet["available_balance"])
            page = await api.statement(account, limit=25)
            print(len(page["entries"]), page["next_cursor"])
        except LedgerError as error:
            print(error.status, error.request_id)
            raise

asyncio.run(main())
```

The first line reports the posted total, the amount reserved and what the wallet can spend. With ₦50 posted and ₦10 held, ₦40 is available. The second line shows the number of statement entries and the cursor for the next page. The client returns money as Decimal values.

## Pay once and find the receipt

The following snippets go inside the client context after the read example. Grant `transfers:write` as well. Set `SHOP_ID` to a different test wallet UUID in NGN. Provision a separate active fee account. Persist a unique order key and the complete request in your application before sending.

```python
shop = os.environ["SHOP_ID"]
key = "book-17"
try:
    payment = await api.transfer(account, shop, "10.00", "NGN",
                                 key=key, fee="0.25", reference="book-17")
except UnknownOutcome:
    # The server may have committed. Look up the original key.
    payment = await api.receipt(key)
print(payment["transaction_id"])
```

The buyer pays ₦10.25, the shop receives ₦10 and the fee account receives ₦0.25. Compare the receipt with the saved intent before fulfilling the order. Keep the original transaction ID for reconciliation.

Use decimal strings such as `"10.00"` or Decimal values. The v0.5.0 HTTP API rejects exponent notation, signed zero and more than two fractional digits. A portable v1 transfer record uses integer strings in minor units instead. Do not send `"1000"` to the HTTP API for a ₦10 payment.

## Collect only what shipped

Try this with a separate order. A reservation reduces available funds. A capture posts a payment. A release frees the unspent remainder.

```python
hold = await api.reserve(account, shop, "10.00", "NGN", key="book-18")
part = await api.capture(hold["id"], amount="3.00", key="book-18-1")
print(part["remaining_amount"])  # 7.00 before release
await api.release(hold["id"])
current = await api.hold_receipt("book-18")
saved = await api.capture_receipt(hold["id"], "book-18-1")
print(current["status"], saved["transaction_id"])
```

Use a distinct key per installment. Supply a future timezone-aware ISO timestamp as `expires_at` on reserve to set a deadline. Without a deadline a reservation can persist until explicitly resolved. Check current state before resuming an interrupted workflow.

## Diagnose an uncertain response

- The SDK makes no automatic retries. Its default HTTP timeout is 15 seconds. A lost or unreadable write response can raise UnknownOutcome. Read transport failures propagate through HTTPX.
- If lookup fails or has no receipt yet, leave the order pending. Reconcile using the same tenant and owner. Retry only the original request with identical terms and key. A new key can charge the wallet again.
- For an HTTP error, LedgerError exposes status, detail and request_id. Check tenant, scopes and expiry for access errors. Investigate a key conflict against the saved request. For 422, check [input rules](https://github.com/itzgeebee/SafeLedger/blob/v0.5.0/docs/P12.md).
- A webhook can arrive after the payment commits. Verify the signature, store the event ID and handle duplicate deliveries safely.

[Interactive example](https://safeledger.pages.dev/) · [Payment lifecycle](https://github.com/itzgeebee/SafeLedger/blob/v0.5.0/docs/PAYMENTS.md) · [Production readiness](https://github.com/itzgeebee/SafeLedger/issues/65)
