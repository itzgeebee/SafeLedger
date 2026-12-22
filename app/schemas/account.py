from datetime import datetime
from decimal import Decimal
from uuid import UUID

from pydantic import BaseModel, Field, computed_field


class AccountResponse(BaseModel):
    id: UUID
    owner_id: str | None
    currency: str
    account_type: str
    is_active: bool
    created_at: datetime | None = None

    model_config = {"from_attributes": True}


class BalanceResponse(BaseModel):
    account_id: UUID
    currency: str
    balance: Decimal
    held_balance: Decimal = Decimal("0.00")

    @computed_field
    @property
    def book_balance(self) -> Decimal:
        return self.balance

    @computed_field
    @property
    def available_balance(self) -> Decimal:
        return self.balance - self.held_balance


class CreateAccountRequest(BaseModel):
    owner_id: str | None = Field(None, description="Required for USER accounts")
    currency: str = Field(..., min_length=3, max_length=3)
    account_type: str = Field(..., description="USER | SYSTEM | SETTLEMENT")


class AccountListResponse(BaseModel):
    accounts: list[AccountResponse]


def account_to_response(account) -> AccountResponse:
    """Convert Account model to response schema."""
    return AccountResponse(
        id=account.id,
        owner_id=account.owner_id,
        currency=account.currency,
        account_type=(
            account.account_type.value
            if hasattr(account.account_type, "value")
            else account.account_type
        ),
        is_active=account.is_active,
        created_at=account.created_at if hasattr(account, "created_at") else None,
    )


class StatementEntry(BaseModel):
    id: UUID
    transaction_id: UUID
    created_at: datetime
    operation: str
    entry_type: str
    amount: Decimal
    currency: str
    reference: str | None
    reversal_of: UUID | None


class StatementPage(BaseModel):
    entries: list[StatementEntry]
    next_cursor: UUID | None
