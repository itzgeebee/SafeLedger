import uuid

from sqlalchemy import (
    Column,
    DateTime,
    Index,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID

from app.models import Base

# Legacy review timestamp. The key remains reserved for the lifetime of the posting.
IDEMPOTENCY_KEY_TTL_HOURS = 48


class IdempotencyKey(Base):
    __tablename__ = "idempotency_keys"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)

    key = Column(String, nullable=False)
    scope = Column(String, nullable=False)

    request_hash = Column(String, nullable=False)
    response_body = Column(String, nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now())

    # Never delete or reclaim a key when this timestamp passes.
    expires_at = Column(
        DateTime(timezone=True),
        server_default=func.now()
        + text(f"interval '{IDEMPOTENCY_KEY_TTL_HOURS} hours'"),
        nullable=False,
    )

    __table_args__ = (
        UniqueConstraint(
            "key",
            "scope",
            name="uq_idempotency_key_scope",
        ),
        Index("idx_idempotency_expires_at", "expires_at"),
    )
