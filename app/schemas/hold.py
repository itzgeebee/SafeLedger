from datetime import datetime
from decimal import Context, Decimal, localcontext
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, ConfigDict, Field, computed_field

from app.schemas.money import MoneyInput


class HoldRequest(MoneyInput):
    model_config = ConfigDict(extra="forbid")
    source_account_id: UUID
    destination_account_id: UUID
    amount: Decimal = Field(gt=0, max_digits=18, decimal_places=2)
    currency: str = Field(pattern="^[A-Z]{3}$")
    expires_at: AwareDatetime | None = None
    reference: str | None = Field(default=None, max_length=128)


class CaptureRequest(MoneyInput):
    model_config = ConfigDict(extra="forbid")
    amount: Decimal = Field(gt=0, max_digits=18, decimal_places=2)


class HoldResponse(HoldRequest):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    status: Literal["reserved", "released", "captured", "expired"]
    transaction_id: UUID | None
    created_at: datetime
    captured_amount: Decimal

    @computed_field
    @property
    def remaining_amount(self) -> Decimal:
        with localcontext(Context(prec=38)):
            return (
                self.amount - self.captured_amount
                if self.status == "reserved"
                else Decimal("0.00")
            )
