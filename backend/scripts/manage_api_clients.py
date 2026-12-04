"""Create, list and disable the API clients of external organizations.

Run from the backend directory (DATABASE_URL comes from the environment / .env,
after `alembic upgrade head`):

    python -m scripts.manage_api_clients create --organization "Acme Ltd" --name "Acme ERP"
    python -m scripts.manage_api_clients list
    python -m scripts.manage_api_clients rotate  --client-id vac_xxxxxxxxxxxxxxxx
    python -m scripts.manage_api_clients disable --client-id vac_xxxxxxxxxxxxxxxx

`create` makes the organization if it does not exist, then prints the client id
and secret ONCE. Only a hash of the secret is stored, so it cannot be shown again
(use `rotate` to issue a new one). Give the id and secret to the organization over
a secure channel; they use them with POST /api/auth/token.
"""

import argparse
import asyncio
from datetime import UTC, datetime, timedelta

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from app.config import get_settings
from app.services.api_clients import ALL_SCOPES, hash_secret, new_credentials


async def _connect() -> psycopg.AsyncConnection:
    settings = get_settings()
    if settings.database_url is None:
        raise SystemExit("DATABASE_URL is not set")
    return await psycopg.AsyncConnection.connect(
        settings.database_url.get_secret_value(),
        options=f"-c search_path={settings.database_schema}",
        connect_timeout=10,
        row_factory=dict_row,
        autocommit=True,
    )


def _show(client_id: str, secret: str, organization: str) -> None:
    print(f"\nOrganization : {organization}")
    print(f"Client ID    : {client_id}")
    print(f"Client secret: {secret}")
    print(
        "\nSave the secret now; it is stored only as a hash and cannot be shown again."
        "\nThe organization gets a token with:"
        "\n  POST /api/auth/token  {\"client_id\": ..., \"client_secret\": ...}"
    )


async def create(args: argparse.Namespace) -> None:
    unknown = set(args.scopes) - set(ALL_SCOPES)
    if unknown:
        raise SystemExit(f"Unknown scope(s): {sorted(unknown)}; use {list(ALL_SCOPES)}")
    settings = get_settings()
    expires_at = (
        datetime.now(UTC) + timedelta(days=args.expires_days)
        if args.expires_days
        else None
    )
    async with await _connect() as conn:
        cur = await conn.execute(
            "SELECT id FROM organizations WHERE name = %s", (args.organization,)
        )
        row = await cur.fetchone()
        if row is None:
            cur = await conn.execute(
                """
                INSERT INTO organizations (id, name, timezone, settings)
                VALUES (gen_random_uuid(), %s, %s, %s) RETURNING id
                """,
                (
                    args.organization,
                    settings.business_timezone,
                    Jsonb({"currency": settings.database_default_currency}),
                ),
            )
            row = await cur.fetchone()
            print(f"Created organization '{args.organization}' ({row['id']})")
        client_id, secret = new_credentials()
        await conn.execute(
            """
            INSERT INTO api_clients (id, organization_id, client_id, name,
                                     secret_hash, scopes, expires_at)
            VALUES (gen_random_uuid(), %s, %s, %s, %s, %s, %s)
            """,
            (
                row["id"],
                client_id,
                args.name,
                hash_secret(secret),
                " ".join(args.scopes),
                expires_at,
            ),
        )
    _show(client_id, secret, args.organization)


async def list_clients(_: argparse.Namespace) -> None:
    async with await _connect() as conn:
        cur = await conn.execute(
            """
            SELECT c.client_id, c.name, o.name AS organization, c.scopes, c.is_active,
                   c.expires_at, c.last_used_at
            FROM api_clients c JOIN organizations o ON o.id = c.organization_id
            ORDER BY o.name, c.name
            """
        )
        rows = await cur.fetchall()
    if not rows:
        print("No API clients yet.")
    for r in rows:
        state = "active" if r["is_active"] else "DISABLED"
        print(
            f"{r['client_id']}  {state:8}  {r['organization']} / {r['name']}  "
            f"scopes=[{r['scopes']}]  expires={r['expires_at'] or 'never'}  "
            f"last used={r['last_used_at'] or 'never'}"
        )


async def rotate(args: argparse.Namespace) -> None:
    _, secret = new_credentials()  # keep the client id; only the secret changes
    async with await _connect() as conn:
        cur = await conn.execute(
            """
            UPDATE api_clients c SET secret_hash = %s, updated_at = now()
            FROM organizations o
            WHERE c.client_id = %s AND o.id = c.organization_id
            RETURNING o.name AS organization
            """,
            (hash_secret(secret), args.client_id),
        )
        row = await cur.fetchone()
    if row is None:
        raise SystemExit(f"No API client {args.client_id}")
    # The old secret stops working now.
    _show(args.client_id, secret, row["organization"])


async def disable(args: argparse.Namespace) -> None:
    async with await _connect() as conn:
        cur = await conn.execute(
            "UPDATE api_clients SET is_active = false, updated_at = now() "
            "WHERE client_id = %s RETURNING client_id",
            (args.client_id,),
        )
        if await cur.fetchone() is None:
            raise SystemExit(f"No API client {args.client_id}")
    print(f"Disabled {args.client_id}. Its tokens stop working immediately.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("create", help="create an API client (and its organization)")
    p.add_argument("--organization", required=True, help="organization name")
    p.add_argument("--name", required=True, help="label for this client, e.g. 'Acme ERP'")
    p.add_argument("--scopes", nargs="+", default=list(ALL_SCOPES))
    p.add_argument("--expires-days", type=int, help="expire the client after N days")
    p.set_defaults(run=create)

    sub.add_parser("list", help="list API clients").set_defaults(run=list_clients)

    p = sub.add_parser("rotate", help="issue a new secret for a client")
    p.add_argument("--client-id", required=True)
    p.set_defaults(run=rotate)

    p = sub.add_parser("disable", help="disable a client immediately")
    p.add_argument("--client-id", required=True)
    p.set_defaults(run=disable)

    args = parser.parse_args()
    # psycopg's async mode needs the selector loop on Windows.
    with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
        runner.run(args.run(args))


if __name__ == "__main__":
    main()
