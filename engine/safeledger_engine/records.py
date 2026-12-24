"""Version 1 transfer representation for adapters and JSON transports."""

import re
from decimal import Decimal
from uuid import UUID

from . import Transfer, _minor

_FIELDS = {
    "version",
    "tenant",
    "actor",
    "key",
    "source",
    "destination",
    "currency",
    "amount_minor",
    "fee_minor",
    "reference",
}


def encode(command: Transfer) -> dict:
    if command.fee.is_signed():
        raise ValueError("Unsigned fee required")
    return dict(
        version=1,
        tenant=command.tenant,
        actor=str(command.actor),
        key=command.key,
        source=str(command.source),
        destination=str(command.destination),
        currency=command.currency,
        amount_minor=str(_minor(command.amount)),
        fee_minor=str(_minor(command.fee)),
        reference=command.reference,
    )


def _money(value: str) -> Decimal:
    if not re.fullmatch(r"0|[1-9][0-9]{0,17}", value):
        raise ValueError("Expected canonical minor units")
    return Decimal(value + "e-2")


def decode(record: dict) -> Transfer:
    if (
        not isinstance(record, dict)
        or record.keys() != _FIELDS
        or type(record["version"]) not in (int, float)
        or record["version"] != 1
        or any(
            not isinstance(record[k], str) for k in _FIELDS - {"version", "reference"}
        )
    ):
        raise ValueError("Invalid v1 record")
    command = Transfer(
        tenant=record["tenant"],
        actor=UUID(record["actor"]),
        key=record["key"],
        source=UUID(record["source"]),
        destination=UUID(record["destination"]),
        currency=record["currency"],
        amount=_money(record["amount_minor"]),
        fee=_money(record["fee_minor"]),
        reference=record["reference"],
    )
    if encode(command) != record:
        raise ValueError("Noncanonical record")
    return command
