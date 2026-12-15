"""Real outbound phone calls: the voice agent on a 3CX call.

The phone bridge does for a phone line what the dashboard's browser does for a
microphone, using the same ConversationService voice path:

  1. Safety checks before anything is dialled: 3CX configured, the voice agent
     configured, inside the calling hours, and the customer's number on the
     allow-list (unless THREECX_ALLOW_ALL_NUMBERS is set).
  2. A session is started for the current customer in the queue (channel
     "phone"), then 3CX dials the customer from the route point.
  3. The participant's state is polled until the customer answers; an
     unanswered call is hung up after the ring timeout and saved as failed, so
     the customer stays in the queue for another attempt.
  4. Once answered, the customer's audio (8 kHz) is converted and streamed to
     the agent, and the agent's audio is converted and played to the customer
     at real-time pace. When the customer talks over the agent, the agent's
     queued audio is dropped (barge-in).
  5. The call ends when the customer hangs up, when the agent has recorded an
     outcome that ends the call and finished its goodbye, when the call limit
     closes the agent, or when an operator hangs up. The session is then
     saved like a browser session (transcript, outcome, follow-up).
"""

import asyncio
import contextlib
import logging
import re
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, tzinfo
from datetime import time as clock_time
from typing import Any, Literal

from app.schemas.session import FinalizeSessionRequest, OutcomeProposal
from app.services.conversation import ConversationService, ends_call
from app.services.followup import FollowUpScheduler
from app.services.phone_audio import (
    PHONE_FRAME_BYTES,
    AgentToPhone,
    PhoneToAgent,
    silence,
)
from app.services.session_manager import SessionManager
from app.services.threecx import ThreeCXClient, ThreeCXError

logger = logging.getLogger(__name__)

FRAME_SECONDS = 0.02  # PHONE_FRAME_BYTES of audio
PARTICIPANT_POLL_SECONDS = 1.0
CONNECTED = "connected"

PhoneCallState = Literal["dialing", "connected", "ended"]


class PhoneCallError(Exception):
    """A phone call could not be placed (the message says why)."""


class PhoneCallsNotConfiguredError(PhoneCallError):
    pass


class PhoneCallNotAllowedError(PhoneCallError):
    """A safety rule stops this call (number not allowed, outside calling hours)."""


class PhoneDialError(PhoneCallError):
    """3CX refused or could not place the call."""


def digits(number: str) -> str:
    return re.sub(r"\D", "", number)


def mask_number(number: str) -> str:
    """For logs and the API: keep only the last 3 digits."""
    d = digits(number)
    return f"***{d[-3:]}" if len(d) > 3 else "***"


def parse_call_hours(text: str) -> tuple[clock_time, clock_time]:
    """Parse "HH:MM-HH:MM" into (start, end); an end of 24:00 means until midnight."""
    start, end = text.split("-")
    first = clock_time.fromisoformat(start)
    last = clock_time.max if end == "24:00" else clock_time.fromisoformat(end)
    if first >= last:
        raise ValueError(f"PHONE_CALL_HOURS {text!r}: the start must be before the end")
    return first, last


@dataclass
class PhoneCall:
    session_id: str
    customer_id: str
    number: str  # masked
    started_at: datetime
    participant_id: str | None = None
    state: PhoneCallState = "dialing"
    answered_at: datetime | None = None
    ended_at: datetime | None = None
    end_reason: str | None = None
    # --- bridge state (not part of the API view) ---
    out_audio: bytearray = field(default_factory=bytearray, repr=False)
    last_agent_audio: float = field(default=0.0, repr=False)
    end_after_goodbye_since: float | None = field(default=None, repr=False)
    stop_reason: str | None = field(default=None, repr=False)
    hang_up_requested: bool = field(default=False, repr=False)

    def view(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "customer_id": self.customer_id,
            "number": self.number,
            "state": self.state,
            "started_at": self.started_at,
            "answered_at": self.answered_at,
            "ended_at": self.ended_at,
            "end_reason": self.end_reason,
        }


class PhoneCallService:
    def __init__(
        self,
        client: ThreeCXClient | None,
        manager: SessionManager,
        conversation: ConversationService,
        followups: FollowUpScheduler,
        *,
        allowed_numbers: str = "",
        allow_all_numbers: bool = False,
        dial_prefix: str = "",
        call_hours: str = "09:00-19:00",
        business_timezone: tzinfo = UTC,
        ring_timeout_seconds: float = 45,
        hangup_grace_seconds: float = 2.0,
        poll_seconds: float = PARTICIPANT_POLL_SECONDS,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._client = client
        self._manager = manager
        self._conversation = conversation
        self._followups = followups
        self._allowed = {d for n in allowed_numbers.split(",") if (d := digits(n))}
        self._allow_all = allow_all_numbers
        self._dial_prefix = dial_prefix
        self._hours = parse_call_hours(call_hours)
        self._zone = business_timezone
        self._ring_timeout = ring_timeout_seconds
        self._grace = hangup_grace_seconds
        self._poll = poll_seconds
        self._clock = clock
        self._calls: dict[str, PhoneCall] = {}
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._lock = asyncio.Lock()

    @property
    def configured(self) -> bool:
        return self._client is not None

    def get(self, session_id: str) -> PhoneCall | None:
        return self._calls.get(session_id)

    def list_calls(self) -> list[PhoneCall]:
        return sorted(self._calls.values(), key=lambda c: c.started_at, reverse=True)

    # --- Placing a call -----------------------------------------------------------

    async def start_call(self, expected_customer_id: str | None = None) -> PhoneCall:
        """Call the current customer in the queue. Raises PhoneCallError."""
        client = self._client
        if client is None:
            raise PhoneCallsNotConfiguredError(
                "Phone calls are not configured (set THREECX_BASE_URL, "
                "THREECX_CLIENT_ID and THREECX_CLIENT_SECRET)"
            )
        if not self._conversation.configured:
            raise PhoneCallsNotConfiguredError("The voice agent is not configured")
        async with self._lock:  # one dial at a time
            self._check_call_hours()
            customer = (await self._manager.queue_state()).current_customer
            if customer is None:
                raise PhoneCallError("There is no customer left in the queue to call")
            if expected_customer_id and customer.customer_id != expected_customer_id:
                raise PhoneCallError(
                    f"The current customer is {customer.customer_id}, "
                    f"not {expected_customer_id}"
                )
            destination = self._destination(customer.phone_number)

            record = await self._manager.start_session(
                customer.customer_id, channel="phone"
            )
            call = PhoneCall(
                session_id=record.session_id,
                customer_id=record.customer_id,
                number=mask_number(destination),
                started_at=self._clock(),
            )
            self._calls[call.session_id] = call
            try:
                call.participant_id = await client.make_call(destination)
            except ThreeCXError as exc:
                logger.warning("3CX could not dial %s: %s", call.number, exc)
                await self._end(call, "failed", f"3CX could not place the call: {exc}")
                raise PhoneDialError(str(exc)) from exc
        logger.info(
            "Phone call %s: dialling %s for customer %s",
            call.session_id,
            call.number,
            call.customer_id,
        )
        self._tasks[call.session_id] = asyncio.create_task(
            self._run(call), name=f"phone-call-{call.session_id}"
        )
        return call

    async def hang_up(self, session_id: str) -> PhoneCall:
        call = self._calls.get(session_id)
        if call is None:
            raise KeyError(session_id)
        if call.state != "ended":
            call.hang_up_requested = True
            call.stop_reason = call.stop_reason or "hung up by the operator"
        return call

    async def aclose(self) -> None:
        """Hang up every call (shutdown) and wait for the sessions to be saved."""
        for call in self._calls.values():
            if call.state != "ended":
                call.hang_up_requested = True
                call.stop_reason = call.stop_reason or "backend shutting down"
        tasks = [t for t in self._tasks.values() if not t.done()]
        if tasks:
            await asyncio.wait(tasks, timeout=10)
        for task in tasks:
            task.cancel()
        if self._client is not None:
            await self._client.aclose()

    def _check_call_hours(self) -> None:
        now = self._clock().astimezone(self._zone)
        first, last = self._hours
        if not first <= now.time().replace(tzinfo=None) <= last:
            raise PhoneCallNotAllowedError(
                f"Outside the calling hours ({first:%H:%M}-{last:%H:%M} "
                f"{getattr(self._zone, 'key', self._zone)}); the time there is {now:%H:%M}"
            )

    def _destination(self, phone_number: str) -> str:
        number = digits(phone_number)
        if not number:
            raise PhoneCallError("The customer has no phone number")
        if not self._allow_all and number not in self._allowed:
            raise PhoneCallNotAllowedError(
                f"{mask_number(number)} is not in THREECX_ALLOWED_NUMBERS "
                "(set THREECX_ALLOW_ALL_NUMBERS=true to call any customer)"
            )
        if phone_number.strip().startswith("+"):
            return "+" + number
        return self._dial_prefix + number

    # --- Running a call -----------------------------------------------------------

    async def _run(self, call: PhoneCall) -> None:
        status: Literal["completed", "failed"] = "failed"
        reason = "the call ended unexpectedly"
        try:
            answered = await self._wait_for_answer(call)
            if not answered:
                status, reason = "failed", call.stop_reason or "no answer"
                return
            call.state = "connected"
            call.answered_at = self._clock()
            logger.info("Phone call %s: answered", call.session_id)
            status = "completed"
            reason = await self._bridge(call)
        except Exception as exc:
            logger.exception("Phone call %s failed", call.session_id)
            reason = f"technical problem: {exc}"
            status = "completed" if call.answered_at else "failed"
        finally:
            await self._hang_up_line(call)
            await self._end(call, status, reason)

    async def _wait_for_answer(self, call: PhoneCall) -> bool:
        assert self._client is not None and call.participant_id is not None
        deadline = time.monotonic() + self._ring_timeout
        while time.monotonic() < deadline:
            if call.hang_up_requested:
                return False
            participant = await self._client.get_participant(call.participant_id)
            if participant is None:
                call.stop_reason = (
                    "no answer (the call was not picked up or was rejected)"
                )
                return False
            if str(participant.get("status", "")).lower() == CONNECTED:
                return True
            await asyncio.sleep(self._poll)
        call.stop_reason = f"no answer within {self._ring_timeout:.0f} seconds"
        return False

    async def _bridge(self, call: PhoneCall) -> str:
        """Connect the answered call to the agent; returns why it ended."""
        assert self._client is not None and call.participant_id is not None
        session_id = call.session_id
        to_phone = AgentToPhone()

        async def sink(event: Any) -> None:
            if isinstance(event, (bytes, bytearray)):
                call.out_audio += to_phone.convert(bytes(event))
                call.last_agent_audio = time.monotonic()
                return
            kind = event.get("type") if isinstance(event, dict) else None
            if kind == "speech_started":
                # Barge-in: the customer is talking; stop the agent's queued audio.
                call.out_audio.clear()
                to_phone.reset()
            elif kind == "transcript" and event.get("proposed_outcome"):
                proposal = OutcomeProposal.model_validate(event["proposed_outcome"])
                if ends_call(proposal) and call.end_after_goodbye_since is None:
                    call.end_after_goodbye_since = time.monotonic()
            elif kind in ("session_ended", "agent_closed"):
                call.stop_reason = call.stop_reason or (
                    "the agent ended the call"
                    if kind == "session_ended"
                    else f"the agent disconnected: {event.get('reason', '')}"
                )

        # Attach first: it opens the agent session, which the customer's audio
        # needs; the agent's opening waits in out_audio until playback starts.
        await self._conversation.attach_voice(session_id, sink)  # agent speaks first
        pumps = [
            asyncio.create_task(self._customer_to_agent(call), name="phone-audio-in"),
            asyncio.create_task(
                self._client.send_audio(call.participant_id, self._paced_audio(call)),
                name="phone-audio-out",
            ),
        ]
        try:
            return await self._watch(call, pumps)
        finally:
            for task in pumps:
                task.cancel()
            for task in pumps:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
            await self._conversation.detach_voice(session_id, sink)

    async def _watch(self, call: PhoneCall, pumps: list[asyncio.Task[Any]]) -> str:
        """Until the call should end; returns the reason."""
        assert self._client is not None and call.participant_id is not None
        next_poll = 0.0
        while True:
            if call.hang_up_requested or call.stop_reason:
                return call.stop_reason or "hung up"
            if self._goodbye_finished(call):
                return "the agent finished the call"
            for task in pumps:
                if task.done():
                    # 3CX closes the audio streams when the customer hangs up.
                    if await self._client.get_participant(call.participant_id) is None:
                        return "the customer hung up"
                    error = None if task.cancelled() else task.exception()
                    return f"the call audio stopped ({error or 'stream closed'})"
            now = time.monotonic()
            if now >= next_poll:
                next_poll = now + self._poll
                if await self._client.get_participant(call.participant_id) is None:
                    return "the customer hung up"
            await asyncio.sleep(0.2)

    def _goodbye_finished(self, call: PhoneCall) -> bool:
        """The agent ended the call and its goodbye has been played."""
        if call.end_after_goodbye_since is None or call.out_audio:
            return False
        quiet_since = max(call.end_after_goodbye_since, call.last_agent_audio)
        return time.monotonic() - quiet_since >= self._grace

    async def _customer_to_agent(self, call: PhoneCall) -> None:
        assert self._client is not None and call.participant_id is not None
        to_agent = PhoneToAgent()
        async for chunk in self._client.receive_audio(call.participant_id):
            pcm = to_agent.convert(chunk)
            if pcm:
                await self._conversation.append_audio(call.session_id, pcm)

    async def _paced_audio(self, call: PhoneCall) -> AsyncIterator[bytes]:
        """The agent's audio in 20 ms frames at real-time pace (silence between)."""
        next_at = time.monotonic()
        while call.state == "connected":
            if len(call.out_audio) >= PHONE_FRAME_BYTES:
                frame = bytes(call.out_audio[:PHONE_FRAME_BYTES])
                del call.out_audio[:PHONE_FRAME_BYTES]
            elif call.out_audio:
                frame = bytes(call.out_audio).ljust(PHONE_FRAME_BYTES, b"\x00")
                call.out_audio.clear()
            else:
                frame = silence()
            yield frame
            next_at += FRAME_SECONDS
            delay = next_at - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)
            elif delay < -0.2:
                next_at = time.monotonic()  # fell behind (e.g. a slow network): resync

    # --- Ending ---------------------------------------------------------------------

    async def _hang_up_line(self, call: PhoneCall) -> None:
        if self._client is None or call.participant_id is None:
            return
        try:
            await self._client.drop(call.participant_id)
        except ThreeCXError as exc:
            logger.warning("Phone call %s: could not hang up: %s", call.session_id, exc)

    async def _end(
        self, call: PhoneCall, status: Literal["completed", "failed"], reason: str
    ) -> None:
        """Save the session (like End Session in the dashboard) and close the agent."""
        if call.state == "ended":
            return
        call.state = "ended"
        call.ended_at = self._clock()
        call.end_reason = reason
        logger.info("Phone call %s ended (%s): %s", call.session_id, status, reason)
        request = FinalizeSessionRequest(
            session_status=status,
            summary=None if status == "completed" else f"Phone call: {reason}",
        )
        try:
            result = await self._manager.finalize_session(call.session_id, request)
        except Exception:
            logger.exception(
                "Phone call %s: the session could not be saved; it stays active "
                "and can be ended from the dashboard",
                call.session_id,
            )
            return
        if result.session.status != "active":
            await self._conversation.close(call.session_id)
        if not result.already_finalized:
            await self._followups.schedule(result.session)
