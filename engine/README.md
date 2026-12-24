# SafeLedger Engine

Experimental Python 3.11+ peer transfer planner. Install from PyPI
with `python -m pip install safeledger-engine==0.5.0`. Only the standard library is required at
runtime. The planner handles currencies with two fractional digits.

```python
import asyncio
from decimal import Decimal
from uuid import uuid4
from safeledger_engine import Engine, MemoryStore, Transfer

payment = Transfer(
    actor=uuid4(), tenant="default", key="order-17",
    source=uuid4(), destination=uuid4(), currency="NGN",
    amount=Decimal("10.00"), fee=Decimal("0.25"),
)
assert [line.minor for line in payment.lines] == [-1025, 1000, 25]

async def demo():
    engine = Engine(MemoryStore())
    receipt = await engine.post(payment)
    assert await engine.post(payment) == receipt

asyncio.run(demo())
```

MemoryStore simulates replay in a single process. It accepts synthetic
accounts without checking ownership or balances and loses all state on
restart. Use the PostgreSQL bridge for durable writes. The host is
responsible for authentication and the enclosing transaction.
See [integration guidance](https://github.com/itzgeebee/SafeLedger/blob/v0.5.0/docs/P11.md).
