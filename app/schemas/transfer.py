from datetime import datetime
from decimal import Decimal
from typing import Optional
from uuid import UUID

from pydantic import BaseModel, Field


class Transfer(BaseModel):
    source_account_id: UUID

    amount: Decimal = Field(..., gt=0, decimal_places=2, max_digits=18)
    currency: str = Field(..., min_length=3, max_length=3)

    fee_amount: Decimal = Field(
        default=Decimal("0.00"), ge=0, decimal_places=2, max_digits=18
    )

    reference: Optional[str] = Field(
        None, max_length=128, description="Client-provided reference"
    )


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

    model_config = {"json_encoders": {Decimal: str}}
