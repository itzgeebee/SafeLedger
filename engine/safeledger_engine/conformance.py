"""Black-box checks for adapters. Run on disposable accounts only."""

import asyncio
from collections import Counter
from dataclasses import replace
from uuid import UUID

from . import Conflict, Transfer, _minor


def assert_posting(command: Transfer, fee_account: UUID, rows):
    """Compare the complete multiset of (account, currency, direction, Decimal) entries."""
    expected = Counter(
        (
            line.account or fee_account,
            command.currency,
            "DEBIT" if line.minor < 0 else "CREDIT",
            abs(line.minor),
        )
        for line in command.lines
    )
    actual = Counter(
        (account, currency, side, _minor(amount))
        for account, currency, side, amount in rows
    )
    if actual != expected:
        raise AssertionError("Journal routing or amounts differ from the plan")


async def exercise_replay(submit, command: Transfer):
    """submit opens a fresh transaction per call. The first response is deliberately discarded."""
    await submit(command)
    receipts = await asyncio.gather(*(submit(command) for _ in range(4)))
    if len(set(receipts)) != 1 or receipts[0].transfer != command:
        raise AssertionError("Replay changed the receipt")
    try:
        await submit(
            replace(
                command, reference="other" if command.reference != "other" else None
            )
        )
    except Conflict:
        return receipts[0]
    raise AssertionError("Changed terms were accepted")
