from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Request, status

from app.api.deps import MonitoringStoreDep, SessionManagerDep
from app.schemas.customer import (
    CustomerListResponse,
    PendingInvoiceImportItem,
    PendingInvoiceImportRequest,
    PendingInvoiceImportResponse,
)
from app.schemas.monitoring import CustomerImportPage
from app.services.api_clients import SCOPE_IMPORT, SCOPE_READ
from app.services.database import DatabaseError
from app.services.principal import current_principal

router = APIRouter(tags=["customers"])

# Import calls allowed per API client per minute.
IMPORT_RATE_LIMIT = 60
IMPORT_RATE_WINDOW_SECONDS = 60


@router.post("/customers/import", response_model=PendingInvoiceImportResponse)
async def import_pending_invoices(
    body: PendingInvoiceImportRequest, request: Request
) -> PendingInvoiceImportResponse:
    """Save customers with pending invoices.

    Who may call it, and where the data goes:
    - An external organization's API client (Bearer token from POST
      /api/auth/token): the customers are saved under THAT organization only.
      The organization comes from the token, never from the request body.
    - A signed-in dashboard user or the legacy service key: your own organization.

    Idempotent: re-sending a customer or invoice updates it. Only your own
    organization's customers are queued for calls (the follow-up poller adds them
    on its next check, FOLLOWUP_POLL_SECONDS); other organizations' customers
    are stored and visible but not called.
    """
    principal = current_principal(request)
    principal.require_scope(SCOPE_IMPORT)
    db = getattr(request.app.state, "database", None)
    if db is None:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "Importing customers needs the PostgreSQL database (DATABASE_URL is not set)",
        )
    if principal.kind == "api_client":
        store = request.app.state.auth_store
        retry_after = await store.consume_rate_limit(
            "api-import",
            principal.subject,
            IMPORT_RATE_LIMIT,
            IMPORT_RATE_WINDOW_SECONDS,
        )
        if retry_after:
            raise HTTPException(
                status.HTTP_429_TOO_MANY_REQUESTS,
                "Too many import requests. Try again later.",
                headers={"Retry-After": str(retry_after)},
            )
    results = await db.import_pending_invoices(
        [c.model_dump(mode="python") for c in body.customers],
        imported_by=principal.label,
        source=principal.source,
        organization_id=principal.organization_id,
    )
    return PendingInvoiceImportResponse(
        total=len(results),
        clients_created=sum(r["client_created"] for r in results),
        calls_queued=sum(r["task_queued"] for r in results),
        results=[PendingInvoiceImportItem(**r) for r in results],
    )


@router.get("/customers/imports", response_model=CustomerImportPage)
async def list_customer_imports(
    request: Request,
    store: MonitoringStoreDep,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    organization_id: UUID | None = None,
) -> CustomerImportPage:
    """The customers that were imported, newest first.

    An API client sees only its own organization's imports (it cannot ask for
    another one). Dashboard staff see every organization and may narrow it with
    `organization_id`.
    """
    principal = current_principal(request)
    if principal.kind == "api_client":
        principal.require_scope(SCOPE_READ)
        if organization_id not in (None, principal.organization_id):
            raise HTTPException(
                status.HTTP_403_FORBIDDEN, "You can only read your own organization"
            )
        scope = principal.organization_id
    elif principal.is_staff:
        scope = organization_id
    else:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "This credential cannot read imports")
    try:
        return await store.list_customer_imports(
            limit=limit, offset=offset, source=None, organization_id=scope
        )
    except DatabaseError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc


@router.get("/customers", response_model=CustomerListResponse)
async def list_customers(manager: SessionManagerDep) -> CustomerListResponse:
    """Return the queued customer records in order (from PostgreSQL or the JSON file)."""
    customers = list(manager.customers)
    return CustomerListResponse(total=len(customers), customers=customers)
