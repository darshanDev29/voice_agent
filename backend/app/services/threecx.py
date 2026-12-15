"""Client for the 3CX Call Control API (outbound calls and live call audio).

Follows 3CX's own call-control example (github.com/3cx/call-control-examples,
ExternalApi.service.ts):

  token     POST /connect/token  (form: client_id, client_secret,
            grant_type=client_credentials) -> access_token
  call      POST /callcontrol/{dn}/makecall  {"destination": ...} -> result.id
  state     GET  /callcontrol/{dn}/participants/{id}  (404 once it has left)
  hang up   POST /callcontrol/{dn}/participants/{id}/drop  {}
  audio in  GET  /callcontrol/{dn}/participants/{id}/stream  (chunked PCM)
  audio out POST /callcontrol/{dn}/participants/{id}/stream  (chunked,
            application/octet-stream)

`dn` is the route point the API client was created for. Audio is raw PCM16
mono at 8 kHz (see phone_audio.py). The example sends the token as the bare
Authorization value; if the PBX answers 401 to that, the client retries with
"Bearer <token>" and keeps whichever works.
"""

import logging
import time
from collections.abc import AsyncIterable, AsyncIterator
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

logger = logging.getLogger(__name__)

# Renew the token this long before it expires.
TOKEN_RENEW_MARGIN_SECONDS = 60
DEFAULT_TOKEN_LIFETIME_SECONDS = 3600
REQUEST_TIMEOUT_SECONDS = 15.0
# Audio streams stay open for the whole call: no read timeout.
STREAM_TIMEOUT = httpx.Timeout(REQUEST_TIMEOUT_SECONDS, read=None, write=None)


class ThreeCXError(Exception):
    """The 3CX PBX refused a request or could not be reached."""


def normalize_base_url(value: str) -> str:
    """The PBX address as https://host[:port], whatever form it was given in.

    3CX shows its address as a bare host name (FQDN), e.g. "company.3cx.in";
    a copied browser address may carry a path such as "/#/office". Both are
    accepted: https:// is added when no scheme is given, and any path is dropped.
    """
    text = value.strip()
    if "://" not in text:
        text = f"https://{text}"
    parts = urlsplit(text)
    if not parts.netloc:
        raise ValueError(f"THREECX_BASE_URL {value!r} is not a host name or URL")
    return f"{parts.scheme}://{parts.netloc}"


class ThreeCXClient:
    def __init__(
        self,
        base_url: str,
        *,
        client_id: str,
        client_secret: str,
        route_point_dn: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._client_id = client_id
        self._client_secret = client_secret
        self.dn = route_point_dn or client_id
        self.base_url = normalize_base_url(base_url)
        self._http = httpx.AsyncClient(
            base_url=self.base_url,
            timeout=REQUEST_TIMEOUT_SECONDS,
            transport=transport,
        )
        self._token: str | None = None
        self._token_expires = 0.0
        self._bearer = False  # True once the PBX wanted "Bearer <token>"

    async def aclose(self) -> None:
        await self._http.aclose()

    # --- Calls ---------------------------------------------------------------

    async def make_call(self, destination: str) -> str:
        """Dial `destination` from the route point; returns the participant id."""
        body = await self._request(
            "POST",
            f"/callcontrol/{self._dn}/makecall",
            json={"destination": destination},
        )
        result = body.get("result") if isinstance(body, dict) else None
        participant_id = result.get("id") if isinstance(result, dict) else None
        if participant_id is None:
            reason = body.get("reasontext") if isinstance(body, dict) else None
            raise ThreeCXError(
                f"3CX did not place the call: {reason or 'no reason given'}"
            )
        return str(participant_id)

    async def get_participant(self, participant_id: str) -> dict[str, Any] | None:
        """The participant's current state, or None once it has left the call."""
        try:
            body = await self._request("GET", self._participant(participant_id))
        except ThreeCXError as exc:
            if getattr(exc, "status_code", None) == 404:
                return None
            raise
        return body if isinstance(body, dict) else None

    async def drop(self, participant_id: str) -> None:
        """Hang up the participant (no error if it has already left)."""
        try:
            await self._request(
                "POST", f"{self._participant(participant_id)}/drop", json={}
            )
        except ThreeCXError as exc:
            if getattr(exc, "status_code", None) != 404:
                raise

    # --- Audio -----------------------------------------------------------------

    async def receive_audio(self, participant_id: str) -> AsyncIterator[bytes]:
        """What the participant says: raw PCM16 8 kHz, until the call ends."""
        url = f"{self._participant(participant_id)}/stream"
        async with self._http.stream(
            "GET", url, headers=await self._auth(), timeout=STREAM_TIMEOUT
        ) as response:
            if response.status_code >= 400:
                await response.aread()
                raise _error(response)
            async for chunk in response.aiter_raw():
                if chunk:
                    yield chunk

    async def send_audio(
        self, participant_id: str, chunks: AsyncIterable[bytes]
    ) -> None:
        """Play `chunks` (raw PCM16 8 kHz) to the participant until they end."""
        response = await self._http.post(
            f"{self._participant(participant_id)}/stream",
            content=chunks,  # an async iterable is sent with chunked encoding
            headers={**await self._auth(), "Content-Type": "application/octet-stream"},
            timeout=STREAM_TIMEOUT,
        )
        if response.status_code >= 400:
            raise _error(response)

    # --- Internals -------------------------------------------------------------

    @property
    def _dn(self) -> str:
        return quote(self.dn, safe="")

    def _participant(self, participant_id: str) -> str:
        return f"/callcontrol/{self._dn}/participants/{quote(participant_id, safe='')}"

    async def _request(self, method: str, url: str, **kwargs: Any) -> Any:
        for attempt in range(2):
            try:
                response = await self._http.request(
                    method, url, headers=await self._auth(), **kwargs
                )
            except httpx.HTTPError as exc:
                raise ThreeCXError(f"3CX could not be reached: {exc}") from exc
            if response.status_code == 401 and attempt == 0:
                # Expired token, or the PBX wants the other Authorization form.
                self._token = None
                self._bearer = not self._bearer
                continue
            if response.status_code >= 400:
                raise _error(response)
            if not response.content:
                return {}
            try:
                return response.json()
            except ValueError:
                return {}
        raise ThreeCXError("3CX refused the credentials (401)")

    async def _auth(self) -> dict[str, str]:
        token = await self._access_token()
        return {"Authorization": f"Bearer {token}" if self._bearer else token}

    async def _access_token(self) -> str:
        if self._token is not None and time.monotonic() < self._token_expires:
            return self._token
        try:
            # Multipart form fields, as 3CX's own example sends them.
            response = await self._http.post(
                "/connect/token",
                files={
                    "client_id": (None, self._client_id),
                    "client_secret": (None, self._client_secret),
                    "grant_type": (None, "client_credentials"),
                },
            )
        except httpx.HTTPError as exc:
            raise ThreeCXError(f"3CX could not be reached: {exc}") from exc
        if response.status_code >= 400:
            raise ThreeCXError(
                f"3CX sign-in failed ({response.status_code}): check THREECX_CLIENT_ID "
                "and THREECX_CLIENT_SECRET"
            )
        body = response.json()
        token = body.get("access_token")
        if not token:
            raise ThreeCXError("3CX sign-in returned no access token")
        lifetime = float(body.get("expires_in") or DEFAULT_TOKEN_LIFETIME_SECONDS)
        self._token = str(token)
        self._token_expires = time.monotonic() + max(
            30.0, lifetime - TOKEN_RENEW_MARGIN_SECONDS
        )
        return self._token


def _error(response: httpx.Response) -> ThreeCXError:
    reason = ""
    try:
        body = response.json()
        if isinstance(body, dict):
            reason = str(body.get("reasontext") or body.get("message") or "")
    except ValueError:
        pass
    error = ThreeCXError(
        f"3CX returned {response.status_code} for {response.request.method} "
        f"{response.request.url.path}" + (f": {reason}" if reason else "")
    )
    error.status_code = response.status_code  # type: ignore[attr-defined]
    return error
