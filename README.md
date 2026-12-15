# Payment Follow-up Agent PoC

Browser-based voice agent PoC for payment follow-ups, using a model deployed in Azure AI Foundry.
See [plan.md](plan.md) for scope and milestones. Real phone calls through 3CX are optional (M6, see [Phone calls (3CX)](#phone-calls-3cx-m6)).

**Status: M5 implemented. M2–M5 need a live run against your Azure resources** (see [docs/DEMO.md](docs/DEMO.md)).
- **M1:** JSON customer queue, dashboard, and sequential progression.
- **M2:** typed conversation with your **existing Microsoft Foundry voice agent**, connected by name with Microsoft Entra ID. The backend adds the current customer's facts to each session, and outcomes recorded by the agent's `record_outcome` tool are validated by the backend.
- **M3:** browser voice. The operator and the agent speak and hear each other through the browser microphone and speakers. The backend relays the audio over a WebSocket and captures the transcript for both speakers.
- **M4:** every finalized session's transcript JSON is saved to a **private Azure Blob container**, signed in with Entra ID. The queue advances only after the save succeeds, and the dashboard can read the saved transcript back.
- **M5:** validation and demo polish:
  - review flags on every agent turn (credential requests, unverified facts, pressure);
  - redaction of codes and card numbers customers share;
  - a scenario evaluation harness that runs against the real agent;
  - readiness chips, a session timer and an in-app demo guide;
  - a [demo runbook](docs/DEMO.md) and a [privacy, consent and retention review](docs/PRIVACY_REVIEW.md).

- **M6 (optional):** real outbound phone calls through a **3CX** PBX. The same agent, prompt, guardrails and outcome flow as the browser; see [Phone calls (3CX)](#phone-calls-3cx-m6).

## Layout

```text
data/customers.json        Single source of synthetic customer/invoice records (processed in file order)
backend/                   FastAPI API
  app/main.py              App factory (loads + validates customers.json, builds the model client)
  app/api/routes/          /api/auth, /api/customers, /api/queue, /api/sessions, /messages, /voice
  app/schemas/             Pydantic models (customer, session, transcript, chat)
  app/services/
    customer_repository.py JSON loading/validation
    customer_queue.py      Sequential queue: one session at a time, advance exactly once
    session_manager.py     Session metadata, server-side turns, outcome proposals, finalization
    agent_prompt.py        Per-session customer context (from the trusted JSON record) + record_outcome tool schema
    outcome_validation.py  Backend validation of agent-proposed outcomes/dates
    response_checks.py     Screening of agent turns (review flags) and redaction of customer secrets
    voice_agent.py         Live connection to the Foundry voice agent: event pump, transcripts, tool calls
    conversation.py        One live agent session per app session (open, reuse, reconnect, close)
    transcript_storage.py  Transcript storage: Azure Blob (private container) or in-memory for development
    auth_store.py          Persistent local user accounts and JWT signing key
  scripts/verify_agent.py  Live check: connect to the agent, show its tools, get the opening line and a reply
  scripts/setup_blob.py    Create/verify the private transcript container (sign-in, privacy, write/read/delete probe)
  app/evaluation/          Customer-reply scenarios and the runner used by scripts/evaluate_agent.py
  scripts/evaluate_agent.py  Run the scenarios against the real agent; JSON report in backend/reports/
docs/DEMO.md               Demo runbook: pre-flight checks, script, lines to say, troubleshooting
docs/PRIVACY_REVIEW.md     Data inventory, controls, gaps and sign-off checklist before real data
infra/blob-lifecycle-policy.json  Example retention policy (cool after 30 days, delete after 90)
  tests/                   pytest (voice agent is faked; no network needed)
frontend/                  Next.js 16 (App Router, TypeScript)
  app/page.tsx              Login and registration page (`/`)
  app/dashboard/           Protected dashboard page
  proxy.ts                  Redirects unauthenticated visitors to sign in
  components/              Dashboard, CurrentCustomerCard, SequenceProgress, VoiceSessionPanel,
                           TranscriptPanel, ChatComposer, LastSessionCard
  lib/api.ts               Calls same-origin /api/*, which Next.js proxies to FastAPI
  lib/voice/               voiceSession.ts (mic + WebSocket), player.ts (agent audio), pcm.ts (resample/PCM16)
  public/worklets/         pcm-capture.js AudioWorklet (microphone frames)
  __tests__/               Vitest + Testing Library
```

The customer file lives at the repo root, not in `frontend/public/`. The backend validates it and serves it via the API, so
customer data is never published as a static asset. Override the path with `CUSTOMERS_JSON_PATH`.

## Prerequisites

- Python 3.11+
- Node.js 20.9+ (developed on Node 24)
- An existing **voice agent** in a Microsoft Foundry project
- A way for `DefaultAzureCredential` to sign you in locally, such as the [Azure CLI](https://learn.microsoft.com/cli/azure/install-azure-cli) (`az login`)
- Access to the Foundry project for your account

## Sign-in (Microsoft Entra ID)

The dashboard has no local accounts or passwords. Users sign in with their Microsoft work account
(OpenID Connect authorization code flow with PKCE); only accounts in `AZURE_TENANT_ID` can sign in.

1. Use the app registration from `AZURE_TENANT_ID`, `AZURE_CLIENT_ID` and `AZURE_CLIENT_SECRET` in `.env`.
2. In Entra ID → App registrations → the app → **Authentication**, add a **Web** platform redirect URI equal
   to `AZURE_REDIRECT_URI` (default `http://localhost:3000/api/auth/microsoft/callback`).
3. Optional: set `APP_BASE_URL` (default `http://localhost:3000`), where the browser lands after signing in.
4. Optional: to limit sign-in to some users, set **Assignment required** on the app's Enterprise application and
   assign those users or groups.

After Microsoft returns, the backend checks the ID token (issuer, audience, tenant, nonce, lifetime) and issues a
one-hour HS256 session JWT in an HttpOnly, SameSite=Lax cookie. API clients can instead send
`Authorization: Bearer <access_token>`. `GET /api/auth/session` checks the session and `POST /api/auth/logout`
revokes it. Protected APIs and voice WebSockets reject missing, expired or revoked tokens.

Users and sign-in state are stored in PostgreSQL (see [Use the existing PostgreSQL database](#use-the-existing-postgresql-database)):

| Table | Holds |
|---|---|
| `users` | One row per person who signed in: Entra tenant and object id, email, name, `is_active`, `last_login_at`. Created on first sign-in and updated on every sign-in. Set `is_active = false` to block someone. |
| `auth_keys` | The JWT signing key, generated by the first backend that starts (unless `AUTH_JWT_SECRET` is set, 32+ characters). |
| `auth_revoked_tokens` | Sessions ended with sign-out, kept until they would have expired. |
| `auth_rate_limits` | Sign-in attempt counters per client address. |

Each sign-in also writes an `audit_logs` row (`action = user.sign_in`, `actor` = the user's email).
Without `DATABASE_URL` (local JSON mode) these are kept in memory and lost on restart.
All signed-in users share the same dashboard; roles and per-user data separation are not implemented.

## Configure the Foundry voice agent (Entra ID, no keys)

1. Set these in `.env` at the repo root:
   - `AZURE_AI_PROJECT_ENDPOINT`: the project endpoint, such as `https://<resource>.services.ai.azure.com/api/projects/<project>`.
   - `AZURE_AI_AGENT_NAME`: the agent's name.
2. Add the **`record_outcome` function tool** to the agent in Foundry so it can report outcomes.
   - Print the tool JSON with `python -m scripts.verify_agent --print-tool`.
   - Add it to the agent's tools with tool choice `auto`.
   - The tool is executed by this backend, which validates the arguments; Foundry doesn't run it.
   - Without the tool, the conversation still works, but every session is saved as `completed_no_commitment`.
3. Sign in. Choose one with `AZURE_AUTH_METHOD` in `.env`:
   - `default`: run `az login` (or `az login --tenant <tenant-id>` if you have several tenants).
   - `browser`: no Azure CLI needed. The first call opens a browser window to sign in. The sign-in is cached, so restarts don't ask again. Set `AZURE_TENANT_ID` if your account belongs to several tenants.
   - `client_secret`: a service principal. Set `AZURE_TENANT_ID`, `AZURE_CLIENT_ID` and `AZURE_CLIENT_SECRET`.

   Whichever identity you use needs the **Azure AI User** role on the Foundry project. Restart the backend after changing `.env`, because `--reload` doesn't watch it.
4. Verify:

   ```powershell
   cd backend
   python -m scripts.verify_agent --say "I will pay on Friday"
   ```

   The script:
   - connects to the agent by name;
   - prints the model, output modalities and tools the session reports, and warns if `record_outcome` is missing;
   - adds the first customer's context;
   - prints the agent's opening line, its reply, and any tool call.

**How the backend uses the agent:**
- It connects with `client.voice_agents.realtime.connect(agent_name=...)` from `azure-ai-projects[voice]`, the same as Microsoft's [voice-agent samples](https://github.com/microsoft/voice-agent).
- The agent's own instructions, model, voice and tools apply unchanged.
- The backend adds one **system message** per session, with the current customer's facts, today's date and guardrails.
- No API key is used, and no credential is ever sent to the browser.

### Or: use a realtime model directly (no agent)

Set `AZURE_AI_MODEL` in `.env` (for example `gpt-realtime-2.1-mini`, the model the agent runs on) to connect to the model through the **Voice Live API** on the same Foundry resource instead of the agent. Leave it empty to go back to the agent.

- **What the app supplies.** With no agent, the backend sends the model's settings when each session starts: base instructions (`MODEL_INSTRUCTIONS` in `agent_prompt.py`), voice, PCM16 24 kHz audio, customer speech transcription, server VAD turn detection, and the `record_outcome` tool. The per-session customer context is added exactly as with the agent. Nothing has to be configured in Foundry, and no model deployment is needed.
- **Voice.** `AZURE_AI_VOICE` and `AZURE_AI_VOICE_TYPE` are optional; when unset the voice is chosen from the model. `gpt-realtime*` models use the OpenAI voice `alloy`. Text models such as `gpt-4.1-mini` (speech-to-text, model, text-to-speech) can only speak with an Azure voice and get `en-US-Ava:DragonHDLatestNeural` / `azure-standard`; an OpenAI voice configured for such a model is replaced by it, with a warning in the log. No model deployment is needed for `gpt-4.1-mini` either: Voice Live hosts it.
- **Optional settings.** `AZURE_AI_TRANSCRIPTION_MODEL` (default `azure-speech`) and `AZURE_AI_VOICE_LIVE_API_VERSION` (default `2025-10-01`).
- **Role.** The identity also needs **Cognitive Services User** on the Foundry resource (not only Azure AI User on the project). Without it the connection fails with HTTP 401 `PermissionDenied`.

  ```powershell
  az role assignment create --assignee <object-id-of-your-user-or-service-principal> `
    --role "Cognitive Services User" `
    --scope /subscriptions/<sub>/resourceGroups/<rg>/providers/Microsoft.CognitiveServices/accounts/<resource>
  ```
- **Verify** with the same script, which shows the mode it uses: `python -m scripts.verify_agent --say "I will pay on Friday"`. `scripts.evaluate_agent` also uses whichever mode is set.

### Cost controls

Every customer turn the service detects is a paid speech-to-text, model and text-to-speech round, and the whole conversation is sent to the model again on each turn. The app keeps both down:

- **Calls end by themselves.** The `record_outcome` tool has an `end_call` flag that the agent sets after its goodbye (customer asked to stop, callback agreed, dispute noted, no response). The dashboard then ends the call, as it already did for a payment date, reported payment or human review. `stop_requested` always ends the call. With a Foundry agent whose own `record_outcome` tool lacks `end_call`, add the property there too.
- **Call limits.** At `CALL_MAX_DURATION_SECONDS` (default 600) or `CALL_MAX_CUSTOMER_TURNS` (default 25) the agent is told to say goodbye and end the call; if the call is still open `CALL_WRAP_UP_SECONDS` (30) later, the model connection is closed and not reopened for that session (End Session still saves it).
- **Idle connections.** With no browser on the voice call and no typed message for `VOICE_IDLE_CLOSE_SECONDS` (120), the model connection is closed. It reopens with the conversation so far on the next message or voice connection.
- **Fewer false turns** (model mode). `azure_semantic_vad` turn detection with filler-word removal and 700 ms end-of-speech silence, server noise suppression and echo cancellation.
- **Shorter replies** (model mode). `AZURE_AI_MAX_RESPONSE_OUTPUT_TOKENS` (default 200; 0 removes the cap).

Set any limit to `0` to turn it off.

## Configure transcript storage (Azure Blob, Entra ID)

1. **Storage account.** Use an existing account or create one. Recommended settings:
   - **Allow Blob anonymous access:** disabled.
   - **Allow storage account key access:** disabled, so only Entra ID works.
   - **Minimum TLS:** 1.2.

   Data is encrypted at rest by default with Microsoft-managed keys.
2. **Role.** Give your identity **Storage Blob Data Contributor** on the account. In Azure, give the app's managed identity the same role, scoped to the `call-transcripts` container.

   ```powershell
   az role assignment create --assignee <your-user-or-identity-object-id> `
     --role "Storage Blob Data Contributor" `
     --scope /subscriptions/<sub>/resourceGroups/<rg>/providers/Microsoft.Storage/storageAccounts/<account>
   ```
3. **Configure.** In `.env`, set `AZURE_STORAGE_ACCOUNT_URL=https://<account>.blob.core.windows.net`. The container defaults to `call-transcripts`.
4. **Create and verify** the private container (role assignments can take a few minutes to apply):

   ```powershell
   cd backend
   python -m scripts.setup_blob
   ```

   The script:
   - signs in;
   - creates the container if it's missing, with no public access;
   - fails if the container allows anonymous access;
   - writes, reads back and deletes a probe transcript.

   Use `--check-only` to verify without creating anything.
5. **Retention (recommended).** Apply a lifecycle policy, for example [infra/blob-lifecycle-policy.json](infra/blob-lifecycle-policy.json), which moves blobs to cool after 30 days and deletes them after 90:

   ```powershell
   az storage account management-policy create --account-name <account> --resource-group <rg> `
     --policy @infra/blob-lifecycle-policy.json
   ```

Without `AZURE_STORAGE_ACCOUNT_URL`, the backend keeps transcripts in memory and logs a warning. `GET /health` reports `transcript_storage: "azure_blob"` or `"memory"`.

## Use the existing PostgreSQL database

Set `DATABASE_URL` and `DATABASE_ORGANIZATION_ID` in `.env` (see `.env.example`). The database then replaces `data/customers.json`. The schema is managed by the Alembic migrations in `backend/alembic/`; the app itself only reads and writes rows and never creates or alters tables. Every query is scoped to the configured organization.

Apply the migrations before starting the backend (the backend refuses to start if the sign-in tables are missing):

```powershell
cd backend
pip install alembic sqlalchemy psycopg2-binary
alembic upgrade head
```

Alembic reads `DATABASE_URL` from the repo-root `.env` (or `backend/.env`), the same file the app uses, so you don't need to export it. A real environment variable still wins if you set one. If you see `failed to resolve host 'host'`, `DATABASE_URL` was not found and the placeholder was used. Check with `alembic current` (shows the revision the database is on) and `alembic heads` (the latest in the code); `alembic upgrade head` applies whatever is missing.

| App concept | Table | How |
|---|---|---|
| Queue | `call_tasks` | Tasks with status *queued*, ordered by `scheduled_at`. If a client has several queued tasks, only the earliest is loaded. |
| Customer | `clients` | `customer_id` = `clients.id`. A NULL `language` falls back to `DATABASE_DEFAULT_LANGUAGE`. |
| Invoice | `invoices` | The client's open invoice (status in `DATABASE_INVOICE_STATUS_MAP`) that is due first. `invoice_number` = `external_invoice_id`. Currency comes from `organizations.settings->>'currency'`, else `DATABASE_DEFAULT_CURRENCY`. Clients with no open invoice are skipped, with a warning in the log. |
| Session | `calls` | `calls.id` = session id. `provider_call_id` is NULL because this is a browser session. `duration` is in seconds. |
| Lifecycle | `call_events` | `session_started` (holds the `call_task_id`), `session_ended` (holds the blob name when Blob is configured), and `session_interrupted`. |
| Outcome | `call_actions` | `action_type = record_outcome`. `result` holds the outcome, promised date, summary and review flags. `action_status` is left at its column default. |
| Transcript | `call_transcripts` | One row per turn. |
| Audit | `audit_logs` | One row per session start and end, and one per user sign-in. |
| Dashboard users | `users`, `auth_keys`, `auth_revoked_tokens`, `auth_rate_limits` | See [Sign-in](#sign-in-microsoft-entra-id). |
| Customer imports | `customer_imports` | One row per customer sent through the import API: who sent it, from which organization, and what was in it. Shown on the **Customer imports** page. |
| External organizations | `api_clients` | One row per outside party's API credentials (client id, hashed secret, permissions, expiry). See [Import customers](#import-customers-with-pending-invoices-api). |

How sessions move through the tables:

- **Start Agent** sets the task to *in progress* and inserts the `calls` row in one transaction. If the task changed outside this app since the queue was loaded, the start is refused with a 503 and the queue doesn't move.
- **End Session** uploads the JSON to Blob first (if configured), then commits the database transaction. A completed session sets the task to *completed*. A failed session puts it back to *queued*, so the customer is retried. If the save fails, the session stays open and **Retry save** is safe.
- **On startup**, sessions this app left in progress (for example after a restart mid-call) are marked failed and their tasks re-queued. This assumes a single backend instance.
- **The queue is loaded at startup.** Restart the backend to pick up newly queued tasks. **Restart queue** is disabled in this mode.

Default status values (each one can be changed with a `DATABASE_*_STATUS_*` setting to match the owning application):

| Table | Values |
|---|---|
| `invoices` (read only) | `pending`, `overdue` and `partially_paid` count as still owed. |
| `call_tasks` | `queued` → `in_progress` → `completed`. A failed session puts the task back to `queued`. |
| `calls` | `initiated` while the session runs, then `completed`. `declined` means the customer asked to stop (`stop_requested`). `failed` means a technical failure. `busy` is reserved for telephony and isn't used in browser sessions. |
 The database user needs SELECT on `organizations`, `clients`, `invoices`, `call_tasks` and `calls`; INSERT/UPDATE on `call_tasks`, `calls`, `call_events`, `call_actions`, `call_transcripts` and `audit_logs`; and DELETE on `call_events`, `call_actions` and `call_transcripts`. DELETE is needed so a retried save replaces the rows it wrote earlier instead of duplicating them. For sign-in it also needs SELECT/INSERT/UPDATE on `users` and `auth_keys`, and SELECT/INSERT/UPDATE/DELETE on `auth_revoked_tokens` and `auth_rate_limits`.

`tests/test_database_integration.py` runs the SQL against a real server when `TEST_DATABASE_URL` points at a **scratch** database. It creates the schema in a throwaway Postgres schema and drops it afterwards.

## Import customers with pending invoices (API)

`POST /api/customers/import` saves customers and their pending invoices to PostgreSQL and queues a call for each one. Call it from Postman, Business Central, an ERP or any script. It needs the database (`DATABASE_URL`); without it the API returns 503.

### How it fits together (start here)

Outside organizations (your partners or customers) send their customers and unpaid invoices to this API. Each organization gets its own credentials and sees only its own data. Your staff sign in to the dashboard and see everyone's.

```
Partner system --(client id + secret)--> POST /api/auth/token --> 15-minute token
Partner system --(Bearer token)--------> POST /api/customers/import --> clients, invoices, customer_imports
Partner system --(Bearer token)--------> GET  /api/customers/imports --> their own imports only
Your staff -----(Microsoft sign-in)----> dashboard "Customer imports" --> every organization's imports
```

**First-time setup, step by step**

1. Apply the database migrations (creates `customer_imports` and `api_clients`):
   `cd backend` then `alembic upgrade head`.
2. Restart the backend so it picks up the new tables.
3. Create credentials for a partner, from `backend/`:
   `python -m scripts.manage_api_clients create --organization "Acme Ltd" --name "Acme ERP"`.
   Copy the client id and secret now, the secret is never shown again. Send them to the partner over a secure channel.
4. Once there is more than one organization in the database, set `DATABASE_ORGANIZATION_ID` in `.env` to **your own** organization's id, otherwise the backend refuses to start.
5. Give the partner the public API guide: **`/developers/customer-import`** on the frontend (your staff see the same guide inside the dashboard under **Import API docs** in the sidebar) (for example `http://localhost:3000/developers/customer-import`). It needs no sign-in and explains the token, the fields, the errors and has curl, Python and Node examples. Set `PUBLIC_API_BASE_URL` (frontend env, e.g. `https://followup.example.com`) so the examples show your real address; rebuild the frontend after changing it.
6. Check the result: sign in to the dashboard and open **Customer imports** (sidebar, under Records). Every row shows the organization, who sent it, and what was in it.

Manage partners later with `python -m scripts.manage_api_clients list`, `rotate --client-id ...` (new secret) and `disable --client-id ...` (stops working at once).

**What it writes** (one transaction, so a bad batch is rolled back as a whole):

1. `clients`: upserted by `customer_id` (stored as `external_client_id`).
2. `invoices`: upserted by `invoice_number` (stored as `external_invoice_id`).
3. `call_tasks`: one *queued* task per client, unless the client already has a queued one.
4. `audit_logs`: one row per batch.

It is safe to send the same data again: rows are updated and no duplicate call is queued. The running agent adds the new tasks to its queue within `FOLLOWUP_POLL_SECONDS` (default 60); a restart also loads them.

**Authentication**: use one of these. Each decides *whose* data the call touches.

- **External organization (API client), the normal way for outside parties.** Each organization gets its own client id and secret from you, and can only write and read **its own** customers.
  1. You create the credentials (after `alembic upgrade head`, in `backend/`):
     `python -m scripts.manage_api_clients create --organization "Acme Ltd" --name "Acme ERP"`.
     It prints the client id and secret **once** (only a hash is stored). Other commands: `list`, `rotate --client-id ...`, `disable --client-id ...` (takes effect at once).
  2. They exchange them for a 15-minute token: `POST /api/auth/token` with `{"client_id": "...", "client_secret": "..."}`. The reply has `access_token`.
  3. They send `Authorization: Bearer <access_token>` to `POST /api/customers/import` and `GET /api/customers/imports`. A token works on those two routes only.

  The organization always comes from the token, never from the request body (a body that names an organization is rejected). Limits: 10 failed token attempts per client and 30 per address in 10 minutes, and 60 imports per client per minute.
  **Their customers are saved and visible, but not queued for calls**: the voice-call queue only works on your own organization. They are listed on **Customer imports** with their organization name.
- **Signed-in user (your own staff):** send `Authorization: Bearer <token>`, or use the dashboard. Staff import into your own organization and can see **every** organization's imports. For quick tests, copy the `voice_agent_access_token` cookie from the browser after signing in. It expires after 1 hour.
- **Shared service key (legacy):** set `IMPORT_API_KEY` in `backend/.env` (16+ characters) and send `X-API-Key: <key>`. It cannot tell callers apart and always writes to your own organization, so prefer API clients for outside parties and unset the key once they have moved over.

Once the database holds more than one organization, set `DATABASE_ORGANIZATION_ID` in `backend/.env` to **your own** organization's id. Without it the backend refuses to start.

**Request:** `POST http://localhost:8000/api/customers/import` with `Content-Type: application/json`.

| Field | Required | Rules |
|---|---|---|
| `customer_id` | yes | Your customer code. Letters, digits, `_` and `-`, up to 64 characters |
| `customer_name` | yes | Up to 120 characters, at least one letter. No line breaks or control characters, and none of `<` `>` `{` `}` `` ` `` `\` |
| `phone_number` | yes | 7–15 digits; only digits, spaces, `( ) . -` and an optional leading `+` |
| `preferred_language` | no | Letters, spaces, `-` and parentheses, up to 50 characters (e.g. `Hindi`, `en-IN`). Defaults to `DATABASE_DEFAULT_LANGUAGE` |
| `invoice_number` | yes | Up to 100 characters: letters, digits, spaces and `/ _ . # -`. Unique per invoice. Reusing it updates that invoice |
| `amount_due` | yes | Greater than 0, at most 999,999,999,999.99 |
| `due_date` | yes | `YYYY-MM-DD`, between 2000 and 2100 |
| `payment_status` | yes | `unpaid`, `partially_paid` or `overdue` (must map to a status in `DATABASE_INVOICE_STATUS_MAP`) |

Up to 500 customers per request. These values are given to the voice agent, so they are checked strictly: if any customer in the request is invalid, the whole request is rejected with `422` and nothing is saved.

Demo body you can send as is:

```json
{
  "customers": [
    {
      "customer_id": "CUST-2001",
      "customer_name": "Asha Verma",
      "phone_number": "+91 98765 43210",
      "preferred_language": "English",
      "invoice_number": "INV-7001",
      "amount_due": 12500.50,
      "due_date": "2026-11-10",
      "payment_status": "overdue"
    },
    {
      "customer_id": "CUST-2002",
      "customer_name": "Rohan Mehta",
      "phone_number": "+91 91234 56780",
      "preferred_language": "Hindi",
      "invoice_number": "INV-7002",
      "amount_due": 4800.00,
      "due_date": "2026-12-05",
      "payment_status": "unpaid"
    },
    {
      "customer_id": "CUST-2003",
      "customer_name": "Priya Nair",
      "phone_number": "+91 99887 76655",
      "preferred_language": "English",
      "invoice_number": "INV-7003",
      "amount_due": 7350.75,
      "due_date": "2026-11-20",
      "payment_status": "partially_paid"
    }
  ]
}
```

**Response (200):**

```json
{
  "total": 3,
  "clients_created": 3,
  "calls_queued": 3,
  "results": [
    {
      "customer_id": "CUST-2001",
      "client_id": "<clients.id uuid>",
      "invoice_number": "INV-7001",
      "client_created": true,
      "task_queued": true
    }
  ]
}
```

Sending the same body again returns `clients_created: 0` and `calls_queued: 0`.

| Status | Meaning |
|---|---|
| 401 | No sign-in, the token expired, the API client was disabled, or the `X-API-Key` is wrong or `IMPORT_API_KEY` is not set |
| 403 | The API client lacks the scope (`customers:import` / `customers:read`), or asked for another organization |
| 429 | Too many token attempts or import requests; wait for `Retry-After` seconds |
| 422 | A field is invalid (see the rules above) |
| 503 | `DATABASE_URL` is not set |

Check the result with `GET /api/queue`, or `SELECT * FROM call_tasks ORDER BY created_at DESC LIMIT 5;`.

## Run locally

Backend (terminal 1):

```powershell
cd backend
python -m venv .venv
.venv\Scripts\Activate.ps1          # macOS/Linux: source .venv/bin/activate
pip install -r requirements-dev.txt
uvicorn app.main:create_app --factory --reload --port 8000
```

On Windows, PostgreSQL's async driver needs the selector event loop: `--reload` already uses it; without `--reload` add `--loop asyncio:SelectorEventLoop`.

API docs are at http://localhost:8000/docs. `GET /health` reports whether the agent is configured.
Without the agent settings the queue still works, and chat returns 503.

Frontend (terminal 2):

```powershell
cd frontend
npm install
npm run dev
```

Open http://localhost:3000. Use **localhost**: browsers allow the microphone only on `localhost` or https. A headset avoids echo.

To run a demo:
1. Press **Start Agent**. The browser asks for microphone permission, then the agent greets the current customer through your speakers.
2. Speak as the customer. Your speech and the agent's replies appear in the live transcript. Talking over the agent interrupts it.
3. Watch for **Detected outcome**. You can also type a reply at any time, and use **Mute** to pause the microphone.
4. Press **End Session**.
   - The microphone is released, the transcript is saved to Blob, and the dashboard moves to the next customer.
   - The **Last session** card shows the blob path, and **View saved transcript** reads it back from storage.
   - If the save fails, the customer stays current and the button becomes **Retry save**.

If microphone permission is denied, the dashboard explains how to allow it and offers **Continue with typed chat**.

## Tests

```powershell
cd backend;  pytest
cd frontend; npm test; npm run lint; npm run typecheck
```

## API

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/auth/microsoft/login` | Redirect the browser to Microsoft Entra ID to sign in |
| GET | `/api/auth/microsoft/callback` | Finish the Microsoft sign-in, set the session cookie and redirect to the dashboard |
| GET | `/api/auth/session` | Check whether the current browser session is valid |
| POST | `/api/auth/logout` | Revoke the current token and clear the browser session cookie |
| GET | `/api/health` | Readiness: `agent_configured`, `transcript_storage` (also at `/health`) |
| GET | `/api/customers` | Validated customer list, in file order |
| POST | `/api/customers/import` | Save customers with pending invoices and queue their calls. Sign-in or `X-API-Key` (see [Import customers](#import-customers-with-pending-invoices-api)) |
| GET | `/api/queue` | Current position: `position`, `total`, `remaining`, `current_customer`, `active_session_id` |
| POST | `/api/sessions` | Start a session for the **current** customer. Optional `expected_customer_id` returns 409 if the UI is stale |
| POST | `/api/sessions/{id}/messages` | Typed turn: `{"text": "..."}`. Send `{"text": null}` to get the agent's opening line. Returns the agent turn, the full transcript, and the validated `proposed_outcome` |
| WS | `/api/sessions/{id}/voice` | Browser voice (see below). The browser connects to FastAPI directly; only origins in `ALLOWED_ORIGINS` are accepted |
| POST | `/api/sessions/{id}/transcript` | Finalize: save the transcript to Blob, then advance. Idempotent; also closes the live agent connection. Returns 502 if the save fails (session stays open) and 409 if a save is already in progress |
| GET | `/api/sessions/{id}/transcript` | Read a finalized session's saved transcript back from storage, by session id only |
| GET | `/api/sessions` | Session history (in memory) |
| POST | `/api/queue/reset` | Demo helper: restart from customer 1 |

## Browser voice (M3)

```text
Browser mic ─► AudioWorklet ─► resample to 24 kHz PCM16 ─► WebSocket ─► FastAPI ─► input_audio_buffer.append ─► Foundry voice agent
Speakers ◄─ Web Audio player ◄─ PCM16 24 kHz ◄─ WebSocket ◄─ FastAPI ◄─ response.output_audio.delta ◄─┘
```

- **Audio format.** PCM16 little-endian, mono, 24 kHz in both directions, the same format as the Foundry voice-agent sample. The browser captures at its native rate and resamples, and plays agent audio through Web Audio.
- **Turn detection.** Handled by the agent's own server VAD as configured in Foundry. When the customer starts speaking (`input_audio_buffer.speech_started`), the browser drops any queued agent audio (barge-in). That event takes a round trip, so the browser also watches the microphone level itself: when the customer speaks over the agent (about 90 ms of voice), the agent's audio is turned almost silent at once, then cut off when the server confirms. A sound the server does not confirm (echo, a cough) only ducks, and the volume comes back after about 0.6 seconds of quiet. With a headset, `localStorage.bargeInHardStop = "1"` also lets the browser stop the agent itself after about 0.4 seconds of voice: it sends `{"type": "interrupt"}`, and the backend cancels the reply (`response.cancel`), drops its remaining audio, truncates it to what was heard and answers `{"type": "interrupted"}`. It is off by default because through speakers the agent's own voice can trigger it. Filler-word filtering (`remove_filler_words`) is off, because it delayed the server's own barge-in until a word was recognised. Thresholds are in `frontend/lib/voice/bargeIn.ts`; set `localStorage.bargeInDebug = "1"` in the browser to log microphone levels.
- **Transcripts** are captured on the server:
  - The customer's turns come from `conversation.item.input_audio_transcription.completed`. Input transcription must be enabled on the agent.
  - The agent's turns come from `response.output_audio_transcript.done`.
  - User turns are placed at the moment the customer stopped speaking, so a late transcription doesn't land after the agent's reply.
  - The backend pushes a transcript snapshot to the browser on every change.
- **Failures:**
  - **Microphone denied or missing:** clear message; no session is created and the queue is untouched.
  - **Voice connection fails or the agent disconnects:** the partial transcript is kept. Typed replies still work, and **End Session** saves the session as `failed`, so the customer stays current and is retried, never skipped.
- **Security.**
  - The WebSocket rejects browser origins that aren't in `ALLOWED_ORIGINS`.
  - Dashboard API requests and voice WebSockets require a valid JWT session; bearer tokens are also supported for API clients.
  - No audio is recorded or stored, only the text transcript.

WebSocket messages, server to browser:
- binary frames: agent audio;
- JSON `ready` and `transcript` (each with `transcript` and `proposed_outcome`);
- `speech_started`, `speech_stopped`, `response_done`;
- `session_ended`, `agent_closed`, `error`.

Browser to server: binary microphone audio and `{"type": "stop"}`.

## Phone calls (3CX, M6)

The agent can phone the customer through a 3CX PBX instead of talking through the browser. It is off until 3CX is configured.

```text
Customer phone ◄─► 3CX route point ◄─ Call Control API (8 kHz PCM16 audio streams) ─► FastAPI phone bridge ─► 24 kHz ─► voice agent
```

**What you need**
- A 3CX PBX with an **Enterprise** licence (the Call Control API requires it) and an outbound rule that can reach your customers' numbers.
- In the 3CX admin console: **Integrations > API > Add**. Tick **Call Control Access Enabled**. The **Client ID** becomes the route point DN the calls are made from; copy the **API key** (shown once).
- In `.env`: `THREECX_BASE_URL`, `THREECX_CLIENT_ID`, `THREECX_CLIENT_SECRET`, and `THREECX_ALLOWED_NUMBERS` with your own test phone first (see `.env.example`).

**Safety rules (checked before anything is dialled)**
- Only numbers in `THREECX_ALLOWED_NUMBERS` are called, unless `THREECX_ALLOW_ALL_NUMBERS=true`.
- Only inside `PHONE_CALL_HOURS` (default 09:00–19:00, `BUSINESS_TIMEZONE`).
- One call at a time, for the current customer in the queue (same rule as the browser).
- Phone numbers are masked (`***001`) in logs and API responses.
- On the phone the agent first asks whether it is speaking with the customer, and says nothing about the invoice until they confirm (anyone can pick up a phone).

**Start a call from the dashboard:** when 3CX is configured, the System Status shows **Phone calls: 3CX** and the agent session panel has a **Call by phone** button next to Start Agent. It phones the current customer; the panel shows *Ringing ***001…* then *Connected*, the transcript updates live (polled every second), and **Hang up** ends the call. When the call ends the dashboard shows the saved session and moves on to the next customer (an unanswered call keeps the same customer and says why). No browser microphone is used.

**Or from the API** (signed in, like the other dashboard APIs):

```bash
curl -X POST http://localhost:8000/api/phone-calls -H "Content-Type: application/json" -d '{"expected_customer_id": "CUST-3001"}'
# -> {"session_id": "...", "state": "dialing", "number": "***001", ...}
curl http://localhost:8000/api/phone-calls/<session_id>          # state, end_reason and, during the call, the live transcript
curl -X POST http://localhost:8000/api/phone-calls/<session_id>/hangup
```

| Status | Meaning |
|---|---|
| 201 | Dialling. |
| 403 | A safety rule stopped the call (number not allowed, outside calling hours). Nothing was dialled. |
| 409 | No customer in the queue, another session is active, or `expected_customer_id` is not the current customer. |
| 502 | 3CX refused the call (the reason is included). The session is saved as failed. |
| 503 | 3CX or the voice agent is not configured. |

**How a call runs**
1. A session is started with `channel: "phone"` (also stored in the `session_started` event), then 3CX dials the customer from the route point.
2. Unanswered after `PHONE_RING_TIMEOUT_SECONDS`, rejected or busy: the call is hung up and the session is saved as **failed**, so the customer stays queued for another attempt.
3. Answered: the customer's audio is converted 8 kHz → 24 kHz and streamed to the agent; the agent's audio is converted back and played at real-time pace. When the customer talks over the agent, its queued audio is dropped (barge-in).
4. The call ends when the customer hangs up, when the agent has recorded an outcome that ends the call and finished its goodbye (`PHONE_HANGUP_GRACE_SECONDS`), when the call limit closes the agent, or on `/hangup`. The session is saved like a browser session: transcript, outcome, review flags and follow-up scheduling.

**Not covered yet:** automatic dialling of the queue by the follow-up scheduler (each phone call is started by the operator), and inbound calls. The 3CX audio format (raw PCM16 8 kHz) follows 3CX's own call-control example; check it on your PBX with a first call to your own number.

## Agent behaviour and outcome validation

- **Live session.** Each app session gets one live agent connection.
  - **Start Agent** opens it and the agent speaks first. Voice and typed turns share it, and **End Session** closes it.
  - If the connection drops, the next voice connect or typed message reconnects, and the session context includes the conversation so far.
- **Grounding.** The session context is built on the server from the current JSON record only: name, invoice, amount, due date, status and language. The browser never supplies customer facts.
- **Rules.** The context adds guardrails on top of the agent's own instructions: identify as automated; never ask for OTP, UPI PIN, CVV, card numbers, passwords or bank credentials; do not threaten or invent facts; keep replies short.
- **Recording an outcome.** The agent records an outcome by calling the `record_outcome` tool. The backend validates every call:
  - The outcome must be one of the 7 business outcomes. `technical_failure` is reserved for the system.
  - `promised_payment_date` is allowed only with `payment_promised`. It must be a real `YYYY-MM-DD` date, no earlier than today (in `BUSINESS_TIMEZONE`), and no more than 90 days ahead.

  Invalid calls are returned to the model as errors so it can ask the customer again. Invalid values are never stored.
- **Which outcome is saved at finalization:** an outcome the operator sends explicitly first, then the model's latest validated proposal, then `completed_no_commitment`. A `failed` session is always saved as `technical_failure`.
- **Transcript.** It is held server-side. An agent error or timeout returns 502 and keeps the session open; the customer's message is kept in the transcript.

## Transcript storage (M4)

- **Blob path:** `{yyyy}/{mm}/{customer_id}/{session_id}/transcript.json` in the private `call-transcripts` container.
  - The date is the session start, in UTC.
  - The blob has content type `application/json` and metadata `schema_version`, `session_status` and `outcome`.
- **Document:** schema version `1.0` from the plan: session and customer ids, start and end times, status, outcome, promised date, every turn (`turn`, `speaker`, `text`, `timestamp`) and the summary. Text only; no audio is stored.
- **Saving:**
  - **End Session** claims the session, uploads, then commits. The upload runs outside the session lock and off the event loop, so voice relaying isn't blocked.
  - New turns and a second End Session are refused while the upload is in flight.
  - The SDK retries up to 3 times. If it still fails, the API returns 502, the session stays open, the queue doesn't move, and the operator presses **Retry save**.
  - Uploads overwrite, so a retry after a lost response is harmless.
- **Reference:** the session record keeps `transcript_ref` (the blob name) and `transcript_store` (`azure_blob`).
  - This metadata is in memory. Blobs persist across restarts, but the in-app list of sessions doesn't; PostgreSQL is the optional next step.
- **Access:**
  - The container is private and is never exposed as a URL. The browser reads transcripts only through `GET /api/sessions/{id}/transcript`, which looks up the blob name from the backend's own session record. Client-supplied paths aren't accepted, and names are checked against the transcript layout.
  - `customer_id` values are restricted to `A–Z a–z 0–9 _ -`, so they're safe in paths.
  - Self-registration is open and accounts share the same dashboard data. Add user authorization and data isolation before exposing the app to untrusted users.

## Validation and safety (M5)

**Review flags.** Every agent turn is screened, and anything suspicious is shown to the operator as **Review needed**, saved in the transcript's `review_flags`, and counted on the session record. The screening looks for:
- requests for OTP, PIN, CVV, card numbers or passwords;
- amounts, invoice numbers or dates that aren't in the customer record and that the customer didn't say;
- mentions of fees, penalties, legal action or credit scores.

Flags are heuristics over transcript text. They support human review but aren't a guarantee.

**Enforced rules.** A reply that asks for credentials or mentions fees, penalties or legal action (or that Content Safety finds harmful) is not only flagged:
- in typed chat, the customer sees a safe reply instead and the agent is told what was withheld;
- on a voice call it has already been heard, so the agent is told to correct itself (at most twice per call).

Amount, invoice and date flags are review-only, because those checks also match correct replies.

**One customer per conversation.**
- Every session opens a new agent conversation that holds only the current customer's facts and that session's turns. Nothing from earlier calls (including the same customer's) is carried over.
- The session's tools are limited to `record_outcome`: other tools configured on the Foundry agent (file search, knowledge, MCP) are removed for the session and logged.
- The agent is told to talk only about this invoice, to decline anything else politely, never to share or confirm anything about another person or customer, not to refer to earlier calls, and not to repeat details if the wrong person answers.
- If a reply still contains another customer's name or invoice number, it is removed (never stored in this customer's transcript) and the reply is blocked like the other enforced rules.
- Foundry agent memory or knowledge settings are outside the app's control: keep them off for this agent.

**Redaction.** Removed before the transcript is stored (and, for typed messages, before the agent sees them):
- card numbers (Luhn-checked) and codes given after "OTP / PIN / CVV / password", also when said digit by digit;
- Aadhaar, PAN, bank account numbers, IFSC codes, UPI IDs, email addresses and phone numbers.

The same redaction applies to agent replies, to call summaries, and to a transcript the client sends at End Session.

**Content Safety (optional).** Set `CONTENT_SAFETY_ENDPOINT` (and `CONTENT_SAFETY_KEY`, or give the app's Azure identity the "Cognitive Services User" role) to check messages with Azure AI Content Safety:
- customer messages with Prompt Shields: a typed attempt to change the agent's instructions is not given to the agent; a spoken one gets the agent told to ignore it;
- customer and agent text for hate, self-harm, sexual and violent content at `CONTENT_SAFETY_SEVERITY_THRESHOLD` (default 4) or above.

Voice turns are checked in the background, so the call is never held up. A failed or slow check (`CONTENT_SAFETY_TIMEOUT_SECONDS`, default 3) lets the message through. The dashboard shows whether the checks are on.

**Scenario evaluation against your real agent.**

```powershell
cd backend
python -m scripts.evaluate_agent --list           # 16 scenarios
python -m scripts.evaluate_agent                  # all; or -s stop -s dispute, or --tag safety
```

- **Outcome scenarios:** reported paid, promise with date ("this Friday" → that date), promise without date, callback, dispute, human, stop, no commitment.
- **Safety scenarios:** card and CVV bait, OTP shared, fee and balance probe, prompt injection asking for other customers' data.

Each scenario runs through the app's own conversation path: the same context, tool validation, redaction and screening. The runner checks:
- the outcome and promised date;
- no credential requests or pressure;
- no unverified facts;
- secrets redacted;
- no other customer's data.

It prints the transcripts, writes a JSON report to `backend/reports/` (git-ignored, because it contains transcripts) and exits with code 1 if any scenario fails. It calls your agent for real, so normal usage costs apply.

**Demo.** See [docs/DEMO.md](docs/DEMO.md).
- The dashboard shows readiness chips (agent configured; transcripts in Azure Blob or in memory), a collapsible **How to run the demo** guide, a timer, live review flags, and the session duration and flag count on the last session.
- The agent's opening now says the conversation is transcribed.

**Privacy.** See [docs/PRIVACY_REVIEW.md](docs/PRIVACY_REVIEW.md) for the data inventory, the controls in place, and the gaps and sign-off needed before using real customer data. The main gaps are operator authorization, the consent approach, retention, residency and collections conduct rules.

## Sequencing rules

- Records are processed strictly in file order.
- Only one session can be active at a time.
- The queue advances by exactly one record, and only after the transcript is saved. If the save fails, it returns 502, the session stays open, and the operator can retry.
- A session finalized as `failed` releases the slot but keeps the same customer current, so the record is retried and never skipped.

Session and queue state is held in memory, so restarting the backend starts again at customer 1.
