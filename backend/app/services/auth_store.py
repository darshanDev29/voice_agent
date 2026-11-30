"""Storage for dashboard sign-in: users, JWT signing key, revoked tokens, rate limits.

Users sign in with Microsoft Entra ID (see app/services/microsoft_sso.py); no
passwords are stored. With a database (`DATABASE_URL`) everything lives in
PostgreSQL (tables from alembic revision b4d2e8f1a9c3). Without one, an
in-memory store is used for local development and tests: sessions and the
user list are lost when the backend restarts.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

SIGNING_KEY_NAME = "jwt_signing_key"
MIN_SIGNING_KEY_BYTES = 32
SIGN_IN_AUDIT_ACTION = "user.sign_in"


class UserDisabledError(Exception):
    """The user exists but has been deactivated (users.is_active = false)."""


@dataclass(frozen=True)
class SignInIdentity:
    """Who Microsoft says signed in."""

    tenant_id: str
    object_id: str
    email: str
    name: str


class AuthStore(Protocol):
    @property
    def signing_key(self) -> bytes: ...

    async def initialize(self) -> None: ...

    async def record_sign_in(self, identity: SignInIdentity) -> dict[str, str]:
        """Create or update the user and return {id, name, email}.

        Raises UserDisabledError when the user has been deactivated.
        """
        ...

    async def consume_rate_limit(
        self, scope: str, identifier: str, limit: int, window_seconds: int
    ) -> int:
        """Count one attempt; return 0 if allowed, else seconds until retry."""
        ...

    async def revoke_token(self, token_id: str, expires_at: int) -> None: ...

    async def is_token_revoked(self, token_id: str) -> bool: ...


def _check_key(key: bytes) -> bytes:
    if len(key) < MIN_SIGNING_KEY_BYTES:
        raise ValueError("The JWT signing key must contain at least 32 bytes.")
    return key


def _bucket_key(signing_key: bytes, scope: str, identifier: str) -> str:
    return hmac.new(
        signing_key, f"{scope}:{identifier}".encode(), hashlib.sha256
    ).hexdigest()


class InMemoryAuthStore:
    """Process-local store for development without a database, and for tests."""

    def __init__(self, signing_key: bytes | None = None) -> None:
        self._configured_signing_key = signing_key
        self._signing_key: bytes | None = None
        self.users: dict[tuple[str, str], dict[str, Any]] = {}
        self._revoked: dict[str, int] = {}
        self._buckets: dict[str, tuple[int, float]] = {}

    @property
    def signing_key(self) -> bytes:
        if self._signing_key is None:
            raise RuntimeError("The authentication store has not been initialized.")
        return self._signing_key

    async def initialize(self) -> None:
        self._signing_key = _check_key(
            self._configured_signing_key or secrets.token_bytes(32)
        )

    async def record_sign_in(self, identity: SignInIdentity) -> dict[str, str]:
        key = (identity.tenant_id, identity.object_id)
        user = self.users.get(key)
        if user is None:
            user = {"id": str(uuid.uuid4()), "is_active": True}
            self.users[key] = user
        user.update(
            email=identity.email,
            name=identity.name,
            last_login_at=datetime.now(UTC),
        )
        if not user["is_active"]:
            raise UserDisabledError(identity.email)
        return {"id": user["id"], "name": user["name"], "email": user["email"]}

    async def consume_rate_limit(
        self, scope: str, identifier: str, limit: int, window_seconds: int
    ) -> int:
        now = time.time()
        key = _bucket_key(self.signing_key, scope, identifier)
        attempts, expires_at = self._buckets.get(key, (0, 0.0))
        if expires_at <= now:
            attempts, expires_at = 0, now + window_seconds
        attempts += 1
        self._buckets[key] = (attempts, expires_at)
        return 0 if attempts <= limit else max(1, int(expires_at - now))

    async def revoke_token(self, token_id: str, expires_at: int) -> None:
        self._revoked[token_id] = expires_at

    async def is_token_revoked(self, token_id: str) -> bool:
        return self._revoked.get(token_id, 0) > time.time()


class PostgresAuthStore:
    """Sign-in state in PostgreSQL, using the application's connection pool.

    Users are scoped to the configured organization. Every sign-in updates the
    user's name, email and last_login_at and writes an audit_logs row.
    """

    def __init__(
        self,
        pool: Any,
        organization_id: uuid.UUID,
        signing_key: bytes | None = None,
    ) -> None:
        self._pool = pool
        self._org = organization_id
        self._configured_signing_key = signing_key
        self._signing_key: bytes | None = None

    @property
    def signing_key(self) -> bytes:
        if self._signing_key is None:
            raise RuntimeError("The authentication store has not been initialized.")
        return self._signing_key

    async def initialize(self) -> None:
        async with self._pool.connection() as conn:
            # Housekeeping: expired revocations and rate-limit buckets.
            await conn.execute(
                "DELETE FROM auth_revoked_tokens WHERE expires_at <= now()"
            )
            await conn.execute("DELETE FROM auth_rate_limits WHERE expires_at <= now()")
            if self._configured_signing_key is not None:
                self._signing_key = _check_key(self._configured_signing_key)
                return
            # The first backend to start creates the key; everyone else reads it.
            await conn.execute(
                "INSERT INTO auth_keys (name, value) VALUES (%s, %s) "
                "ON CONFLICT (name) DO NOTHING",
                (SIGNING_KEY_NAME, secrets.token_bytes(32)),
            )
            cursor = await conn.execute(
                "SELECT value FROM auth_keys WHERE name = %s", (SIGNING_KEY_NAME,)
            )
            row = await cursor.fetchone()
        if row is None:
            raise RuntimeError("The authentication signing key was not initialized.")
        self._signing_key = _check_key(bytes(_value(row, "value", 0)))

    async def record_sign_in(self, identity: SignInIdentity) -> dict[str, str]:
        now = datetime.now(UTC)
        async with self._pool.connection() as conn, conn.transaction():
            cursor = await conn.execute(
                """
                INSERT INTO users (
                    id, organization_id, entra_tenant_id, entra_object_id,
                    email, name, last_login_at, created_at, updated_at
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (organization_id, entra_tenant_id, entra_object_id)
                DO UPDATE SET
                    email = EXCLUDED.email,
                    name = EXCLUDED.name,
                    last_login_at = EXCLUDED.last_login_at,
                    updated_at = EXCLUDED.updated_at
                RETURNING id, name, email, is_active
                """,
                (
                    uuid.uuid4(),
                    self._org,
                    identity.tenant_id,
                    identity.object_id,
                    identity.email,
                    identity.name,
                    now,
                    now,
                    now,
                ),
            )
            row = await cursor.fetchone()
            if not _value(row, "is_active", 3):
                raise UserDisabledError(identity.email)
            await conn.execute(
                """
                INSERT INTO audit_logs (id, organization_id, actor, "action", "timestamp")
                VALUES (%s, %s, %s, %s, %s)
                """,
                (
                    uuid.uuid4(),
                    self._org,
                    identity.email[:255],
                    SIGN_IN_AUDIT_ACTION,
                    now,
                ),
            )
        return {
            "id": str(_value(row, "id", 0)),
            "name": str(_value(row, "name", 1)),
            "email": str(_value(row, "email", 2)),
        }

    async def consume_rate_limit(
        self, scope: str, identifier: str, limit: int, window_seconds: int
    ) -> int:
        expires_at = datetime.now(UTC) + timedelta(seconds=window_seconds)
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                """
                INSERT INTO auth_rate_limits AS r (bucket_key, attempts, expires_at)
                VALUES (%s, 1, %s)
                ON CONFLICT (bucket_key) DO UPDATE SET
                    attempts = CASE WHEN r.expires_at <= now() THEN 1
                                    ELSE r.attempts + 1 END,
                    expires_at = CASE WHEN r.expires_at <= now() THEN EXCLUDED.expires_at
                                      ELSE r.expires_at END
                RETURNING attempts,
                          GREATEST(1, CEIL(EXTRACT(EPOCH FROM expires_at - now())))::int
                              AS retry_after
                """,
                (_bucket_key(self.signing_key, scope, identifier), expires_at),
            )
            row = await cursor.fetchone()
        if int(_value(row, "attempts", 0)) <= limit:
            return 0
        return int(_value(row, "retry_after", 1))

    async def revoke_token(self, token_id: str, expires_at: int) -> None:
        async with self._pool.connection() as conn:
            await conn.execute(
                """
                INSERT INTO auth_revoked_tokens (token_id, expires_at)
                VALUES (%s, %s)
                ON CONFLICT (token_id) DO UPDATE SET expires_at = EXCLUDED.expires_at
                """,
                (token_id[:64], datetime.fromtimestamp(expires_at, UTC)),
            )

    async def is_token_revoked(self, token_id: str) -> bool:
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                "SELECT 1 FROM auth_revoked_tokens "
                "WHERE token_id = %s AND expires_at > now()",
                (token_id[:64],),
            )
            return await cursor.fetchone() is not None


def _value(row: Any, name: str, index: int) -> Any:
    """Read a column from a dict_row (the app's pool) or a tuple row."""
    return row[name] if isinstance(row, dict) else row[index]
