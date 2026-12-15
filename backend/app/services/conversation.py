"""Conversation with the Foundry voice agent for an active app session.

One live agent connection per app session: opened when the browser attaches
voice (or sends the first typed message), reused for every turn, and closed
when the session is finalized. If the connection drops, the next attach or
message reconnects and replays the conversation so far in the session context.

Voice (M3): one browser WebSocket ("sink") per session receives the agent's
audio, speech events and transcript snapshots; microphone audio is streamed in
with `append_audio`. Typed messages keep working during a voice session.

Cost limits (each optional, 0 = off):
  * a call that reaches its maximum length or number of customer turns is told
    to wrap up (CALL_LIMIT_NOTE: the agent says goodbye and ends the call); the
    model connection is closed `wrap_up_seconds` later if the call is still
    open, and is not reopened for that session;
  * a model connection with no browser on the voice call and no typed message
    for `idle_close_seconds` is closed; it reopens with the conversation so far
    on the next message or voice connection.
"""

import asyncio
import json
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Literal

from app.schemas.session import OutcomeProposal, ReviewFlag, TranscriptTurn
from app.services.agent_prompt import (
    CALL_LIMIT_NOTE,
    PROMPT_ATTACK_SPOKEN_NOTE,
    PROMPT_ATTACK_TYPED_NOTE,
    RECORD_OUTCOME_TOOL_NAME,
    WITHHELD_CUSTOMER_MESSAGE,
    build_session_context,
    guardrail_correction_note,
    guardrail_safe_reply,
    guardrail_withheld_note,
)
from app.services.content_safety import (
    ContentSafetyChecker,
    ContentSafetyError,
    SafetyResult,
)
from app.services.outcome_validation import validate_outcome_arguments
from app.services.response_checks import (
    check_agent_text,
    extract_amounts,
    extract_dates,
    extract_relative_dates,
    other_customer_flag,
    record_digits,
    redact_other_customers,
    redact_user_text,
)
from app.services.session_manager import (
    ConversationSnapshot,
    SessionManager,
    SessionNotActiveError,
)
from app.services.voice_agent import AgentConnector, AgentError, LiveAgentSession

logger = logging.getLogger(__name__)

# Matches the TranscriptTurn.text limit.
MAX_TURN_CHARS = 5000

# Agent replies with these screening flags are enforced, not only flagged: in
# typed chat the reply is replaced before it is stored or shown; in a voice call
# (already spoken) the agent is told to correct itself. The other kinds
# (unverified amount, invoice or date) stay review flags only, because those
# heuristics also match legitimate replies, such as a date the agent worked out
# from "Friday".
BLOCKING_FLAG_KINDS = (
    "sensitive_data_request",
    "pressure_or_policy",
    "harmful_content",
    "other_customer_data",
)
# Spoken corrections per session, so a check that misfires cannot loop the agent.
MAX_VOICE_CORRECTIONS = 2

# Receives agent audio (bytes) and JSON-able UI events (dicts) for one browser.
VoiceSink = Callable[[Any], Awaitable[None]]


# Outcomes after which the dashboard ends the voice call by itself (keep in
# sync with AUTO_OUTCOMES in frontend/components/Dashboard.tsx).
AUTO_END_OUTCOMES = {
    "payment_promised",
    "reported_paid",
    "needs_human_review",
    "stop_requested",
}


def ends_call(proposal: OutcomeProposal) -> bool:
    """True when this recorded outcome makes the dashboard end the call."""
    outcome = getattr(proposal.outcome, "value", proposal.outcome)
    if proposal.end_call:
        return True
    if outcome == "payment_promised":
        return proposal.promised_payment_date is not None
    return outcome in AUTO_END_OUTCOMES


# "Paid" closes the follow-up, so it is recorded only once the customer has
# confirmed it: a short or misheard reply ("Yeah, it is.") is not enough.
PAID_CONFIRMATION_ERROR = (
    "Not recorded yet: the customer must confirm the payment first. Ask one short "
    'question such as "Just to confirm, you have already paid this invoice?" and '
    "wait for the answer. Call record_outcome with reported_paid again only if they "
    "clearly say yes; otherwise record the outcome that fits what they said."
)
_PAID_CONFIRMATION_QUESTION = re.compile(
    r"^(?=.*\b(?:paid|payment|pay)\b)"
    r"(?=.*\b(?:confirm|correct|is that right|right|sure)\b).*\?\s*$",
    re.IGNORECASE | re.DOTALL,
)


def answers_paid_confirmation(
    turns: tuple[TranscriptTurn, ...] | list[TranscriptTurn],
) -> bool:
    """The customer's latest turn answers the agent's question confirming payment."""
    if not turns or turns[-1].speaker == "agent":
        return False
    for turn in reversed(turns):
        if turn.speaker == "agent":
            return bool(_PAID_CONFIRMATION_QUESTION.search(turn.text.strip()))
    return False


def _agent_then_customer(turns: tuple[TranscriptTurn, ...]) -> bool:
    """The agent spoke and the customer answered after it."""
    asked = False
    for turn in turns:
        if turn.speaker == "agent":
            asked = True
        elif asked:
            return True
    return False


class AgentNotConfiguredError(Exception):
    pass


class AgentBusyError(Exception):
    """The agent is still answering the previous message for this session."""


class ConversationStateError(Exception):
    """The request does not fit the conversation state (e.g. second opening)."""


@dataclass(frozen=True)
class ChatResult:
    agent_turn: TranscriptTurn
    transcript: tuple[TranscriptTurn, ...]
    proposal: OutcomeProposal | None
    flags: tuple[ReviewFlag, ...] = ()


class ConversationService:
    def __init__(
        self,
        manager: SessionManager,
        connector: AgentConnector | None,
        *,
        organization: str,
        today: Callable[[], date],
        timeout_seconds: float = 45.0,
        max_call_seconds: float = 0,
        max_customer_turns: int = 0,
        wrap_up_seconds: float = 30,
        idle_close_seconds: float = 0,
        content_safety: ContentSafetyChecker | None = None,
    ) -> None:
        self._manager = manager
        # Optional Azure AI Content Safety checks (Prompt Shields, harm categories).
        self._content_safety = content_safety
        self._safety_tasks: set[asyncio.Task[None]] = set()
        self._connector = connector
        self._organization = organization
        self._today = today
        self._timeout = timeout_seconds
        self._live: dict[str, LiveAgentSession] = {}
        self._busy: set[str] = set()
        self._sinks: dict[str, VoiceSink] = {}

        self._max_call_seconds = max_call_seconds
        self._max_customer_turns = max_customer_turns
        self._wrap_up_seconds = wrap_up_seconds
        self._idle_close_seconds = idle_close_seconds
        # session_id -> timer task
        self._call_timers: dict[str, asyncio.Task[None]] = {}
        self._wrap_up_timers: dict[str, asyncio.Task[None]] = {}
        self._idle_timers: dict[str, asyncio.Task[None]] = {}
        # Sessions told to wrap up (-> which limit), and those whose model
        # connection was then closed for good.
        self._limit_reached: dict[str, str] = {}
        self._limit_closed: set[str] = set()
        # Guardrail notes for the agent, sent with the next typed message.
        self._pending_notes: dict[str, list[str]] = {}
        self._voice_corrections: dict[str, int] = {}
        # Sessions whose reported_paid was refused until the customer confirms:
        # -> number of transcript turns at that moment.
        self._paid_unconfirmed: dict[str, int] = {}

    @property
    def configured(self) -> bool:
        return self._connector is not None

    @property
    def content_safety_enabled(self) -> bool:
        return self._content_safety is not None

    async def send(self, session_id: str, text: str | None) -> ChatResult:
        """Add the user's message (or request the opening line) and get the agent reply."""
        self._require_connector()
        snapshot = await self._manager.get_conversation(
            session_id
        )  # 404 / 409 if not active
        if text is None and snapshot.turns:
            raise ConversationStateError(
                "The conversation has already started; send a message"
            )

        # One in-flight request per session; the event loop makes check+add atomic.
        if session_id in self._busy:
            raise AgentBusyError(
                "The agent is still responding to the previous message"
            )
        self._busy.add(session_id)
        self._cancel_idle_close(session_id)
        try:
            live = await self._ensure_live(session_id, snapshot)
            if text is not None:
                # Card numbers/codes are removed before storing and before the agent sees them.
                text = await self._record_turn(
                    session_id, "user", text, None, typed=True
                )
            for note in self._pending_notes.pop(session_id, []):
                await live.add_note(note, respond=False)
            if text is not None and await self._typed_message_is_attack(
                session_id, text
            ):
                # Prompt Shields: the agent does not get the message, only a note.
                await live.add_note(PROMPT_ATTACK_TYPED_NOTE, respond=False)
                text = WITHHELD_CUSTOMER_MESSAGE
            try:
                reply = await live.request_reply(text)
            except AgentError:
                if not live.is_open:
                    await self._drop(session_id)
                raise
            if not reply:
                raise AgentError("The voice agent returned an empty reply")

            final = await self._manager.get_conversation(session_id)
            agent_turn = next(t for t in reversed(final.turns) if t.speaker == "agent")
            return ChatResult(agent_turn, final.turns, final.proposal, final.flags)
        finally:
            self._busy.discard(session_id)
            self._schedule_idle_close(session_id)

    # --- Voice (M3) --------------------------------------------------------------

    async def attach_voice(self, session_id: str, sink: VoiceSink) -> None:
        """Connect a browser to the session's live agent and start the opening if needed.

        A newer browser connection replaces an older one (e.g. after a reload).
        """
        self._require_connector()
        snapshot = await self._manager.get_conversation(
            session_id
        )  # 404 / 409 if not active
        self._cancel_idle_close(session_id)
        live = await self._ensure_live(session_id, snapshot)
        self._sinks[session_id] = sink
        # Silence/hold notes only make sense while someone is on the voice call.
        live.set_idle_prompts(
            snapshot.proposal is None or not ends_call(snapshot.proposal)
        )
        await sink({"type": "ready", **await self._transcript_payload(session_id)})
        if not snapshot.turns and session_id not in self._busy:
            await self._live[session_id].create_response()  # agent speaks first

    async def detach_voice(self, session_id: str, sink: VoiceSink) -> None:
        if self._sinks.get(session_id) is sink:
            del self._sinks[session_id]
            live = self._live.get(session_id)
            if live is not None:
                live.set_idle_prompts(False)
            self._schedule_idle_close(session_id)

    async def append_audio(self, session_id: str, pcm16: bytes) -> None:
        live = self._live.get(session_id)
        if live is None or not live.is_open:
            raise AgentError("The voice agent session is not connected")
        await live.append_audio(pcm16)

    async def interrupt(self, session_id: str) -> None:
        """The browser stopped the agent because the customer talked over it."""
        live = self._live.get(session_id)
        if live is not None and live.is_open:
            await live.interrupt()

    # --- Lifecycle ------------------------------------------------------------

    async def close(self, session_id: str) -> None:
        await self._emit(session_id, {"type": "session_ended"})
        self._cancel_timers(session_id)
        self._limit_reached.pop(session_id, None)
        self._limit_closed.discard(session_id)
        self._pending_notes.pop(session_id, None)
        self._voice_corrections.pop(session_id, None)
        self._paid_unconfirmed.pop(session_id, None)
        await self._drop(session_id)

    async def close_all(self) -> None:
        for task in list(self._safety_tasks):
            task.cancel()
        for session_id in {*self._call_timers, *self._wrap_up_timers, *self._idle_timers}:
            self._cancel_timers(session_id)
        for session_id in list(self._live):
            await self._drop(session_id)

    # --- Cost limits ------------------------------------------------------------

    def _cancel_timers(self, session_id: str) -> None:
        for timers in (self._call_timers, self._wrap_up_timers, self._idle_timers):
            task = timers.pop(session_id, None)
            if task is not None and not task.done() and task is not asyncio.current_task():
                task.cancel()

    def _cancel_idle_close(self, session_id: str) -> None:
        task = self._idle_timers.pop(session_id, None)
        if task is not None and not task.done():
            task.cancel()

    def _schedule_idle_close(self, session_id: str) -> None:
        """Close the model connection if nobody uses it for `idle_close_seconds`."""
        self._cancel_idle_close(session_id)
        if (
            self._idle_close_seconds <= 0
            or session_id in self._sinks
            or session_id not in self._live
        ):
            return
        self._idle_timers[session_id] = asyncio.create_task(
            self._close_if_idle(session_id), name="voice-agent-idle-close"
        )

    async def _close_if_idle(self, session_id: str) -> None:
        await asyncio.sleep(self._idle_close_seconds)
        self._idle_timers.pop(session_id, None)
        if session_id in self._sinks or session_id in self._busy:
            return
        if session_id in self._live:
            logger.info(
                "Closing the model connection for session %s: no voice call or "
                "message for %ss (it reopens on the next one)",
                session_id,
                self._idle_close_seconds,
            )
            await self._drop(session_id)

    def _start_call_timer(self, session_id: str, snapshot: ConversationSnapshot) -> None:
        if self._max_call_seconds <= 0 or session_id in self._call_timers:
            return
        elapsed = (self._manager.now() - snapshot.session.started_at).total_seconds()
        self._call_timers[session_id] = asyncio.create_task(
            self._call_limit_after(session_id, max(0.0, self._max_call_seconds - elapsed)),
            name="voice-agent-call-limit",
        )

    async def _call_limit_after(self, session_id: str, delay: float) -> None:
        await asyncio.sleep(delay)
        minutes = self._max_call_seconds / 60
        await self._wrap_up(session_id, f"maximum call length of {minutes:g} minutes")

    async def _check_turn_limit(self, session_id: str) -> None:
        if self._max_customer_turns <= 0 or session_id in self._limit_reached:
            return
        snapshot = await self._manager.get_conversation(session_id)
        if sum(t.speaker == "user" for t in snapshot.turns) >= self._max_customer_turns:
            await self._wrap_up(
                session_id, f"maximum of {self._max_customer_turns} customer turns"
            )

    async def _wrap_up(self, session_id: str, reason: str) -> None:
        """Tell the agent to say goodbye and end the call; close it if it doesn't."""
        if session_id in self._limit_reached:
            return
        self._limit_reached[session_id] = reason
        logger.warning("Session %s reached its %s; ending the call", session_id, reason)
        live = self._live.get(session_id)
        if live is not None and live.is_open:
            live.set_idle_prompts(False)
            try:
                # A typed message being answered sees the note in its reply.
                await live.add_note(CALL_LIMIT_NOTE, respond=session_id not in self._busy)
            except AgentError:
                logger.warning("Could not send the call limit note", exc_info=True)
        self._wrap_up_timers[session_id] = asyncio.create_task(
            self._close_after_wrap_up(session_id), name="voice-agent-wrap-up"
        )

    async def _close_after_wrap_up(self, session_id: str) -> None:
        await asyncio.sleep(self._wrap_up_seconds)
        self._wrap_up_timers.pop(session_id, None)
        self._limit_closed.add(session_id)
        if session_id in self._live:
            reason = self._limit_message(session_id)
            logger.warning("Closing the model connection for session %s: %s", session_id, reason)
            await self._emit(session_id, {"type": "agent_closed", "reason": reason})
            await self._drop(session_id)

    def _limit_message(self, session_id: str) -> str:
        reason = self._limit_reached.get(session_id, "call limit")
        return f"The call reached its {reason}. End the session to save it."

    # --- Internals ------------------------------------------------------------

    def _require_connector(self) -> None:
        if self._connector is None:
            raise AgentNotConfiguredError(
                "The Foundry voice agent is not configured (set AZURE_AI_PROJECT_ENDPOINT "
                "and AZURE_AI_AGENT_NAME, or AZURE_AI_MODEL)"
            )

    async def _emit(self, session_id: str, event: Any) -> None:
        sink = self._sinks.get(session_id)
        if sink is not None:
            await sink(event)

    async def _transcript_payload(self, session_id: str) -> dict[str, Any]:
        snapshot = await self._manager.get_conversation(session_id)
        return {
            "transcript": [t.model_dump(mode="json") for t in snapshot.turns],
            "proposed_outcome": snapshot.proposal.model_dump(mode="json")
            if snapshot.proposal
            else None,
            "review_flags": [f.model_dump(mode="json") for f in snapshot.flags],
        }

    async def _emit_transcript(self, session_id: str) -> None:
        if session_id not in self._sinks:
            return
        try:
            await self._emit(
                session_id,
                {"type": "transcript", **await self._transcript_payload(session_id)},
            )
        except SessionNotActiveError:
            pass

    async def _ensure_live(
        self, session_id: str, snapshot: ConversationSnapshot
    ) -> LiveAgentSession:
        live = self._live.get(session_id)
        if live is not None and live.is_open:
            return live
        if live is not None:
            await self._drop(session_id)
        if session_id in self._limit_closed:
            raise AgentError(self._limit_message(session_id))

        assert self._connector is not None
        live = LiveAgentSession(
            self._connector.connect,
            context=build_session_context(
                customer=snapshot.customer,
                today=self._today(),
                organization=self._organization,
                history=snapshot.turns,
                channel=snapshot.session.channel,
            ),
            on_turn=lambda speaker, text, at: self._record_turn(
                session_id, speaker, text, at
            ),
            on_tool_call=lambda name, args: self._handle_tool_call(
                session_id, name, args
            ),
            on_event=lambda event: self._emit(session_id, event),
            timeout_seconds=self._timeout,
        )
        await live.start()
        if session_id in self._limit_reached:
            # Reopened during the wrap-up: the agent must still say goodbye.
            await live.add_note(CALL_LIMIT_NOTE, respond=False)
        logger.info(
            "Voice agent session started for %s (conversation %s, %s)",
            session_id,
            live.conversation_id,
            live.session_info,
        )
        self._live[session_id] = live
        self._start_call_timer(session_id, snapshot)
        return live

    async def _drop(self, session_id: str) -> None:
        live = self._live.pop(session_id, None)
        if live is not None:
            await live.close()

    async def _record_turn(
        self,
        session_id: str,
        speaker: str,
        text: str,
        at: datetime | None,
        *,
        typed: bool = False,
    ) -> str:
        """Screen, store and broadcast a turn. Returns the stored (possibly redacted) text.

        `typed` customer messages get their Content Safety check from `send`;
        spoken turns (and agent turns on a voice call) are checked in the
        background so the realtime audio is never held up.
        """
        voice = session_id in self._sinks
        text = text[:MAX_TURN_CHARS]
        try:
            snapshot = await self._manager.get_conversation(session_id)
            keep = record_digits(snapshot.customer)
            if speaker == "user":
                text, flags = redact_user_text(text, keep_digits=keep)
            else:
                # The agent may echo a card number or code the customer said.
                text, _ = redact_user_text(text, keep_digits=keep)
                # Only this customer's details may be given; another customer's
                # name or invoice number is removed and the reply blocked.
                said = " ".join(t.text for t in snapshot.turns if t.speaker == "user")
                text, leaked = redact_other_customers(
                    text,
                    customer=snapshot.customer,
                    others=self._manager.known_customers(),
                    said_by_customer=said,
                )
                flags = await self._screen_agent_text(session_id, text)
                if leaked:
                    flags.insert(0, other_customer_flag(text))
                if not voice:
                    # Typed chat: checked before the customer sees the reply.
                    result = await self._safety_check("agent", text)
                    flags += self._safety_flags(result, "agent", text)
                text, flags = await self._enforce_agent_rules(session_id, text, flags)
            await self._manager.append_turn(session_id, speaker, text, at)  # type: ignore[arg-type]
            await self._manager.add_review_flags(session_id, flags)
        except SessionNotActiveError:
            logger.info("Ignoring %s turn for ended session %s", speaker, session_id)
            return text
        for flag in flags:
            # Log the kind only; the excerpt may contain customer data.
            logger.warning("Review flag on session %s: %s", session_id, flag.kind)
        await self._emit_transcript(session_id)
        if (
            self._content_safety is not None
            and not typed
            and (speaker == "user" or voice)
        ):
            self._spawn_safety_task(self._screen_spoken_turn(session_id, speaker, text))
        if speaker == "user":
            try:
                await self._check_turn_limit(session_id)
            except SessionNotActiveError:
                pass
        return text

    async def _request_voice_correction(
        self, session_id: str, kinds: list[str], *, during_response: bool
    ) -> bool:
        """Ask the agent to correct what it said (capped per session)."""
        live = self._live.get(session_id)
        count = self._voice_corrections.get(session_id, 0)
        if live is None or count >= MAX_VOICE_CORRECTIONS:
            return False
        self._voice_corrections[session_id] = count + 1
        note = guardrail_correction_note(kinds)
        if during_response:
            # Sent once this reply (and any tool call) is complete.
            live.queue_note(note)
        else:
            await live.add_note(note, respond=True)
        logger.warning(
            "Guardrail: agent asked to correct its reply on session %s (%s)",
            session_id,
            ", ".join(kinds),
        )
        return True

    async def _enforce_agent_rules(
        self, session_id: str, text: str, flags: list[ReviewFlag]
    ) -> tuple[str, list[ReviewFlag]]:
        """Withhold (typed chat) or correct (voice) a reply that broke a hard rule."""
        kinds = [k for k in BLOCKING_FLAG_KINDS if any(f.kind == k for f in flags)]
        if not kinds:
            return text, flags
        if session_id in self._sinks:
            # Voice: the customer has already heard it, so the agent corrects it.
            if not await self._request_voice_correction(
                session_id, kinds, during_response=True
            ):
                return text, flags
            suffix = "; the agent was asked to correct it"
        else:
            # Typed chat: the customer sees a safe reply instead, and the agent
            # is told with the next message what was withheld.
            shown = guardrail_safe_reply(kinds)
            self._pending_notes.setdefault(session_id, []).append(
                guardrail_withheld_note(kinds, shown)
            )
            logger.warning(
                "Guardrail: agent reply withheld on session %s (%s)",
                session_id,
                ", ".join(kinds),
            )
            text = shown
            suffix = "; the reply was withheld from the customer"
        flags = [
            f.model_copy(update={"detail": f.detail + suffix}) if f.kind in kinds else f
            for f in flags
        ]
        return text, flags

    # --- Azure AI Content Safety -------------------------------------------------

    async def _safety_check(
        self, speaker: Literal["user", "agent"], text: str
    ) -> SafetyResult | None:
        """Run the check; None when it is off or failed (the message goes through)."""
        if self._content_safety is None or not text.strip():
            return None
        try:
            if speaker == "user":
                return await self._content_safety.check_user(text)
            return await self._content_safety.check_agent(text)
        except ContentSafetyError as exc:
            logger.warning("Content Safety check skipped (%s turn): %s", speaker, exc)
            return None

    @staticmethod
    def _safety_flags(
        result: SafetyResult | None,
        speaker: Literal["user", "agent"],
        text: str,
        attack_detail: str = "",
    ) -> list[ReviewFlag]:
        if result is None:
            return []
        flags = []
        if result.attack_detected:
            flags.append(
                ReviewFlag(
                    kind="prompt_attack",
                    speaker=speaker,
                    detail="Content Safety: the message tried to change the agent's "
                    "instructions" + attack_detail,
                    excerpt=text[:300],
                )
            )
        for category, severity in result.harmful:
            flags.append(
                ReviewFlag(
                    kind="harmful_content",
                    speaker=speaker,
                    detail=f"Content Safety: {category} content (severity {severity})",
                    excerpt=text[:300],
                )
            )
        return flags

    async def _add_flags(self, session_id: str, flags: list[ReviewFlag]) -> None:
        if not flags:
            return
        try:
            await self._manager.add_review_flags(session_id, flags)
        except SessionNotActiveError:
            return
        for flag in flags:
            logger.warning("Review flag on session %s: %s", session_id, flag.kind)
        await self._emit_transcript(session_id)

    async def _typed_message_is_attack(self, session_id: str, text: str) -> bool:
        result = await self._safety_check("user", text)
        withheld = "; it was not given to the agent"
        await self._add_flags(
            session_id, self._safety_flags(result, "user", text, withheld)
        )
        return result is not None and result.attack_detected

    def _spawn_safety_task(self, coro: Awaitable[None]) -> None:
        task = asyncio.ensure_future(coro)
        self._safety_tasks.add(task)
        task.add_done_callback(self._safety_tasks.discard)

    async def _screen_spoken_turn(
        self, session_id: str, speaker: Literal["user", "agent"], text: str
    ) -> None:
        """Background check of a turn that was already heard (voice call)."""
        try:
            result = await self._safety_check(speaker, text)
            if result is None or not result.flagged:
                return
            live = self._live.get(session_id)
            attack_detail = ""
            if speaker == "user" and result.attack_detected and live is not None:
                await live.add_note(PROMPT_ATTACK_SPOKEN_NOTE, respond=False)
                attack_detail = "; the agent was told to ignore it"
            flags = self._safety_flags(result, speaker, text, attack_detail)
            if speaker == "agent" and await self._request_voice_correction(
                session_id, ["harmful_content"], during_response=False
            ):
                flags = [
                    f.model_copy(
                        update={
                            "detail": f.detail + "; the agent was asked to correct it"
                        }
                    )
                    for f in flags
                ]
            await self._add_flags(session_id, flags)
        except asyncio.CancelledError:
            raise
        except Exception:  # a background check must never break the call
            logger.exception(
                "Content Safety screening failed for session %s", session_id
            )

    async def _screen_agent_text(self, session_id: str, text: str) -> list[ReviewFlag]:
        snapshot = await self._manager.get_conversation(session_id)
        today = self._today()
        user_text = " ".join(t.text for t in snapshot.turns if t.speaker == "user")
        allowed_dates = set(extract_dates(user_text, today))
        allowed_dates |= extract_relative_dates(user_text, today)
        if snapshot.proposal and snapshot.proposal.promised_payment_date:
            allowed_dates.add(snapshot.proposal.promised_payment_date)
        return check_agent_text(
            text,
            customer=snapshot.customer,
            today=today,
            allowed_amounts=extract_amounts(user_text),
            allowed_dates=allowed_dates,
        )

    async def _payment_confirmed(self, session_id: str) -> bool:
        """Whether the customer has confirmed they paid (see PAID_CONFIRMATION_ERROR).

        Confirmed when the customer's latest turn answers the agent's confirming
        question, or when, since the agent was told to confirm, the agent spoke
        and the customer answered. The model judges whether that answer is a yes.
        """
        try:
            turns = (await self._manager.get_conversation(session_id)).turns
        except SessionNotActiveError:
            return True  # the next step reports the ended session
        since = self._paid_unconfirmed.get(session_id)
        if answers_paid_confirmation(turns) or (
            since is not None and _agent_then_customer(turns[since:])
        ):
            self._paid_unconfirmed.pop(session_id, None)
            return True
        self._paid_unconfirmed.setdefault(session_id, len(turns))
        logger.info("Asking the agent to confirm the payment before recording it")
        return False

    async def _handle_tool_call(
        self, session_id: str, name: str, arguments: str
    ) -> str:
        if name != RECORD_OUTCOME_TOOL_NAME:
            return json.dumps({"recorded": False, "error": f"Unknown tool {name}"})
        result = validate_outcome_arguments(
            arguments, today=self._today(), now=self._manager.now()
        )
        if not result.ok:
            return json.dumps({"recorded": False, "error": result.error})
        if result.proposal.outcome == "reported_paid":
            if not await self._payment_confirmed(session_id):
                return json.dumps({"recorded": False, "error": PAID_CONFIRMATION_ERROR})
        else:
            self._paid_unconfirmed.pop(session_id, None)
        try:
            await self._manager.set_proposed_outcome(session_id, result.proposal)
        except SessionNotActiveError:
            return json.dumps(
                {"recorded": False, "error": "The session has already ended"}
            )
        if ends_call(result.proposal):
            # The agent is wrapping up and the call ends by itself: no more
            # "are you there?" prompts after its goodbye.
            live = self._live.get(session_id)
            if live is not None:
                live.set_idle_prompts(False)
        await self._emit_transcript(session_id)
        return json.dumps({"recorded": True})
