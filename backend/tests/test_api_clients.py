"""External organizations: own credentials, own data, nothing else."""

import uuid
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from app.api.routes.auth import _issue_access_token
from app.main import create_app
from app.schemas.monitoring import CustomerImportItem, CustomerImportPage
from app.services.api_clients import InMemoryApiClientStore
from app.services.auth_store import InMemoryAuthStore
from tests.conftest import isolated_settings
from tests.test_customer_import import RECORD, FakeDatabase

USER = {"id": "entra:oid-1", "name": "Staff User", "email": "staff@example.com"}
ORG_A = uuid.UUID("00000000-0000-0000-0000-0000000000aa")
ORG_B = uuid.UUID("00000000-0000-0000-0000-0000000000bb")
TOKEN_URL = "/api/auth/token"
IMPORT_URL = "/api/customers/import"
READ_URL = "/api/customers/imports"


class FakeMonitoring:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def list_customer_imports(self, **kwargs: Any) -> CustomerImportPage:
        self.calls.append(kwargs)
        item = CustomerImportItem(
            import_id="i1",
            organization_id=str(kwargs.get("organization_id") or ORG_A),
            organization_name="Acme",
            batch_id="b1",
            imported_by="Acme ERP",
            source="api_client",
            customer_id="CUST-1001",
            customer_name="Asha Verma",
            phone_number="+91 98765 43210",
            invoice_number="INV-5001",
            amount_due=1,
            due_date=date(2026, 11, 15),
            payment_status="overdue",
            client_created=True,
            task_queued=False,
            imported_at=datetime(2026, 12, 1, tzinfo=UTC),
        )
        return CustomerImportPage(total=1, items=[item])


def build(
    customers_file: Path, *, with_clients: bool = True
) -> tuple[TestClient, InMemoryAuthStore, InMemoryApiClientStore, FakeDatabase, FakeMonitoring]:
    store = InMemoryAuthStore()
    clients = InMemoryApiClientStore()
    settings = isolated_settings(
        auth_enabled=True,
        customers_json_path=customers_file,
        azure_tenant_id="11111111-2222-3333-4444-555555555555",
        azure_client_id="aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
        azure_client_secret="secret",
    )
    app = create_app(
        settings=settings,
        connector=None,
        auth_store=store,
        api_clients=clients if with_clients else None,
    )
    return TestClient(app), store, clients, FakeDatabase(), FakeMonitoring()


def get_token(client: TestClient, client_id: str, secret: str) -> dict[str, str]:
    res = client.post(TOKEN_URL, json={"client_id": client_id, "client_secret": secret})
    assert res.status_code == 200, res.text
    return {"Authorization": f"Bearer {res.json()['access_token']}"}


def test_token_needs_correct_secret(customers_file: Path) -> None:
    client, _, clients, _, _ = build(customers_file)
    client_id, secret = clients.add(organization_id=ORG_A, name="Acme ERP")
    with client:
        wrong = client.post(
            TOKEN_URL, json={"client_id": client_id, "client_secret": "nope"}
        )
        unknown = client.post(
            TOKEN_URL, json={"client_id": "vac_unknown", "client_secret": secret}
        )
        assert wrong.status_code == unknown.status_code == 401
        assert wrong.json() == unknown.json()  # does not reveal which part was wrong
        ok = client.post(
            TOKEN_URL, json={"client_id": client_id, "client_secret": secret}
        )
        assert ok.status_code == 200
        assert ok.json()["token_type"] == "bearer"
        assert ok.json()["expires_in"] == 900


def test_token_endpoint_is_unavailable_without_a_database(customers_file: Path) -> None:
    client, *_ = build(customers_file, with_clients=False)
    with client:
        res = client.post(TOKEN_URL, json={"client_id": "x", "client_secret": "y"})
        assert res.status_code == 503


def test_token_requests_are_rate_limited(customers_file: Path) -> None:
    client, _, clients, _, _ = build(customers_file)
    client_id, _ = clients.add(organization_id=ORG_A, name="Acme ERP")
    with client:
        codes = [
            client.post(
                TOKEN_URL, json={"client_id": client_id, "client_secret": "guess"}
            ).status_code
            for _ in range(12)
        ]
        assert codes[:10] == [401] * 10
        assert 429 in codes[10:]


def test_import_goes_to_the_clients_own_organization(customers_file: Path) -> None:
    client, _, clients, db, _ = build(customers_file)
    id_a, secret_a = clients.add(organization_id=ORG_A, name="Acme ERP")
    id_b, secret_b = clients.add(organization_id=ORG_B, name="Beta Billing")
    with client:
        client.app.state.database = db
        for cid, secret in ((id_a, secret_a), (id_b, secret_b)):
            res = client.post(
                IMPORT_URL,
                json={"customers": [RECORD]},
                headers=get_token(client, cid, secret),
            )
            assert res.status_code == 200
        assert db.organizations == [ORG_A, ORG_B]
        assert db.importers == [
            ("Acme ERP", "api_client"),
            ("Beta Billing", "api_client"),
        ]


def test_the_organization_cannot_be_chosen_in_the_request(customers_file: Path) -> None:
    client, _, clients, db, _ = build(customers_file)
    cid, secret = clients.add(organization_id=ORG_A, name="Acme ERP")
    with client:
        client.app.state.database = db
        res = client.post(
            IMPORT_URL,
            json={"customers": [{**RECORD, "organization_id": str(ORG_B)}]},
            headers=get_token(client, cid, secret),
        )
        assert res.status_code == 422
        assert db.calls == 0


def test_api_token_works_on_the_import_routes_only(customers_file: Path) -> None:
    client, _, clients, db, _ = build(customers_file)
    cid, secret = clients.add(organization_id=ORG_A, name="Acme ERP")
    with client:
        client.app.state.database = db
        headers = get_token(client, cid, secret)
        for path in (
            "/api/queue",
            "/api/customers",
            "/api/sessions",
            "/api/monitoring/summary",
            "/api/monitoring/customer-imports",
            "/api/monitoring/audit-logs",
        ):
            assert client.get(path, headers=headers).status_code == 401, path


def test_no_token_and_forged_token_are_refused(customers_file: Path) -> None:
    client, _, _, db, _ = build(customers_file)
    with client:
        client.app.state.database = db
        assert client.post(IMPORT_URL, json={"customers": [RECORD]}).status_code == 401
        forged = {"Authorization": "Bearer aaa.bbb.ccc"}
        assert (
            client.post(IMPORT_URL, json={"customers": [RECORD]}, headers=forged).status_code
            == 401
        )
        assert db.calls == 0


def test_disabling_a_client_stops_its_token_immediately(customers_file: Path) -> None:
    client, _, clients, db, _ = build(customers_file)
    cid, secret = clients.add(organization_id=ORG_A, name="Acme ERP")
    with client:
        client.app.state.database = db
        headers = get_token(client, cid, secret)
        assert client.post(IMPORT_URL, json={"customers": [RECORD]}, headers=headers).status_code == 200
        clients.rows[cid]["is_active"] = False
        assert client.post(IMPORT_URL, json={"customers": [RECORD]}, headers=headers).status_code == 401
        # And a new token cannot be obtained either.
        res = client.post(TOKEN_URL, json={"client_id": cid, "client_secret": secret})
        assert res.status_code == 401


def test_expired_client_is_refused(customers_file: Path) -> None:
    client, _, clients, _, _ = build(customers_file)
    cid, secret = clients.add(
        organization_id=ORG_A, name="Old", expires_at=datetime(2020, 1, 1, tzinfo=UTC)
    )
    with client:
        res = client.post(TOKEN_URL, json={"client_id": cid, "client_secret": secret})
        assert res.status_code == 401


def test_scopes_are_enforced(customers_file: Path) -> None:
    client, _, clients, db, mon = build(customers_file)
    read_only, s1 = clients.add(
        organization_id=ORG_A, name="Viewer", scopes="customers:read"
    )
    write_only, s2 = clients.add(
        organization_id=ORG_A, name="Sender", scopes="customers:import"
    )
    with client:
        client.app.state.database = db
        client.app.state.monitoring = mon
        viewer = get_token(client, read_only, s1)
        sender = get_token(client, write_only, s2)
        assert client.post(IMPORT_URL, json={"customers": [RECORD]}, headers=viewer).status_code == 403
        assert client.get(READ_URL, headers=sender).status_code == 403
        assert client.get(READ_URL, headers=viewer).status_code == 200
        assert client.post(IMPORT_URL, json={"customers": [RECORD]}, headers=sender).status_code == 200


def test_api_client_reads_only_its_own_organization(customers_file: Path) -> None:
    client, _, clients, _, mon = build(customers_file)
    cid, secret = clients.add(organization_id=ORG_A, name="Acme ERP")
    with client:
        client.app.state.monitoring = mon
        headers = get_token(client, cid, secret)
        assert client.get(READ_URL, headers=headers).status_code == 200
        assert mon.calls[-1]["organization_id"] == ORG_A
        # Asking for another organization is refused, not silently allowed.
        other = client.get(f"{READ_URL}?organization_id={ORG_B}", headers=headers)
        assert other.status_code == 403
        own = client.get(f"{READ_URL}?organization_id={ORG_A}", headers=headers)
        assert own.status_code == 200
        assert mon.calls[-1]["organization_id"] == ORG_A


def test_staff_see_every_organization(customers_file: Path) -> None:
    client, store, _, _, mon = build(customers_file)
    with client:
        client.app.state.monitoring = mon
        headers = {
            "Authorization": f"Bearer {_issue_access_token(USER, store.signing_key)}"
        }
        assert client.get(READ_URL, headers=headers).status_code == 200
        assert mon.calls[-1]["organization_id"] is None  # all organizations
        assert client.get(f"{READ_URL}?organization_id={ORG_B}", headers=headers).status_code == 200
        assert mon.calls[-1]["organization_id"] == ORG_B


def test_staff_token_is_not_an_api_client(customers_file: Path) -> None:
    """A dashboard token must not be accepted where an API token is, nor the reverse."""
    client, store, clients, db, _ = build(customers_file)
    cid, secret = clients.add(organization_id=ORG_A, name="Acme ERP")
    with client:
        client.app.state.database = db
        api = get_token(client, cid, secret)
        # API token is not a dashboard session.
        assert client.get("/api/auth/session", headers=api).json().get("authenticated") in (
            False,
            None,
        )
        staff = {"Authorization": f"Bearer {_issue_access_token(USER, store.signing_key)}"}
        client.post(IMPORT_URL, json={"customers": [RECORD]}, headers=staff)
        assert db.organizations == [None]  # staff go to your own organization


def test_secrets_are_stored_hashed(customers_file: Path) -> None:
    _, _, clients, _, _ = build(customers_file)
    cid, secret = clients.add(organization_id=ORG_A, name="Acme ERP")
    stored = clients.rows[cid]["secret_hash"]
    assert secret not in stored and stored != secret and len(stored) == 64
