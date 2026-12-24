# SafeLedger Python client

The asynchronous `safeledger-client` package connects to a SafeLedger server.
It supports transfers, balances, statements, reservations and partial captures.
Import it as `safeledger`. The server is distributed separately.

## Install

Run `python -m pip install safeledger-client==0.5.0`. Use
`await client.hold_receipt(order_key)` to find the current reservation or
`await client.capture_receipt(hold_id, capture_key)` to recover a saved
capture response. Both require a v0.4.0 or newer server and transfers:read. Use
`await client.receipt(order_key)` with `transfers:read` for scoped peer transfer
lookup. Treat unknown outcomes as pending and retain the original key and
terms. See the [recovery guide](https://github.com/itzgeebee/SafeLedger/blob/v0.5.0/docs/P9.md).

Download the client wheel from [GitHub Releases](https://github.com/itzgeebee/SafeLedger/releases/tag/v0.5.0)
and run `python -m pip install ./safeledger_client-0.5.0-py3-none-any.whl`.
Alternatively, from the repository root, run `python -m pip install ./sdk/python` with
Python 3.11 or newer. Configure a [scoped API key](https://github.com/itzgeebee/SafeLedger/blob/v0.5.0/docs/INTEGRATIONS.md).
Grant `accounts:read` and `transfers:read`.

## Read a wallet

The example reads the available balance and first statement page.

```python
import asyncio
import os
from safeledger import Client, LedgerError

async def main():
    async with Client(
        os.environ["SAFELEDGER_ORIGIN"],
        os.environ["SAFELEDGER_KEY"],
        tenant=os.getenv("SAFELEDGER_TENANT", "default"),
    ) as api:
        account = os.environ["ACCOUNT_ID"]
        try:
            print((await api.balance(account))["available_balance"])
            page = await api.statement(account, limit=25)
            print(len(page["entries"]), page["next_cursor"])
        except LedgerError as error:
            print(error.status, error.request_id)
            raise

asyncio.run(main())
```

Use an HTTPS origin without an API path. HTTP is allowed only on loopback.
The client preserves money as Decimal. Supply amounts as decimal strings
or Decimal objects with up to two decimal places. The HTTP timeout defaults
to 15 seconds. HTTP errors expose `status`, `detail` and `request_id`.
Network failures propagate as HTTPX exceptions.

## Post a payment

Use `transfers:write` and replace `source` and `destination` with account UUIDs.
Run these examples inside the client context.

```python
# Direct posting
payment = await api.transfer(source, destination, "12.40", "NGN",
                             key="order-42", reference="invoice-42")

# Separate reservation for another order
hold = await api.reserve(source, destination, "20.00", "NGN", key="order-43")
current = await api.hold(hold["id"])
# When approved, capture. To cancel instead, call api.release(hold["id"]).
receipt = await api.capture(hold["id"])
```

The SDK never retries automatically. Persist your original idempotency key and
request terms before sending. After a timeout, reconcile the result or repeat
the identical request with the same key. For capture and release, look up the
hold first and retry only the original action by ID.

Supply a future timezone-aware ISO timestamp as `expires_at` to bound a
reservation. Omit it for a hold without a deadline. Each installment needs a
distinct key. Reuse the same key and amount after a timeout.

```python
from decimal import Decimal

order = await api.reserve(source, destination, "60.00", "NGN", key="order-44",
                          expires_at="2030-01-01T12:00:00Z")
receipt = await api.capture(order["id"], amount="20.00", key="order-44-item-1")
assert receipt["remaining_amount"] == Decimal("40.00")
await api.release(order["id"])  # Free only the unspent 40.00
```
