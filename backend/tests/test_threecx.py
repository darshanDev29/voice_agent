"""3CX Call Control client against a mocked PBX (httpx MockTransport)."""

import asyncio
import json
from collections.abc import AsyncIterator

import httpx
import pytest

from app.services.threecx import ThreeCXClient, ThreeCXError, normalize_base_url

BASE = "https://pbx.example.test"


class FakePBX:
    def __init__(self, *, token_scheme: str = "bare") -> None:
        self.requests: list[httpx.Request] = []
        self.bodies: list[bytes] = []
        self.tokens_issued = 0
        self.token_scheme = token_scheme  # "bare" or "bearer"
        self.participants: dict[str, dict] = {}
        self.audio_in = [b"\x01\x00" * 160, b"\x02\x00" * 160]

    def authorized(self, request: httpx.Request) -> bool:
        value = request.headers.get("authorization", "")
        token = f"token-{self.tokens_issued}"
        return value == (f"Bearer {token}" if self.token_scheme == "bearer" else token)

    async def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path == "/connect/token":
            body = (await request.aread()).decode()
            assert 'name="grant_type"' in body and "client_credentials" in body
            assert 'name="client_id"' in body and "8001" in body
            self.tokens_issued += 1
            return httpx.Response(
                200,
                json={
                    "access_token": f"token-{self.tokens_issued}",
                    "expires_in": 3600,
                },
            )
        if not self.authorized(request):
            return httpx.Response(401)
        if path == "/callcontrol/8001/makecall":
            body = json.loads(await request.aread())
            if body["destination"] == "+910000000000":
                return httpx.Response(200, json={"reasontext": "Invalid destination"})
            self.participants["42"] = {"id": 42, "status": "Dialing"}
            return httpx.Response(
                200, json={"finalstatus": "Success", "result": {"id": 42}}
            )
        if path == "/callcontrol/8001/participants/42":
            if "42" not in self.participants:
                return httpx.Response(404)
            return httpx.Response(200, json=self.participants["42"])
        if path == "/callcontrol/8001/participants/42/drop":
            self.participants.pop("42", None)
            return httpx.Response(200, json={"finalstatus": "Success"})
        if path == "/callcontrol/8001/participants/42/stream":
            if request.method == "GET":
                return httpx.Response(200, content=iter_bytes(self.audio_in))
            assert request.headers["content-type"] == "application/octet-stream"
            self.bodies.append(await request.aread())
            return httpx.Response(200)
        return httpx.Response(404)


async def iter_bytes(chunks: list[bytes]) -> AsyncIterator[bytes]:
    for chunk in chunks:
        yield chunk


def make_client(pbx: FakePBX) -> ThreeCXClient:
    return ThreeCXClient(
        BASE,
        client_id="8001",
        client_secret="secret",
        transport=httpx.MockTransport(pbx.handler),
    )


def run(coro):
    return asyncio.run(coro)


def test_call_lifecycle_with_one_token() -> None:
    pbx = FakePBX()

    async def scenario():
        client = make_client(pbx)
        participant = await client.make_call("+919000030001")
        before = await client.get_participant(participant)
        await client.drop(participant)
        after = await client.get_participant(participant)
        await client.drop(participant)  # already gone: no error
        await client.aclose()
        return participant, before, after

    participant, before, after = run(scenario())
    assert participant == "42"
    assert before == {"id": 42, "status": "Dialing"}
    assert after is None
    assert pbx.tokens_issued == 1  # the token is reused


def test_bearer_scheme_is_used_when_the_bare_token_is_refused() -> None:
    pbx = FakePBX(token_scheme="bearer")

    async def scenario():
        client = make_client(pbx)
        participant = await client.make_call("+919000030001")
        state = await client.get_participant(participant)
        await client.aclose()
        return state

    assert run(scenario())["status"] == "Dialing"


def test_refused_call_reports_the_reason() -> None:
    async def scenario():
        client = make_client(FakePBX())
        try:
            await client.make_call("+910000000000")
        finally:
            await client.aclose()

    with pytest.raises(ThreeCXError, match="Invalid destination"):
        run(scenario())


def test_bad_credentials_are_reported_clearly() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": "invalid_client"})

    async def scenario():
        client = ThreeCXClient(
            BASE,
            client_id="8001",
            client_secret="wrong",
            transport=httpx.MockTransport(handler),
        )
        try:
            await client.make_call("+919000030001")
        finally:
            await client.aclose()

    with pytest.raises(ThreeCXError, match="THREECX_CLIENT_SECRET"):
        run(scenario())


def test_audio_streams_both_ways() -> None:
    pbx = FakePBX()

    async def scenario():
        client = make_client(pbx)
        participant = await client.make_call("+919000030001")
        received = [c async for c in client.receive_audio(participant)]
        await client.send_audio(participant, iter_bytes([b"\x05\x00" * 160] * 3))
        await client.aclose()
        return received

    received = run(scenario())
    assert b"".join(received) == b"".join(pbx.audio_in)
    assert pbx.bodies == [b"\x05\x00" * 480]


def test_route_point_dn_can_differ_from_the_client_id() -> None:
    seen: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        if request.url.path == "/connect/token":
            return httpx.Response(200, json={"access_token": "t"})
        return httpx.Response(200, json={"result": {"id": 7}})

    async def scenario():
        client = ThreeCXClient(
            BASE,
            client_id="app",
            client_secret="s",
            route_point_dn="9000",
            transport=httpx.MockTransport(handler),
        )
        await client.make_call("+919000030001")
        await client.aclose()

    run(scenario())
    assert seen[-1] == "/callcontrol/9000/makecall"


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        ("company.3cx.in", "https://company.3cx.in"),
        ("  company.3cx.in:5001  ", "https://company.3cx.in:5001"),
        ("https://company.3cx.in/", "https://company.3cx.in"),
        ("https://company.3cx.in/#/office/dashboard", "https://company.3cx.in"),
        ("http://pbx.local:5000", "http://pbx.local:5000"),
    ],
)
def test_base_url_accepts_the_forms_3cx_shows(given: str, expected: str) -> None:
    assert normalize_base_url(given) == expected


def test_bare_host_name_is_called_over_https() -> None:
    seen: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if request.url.path == "/connect/token":
            return httpx.Response(200, json={"access_token": "t"})
        return httpx.Response(200, json={"result": {"id": 7}})

    async def scenario():
        client = ThreeCXClient(
            "company.3cx.in",
            client_id="8001",
            client_secret="s",
            transport=httpx.MockTransport(handler),
        )
        await client.make_call("+919000030001")
        await client.aclose()

    run(scenario())
    assert seen == [
        "https://company.3cx.in/connect/token",
        "https://company.3cx.in/callcontrol/8001/makecall",
    ]
