"""Who is calling: the identity the auth middleware attached to the request.

- staff:       a signed-in dashboard user (Microsoft Entra ID). Staff belong to
               your own organization and may see every organization's data.
- api_client:  an external organization's API client. It is tied to ONE
               organization (taken from its token, never from the request body).
- service_key: the legacy shared IMPORT_API_KEY. Treated as your own organization.
- anonymous:   sign-in is turned off (local development only).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Literal

from fastapi import HTTPException, Request, status

PrincipalKind = Literal["staff", "api_client", "service_key", "anonymous"]

_SOURCE = {
    "staff": "user",
    "api_client": "api_client",
    "service_key": "service",
    "anonymous": "anonymous",
}


@dataclass(frozen=True)
class Principal:
    kind: PrincipalKind
    label: str
    organization_id: uuid.UUID | None = None  # api_client only
    subject: str = ""  # api client id, for rate limits
    scopes: frozenset[str] = field(default_factory=frozenset)

    @property
    def source(self) -> str:
        """Value stored in customer_imports.source."""
        return _SOURCE[self.kind]

    @property
    def is_staff(self) -> bool:
        return self.kind in ("staff", "anonymous")

    def require_scope(self, scope: str) -> None:
        if self.kind == "api_client" and scope not in self.scopes:
            raise HTTPException(
                status.HTTP_403_FORBIDDEN, f"This API client lacks the '{scope}' scope"
            )


def current_principal(request: Request) -> Principal:
    principal = getattr(request.state, "principal", None)
    if principal is not None:
        return principal
    user = getattr(request.state, "user", None)
    if user:
        label = str(user.get("email") or user.get("name") or user.get("id"))
        return Principal("staff", label)
    if not request.app.state.settings.auth_enabled:
        return Principal("anonymous", "anonymous (sign-in disabled)")
    raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Authentication required.")
