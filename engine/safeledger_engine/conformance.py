"""Black-box checks for adapters. Run on disposable accounts only."""

import asyncio
from collections import Counter
from dataclasses import replace
from uuid import UUID

from . import Conflict, Receipt, Transfer, _minor


def assert_posting(command: Transfer, fee_account: UUID | None, rows):
    """Compare the complete multiset of (account, currency, direction, Decimal) entries."""
    if command.fee and (
        not isinstance(fee_account, UUID)
        or fee_account in (command.source, command.destination)
    ):
        raise AssertionError("Expected a separate fee account")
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


def _validated(result, command):
    if (
        not isinstance(result, Receipt)
        or not isinstance(result.transaction_id, UUID)
        or result.transfer != command
    ):
        raise AssertionError("Invalid posting receipt")
    return result


async def _conflict(submit, command):
    try:
        await submit(
            replace(
                command, reference="other" if command.reference != "other" else None
            )
        )
    except Conflict:
        return
    raise AssertionError("Changed terms were accepted")


async def _race(submit, command):
    results = await asyncio.gather(
        *(submit(command) for _ in range(4)), return_exceptions=True
    )
    for result in results:
        if isinstance(result, BaseException):
            raise result
        if _validated(result, command) != results[0]:
            raise AssertionError("Concurrent calls returned different receipts")
    return results[0]


async def exercise_replay(submit, command: Transfer):
    """Each call opens a fresh transaction. Compare retries to the original."""
    first = _validated(await submit(command), command)
    if await _race(submit, command) != first:
        raise AssertionError("Replay replaced the original receipt")
    await _conflict(submit, command)
    return first


async def exercise_contention(submit, lookup, command: Transfer):
    """Use an unused key, independent transactions and a disposable funded source."""
    if await lookup(command) is not None:
        raise AssertionError("Expected an unused key")
    first = await _race(submit, command)
    await _conflict(submit, command)
    if _validated(await lookup(command), command) != first:
        raise AssertionError("Recovered a different receipt")
    return first


async def exercise_effects(
    submit, lookup, command: Transfer, rows, fee_account: UUID | None
):
    """Supply fresh transactions and an isolated journal of (account text, signed minor units)."""
    if await rows():
        raise AssertionError("Expected an empty journal slice")
    if command.fee and (
        not isinstance(fee_account, UUID)
        or fee_account in (command.source, command.destination)
    ):
        raise AssertionError("Expected a separate fee account")
    first = await exercise_contention(submit, lookup, command)
    # The host lost a reply after commit. Recover without submitting new terms.
    await submit(command)
    if _validated(await lookup(command), command) != first:
        raise AssertionError("Receipt changed after lost reply")
    expected = Counter(
        (str(line.account or fee_account), line.minor) for line in command.lines
    )
    if Counter(tuple(row) for row in await rows()) != expected:
        raise AssertionError("Unexpected durable journal effects")
    return first
