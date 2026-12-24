"""Fixed scale request policy for peer postings and holds."""

import re
from decimal import Decimal

from pydantic import BaseModel, field_validator


class MoneyInput(BaseModel):
    @field_validator("amount", "fee_amount", mode="before", check_fields=False)
    @classmethod
    def fixed_point(cls, value):
        if isinstance(value, Decimal) or type(value) is int:
            return value
        if not isinstance(value, str) or not re.fullmatch(
            r"[0-9]{1,16}(?:\.[0-9]{1,2})?", value
        ):
            raise ValueError("Expected unsigned fixed-point money")
        return value

    @field_validator("amount", "fee_amount", check_fields=False)
    @classmethod
    def fixed_scale(cls, value: Decimal):
        if not value.is_finite() or value.as_tuple().exponent < -2 or value.is_signed():
            raise ValueError(
                "Expected unsigned money with at most two fractional digits"
            )
        return value

    @field_validator("currency", check_fields=False)
    @classmethod
    def currency_code(cls, value: str):
        if not re.fullmatch("[A-Z]{3}", value):
            raise ValueError("Use a three-letter uppercase currency")
        return value
