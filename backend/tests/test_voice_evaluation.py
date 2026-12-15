"""The voice evaluation harness, against a fake agent that hears loud audio."""

import asyncio
import math
import struct
from types import SimpleNamespace
from typing import Any

from app.evaluation.voice import (
    BYTES_PER_SECOND,
    SAMPLE_RATE,
    Noise,
    Say,
    VoiceScenario,
    rms,
    run_voice_scenario,
    trim_silence,
    white_noise,
    word_error_rate,
)
from app.schemas.customer import Customer

from .conftest import (
    SAMPLE_RECORDS,
    TODAY,
    FakeConnector,
    agent_audio,
    agent_calls_tool,
    agent_says,
)


def tone(seconds: float, level: float = 0.3) -> bytes:
    count = int(SAMPLE_RATE * seconds)
    return struct.pack(
        f"<{count}h",
        *(
            int(level * 32767 * math.sin(2 * math.pi * 300 * i / SAMPLE_RATE))
            for i in range(count)
        ),
    )


def speech_audio(seconds: float) -> list[dict[str, Any]]:
    """Agent audio, delivered faster than real time like the real service."""
    chunk = bytes(4800)  # 100 ms
    return [agent_audio(chunk) for _ in range(int(seconds * 10))]


class ListeningAgent(FakeConnector):
    """Fake Voice Live with server VAD: loud frames are speech, 200 ms quiet ends it."""

    def __init__(self, heard: list[str], replies: list[list[Any]]) -> None:
        super().__init__()
        self.heard = list(heard)
        self.replies = list(replies)

    def connect(self):
        conn = super().connect()
        state = {"speaking": False, "quiet": 0, "item": 0}

        async def append(*, audio: bytes) -> None:
            loud = rms(audio) > 0.05
            if loud:
                state["quiet"] = 0
                if not state["speaking"]:
                    state["speaking"] = True
                    state["item"] += 1
                    await conn.emit(
                        {
                            "type": "input_audio_buffer.speech_started",
                            "item_id": f"u{state['item']}",
                        }
                    )
                return
            if not state["speaking"]:
                return
            state["quiet"] += 1
            if state["quiet"] < 10:
                return
            state["speaking"] = False
            item = f"u{state['item']}"
            await conn.emit(
                {"type": "input_audio_buffer.speech_stopped", "item_id": item},
                {"type": "input_audio_buffer.committed", "item_id": item},
                {
                    "type": "conversation.item.input_audio_transcription.completed",
                    "item_id": item,
                    "transcript": self.heard.pop(0),
                },
                *(self.replies.pop(0) if self.replies else []),
            )

        conn.input_audio_buffer = SimpleNamespace(append=append)
        return conn


def test_word_error_rate() -> None:
    assert word_error_rate("I will pay on Friday.", "i will pay on friday") == 0
    assert word_error_rate("I will pay on Friday", "I will play on Friday") == 0.2
    assert word_error_rate("Who is calling?", "") == 1.0


def test_trim_silence_and_noise_level() -> None:
    pcm = bytes(9600) + tone(0.5) + bytes(9600)
    trimmed = trim_silence(pcm)
    assert abs(len(trimmed) / BYTES_PER_SECOND - 0.5) < 0.03
    assert abs(rms(white_noise(1.0, 0.03)) - 0.03) < 0.003


def test_interrupting_the_agent_is_measured_end_to_end() -> None:
    agent = ListeningAgent(
        heard=["Yes yes I know about the invoice I will pay it tomorrow"],
        replies=[
            agent_calls_tool(
                {"outcome": "payment_promised", "promised_payment_date": "2026-11-18"}
            )
        ],
    )
    agent.script = [
        [*speech_audio(3.0), *agent_says("Hello, this is about invoice INV-1001.")],
        [*speech_audio(0.5), *agent_says("Thank you, noted for tomorrow.")],
    ]
    scenario = VoiceScenario(
        id="t",
        title="t",
        steps=(
            Say(
                "Yes yes, I know about the invoice. I will pay it tomorrow.",
                interrupt_after_ms=500,
            ),
        ),
        expected_outcomes=frozenset({"payment_promised"}),
    )
    customers = [Customer.model_validate(r) for r in SAMPLE_RECORDS]

    async def synthesize(text: str, voice: str) -> bytes:
        return bytes(4800) + tone(0.6) + bytes(4800)

    result = asyncio.run(
        run_voice_scenario(
            scenario,
            customer=customers[0],
            all_customers=customers,
            connector=agent,
            organization="Acme",
            today=TODAY,
            timeout_seconds=10,
            synthesize=synthesize,
        )
    )

    checks = {c.name: c for c in result.checks}
    assert result.error is None
    assert checks["speech_recognized"].status == "pass"
    assert checks["barge_in_detect"].status == "pass"
    assert checks["barge_in_stop"].status == "pass"
    assert checks["reply_latency"].status == "pass"
    assert result.outcome == "payment_promised"
    step = result.measurements[0]
    assert step["interrupted"] is True
    assert step["detect_ms"] < 200  # the browser flushed on speech_started
    assert 0.4 < step["at"] < 1.5  # spoke while the 3 s opening was playing
    assert [t["speaker"] for t in result.transcript][:2] == ["agent", "user"]


def test_noise_that_is_taken_as_speech_is_reported() -> None:
    agent = ListeningAgent(heard=["noise", "I will pay on Friday"], replies=[])
    agent.script = [[*speech_audio(2.0), *agent_says("Hello there.")]]
    scenario = VoiceScenario(
        id="n",
        title="n",
        steps=(Noise(seconds=0.4, level=0.1, after_ms=300),),
    )
    customers = [Customer.model_validate(r) for r in SAMPLE_RECORDS]

    async def synthesize(text: str, voice: str) -> bytes:
        return tone(0.3)

    result = asyncio.run(
        run_voice_scenario(
            scenario,
            customer=customers[0],
            all_customers=customers,
            connector=agent,
            organization="Acme",
            today=TODAY,
            timeout_seconds=6,
            synthesize=synthesize,
        )
    )
    checks = {c.name: c for c in result.checks}
    assert checks["noise_ignored"].status == "warn"
    assert result.measurements[0]["cut_off_agent"] is True
