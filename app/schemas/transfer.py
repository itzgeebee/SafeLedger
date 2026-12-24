from datetime import datetime
from decimal import Context, Decimal, localcontext
from typing import Optional
from uuid import UUID

from pydantic import BaseModel, Field, model_validator

from app.schemas.money import MoneyInput


class Transfer(MoneyInput):
    source_account_id: UUID

    amount: Decimal = Field(..., gt=0, decimal_places=2, max_digits=18)
    currency: str = Field(..., min_length=3, max_length=3)

    fee_amount: Decimal = Field(
        default=Decimal("0.00"), ge=0, decimal_places=2, max_digits=18
    )

    reference: Optional[str] = Field(
        None, max_length=128, description="Client-provided reference"
    )

    @model_validator(mode="after")
    def debit_fits(self):
        with localcontext(Context(prec=38)):
            if self.amount + self.fee_amount >= 10**16:
                raise ValueError("Total debit exceeds NUMERIC(18,2)")
        return self


class TransferRequest(Transfer):
    destination_account_id: UUID


class TransferResponse(BaseModel):
    transaction_id: UUID

    source_account_id: UUID
    destination_account_id: UUID

    # Use Decimal to avoid float precision issues with money
    amount: Decimal
    fee_amount: Decimal
    currency: str

    status: str = Field(..., description="SUCCESS | REVERSED | FAILED")

    created_at: datetime
