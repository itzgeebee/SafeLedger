from datetime import datetime
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class HoldRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_account_id: UUID
    destination_account_id: UUID
    amount: Decimal = Field(gt=0, max_digits=18, decimal_places=2)
    currency: str = Field(pattern="^[A-Z]{3}$")
    reference: str | None = Field(default=None, max_length=128)


class HoldResponse(HoldRequest):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    status: Literal["reserved", "released", "captured"]
    transaction_id: UUID | None
    created_at: datetime
