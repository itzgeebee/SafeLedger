from decimal import Decimal
from uuid import UUID

from pydantic import BaseModel, Field


class PayInSimulationRequest(BaseModel):
    user_account_id: UUID
    amount: Decimal = Field(..., gt=0, decimal_places=2, max_digits=18)
    currency: str = Field("NGN", min_length=3, max_length=3)
    external_reference: str = Field(..., min_length=1)
