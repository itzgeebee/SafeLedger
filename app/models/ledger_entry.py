import uuid

from sqlalchemy import (
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    func,
)
from sqlalchemy.dialects.postgresql import UUID

from app.models import Base


class LedgerEntry(Base):
    __tablename__ = "ledger_entries"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)

    transaction_id = Column(
        UUID(as_uuid=True),
        ForeignKey("journal.transaction_id"),
        nullable=False,
        index=True,
    )

    account_id = Column(
        UUID(as_uuid=True),
        ForeignKey("accounts.id", ondelete="RESTRICT"),
        nullable=False,
    )

    # Amount is always POSITIVE
    amount = Column(Numeric(18, 2), nullable=False)

    # DEBIT or CREDIT
    entry_type = Column(String, nullable=False)

    currency = Column(String(3), nullable=False)

    created_at = Column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        CheckConstraint("amount > 0", name="chk_amount_positive"),
        CheckConstraint(
            "entry_type IN ('DEBIT', 'CREDIT')",
            name="chk_entry_type",
        ),
        CheckConstraint("length(currency) = 3", name="chk_currency_length"),
        Index("ix_statement", "account_id", "created_at", "id"),
        Index(
            "idx_transaction_account",
            "transaction_id",
            "account_id",
        ),
    )


class Journal(Base):
    """One immutable header per posting, including the expected number of legs."""

    __tablename__ = "journal"

    transaction_id = Column(UUID(as_uuid=True), primary_key=True)
    operation = Column(String, nullable=False)
    actor_id = Column(String)
    reference = Column(String)
    reversal_of = Column(
        UUID(as_uuid=True), ForeignKey("journal.transaction_id"), unique=True
    )
    entry_count = Column(Integer, nullable=False)
    created_at = Column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    __table_args__ = (CheckConstraint("entry_count >= 2", name="journal_min_entries"),)
