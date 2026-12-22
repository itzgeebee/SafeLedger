from uuid import uuid4

from sqlalchemy import (
    UUID,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    String,
    func,
)
from sqlalchemy.dialects.postgresql import ARRAY

from app.models import Base


class TenantBinding(Base):
    """A database belongs to exactly one configured tenant."""

    __tablename__ = "tenant_binding"
    singleton = Column(Boolean, primary_key=True)
    name = Column(String(48), nullable=False)
    __table_args__ = (CheckConstraint("singleton", name="one_tenant"),)


class APIKey(Base):
    __tablename__ = "api_keys"
    id = Column(UUID, primary_key=True, default=uuid4)
    owner_id = Column(UUID, ForeignKey("users.id"), nullable=False, index=True)
    label = Column(String(64), nullable=False)
    digest = Column(String(64), nullable=False, unique=True)
    scopes = Column(ARRAY(String), nullable=False)
    created_at = Column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    expires_at = Column(DateTime(timezone=True), nullable=False)
    revoked_at = Column(DateTime(timezone=True))
