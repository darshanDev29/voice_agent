"""Application configuration, read from environment variables / a local .env file."""

from functools import lru_cache
from pathlib import Path
from typing import Literal
from uuid import UUID

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.schemas.customer import PaymentStatus

# backend/app/config.py -> repository root is two levels above the `app` package.
REPO_ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(REPO_ROOT / ".env", ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # The single JSON file that is the source of the customer/invoice queue.
    # Relative paths are resolved against the repository root.
    customers_json_path: Path = REPO_ROOT / "data" / "customers.json"

    # --- Existing Microsoft Foundry voice agent -------------------------------
    # Project endpoint, e.g. https://<resource>.services.ai.azure.com/api/projects/<project>
    azure_ai_project_endpoint: str | None = None
    # Name of the voice agent created in the Foundry project.
    azure_ai_agent_name: str | None = None
    # Max wait for the session to start / for each agent reply.
    azure_ai_agent_timeout_seconds: float = 45.0

    # --- Or: a realtime model directly (Voice Live API, no Foundry agent) -------
    # When set (e.g. gpt-realtime-2.1-mini), the app connects to this model on the
    # project's Foundry resource and supplies the instructions, voice, turn
    # detection and record_outcome tool itself; AZURE_AI_AGENT_NAME is ignored.
    # The identity needs the "Cognitive Services User" role on the Foundry resource.
    azure_ai_model: str | None = None
    # Voice for the model: an OpenAI voice name (type "openai") or an Azure voice
    # such as en-US-Ava:DragonHDLatestNeural (type "azure-standard"). Both are
    # optional: when unset they are chosen from the model (see `model_voice`).
    # OpenAI voices only work with the gpt-realtime models; any other model
    # (e.g. gpt-4.1-mini) speaks through an Azure text-to-speech voice.
    azure_ai_voice: str | None = None
    azure_ai_voice_type: str | None = None
    # Speech-to-text for the customer's side of the transcript.
    azure_ai_transcription_model: str = "azure-speech"
    # Language of the customer's speech, as a locale: en-IN (Indian English),
    # en-US, en-AU... A comma-separated list lets the service pick among them
    # (the first is the main one); empty lets it detect any language.
    azure_ai_transcription_language: str = "en-IN"
    # Extra words or names the speech recognizer should expect (comma-separated;
    # azure-speech only). Short answers such as "yes" and "no" and payment words
    # are always included: without them, a lone "yes" is often misheard.
    azure_ai_transcription_phrases: str = ""
    azure_ai_voice_live_api_version: str = "2025-10-01"
    # Cap on each model reply (tokens). 0 removes the cap. Only for AZURE_AI_MODEL.
    azure_ai_max_response_output_tokens: int = Field(default=200, ge=0, le=4096)

    # --- Call limits (cost control; 0 turns a limit off) ------------------------
    # The agent is told to say goodbye when a call reaches this length (counted
    # from the session start) or this many customer turns; the connection to the
    # model is closed CALL_WRAP_UP_SECONDS later if the call has not ended.
    call_max_duration_seconds: int = Field(default=600, ge=0)
    call_max_customer_turns: int = Field(default=25, ge=0)
    call_wrap_up_seconds: int = Field(default=30, ge=1)
    # Close the connection to the model when no browser has been on the voice
    # call and no message has been typed for this long. It reopens by itself
    # (with the conversation so far) on the next message or voice connection.
    voice_idle_close_seconds: int = Field(default=120, ge=0)

    # --- Azure sign-in (Entra ID) -------------------------------------------------
    # default: DefaultAzureCredential (az login, managed identity, env vars)
    # browser: sign in once in a browser window; no Azure CLI needed
    # client_secret: service principal (tenant + client id + secret below)
    azure_auth_method: Literal["default", "browser", "client_secret"] = "default"
    # Optional for browser (pins the tenant); required for client_secret.
    azure_tenant_id: str | None = None
    azure_client_id: str | None = None
    azure_client_secret: SecretStr | None = None

    # Dashboard sign-in with Microsoft Entra ID (single tenant). Uses the app
    # registration above (AZURE_TENANT_ID / AZURE_CLIENT_ID / AZURE_CLIENT_SECRET);
    # AZURE_REDIRECT_URI must be registered on it as a Web redirect URI.
    auth_enabled: bool = True
    azure_redirect_uri: str = "http://localhost:3000/api/auth/microsoft/callback"
    # Where the browser lands after signing in (the Next.js frontend).
    app_base_url: str = "http://localhost:3000"
    # Optional fixed JWT signing key (32+ characters). By default the key is
    # generated once and stored in PostgreSQL (auth_keys).
    auth_jwt_secret: SecretStr | None = None
    # Optional service key (16+ characters) that lets an ERP / Business Central /
    # script call POST /api/customers/import with the `X-API-Key` header instead
    # of a signed-in user. Valid for that one endpoint only; unset = key disabled.
    import_api_key: SecretStr | None = None

    @field_validator("import_api_key")
    @classmethod
    def _import_api_key_is_long_enough(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None and len(value.get_secret_value()) < 16:
            raise ValueError("IMPORT_API_KEY must be at least 16 characters")
        return value

    # --- Transcript storage (Azure Blob, M4) ------------------------------------
    # e.g. https://<account>.blob.core.windows.net. When unset, transcripts are
    # kept in memory (development only; lost on restart).
    azure_storage_account_url: str | None = None
    # Private container; created by `python -m scripts.setup_blob`.
    azure_storage_container: str = "call-transcripts"

    # Browser origins allowed to open the voice WebSocket (JSON list in env).
    allowed_origins: list[str] = ["http://localhost:3000", "http://127.0.0.1:3000"]

    # --- Azure AI Content Safety (optional) ---------------------------------------
    # e.g. https://<resource>.cognitiveservices.azure.com. When set, customer
    # messages are checked with Prompt Shields (attempts to change the agent's
    # instructions) and customer and agent text with harm-category analysis.
    # Signs in with AZURE_AUTH_METHOD (role "Cognitive Services User") unless
    # CONTENT_SAFETY_KEY is set. Unset = off.
    content_safety_endpoint: str | None = None
    content_safety_key: SecretStr | None = None
    # Harm severity (0, 2, 4 or 6) at or above which text is treated as harmful.
    content_safety_severity_threshold: int = Field(default=4, ge=1, le=7)
    # A check that takes longer is skipped (the message goes through).
    content_safety_timeout_seconds: float = Field(default=3.0, gt=0, le=30)

    # --- 3CX phone calls (optional) ----------------------------------------------
    # Real outbound phone calls through a 3CX PBX (Call Control API, Enterprise
    # licence). In the 3CX admin console, Integrations > API: add a client with
    # "Call Control Access Enabled"; its Client ID is the route point DN the
    # calls are made from, and the API key shown once is the secret. Unset = off.
    threecx_base_url: str | None = None  # e.g. https://yourcompany.3cx.in
    threecx_client_id: str | None = None
    threecx_client_secret: SecretStr | None = None
    # Route point DN to dial from; defaults to the client id.
    threecx_route_point_dn: str | None = None
    # Safety: only these numbers can be dialled (comma-separated, compared by
    # digits). Set THREECX_ALLOW_ALL_NUMBERS=true to call any customer number.
    threecx_allowed_numbers: str = ""
    threecx_allow_all_numbers: bool = False
    # Prefix for customer numbers without a leading "+" (e.g. "0" for an
    # outbound rule that expects it); empty dials the number as stored.
    threecx_dial_prefix: str = ""
    # Calls are only placed in this window, in business_timezone ("HH:MM-HH:MM").
    phone_call_hours: str = Field(
        default="09:00-19:00", pattern=r"^\d{2}:\d{2}-\d{2}:\d{2}$"
    )
    # Hang up an unanswered call after this long.
    phone_ring_timeout_seconds: int = Field(default=45, ge=10, le=180)
    # Seconds of quiet after the agent's goodbye before the call is hung up.
    phone_hangup_grace_seconds: float = Field(default=2.0, ge=0, le=15)

    # --- Agent behaviour -----------------------------------------------------
    agent_organization_name: str = "the accounts team"
    # Used to resolve "today" for promised-payment-date validation.
    business_timezone: str = "Asia/Kolkata"

    # Seconds between a call that ended with a payment promise and the customer's
    # next call becoming ready in the queue (0 turns follow-up calls off).
    followup_delay_seconds: int = Field(default=180, ge=0)
    # A call that ends with a promised payment *date* is followed up on that date
    # (or, for a promise to pay today, the next business day) at this hour in
    # `business_timezone`. Weekends are skipped: calls are made Monday to Friday.
    followup_call_hour: int = Field(default=10, ge=0, le=23)
    # Seconds between checks for scheduled calls that have become due.
    followup_poll_seconds: int = Field(default=60, ge=1)

    # --- Existing PostgreSQL database ------------------------------------------
    # When set, the database replaces customers.json: the queue is read from
    # call_tasks/clients/invoices, and sessions, outcomes and transcript turns
    # are written to calls/call_events/call_actions/call_transcripts.
    # e.g. postgresql://user:password@host:5432/dbname?sslmode=require
    database_url: SecretStr | None = None
    # Every query is scoped to this organization (organizations.id). Optional:
    # when unset and the database holds exactly one organization, that one is used.
    database_organization_id: UUID | None = None
    # Schema holding the tables (search_path).
    database_schema: str = Field(
        default="public", pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,62}$"
    )
    # Optional agents.id to set on calls.agent_id.
    database_agent_id: UUID | None = None
    # invoices has no currency column: organizations.settings->>'currency'
    # is used when present, otherwise this.
    database_default_currency: str = Field(default="INR", pattern=r"^[A-Z]{3}$")
    # clients.language is nullable.
    database_default_language: str = Field(default="English", min_length=1)
    # invoices.status values that mean money is still owed, mapped to the
    # app's payment status. Invoices with any other status are not called about.
    database_invoice_status_map: dict[str, PaymentStatus] = {
        "pending": "unpaid",
        "overdue": "overdue",
        "partially_paid": "partially_paid",
    }
    # Status values written to call_tasks.status / calls.status. They must
    # match the values the application that owns the schema expects.
    database_task_status_queued: str = Field(
        default="queued", min_length=1, max_length=30
    )
    database_task_status_in_progress: str = Field(
        default="in_progress", min_length=1, max_length=30
    )
    database_task_status_completed: str = Field(
        default="completed", min_length=1, max_length=30
    )
    # calls: initiated (column default) while the session runs, then completed,
    # declined (customer asked to stop) or failed (technical failure).
    database_call_status_in_progress: str = Field(
        default="initiated", min_length=1, max_length=30
    )
    database_call_status_completed: str = Field(
        default="completed", min_length=1, max_length=30
    )
    database_call_status_declined: str = Field(
        default="declined", min_length=1, max_length=30
    )
    database_call_status_failed: str = Field(
        default="failed", min_length=1, max_length=30
    )

    @field_validator("customers_json_path")
    @classmethod
    def _resolve_relative(cls, value: Path) -> Path:
        return value if value.is_absolute() else (REPO_ROOT / value).resolve()

    @field_validator("database_invoice_status_map")
    @classmethod
    def _non_empty_status_map(
        cls, value: dict[str, PaymentStatus]
    ) -> dict[str, PaymentStatus]:
        if not value:
            raise ValueError("at least one open invoice status is required")
        return value

    @model_validator(mode="after")
    def _client_secret_needs_ids(self) -> "Settings":
        if self.azure_auth_method == "client_secret" and not (
            self.azure_tenant_id and self.azure_client_id and self.azure_client_secret
        ):
            raise ValueError(
                "AZURE_AUTH_METHOD=client_secret requires AZURE_TENANT_ID, "
                "AZURE_CLIENT_ID and AZURE_CLIENT_SECRET"
            )
        return self

    @property
    def sso_configured(self) -> bool:
        return bool(
            self.azure_tenant_id and self.azure_client_id and self.azure_client_secret
        )

    @property
    def uses_model(self) -> bool:
        """True when the app talks to AZURE_AI_MODEL directly instead of the agent."""
        return bool(self.azure_ai_model)

    @property
    def model_voice(self) -> tuple[str, str]:
        """(voice name, voice type) for AZURE_AI_MODEL, valid for that model."""
        return resolve_model_voice(
            self.azure_ai_model or "", self.azure_ai_voice, self.azure_ai_voice_type
        )

    @property
    def agent_configured(self) -> bool:
        return bool(
            self.azure_ai_project_endpoint
            and (self.azure_ai_model or self.azure_ai_agent_name)
        )

    @property
    def database_configured(self) -> bool:
        return self.database_url is not None

    @property
    def phone_configured(self) -> bool:
        """True when 3CX phone calls can be placed."""
        return bool(
            self.threecx_base_url
            and self.threecx_client_id
            and self.threecx_client_secret is not None
        )


DEFAULT_OPENAI_VOICE = "alloy"
DEFAULT_AZURE_VOICE = "en-US-Ava:DragonHDLatestNeural"
OPENAI_VOICE_TYPE = "openai"
AZURE_VOICE_TYPE = "azure-standard"


def supports_openai_voices(model: str) -> bool:
    """True for the GPT realtime models (gpt-realtime*, gpt-4o-realtime*, ...).

    Their audio comes from the model itself, with its built-in OpenAI voices.
    Every other Voice Live model (gpt-4.1-mini, gpt-5, phi, ...) is a text model
    that Voice Live gives an Azure text-to-speech voice.
    """
    name = model.strip().lower()
    return name.startswith("gpt-") and "realtime" in name


def resolve_model_voice(
    model: str, voice: str | None, voice_type: str | None
) -> tuple[str, str]:
    """Pick a voice the model can use, keeping the configured one when it is valid.

    * Nothing set: an OpenAI voice for realtime models, an Azure voice otherwise.
    * Only a name set: its type is inferred (Azure names look like en-US-...).
    * An OpenAI voice with a non-realtime model would be rejected by Voice Live,
      so the default Azure voice is used instead.
    """
    realtime = supports_openai_voices(model)
    voice = (voice or "").strip() or None
    voice_type = (voice_type or "").strip() or None
    if voice_type is None:
        if voice is None:
            voice_type = OPENAI_VOICE_TYPE if realtime else AZURE_VOICE_TYPE
        else:
            # Azure voice names carry a locale (en-US-AvaNeural); OpenAI's don't.
            voice_type = OPENAI_VOICE_TYPE if "-" not in voice else AZURE_VOICE_TYPE
    if voice_type == OPENAI_VOICE_TYPE and not realtime:
        return DEFAULT_AZURE_VOICE, AZURE_VOICE_TYPE
    if voice is None:
        voice = DEFAULT_OPENAI_VOICE if voice_type == OPENAI_VOICE_TYPE else DEFAULT_AZURE_VOICE
    return voice, voice_type


@lru_cache
def get_settings() -> Settings:
    return Settings()
