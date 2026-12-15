"""Phone calls end to end: the app, a fake 3CX PBX and the fake voice agent."""

import asyncio
import copy
import json
import time
from collections.abc import AsyncIterable, AsyncIterator, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.services.phone_calls import (
    PhoneCallNotAllowedError,
    PhoneCallService,
    mask_number,
    parse_call_hours,
)
from app.services.threecx import ThreeCXError

from .conftest import (
    SAMPLE_RECORDS,
    TODAY,
    FakeConnector,
    agent_audio,
    agent_calls_tool,
    agent_says,
    isolated_settings,
    user_speaks,
)

CHARLIE_PHONE = "+91 90000 30001"
ALPHA_PHONE = "+91 90000 30002"
AGENT_AUDIO = b"\x10\x00" * 2400  # 100 ms of 24 kHz agent audio
CUSTOMER_AUDIO = b"\x20\x00" * 160  # 20 ms of 8 kHz phone audio


class FakeThreeCX:
    """Just enough of the 3CX Call Control API for the phone bridge."""

    dn = "8001"

    def __init__(self, *, answer: bool = True, rings: int = 1) -> None:
        self.answer = answer
        self.rings = rings  # polls showing "Dialing" before the answer
        self.dialled: list[str] = []
        self.dropped: list[str] = []
        self.sent = bytearray()
        self.present = False
        self.customer_hangs_up_after: float | None = None
        self.fail_dial: str | None = None
        self.polls = 0

    async def make_call(self, destination: str) -> str:
        if self.fail_dial:
            raise ThreeCXError(self.fail_dial)
        self.dialled.append(destination)
        self.present = True
        return "p1"

    async def get_participant(self, participant_id: str) -> dict[str, Any] | None:
        if not self.present:
            return None
        self.polls += 1
        if self.polls <= self.rings:
            return {"id": participant_id, "status": "Dialing"}
        if not self.answer:
            self.present = False  # rejected / gave up ringing
            return None
        return {"id": participant_id, "status": "Connected"}

    async def drop(self, participant_id: str) -> None:
        self.dropped.append(participant_id)
        self.present = False

    async def receive_audio(self, participant_id: str) -> AsyncIterator[bytes]:
        yield CUSTOMER_AUDIO  # the customer says something
        started = time.monotonic()
        while self.present:
            if (
                self.customer_hangs_up_after is not None
                and time.monotonic() - started > self.customer_hangs_up_after
            ):
                self.present = False
            await asyncio.sleep(0.02)

    async def send_audio(
        self, participant_id: str, chunks: AsyncIterable[bytes]
    ) -> None:
        async for chunk in chunks:
            self.sent += chunk

    async def aclose(self) -> None:
        pass


def phone_customers(tmp_path: Path) -> Path:
    records = copy.deepcopy(SAMPLE_RECORDS)
    records[0]["phone_number"] = CHARLIE_PHONE  # cust_c, first in the queue
    records[1]["phone_number"] = ALPHA_PHONE
    path = tmp_path / "customers.json"
    path.write_text(json.dumps(records), encoding="utf-8")
    return path


@pytest.fixture
def pbx() -> FakeThreeCX:
    return FakeThreeCX()


@pytest.fixture
def phone_app(
    tmp_path: Path, fake_agent: FakeConnector, pbx: FakeThreeCX
) -> Iterator[TestClient]:
    app = create_app(
        isolated_settings(
            customers_json_path=phone_customers(tmp_path),
            azure_ai_agent_timeout_seconds=5,
            threecx_allowed_numbers=CHARLIE_PHONE,
            phone_call_hours="00:00-24:00",
            phone_hangup_grace_seconds=0.1,
        ),
        connector=fake_agent,
        today=lambda: TODAY,
        phone_client=pbx,
    )
    with TestClient(app) as client:
        app.state.phone_calls._poll = 0.02  # fast polling for the tests
        yield client


def wait_for_end(client: TestClient, session_id: str, timeout: float = 5.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        call = client.get(f"/api/phone-calls/{session_id}").json()
        if call["state"] == "ended":
            return call
        time.sleep(0.02)
    raise AssertionError(f"call did not end: {call}")


def session(client: TestClient, session_id: str) -> dict:
    return next(
        s for s in client.get("/api/sessions").json() if s["session_id"] == session_id
    )


def test_agent_phones_the_customer_and_records_the_outcome(
    phone_app: TestClient, fake_agent: FakeConnector, pbx: FakeThreeCX
) -> None:
    fake_agent.script = [
        [
            agent_audio(AGENT_AUDIO),
            *agent_says("Hello, am I speaking with Charlie Test?"),
        ],
        [
            agent_audio(AGENT_AUDIO),
            *agent_says("Thank you, noted for Friday. Goodbye."),
        ],
    ]
    fake_agent.audio_script = [
        [
            *user_speaks("Yes, I will pay on Friday"),
            *agent_calls_tool(
                {
                    "outcome": "payment_promised",
                    "promised_payment_date": "2026-11-20",
                    "end_call": True,
                }
            ),
        ]
    ]

    res = phone_app.post("/api/phone-calls", json={"expected_customer_id": "cust_c"})
    assert res.status_code == 201, res.text
    started = res.json()
    assert started["state"] == "dialing"
    assert started["number"] == "***001"  # never the full number

    call = wait_for_end(phone_app, started["session_id"])
    assert call["end_reason"] == "the agent finished the call"
    assert call["answered_at"] is not None
    assert pbx.dialled == ["+919000030001"]
    assert pbx.dropped == ["p1"]  # the agent hung up after its goodbye
    assert any(pbx.sent), "the agent's audio was played to the customer"

    record = session(phone_app, started["session_id"])
    assert record["channel"] == "phone"
    assert record["status"] == "completed"
    assert record["outcome"] == "payment_promised"
    assert record["promised_payment_date"] == "2026-11-20"
    transcript = phone_app.get(
        f"/api/sessions/{started['session_id']}/transcript"
    ).json()
    assert [t["speaker"] for t in transcript["transcript"]] == [
        "agent",
        "user",
        "agent",
    ]

    context = fake_agent.connections[0].system_context
    assert "real outbound phone call" in context
    assert "whether you are speaking with Charlie Test" in context
    assert "browser-based demo" not in context


def test_unanswered_call_is_saved_as_failed_and_customer_stays_queued(
    phone_app: TestClient, pbx: FakeThreeCX
) -> None:
    pbx.answer = False
    started = phone_app.post("/api/phone-calls").json()
    call = wait_for_end(phone_app, started["session_id"])
    assert call["answered_at"] is None
    assert "no answer" in call["end_reason"]
    record = session(phone_app, started["session_id"])
    assert record["status"] == "failed"
    queue = phone_app.get("/api/queue").json()
    assert queue["current_customer"]["customer_id"] == "cust_c"  # not advanced


def test_customer_hanging_up_ends_and_saves_the_call(
    phone_app: TestClient, fake_agent: FakeConnector, pbx: FakeThreeCX
) -> None:
    fake_agent.script = [[*agent_says("Hello, am I speaking with Charlie Test?")]]
    pbx.customer_hangs_up_after = 0.1
    started = phone_app.post("/api/phone-calls").json()
    call = wait_for_end(phone_app, started["session_id"])
    assert call["end_reason"] == "the customer hung up"
    assert session(phone_app, started["session_id"])["status"] == "completed"


def test_customer_talking_over_the_agent_cuts_its_audio(
    phone_app: TestClient, fake_agent: FakeConnector, pbx: FakeThreeCX
) -> None:
    long_opening = b"\x10\x00" * 24_000 * 5  # 5 s of agent audio, generated at once
    fake_agent.script = [
        [agent_audio(long_opening), *agent_says("Hello, this is a long opening.")]
    ]
    fake_agent.audio_script = [
        [*user_speaks("Sorry, who is this?")]
    ]  # interrupts at once
    pbx.customer_hangs_up_after = 0.5
    started = phone_app.post("/api/phone-calls").json()
    wait_for_end(phone_app, started["session_id"])
    played = sum(
        1 for i in range(0, len(pbx.sent), 2) if pbx.sent[i : i + 2] != b"\x00\x00"
    )
    # Cut within the first frames: without barge-in ~0.6 s (4 800 samples) plays.
    assert played < 1_600  # under 0.2 s of the 5 s generated


def test_call_status_shows_the_live_transcript(
    phone_app: TestClient, fake_agent: FakeConnector, pbx: FakeThreeCX
) -> None:
    fake_agent.script = [[*agent_says("Hello, am I speaking with Charlie Test?")]]
    fake_agent.audio_script = [[*user_speaks("Yes, speaking")]]
    sid = phone_app.post("/api/phone-calls").json()["session_id"]

    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        live = phone_app.get(f"/api/phone-calls/{sid}").json()
        if len(live["transcript"]) >= 2:
            break
        time.sleep(0.02)
    assert live["state"] == "connected"
    assert [t["speaker"] for t in live["transcript"]] == ["agent", "user"]
    assert live["proposed_outcome"] is None

    phone_app.post(f"/api/phone-calls/{sid}/hangup")
    ended = wait_for_end(phone_app, sid)
    assert (
        ended["transcript"] == []
    )  # saved: read it from /api/sessions/{id}/transcript
    saved = phone_app.get(f"/api/sessions/{sid}/transcript").json()
    assert len(saved["transcript"]) == 2


def test_operator_can_hang_up(phone_app: TestClient, pbx: FakeThreeCX) -> None:
    pbx.rings = 10_000  # keeps ringing
    started = phone_app.post("/api/phone-calls").json()
    res = phone_app.post(f"/api/phone-calls/{started['session_id']}/hangup")
    assert res.status_code == 200
    call = wait_for_end(phone_app, started["session_id"])
    assert call["end_reason"] == "hung up by the operator"
    assert pbx.dropped == ["p1"]


def test_number_not_on_the_allow_list_is_never_dialled(
    phone_app: TestClient, pbx: FakeThreeCX
) -> None:
    # Move the queue past Charlie (allowed) to Alpha (not allowed).
    started = phone_app.post("/api/sessions").json()
    phone_app.post(
        f"/api/sessions/{started['session_id']}/transcript",
        json={"session_status": "completed"},
    )
    res = phone_app.post("/api/phone-calls")
    assert res.status_code == 403
    assert "THREECX_ALLOWED_NUMBERS" in res.json()["detail"]
    assert "90000" not in res.json()["detail"]  # the number is masked
    assert pbx.dialled == []
    assert len(phone_app.get("/api/sessions").json()) == 1  # no phone session started


def test_failed_dial_is_reported_and_saved(
    phone_app: TestClient, pbx: FakeThreeCX
) -> None:
    pbx.fail_dial = "Invalid destination"
    res = phone_app.post("/api/phone-calls")
    assert res.status_code == 502
    assert "Invalid destination" in res.json()["detail"]
    [record] = phone_app.get("/api/sessions").json()
    assert record["status"] == "failed"
    assert record["channel"] == "phone"


def test_wrong_expected_customer_is_refused(
    phone_app: TestClient, pbx: FakeThreeCX
) -> None:
    res = phone_app.post("/api/phone-calls", json={"expected_customer_id": "cust_a"})
    assert res.status_code == 409
    assert pbx.dialled == []


def test_phone_calls_are_off_without_3cx(client: TestClient) -> None:
    res = client.post("/api/phone-calls")
    assert res.status_code == 503
    assert "THREECX_BASE_URL" in res.json()["detail"]
    assert client.get("/api/health").json()["phone_calls"] is False


def test_health_reports_phone_calls(phone_app: TestClient) -> None:
    assert phone_app.get("/api/health").json()["phone_calls"] is True


# --- Rules (no app needed) -------------------------------------------------------


def _service(**kwargs: Any) -> PhoneCallService:
    return PhoneCallService(FakeThreeCX(), None, None, None, **kwargs)  # type: ignore[arg-type]


def test_calling_hours_are_enforced_in_the_business_timezone() -> None:
    zone = ZoneInfo("Asia/Kolkata")
    late = datetime(2026, 11, 17, 15, 0, tzinfo=UTC)  # 20:30 in Kolkata
    service = _service(
        call_hours="09:00-19:00", business_timezone=zone, clock=lambda: late
    )
    with pytest.raises(PhoneCallNotAllowedError, match="20:30"):
        service._check_call_hours()
    morning = datetime(2026, 11, 17, 5, 0, tzinfo=UTC)  # 10:30 in Kolkata
    _service(
        call_hours="09:00-19:00", business_timezone=zone, clock=lambda: morning
    )._check_call_hours()


def test_destination_follows_the_allow_list_and_prefix() -> None:
    allow_all = _service(allow_all_numbers=True, dial_prefix="0")
    assert allow_all._destination("+91 90000 30001") == "+919000030001"
    assert allow_all._destination("(022) 4000-1234") == "002240001234"
    listed = _service(allowed_numbers="+91 90000 30001, 022 4000 1234")
    assert listed._destination("+919000030001") == "+919000030001"
    with pytest.raises(PhoneCallNotAllowedError):
        listed._destination("+91 90000 30009")


def test_helpers() -> None:
    assert mask_number("+91 90000 30001") == "***001"
    assert parse_call_hours("00:00-24:00")[1].hour == 23
    with pytest.raises(ValueError):
        parse_call_hours("19:00-09:00")
