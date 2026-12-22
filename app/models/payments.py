from uuid import uuid4

from sqlalchemy import (
    UUID,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB

from app.models import Base


class Hold(Base):
    __tablename__ = "holds"
    id = Column(UUID, primary_key=True, default=uuid4)
    owner_id = Column(String, nullable=False)
    request_key = Column(String(128), nullable=False)
    source_account_id = Column(UUID, ForeignKey("accounts.id"), nullable=False)
    destination_account_id = Column(UUID, ForeignKey("accounts.id"), nullable=False)
    amount = Column(Numeric(18, 2), nullable=False)
    captured_amount = Column(Numeric(18, 2), nullable=False, server_default="0")
    expires_at = Column(DateTime(timezone=True))

    @classmethod
    def active(cls):
        return (cls.status == "reserved") & (
            cls.expires_at.is_(None) | (cls.expires_at > func.statement_timestamp())
        )

    currency = Column(String(3), nullable=False)
    reference = Column(String(128))
    status = Column(String, nullable=False, default="reserved")
    transaction_id = Column(UUID, ForeignKey("journal.transaction_id"), unique=True)
    created_at = Column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    __table_args__ = (
        UniqueConstraint("owner_id", "request_key", name="uq_hold_request"),
        CheckConstraint(
            "amount > 0 AND source_account_id <> destination_account_id",
            name="hold_terms",
        ),
        CheckConstraint(
            "status IN ('reserved','captured','released','expired') AND captured_amount BETWEEN 0 AND amount AND (status='captured')=(captured_amount=amount) AND (captured_amount>0)=(transaction_id IS NOT NULL)",
            name="hold_state",
        ),
        Index(
            "ix_hold_expiry", "expires_at", postgresql_where=text("status='reserved'")
        ),
        Index(
            "ix_open_holds",
            "source_account_id",
            "currency",
            postgresql_where=text("status='reserved'"),
        ),
    )


class OutboxEvent(Base):
    __tablename__ = "outbox_events"
    id = Column(UUID, primary_key=True, server_default=func.gen_random_uuid())
    kind = Column(String, nullable=False)
    payload = Column(JSONB, nullable=False)
    created_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    generation = Column(Integer, nullable=False, server_default="0")
    attempts = Column(Integer, nullable=False, server_default="0")
    next_attempt = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    delivered_at = Column(DateTime(timezone=True))
    failed_at = Column(DateTime(timezone=True))
    last_error = Column(String)
    __table_args__ = (
        Index(
            "ix_outbox_due",
            "next_attempt",
            "id",
            postgresql_where=text("delivered_at IS NULL AND failed_at IS NULL"),
        ),
    )


class HoldCapture(Base):
    __tablename__ = "hold_captures"
    hold_id = Column(UUID, ForeignKey("holds.id"), primary_key=True)
    request_key = Column(String(128), primary_key=True)
    requested = Column(Numeric(18, 2))
    response = Column(JSONB, nullable=False)
    transaction_id = Column(
        UUID, ForeignKey("journal.transaction_id"), unique=True, nullable=False
    )


class BalanceAlert(Base):
    __tablename__ = "balance_alerts"
    account_id = Column(UUID, primary_key=True)
    currency = Column(String(3), primary_key=True)
    ledger_balance = Column(Numeric, nullable=False)
    cached_balance = Column(Numeric)
    detected_at = Column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class WorkerHealth(Base):
    __tablename__ = "worker_health"
    name = Column(String, primary_key=True)
    seen_at = Column(DateTime(timezone=True), nullable=False)


class RequestWindow(Base):
    __tablename__ = "request_windows"
    client = Column(String, primary_key=True)
    window_start = Column(DateTime(timezone=True), nullable=False)
    hits = Column(Integer, nullable=False)
