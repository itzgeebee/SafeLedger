# SafeLedger Engine

Work out which accounts change when someone pays, and give a repeated request the same receipt. This experimental Python library handles the accounting plan for a transfer between two wallets in one currency. Your application supplies the accounts and chooses where to save the result.

**Start here to learn double entry.** The example runs offline after installation. You need Python 3.11+ and no database. The core uses only the standard library. Use synthetic funds.

## Try a payment with a fee

Ada buys a ₦10.00 book. The shop gets ₦10.00 and the platform charges Ada ₦0.25. One naira is 100 kobo, so the three changes in kobo are −1025, +1000 and +25. They sum to zero. These changes belong to one journal posting, the permanent record a durable store would write for the purchase.

```sh
python -m pip install safeledger-engine==0.5.0.post1
```

Save the following as `purchase.py` and run `python purchase.py`.

```python
import asyncio
from dataclasses import replace
from decimal import Decimal
from uuid import uuid4

from safeledger_engine import Conflict, Engine, MemoryStore, Transfer
from safeledger_engine.records import decode, encode

async def main():
    payment = Transfer(
        tenant="default", actor=uuid4(), key="book-17",
        source=uuid4(), destination=uuid4(), currency="NGN",
        amount=Decimal("10.00"), fee=Decimal("0.25"),
    )
    changes = [line.minor for line in payment.lines]
    print(changes, sum(changes))

    engine = Engine(MemoryStore())
    original = await engine.post(payment)
    record = encode(payment)
    print(record["amount_minor"], record["fee_minor"])
    replay = await engine.post(decode(record))
    print(original.transaction_id == replay.transaction_id)

    try:
        await engine.post(replace(payment, amount=Decimal("11.00")))
    except Conflict:
        print("Same key, different price")

asyncio.run(main())
```

Expected output

```text
[-1025, 1000, 25] 0
1000 25
True
Same key, different price
```

## Why the second submission is safe here

The tenant identifies the business, the actor identifies the caller and the key identifies one intent within that pair. An identical submission returns the first receipt. Changing the price while keeping the key raises a conflict. A second purchase needs its own key. Save the original command, including account IDs and reference, before sending a real request to a durable store.

The example creates new IDs and a new store each run. MemoryStore forgets everything on restart and accepts simulated accounts without checking ownership or available funds. A balanced plan alone cannot tell you whether Ada has enough money.

## Move a command between languages

Use Decimal values in major units for Python and currencies with two fractional digits. The [v1 JSON record](https://github.com/itzgeebee/SafeLedger/blob/v0.5.0/contracts/transfer-v1.schema.json) carries integer **strings** in minor units. For ₦10.00, Python uses `Decimal("10.00")`, HTTP uses `"10.00"` and the record uses `"1000"`. Keep strings intact in JavaScript. The [TypeScript reference](https://github.com/itzgeebee/SafeLedger/tree/v0.5.0/sdk/typescript) reads the same format.

Encoding saves the instruction. It proves neither authorization nor settlement. Authenticate the caller independently, check the selected tenant and validate account access before posting.

## Add storage or use the service

- [safeledger-postgres](https://pypi.org/project/safeledger-postgres/) installs the matching engine. It supports durable postings, a shared order transaction, lookup and holds. The host owns authentication, migrations, commit and workers.
- [safeledger-client](https://pypi.org/project/safeledger-client/) talks to a running SafeLedger HTTP service. Choose this when the ledger is in a separate application.
- Building an adapter? Implement the async Store contract. Keep the key, terms, receipt and balanced entries atomic under concurrent requests. RecoveryStore adds lookup and HoldStore adds reservations. Check optional capabilities before using them. MemoryStore supports neither extension. Follow the [adapter tests and SQLite exercise](https://github.com/itzgeebee/SafeLedger/blob/v0.5.0/docs/P11.md).

[Interactive walkthrough](https://safeledger.pages.dev/) · [Source](https://github.com/itzgeebee/SafeLedger/tree/v0.5.0/engine) · [Production readiness](https://github.com/itzgeebee/SafeLedger/issues/65)
