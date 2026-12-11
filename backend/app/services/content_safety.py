"""Azure AI Content Safety: Prompt Shields and harm-category analysis.

Optional (CONTENT_SAFETY_ENDPOINT). When configured, conversation.py checks:
  * customer messages with Prompt Shields (attempts to change the agent's
    instructions, "jailbreaks") and the harm categories;
  * agent replies with the harm categories (Hate, SelfHarm, Sexual, Violence).

REST API, version 2024-09-01:
  POST {endpoint}/contentsafety/text:shieldPrompt  {"userPrompt": ..., "documents": []}
  POST {endpoint}/contentsafety/text:analyze       {"text": ..., "categories": [...]}

Signs in with the app's Azure identity (AZURE_AUTH_METHOD; the identity needs
the "Cognitive Services User" role on the resource) or, if CONTENT_SAFETY_KEY
is set, with the resource key.

A failed or slow check raises ContentSafetyError; callers let the message
through (fail open) so an outage of this service never breaks a call.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Any, Protocol

import aiohttp

logger = logging.getLogger(__name__)

API_VERSION = "2024-09-01"
TOKEN_SCOPE = "https://cognitiveservices.azure.com/.default"
HARM_CATEGORIES = ("Hate", "SelfHarm", "Sexual", "Violence")
# Both operations accept up to 10 000 characters.
MAX_TEXT_CHARS = 10_000
# Refresh the Entra ID token this long before it expires.
TOKEN_REFRESH_MARGIN_SECONDS = 300


class ContentSafetyError(Exception):
    """The check could not be completed (network, auth, timeout or bad response)."""


@dataclass(frozen=True)
class SafetyResult:
    attack_detected: bool = False
    # (category, severity) at or above the configured threshold.
    harmful: tuple[tuple[str, int], ...] = ()

    @property
    def flagged(self) -> bool:
        return self.attack_detected or bool(self.harmful)


class ContentSafetyChecker(Protocol):
    async def check_user(self, text: str) -> SafetyResult:
        """Prompt Shields + harm categories for a customer message."""
        ...

    async def check_agent(self, text: str) -> SafetyResult:
        """Harm categories for an agent reply."""
        ...

    async def aclose(self) -> None: ...


class AzureContentSafety:
    def __init__(
        self,
        endpoint: str,
        *,
        key: str | None = None,
        credential: Any = None,
        severity_threshold: int = 4,
        timeout_seconds: float = 3.0,
    ) -> None:
        if key is None and credential is None:
            raise ValueError("Content Safety needs a key or an Azure credential")
        self._endpoint = endpoint.rstrip("/")
        self._key = key
        self._credential = credential
        self._threshold = severity_threshold
        self._timeout = aiohttp.ClientTimeout(total=timeout_seconds)
        self._session: aiohttp.ClientSession | None = None
        self._token: str | None = None
        self._token_expires = 0.0
        self._token_lock = asyncio.Lock()

    async def check_user(self, text: str) -> SafetyResult:
        shield, analysis = await asyncio.gather(
            self._post(
                "text:shieldPrompt",
                {"userPrompt": text[:MAX_TEXT_CHARS], "documents": []},
            ),
            self._analyze(text),
        )
        attack = bool((shield.get("userPromptAnalysis") or {}).get("attackDetected"))
        return SafetyResult(attack_detected=attack, harmful=analysis)

    async def check_agent(self, text: str) -> SafetyResult:
        return SafetyResult(harmful=await self._analyze(text))

    async def aclose(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None
        close = getattr(self._credential, "close", None)
        if close is not None:
            await close()

    async def _analyze(self, text: str) -> tuple[tuple[str, int], ...]:
        body = {
            "text": text[:MAX_TEXT_CHARS],
            "categories": list(HARM_CATEGORIES),
            "outputType": "FourSeverityLevels",
        }
        result = await self._post("text:analyze", body)
        harmful = []
        for item in result.get("categoriesAnalysis") or []:
            severity = item.get("severity") or 0
            if isinstance(severity, int) and severity >= self._threshold:
                harmful.append((str(item.get("category")), severity))
        return tuple(harmful)

    async def _post(self, operation: str, body: dict[str, Any]) -> dict[str, Any]:
        url = f"{self._endpoint}/contentsafety/{operation}?api-version={API_VERSION}"
        try:
            headers = await self._headers()
            if self._session is None:
                self._session = aiohttp.ClientSession(timeout=self._timeout)
            async with self._session.post(url, json=body, headers=headers) as response:
                if response.status != 200:
                    detail = (await response.text())[:200]
                    raise ContentSafetyError(
                        f"{operation} returned HTTP {response.status}: {detail}"
                    )
                data = await response.json()
        except ContentSafetyError:
            raise
        except Exception as exc:  # network, timeout, auth, invalid JSON
            raise ContentSafetyError(f"{operation} failed: {exc!r}") from exc
        if not isinstance(data, dict):
            raise ContentSafetyError(f"{operation} returned an unexpected response")
        return data

    async def _headers(self) -> dict[str, str]:
        if self._key is not None:
            return {"Ocp-Apim-Subscription-Key": self._key}
        async with self._token_lock:
            if (
                self._token is None
                or time.time() > self._token_expires - TOKEN_REFRESH_MARGIN_SECONDS
            ):
                # Cached here: some credentials (e.g. Azure CLI) are slow to ask.
                token = await self._credential.get_token(TOKEN_SCOPE)
                self._token, self._token_expires = token.token, float(token.expires_on)
            return {"Authorization": f"Bearer {self._token}"}
