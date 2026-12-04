"""Credentials for external organizations that call the import API.

Each API client belongs to one organization. The caller trades its client id and
secret for a short-lived token (POST /api/auth/token); the token carries the
organization, so a client can only ever write and read its own customers.

Only a SHA-256 hash of the secret is stored. Secrets are 256-bit random values,
so a fast hash is enough (there is nothing to brute-force like a password).
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol

SCOPE_IMPORT = "customers:import"
SCOPE_READ = "customers:read"
ALL_SCOPES = (SCOPE_IMPORT, SCOPE_READ)
CLIENT_ID_PREFIX = "vac_"
SECRET_PREFIX = "vas_"


@dataclass(frozen=True)
class ApiClient:
    id: str
    client_id: str
    name: str
    organization_id: uuid.UUID
    scopes: frozenset[str]


class ApiClientStore(Protocol):
    async def authenticate(self, client_id: str, secret: str) -> ApiClient | None:
        """The active, unexpired client when the secret matches, else None."""
        ...

    async def get_active(self, client_id: str) -> ApiClient | None:
        """The client if it is still active and unexpired (checked on every call)."""
        ...

    async def touch(self, client_id: str) -> None:
        """Record the time of last use."""
        ...


def new_credentials() -> tuple[str, str]:
    """A fresh (client_id, secret). Show the secret once; store only its hash."""
    return (
        CLIENT_ID_PREFIX + secrets.token_hex(8),
        SECRET_PREFIX + secrets.token_urlsafe(32),
    )


def hash_secret(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def parse_scopes(value: str) -> frozenset[str]:
    return frozenset(part for part in value.split() if part)


def _matches(secret: str, secret_hash: str | None) -> bool:
    # Hash even for an unknown client so response time does not reveal who exists.
    return hmac.compare_digest(hash_secret(secret), secret_hash or "0" * 64) and bool(
        secret_hash
    )


class InMemoryApiClientStore:
    """For tests and development without a database."""

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}

    def add(
        self,
        *,
        organization_id: uuid.UUID,
        name: str,
        scopes: str = " ".join(ALL_SCOPES),
        expires_at: datetime | None = None,
    ) -> tuple[str, str]:
        client_id, secret = new_credentials()
        self.rows[client_id] = {
            "id": str(uuid.uuid4()),
            "name": name,
            "organization_id": organization_id,
            "secret_hash": hash_secret(secret),
            "scopes": scopes,
            "is_active": True,
            "expires_at": expires_at,
            "last_used_at": None,
        }
        return client_id, secret

    def _active(self, client_id: str) -> ApiClient | None:
        row = self.rows.get(client_id)
        if row is None or not row["is_active"]:
            return None
        if row["expires_at"] is not None and row["expires_at"] <= datetime.now(UTC):
            return None
        return ApiClient(
            id=row["id"],
            client_id=client_id,
            name=row["name"],
            organization_id=row["organization_id"],
            scopes=parse_scopes(row["scopes"]),
        )

    async def authenticate(self, client_id: str, secret: str) -> ApiClient | None:
        row = self.rows.get(client_id)
        ok = _matches(secret, row["secret_hash"] if row else None)
        return self._active(client_id) if ok else None

    async def get_active(self, client_id: str) -> ApiClient | None:
        return self._active(client_id)

    async def touch(self, client_id: str) -> None:
        if client_id in self.rows:
            self.rows[client_id]["last_used_at"] = datetime.now(UTC)


class PostgresApiClientStore:
    """API clients in PostgreSQL (alembic revision d6f0b2c8e3a5)."""

    _SELECT = """
        SELECT id, client_id, name, organization_id, secret_hash, scopes
        FROM api_clients
        WHERE client_id = %s AND is_active
          AND (expires_at IS NULL OR expires_at > now())
    """

    def __init__(self, pool: Any) -> None:
        self._pool = pool

    async def _row(self, client_id: str) -> Any:
        async with self._pool.connection() as conn:
            cur = await conn.execute(self._SELECT, (client_id[:64],))
            return await cur.fetchone()

    @staticmethod
    def _client(row: Any) -> ApiClient:
        return ApiClient(
            id=str(row["id"]),
            client_id=row["client_id"],
            name=row["name"],
            organization_id=row["organization_id"],
            scopes=parse_scopes(row["scopes"]),
        )

    async def authenticate(self, client_id: str, secret: str) -> ApiClient | None:
        row = await self._row(client_id)
        if not _matches(secret, row["secret_hash"] if row else None) or row is None:
            return None
        return self._client(row)

    async def get_active(self, client_id: str) -> ApiClient | None:
        row = await self._row(client_id)
        return self._client(row) if row else None

    async def touch(self, client_id: str) -> None:
        async with self._pool.connection() as conn:
            await conn.execute(
                "UPDATE api_clients SET last_used_at = now() WHERE client_id = %s",
                (client_id[:64],),
            )
