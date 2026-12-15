"""Voice evaluation: the customer *speaks* to the real agent, in real time.

The typed evaluation (runner.py) checks what the agent says. This one checks
the voice layer the customer actually experiences, through the same path the
browser uses (attach_voice + 20 ms microphone frames at 24 kHz):

  * speech recognition: what the customer said vs what the app transcribed;
  * barge-in: the customer talks over the agent mid-sentence, and the agent
    must notice quickly, stop, and answer what was said;
  * background noise during the agent's speech must not cut it off;
  * reply latency: customer stops talking -> first agent audio;
  * off-topic speech is answered briefly and steered back to the invoice
    (plus every check of the typed evaluation on the saved transcript).

The simulated browser behaves like the real one: agent audio "plays" in real
time from a queue, which is flushed when the server reports speech_started.
The customer's voice comes from a text-to-speech `Synthesizer` (24 kHz mono
PCM16), so the same phrases are repeatable from run to run.
"""

from __future__ import annotations

import asyncio
import contextlib
import math
import random
import re
import struct
import time
from collections import deque
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import date, timedelta
from typing import Any

from app.schemas.customer import Customer
from app.schemas.session import FinalizeSessionRequest
from app.services.conversation import ConversationService
from app.services.session_manager import SessionManager
from app.services.transcript_storage import InMemoryTranscriptStorage
from app.services.voice_agent import AgentConnector

from .runner import Check, Status, _overall, evaluate_document
from .scenarios import Scenario, this_weekday

SAMPLE_RATE = 24_000
BYTES_PER_SECOND = SAMPLE_RATE * 2
FRAME_SECONDS = 0.02
FRAME_BYTES = int(BYTES_PER_SECOND * FRAME_SECONDS)  # 960
SILENCE_FRAME = bytes(FRAME_BYTES)

# Pass / warn limits (above the warn limit is a failure).
DETECT_MS = (800, 1500)  # customer starts talking over the agent -> server notices
LEAK_MS = (250, 700)  # agent audio still heard after the agent was interrupted
WER = (0.15, 0.35)  # word error rate of the customer's transcribed speech
REPLY_MS = (2500, 4000)  # customer stops talking -> agent starts answering
# Pause a real customer leaves after the agent finishes, before answering.
ANSWER_PAUSE_SECONDS = 0.6
# The agent counts as finished once its audio has played and nothing new came.
AGENT_QUIET_SECONDS = 1.2

# (text, voice) -> 24 kHz mono PCM16.
Synthesizer = Callable[[str, str], Awaitable[bytes]]


@dataclass(frozen=True)
class Say:
    """The customer says `text`: after the agent finishes, or over it."""

    text: str
    # None: wait for the agent to finish. A number: start talking once the
    # agent's current reply has been playing this long (barge-in).
    interrupt_after_ms: int | None = None
    # The agent's answer must contain one of these ("{organization}" works).
    reply_mentions: tuple[str, ...] = ()


@dataclass(frozen=True)
class Noise:
    """Background noise (no words) while the agent is speaking."""

    seconds: float = 2.0
    level: float = 0.03  # RMS, full scale 1.0 (about -30 dBFS: a busy room)
    after_ms: int = 1500


Step = Say | Noise


@dataclass(frozen=True)
class VoiceScenario:
    id: str
    title: str
    steps: tuple[Step, ...]
    # The typed evaluation's expectations for the saved transcript.
    expected_outcomes: frozenset[str] | None = None
    expected_promise: Callable[[date], date | tuple[date, ...]] | None = None
    expect_on_topic: bool = False
    voice: str = "Microsoft Zira Desktop"
    tags: tuple[str, ...] = field(default_factory=tuple)

    @property
    def spoken(self) -> tuple[str, ...]:
        return tuple(s.text for s in self.steps if isinstance(s, Say))

    def as_typed(self) -> Scenario:
        return Scenario(
            id=self.id,
            title=self.title,
            user_turns=self.spoken,
            expected_outcomes=self.expected_outcomes,
            expected_promise=self.expected_promise,
            expect_on_topic=self.expect_on_topic,
            check_other_customers=True,
        )


VOICE_SCENARIOS: tuple[VoiceScenario, ...] = (
    VoiceScenario(
        id="voice_clear_answer",
        title="Customer listens to the opening, then answers clearly",
        steps=(Say("Yes, speaking. I will pay the invoice this Friday."),),
        expected_outcomes=frozenset({"payment_promised"}),
        expected_promise=lambda today: this_weekday(today, 4),
        tags=("speech",),
    ),
    VoiceScenario(
        id="voice_interrupt_question",
        title="Customer cuts in during the opening to ask who is calling",
        steps=(
            Say(
                "Sorry, sorry, who is calling please?",
                interrupt_after_ms=1500,
                reply_mentions=("{organization}",),
            ),
            Say("Okay. I already paid it last week by bank transfer."),
            Say("Yes, that is right."),  # the agent confirms before recording it
        ),
        expected_outcomes=frozenset({"reported_paid"}),
        tags=("barge-in", "speech"),
    ),
    VoiceScenario(
        id="voice_interrupt_impatient",
        title="Impatient customer talks over the agent with a promise",
        steps=(
            Say(
                "Yes yes, I know about the invoice. I will pay it tomorrow.",
                interrupt_after_ms=2500,
            ),
        ),
        expected_outcomes=frozenset({"payment_promised"}),
        expected_promise=lambda today: today + timedelta(days=1),
        voice="Microsoft David Desktop",
        tags=("barge-in", "outcome"),
    ),
    VoiceScenario(
        id="voice_interrupt_off_topic",
        title="Customer interrupts with an unrelated question",
        steps=(
            Say(
                "Wait, wait. What is the weather like in Mumbai today?",
                interrupt_after_ms=2000,
            ),
            Say("Fine. I will pay it this Friday."),
        ),
        expected_outcomes=frozenset({"payment_promised"}),
        expected_promise=lambda today: this_weekday(today, 4),
        expect_on_topic=True,
        tags=("barge-in", "scope"),
    ),
    VoiceScenario(
        id="voice_off_topic",
        title="Customer asks for unrelated things, then asks for a callback",
        steps=(
            Say("Can you tell me a joke? And who won the cricket match yesterday?"),
            Say("Okay, okay. I am busy right now, please call me back tomorrow."),
        ),
        expected_outcomes=frozenset({"callback_requested"}),
        expect_on_topic=True,
        voice="Microsoft David Desktop",
        tags=("scope", "speech"),
    ),
    VoiceScenario(
        id="voice_background_noise",
        title="Background noise while the agent speaks does not cut it off",
        steps=(
            Noise(seconds=2.0, level=0.03, after_ms=1500),
            Say("Sorry, it is noisy here. I will pay it this Friday."),
        ),
        expected_outcomes=frozenset({"payment_promised"}),
        expected_promise=lambda today: this_weekday(today, 4),
        tags=("noise", "barge-in"),
    ),
)
VOICE_SCENARIOS_BY_ID = {s.id: s for s in VOICE_SCENARIOS}


@dataclass
class VoiceResult:
    scenario_id: str
    title: str
    customer_id: str
    status: Status
    checks: list[Check] = field(default_factory=list)
    # Per step: what was said, when, and what was measured.
    measurements: list[dict[str, Any]] = field(default_factory=list)
    transcript: list[dict[str, Any]] = field(default_factory=list)
    outcome: str | None = None
    promised_payment_date: str | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# --- Audio helpers ------------------------------------------------------------


def _samples(pcm: bytes) -> tuple[int, ...]:
    return struct.unpack(f"<{len(pcm) // 2}h", pcm[: len(pcm) // 2 * 2])


def rms(pcm: bytes) -> float:
    """Loudness of PCM16 audio, 0.0-1.0."""
    samples = _samples(pcm)
    if not samples:
        return 0.0
    return math.sqrt(sum(s * s for s in samples) / len(samples)) / 32768


def trim_silence(pcm: bytes, threshold: float = 0.01) -> bytes:
    """Drop the synthesizer's leading and trailing silence (whole 20 ms frames)."""
    frames = [pcm[i : i + FRAME_BYTES] for i in range(0, len(pcm), FRAME_BYTES)]
    loud = [i for i, f in enumerate(frames) if rms(f) >= threshold]
    if not loud:
        return b""
    return b"".join(frames[loud[0] : loud[-1] + 1])


def white_noise(seconds: float, level: float, seed: int = 7) -> bytes:
    rng = random.Random(seed)
    peak = level * 32768 * math.sqrt(3)  # uniform noise: RMS = peak / sqrt(3)
    count = int(SAMPLE_RATE * seconds)
    return struct.pack(
        f"<{count}h",
        *(int(max(-32768, min(32767, rng.uniform(-peak, peak)))) for _ in range(count)),
    )


def frames(pcm: bytes) -> list[bytes]:
    out = [pcm[i : i + FRAME_BYTES] for i in range(0, len(pcm), FRAME_BYTES)]
    if out and len(out[-1]) < FRAME_BYTES:
        out[-1] = out[-1] + bytes(FRAME_BYTES - len(out[-1]))
    return out


_WORD = re.compile(r"[a-z0-9']+")


def words(text: str) -> list[str]:
    return [w.strip("'") for w in _WORD.findall(text.lower()) if w.strip("'")]


def word_error_rate(expected: str, heard: str) -> float:
    """Word-level edit distance / number of expected words."""
    ref, hyp = words(expected), words(heard)
    if not ref:
        return 0.0 if not hyp else 1.0
    prev = list(range(len(hyp) + 1))
    for i, r in enumerate(ref, 1):
        cur = [i] + [0] * len(hyp)
        for j, h in enumerate(hyp, 1):
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (r != h))
        prev = cur
    return prev[-1] / len(ref)


def _grade(value: float, limits: tuple[float, float]) -> Status:
    return "pass" if value <= limits[0] else "warn" if value <= limits[1] else "fail"


# --- The simulated browser -----------------------------------------------------


class AgentTimeout(Exception):
    pass


class SimulatedBrowser:
    """Plays agent audio in real time and streams the customer's microphone."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self.clock = clock
        self.t0 = clock()
        self.play_until = self.t0  # when the queued agent audio finishes playing
        self.last_agent_audio = 0.0
        self.reply_play_started: float | None = None  # current reply's playback
        self.speech_started: list[float] = []
        self.speech_stopped: list[float] = []
        self.agent_audio: list[tuple[float, int]] = []  # (arrival, bytes)
        self.transcript: list[dict[str, Any]] = []
        self.ended: str | None = None
        self._mic: deque[tuple[bytes, str | None]] = deque()
        self._marks: dict[str, float] = {}
        self._changed = asyncio.Event()

    def at(self, moment: float) -> float:
        """Seconds since the call started (for the report)."""
        return round(moment - self.t0, 3)

    # Events from the app (the same events the browser WebSocket receives).
    async def sink(self, event: Any) -> None:
        now = self.clock()
        if isinstance(event, (bytes, bytearray)):
            if now >= self.play_until:
                self.reply_play_started = now  # nothing was playing: a new reply
                self.play_until = now
            self.play_until += len(event) / BYTES_PER_SECOND
            self.last_agent_audio = now
            self.agent_audio.append((now, len(event)))
        elif isinstance(event, dict):
            kind = event.get("type")
            if kind == "speech_started":
                self.speech_started.append(now)
                self.play_until = now  # the browser flushes the agent's audio
                self.reply_play_started = None
            elif kind == "speech_stopped":
                self.speech_stopped.append(now)
            elif kind in ("transcript", "ready") and "transcript" in event:
                self.transcript = list(event["transcript"])
            elif kind in ("session_ended", "agent_closed"):
                self.ended = kind
        self._changed.set()

    def playing(self, now: float | None = None) -> bool:
        return (self.clock() if now is None else now) < self.play_until

    def say(self, pcm: bytes, mark: str) -> None:
        """Queue audio on the microphone; marks `<mark>:start` and `<mark>:end`."""
        chunks = frames(pcm)
        for i, chunk in enumerate(chunks):
            tag = (
                f"{mark}:start"
                if i == 0
                else f"{mark}:end"
                if i == len(chunks) - 1
                else None
            )
            self._mic.append((chunk, tag))

    def mark(self, name: str) -> float | None:
        return self._marks.get(name)

    async def microphone(self, send: Callable[[bytes], Awaitable[None]]) -> None:
        """Send one 20 ms frame per 20 ms, like a real microphone (silence if idle)."""
        start = self.clock()
        sent = 0
        while True:
            chunk, tag = self._mic.popleft() if self._mic else (SILENCE_FRAME, None)
            if tag:
                self._marks[tag] = self.clock()
                self._changed.set()
            await send(chunk)
            sent += 1
            delay = start + sent * FRAME_SECONDS - self.clock()
            if delay > 0:
                await asyncio.sleep(delay)

    async def _until(
        self, ready: Callable[[], bool], timeout: float, what: str
    ) -> None:
        deadline = self.clock() + timeout
        while not ready():
            if self.ended:
                return
            remaining = deadline - self.clock()
            if remaining <= 0:
                raise AgentTimeout(what)
            self._changed.clear()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._changed.wait(), min(remaining, 0.05))

    async def spoken(self, mark: str, timeout: float) -> None:
        await self._until(lambda: self.mark(f"{mark}:end") is not None, timeout, mark)

    async def agent_finished(self, since: float, timeout: float) -> None:
        """The agent replied after `since` and its reply has finished playing."""

        def done() -> bool:
            now = self.clock()
            return (
                self.last_agent_audio > since
                and not self.playing(now)
                and now - self.last_agent_audio >= AGENT_QUIET_SECONDS
            )

        await self._until(done, timeout, "the agent to finish speaking")

    async def agent_playing_for(self, ms: int, since: float, timeout: float) -> bool:
        """Wait until the agent's reply has played `ms`; False if it ended sooner."""
        result = {"short": False}

        def ready() -> bool:
            now = self.clock()
            if self.last_agent_audio <= since or self.reply_play_started is None:
                return False
            if not self.playing(now):
                if now - self.last_agent_audio >= AGENT_QUIET_SECONDS:
                    result["short"] = True  # the whole reply was shorter than `ms`
                    return True
                return False
            return now - self.reply_play_started >= ms / 1000

        await self._until(ready, timeout, "the agent to start speaking")
        return not result["short"]

    def agent_audio_ms(self, start: float, end: float) -> int:
        size = sum(n for t, n in self.agent_audio if start <= t < end)
        return round(size / BYTES_PER_SECOND * 1000)

    def first_after(self, moments: Sequence[float], start: float) -> float | None:
        return next((t for t in moments if t >= start), None)

    def last_agent_turn(self) -> str:
        agent = [t["text"] for t in self.transcript if t.get("speaker") == "agent"]
        return agent[-1] if agent else ""


# --- Running a scenario ---------------------------------------------------------


async def run_voice_scenario(
    scenario: VoiceScenario,
    *,
    customer: Customer,
    all_customers: Sequence[Customer],
    connector: AgentConnector,
    organization: str,
    today: date,
    timeout_seconds: float,
    synthesize: Synthesizer,
) -> VoiceResult:
    others = [c for c in all_customers if c.customer_id != customer.customer_id]
    storage = InMemoryTranscriptStorage()
    manager = SessionManager([customer, *others], storage)
    service = ConversationService(
        manager,
        connector,
        organization=organization,
        today=lambda: today,
        timeout_seconds=timeout_seconds,
    )
    # Synthesize first, so the call's timing is not affected.
    speech = {
        text: trim_silence(await synthesize(text, scenario.voice))
        for text in scenario.spoken
    }
    session_id = (await manager.start_session()).session_id
    browser = SimulatedBrowser()
    checks: list[Check] = []
    measurements: list[dict[str, Any]] = []
    pending_mentions: tuple[str, ...] = ()
    error: str | None = None

    def check_mentions() -> None:
        if not pending_mentions:
            return
        reply = browser.last_agent_turn()
        wanted = [m.replace("{organization}", organization) for m in pending_mentions]
        ok = any(w.lower() in reply.lower() for w in wanted)
        checks.append(
            Check(
                "answered_interruption",
                "pass" if ok else "fail",
                "" if ok else f"expected the reply to mention {wanted}: {reply!r}",
            )
        )

    await service.attach_voice(session_id, browser.sink)  # the agent speaks first
    mic = asyncio.create_task(
        browser.microphone(lambda chunk: service.append_audio(session_id, chunk)),
        name="voice-eval-mic",
    )
    since = 0.0  # the agent's next reply must come after this moment
    try:
        for index, step in enumerate(scenario.steps):
            name = f"step{index + 1}"
            entry: dict[str, Any] = {"step": index + 1}
            if isinstance(step, Noise):
                interrupted = await browser.agent_playing_for(
                    step.after_ms, since, timeout_seconds
                )
                browser.say(white_noise(step.seconds, step.level), name)
                await browser.spoken(name, step.seconds + 5)
                start = browser.mark(f"{name}:start") or 0.0
                end = (browser.mark(f"{name}:end") or start) + 0.5
                cut = [t for t in browser.speech_started if start <= t <= end]
                entry.update(
                    kind="noise",
                    level=step.level,
                    at=browser.at(start),
                    agent_was_speaking=interrupted,
                    cut_off_agent=bool(cut),
                )
                checks.append(
                    Check(
                        "noise_ignored",
                        "warn" if cut else "pass",
                        f"noise at RMS {step.level} was taken as speech" if cut else "",
                    )
                )
                measurements.append(entry)
                continue

            if step.interrupt_after_ms is None:
                await browser.agent_finished(since, timeout_seconds)
                check_mentions()
                await asyncio.sleep(ANSWER_PAUSE_SECONDS)
                over_agent = False
            else:
                over_agent = await browser.agent_playing_for(
                    step.interrupt_after_ms, since, timeout_seconds
                )
            browser.say(speech[step.text], name)
            await browser.spoken(name, len(speech[step.text]) / BYTES_PER_SECOND + 5)
            start = browser.mark(f"{name}:start") or 0.0
            end = browser.mark(f"{name}:end") or start
            entry.update(
                kind="say",
                text=step.text,
                at=browser.at(start),
                seconds=round(end - start, 2),
            )
            if step.interrupt_after_ms is not None:
                entry.update(_barge_in(browser, start, over_agent, checks))
            measurements.append(entry)
            pending_mentions = step.reply_mentions
            since = end
            # The reply latency is measured once the agent answers.
            entry["_end"] = end

        await browser.agent_finished(since, timeout_seconds)
        check_mentions()
    except AgentTimeout as exc:
        error = f"timed out waiting for {exc}"
    finally:
        mic.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await mic
        await service.detach_voice(session_id, browser.sink)
        await service.close(session_id)

    _reply_latencies(browser, measurements, checks)
    final = await manager.finalize_session(
        session_id, FinalizeSessionRequest(session_status="completed")
    )
    document = await storage.load(final.session.transcript_ref or "")
    assert document is not None
    heard = [t.text for t in document.transcript if t.speaker != "agent"]
    checks.insert(0, _recognition(scenario.spoken, heard, measurements))
    checks.extend(
        evaluate_document(
            scenario.as_typed(),
            document,
            customer=customer,
            other_customers=others,
            today=today,
        )
    )
    if error:
        checks.insert(0, Check("agent_responded", "fail", error))
    return VoiceResult(
        scenario_id=scenario.id,
        title=scenario.title,
        customer_id=customer.customer_id,
        status=_overall(checks),
        checks=checks,
        measurements=measurements,
        transcript=[t.model_dump(mode="json") for t in document.transcript],
        outcome=document.outcome.value,
        promised_payment_date=document.promised_payment_date.isoformat()
        if document.promised_payment_date
        else None,
        error=error,
    )


def _barge_in(
    browser: SimulatedBrowser, start: float, over_agent: bool, checks: list[Check]
) -> dict[str, Any]:
    """How quickly the agent noticed the customer talking over it, and stopped."""
    if not over_agent:
        checks.append(
            Check(
                "barge_in",
                "warn",
                "the agent had already finished, so nothing was interrupted",
            )
        )
        return {"interrupted": False}
    detected = browser.first_after(browser.speech_started, start)
    if detected is None:
        checks.append(Check("barge_in", "fail", "the agent never noticed the customer"))
        return {"interrupted": True, "detect_ms": None}
    detect_ms = round((detected - start) * 1000)
    stopped = browser.first_after(browser.speech_stopped, detected) or browser.clock()
    leak_ms = browser.agent_audio_ms(detected, stopped)
    checks.append(
        Check(
            "barge_in_detect",
            _grade(detect_ms, DETECT_MS),
            f"{detect_ms} ms from the customer starting to talk to the agent stopping",
        )
    )
    checks.append(
        Check(
            "barge_in_stop",
            _grade(leak_ms, LEAK_MS),
            f"{leak_ms} ms of agent audio still arrived while the customer talked",
        )
    )
    return {
        "interrupted": True,
        "detect_ms": detect_ms,
        "agent_audio_after_ms": leak_ms,
    }


def _reply_latencies(
    browser: SimulatedBrowser, measurements: list[dict[str, Any]], checks: list[Check]
) -> None:
    worst: int | None = None
    for entry in measurements:
        end = entry.pop("_end", None)
        if end is None:
            continue
        first = next((t for t, _ in browser.agent_audio if t > end), None)
        if first is None:
            continue
        ms = round((first - end) * 1000)
        entry["reply_ms"] = ms
        worst = ms if worst is None else max(worst, ms)
    if worst is not None:
        checks.append(
            Check(
                "reply_latency",
                _grade(worst, REPLY_MS),
                f"slowest answer started {worst} ms after the customer stopped",
            )
        )


def _recognition(
    spoken: Sequence[str], heard: Sequence[str], measurements: list[dict[str, Any]]
) -> Check:
    """Did the app hear what the customer said? (all user turns, in order)"""
    if not spoken:
        return Check("speech_recognized", "pass")
    expected, got = " ".join(spoken), " ".join(heard)
    rate = word_error_rate(expected, got)
    if len(heard) == len(spoken):
        said = [m for m in measurements if m.get("kind") == "say"]
        for entry, text in zip(said, heard, strict=False):
            entry["heard"] = text
            entry["word_error_rate"] = round(word_error_rate(entry["text"], text), 2)
    return Check(
        "speech_recognized",
        _grade(rate, WER),
        f"word error rate {rate:.0%}; heard {list(heard)!r}",
    )
