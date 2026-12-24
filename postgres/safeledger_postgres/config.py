"""Posting limits for hosts that supply their own sessions."""

from typing import NamedTuple


class Limits(NamedTuple):
    MIN_TRANSACTION_AMOUNT: str = "0.01"
    MAX_TRANSACTION_AMOUNT: int = 10_000_000


def get_settings() -> Limits:
    return Limits()
