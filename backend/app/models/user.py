"""Dashboard users and sign-in state (Microsoft Entra ID sign-in).

The application reads and writes these tables directly (app/services/auth_store.py);
these models keep Alembic autogenerate in sync with the migration.
"""

import uuid
from datetime import datetime

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.models.mixins import Timestamps, UUIDPrimaryKey


class User(UUIDPrimaryKey, Timestamps, Base):
    """A person who signed in to the dashboard with their Microsoft account."""

    __tablename__ = "users"
    __table_args__ = (
        UniqueConstraint(
            "organization_id",
            "entra_tenant_id",
            "entra_object_id",
            name="uq_users_entra_identity",
        ),
        Index("ix_users_organization_id_email", "organization_id", "email"),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
    )
    entra_tenant_id: Mapped[str] = mapped_column(String(64), nullable=False)
    entra_object_id: Mapped[str] = mapped_column(String(64), nullable=False)
    email: Mapped[str] = mapped_column(String(254), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    # Set false to block a user from signing in.
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("true")
    )
    last_login_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class ApiClient(UUIDPrimaryKey, Timestamps, Base):
    """An external organization's credentials for the import API (secret stored hashed)."""

    __tablename__ = "api_clients"
    __table_args__ = (
        UniqueConstraint("client_id", name="uq_api_clients_client_id"),
        Index("ix_api_clients_organization_id", "organization_id"),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
    )
    client_id: Mapped[str] = mapped_column(String(64), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    secret_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    # Space-separated: customers:import, customers:read.
    scopes: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
        server_default="customers:import customers:read",
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("true")
    )
    expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_used_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class AuthKey(Base):
    """Secrets the backend generates once and shares across restarts (JWT signing key)."""

    __tablename__ = "auth_keys"

    name: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class AuthRevokedToken(Base):
    """Session tokens revoked by sign-out, kept until they would have expired."""

    __tablename__ = "auth_revoked_tokens"
    __table_args__ = (Index("ix_auth_revoked_tokens_expires_at", "expires_at"),)

    token_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )


class AuthRateLimit(Base):
    """Sign-in attempt counters per hashed (scope, client address) bucket."""

    __tablename__ = "auth_rate_limits"
    __table_args__ = (Index("ix_auth_rate_limits_expires_at", "expires_at"),)

    bucket_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
