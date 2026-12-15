"""The Voice Live model connection (AZURE_AI_MODEL) against a fake WebSocket (no network)."""

import asyncio
import base64
import json
from types import SimpleNamespace

import aiohttp
import pytest

from app.config import Settings, resolve_model_voice
from app.services.agent_prompt import RECORD_OUTCOME_TOOL_NAME, build_model_session
from app.services.voice_agent import (
    AgentError,
    FoundryAgentConnector,
    LiveAgentSession,
    VoiceLiveConnection,
    VoiceLiveModelConnector,
    _handshake_error,
    build_connector,
    voice_live_url,
)

ENDPOINT = "https://res.services.ai.azure.com/api/projects/proj"
SESSION = build_model_session(
    organization="Acme",
    voice="alloy",
    voice_type="openai",
    transcription_model="azure-speech",
)


def text(event: dict) -> SimpleNamespace:
    return SimpleNamespace(type=aiohttp.WSMsgType.TEXT, data=json.dumps(event))


CLOSED = SimpleNamespace(type=aiohttp.WSMsgType.CLOSED, data=None)


class FakeWS:
    """Scripted Voice Live socket: `replies` maps a client event type to the
    server events sent back when the client sends it (in order, once each)."""

    def __init__(self, initial: list[dict], replies: dict[str, list[list[dict]]] | None = None):
        self.sent: list[dict] = []
        self._queue: asyncio.Queue = asyncio.Queue()
        self._replies = {k: list(v) for k, v in (replies or {}).items()}
        for event in initial:
            self._queue.put_nowait(text(event))

    async def send_str(self, data: str) -> None:
        event = json.loads(data)
        self.sent.append(event)
        batches = self._replies.get(event["type"])
        if batches:
            for reply in batches.pop(0):
                self._queue.put_nowait(text(reply))

    async def receive(self):
        return await self._queue.get()

    def close_now(self) -> None:
        self._queue.put_nowait(CLOSED)

    async def close(self) -> None:
        self.close_now()


def created_and_updated(tools=(RECORD_OUTCOME_TOOL_NAME,)):
    return (
        [{"type": "session.created", "session": {"id": "s1", "model": "gpt-realtime-2.1-mini"}}],
        {
            "session.update": [
                [
                    {
                        "type": "session.updated",
                        "session": {
                            "id": "s1",
                            "model": "gpt-realtime-2.1-mini",
                            "modalities": ["text", "audio"],
                            "tools": [{"type": "function", "name": n} for n in tools],
                        },
                    }
                ]
            ]
        },
    )


def test_url_uses_the_project_resource_host() -> None:
    assert voice_live_url(ENDPOINT, "gpt-realtime-2.1-mini", "2025-10-01") == (
        "wss://res.cognitiveservices.azure.com/voice-live/realtime"
        "?api-version=2025-10-01&model=gpt-realtime-2.1-mini"
    )
    with pytest.raises(ValueError):
        voice_live_url("not a url", "m", "v")


def test_model_session_carries_the_tool_and_browser_audio_format() -> None:
    assert [t["name"] for t in SESSION["tools"]] == [RECORD_OUTCOME_TOOL_NAME]
    assert SESSION["tool_choice"] == "auto"
    assert SESSION["input_audio_format"] == SESSION["output_audio_format"] == "pcm16"
    assert SESSION["input_audio_sampling_rate"] == 24000
    assert SESSION["input_audio_transcription"]["model"] == "azure-speech"
    assert SESSION["voice"] == {"name": "alloy", "type": "openai"}
    assert "Acme" in SESSION["instructions"]


def test_configure_applies_settings_and_reports_the_applied_session() -> None:
    async def scenario():
        initial, replies = created_and_updated()
        ws = FakeWS(initial, replies)
        conn = VoiceLiveConnection(ws)
        await conn.configure(SESSION, timeout=1)
        ws.close_now()
        return ws, [e async for e in conn]

    ws, events = asyncio.run(scenario())
    assert ws.sent == [{"type": "session.update", "session": SESSION}]
    assert events[0]["type"] == "session.created"
    assert events[0]["session"]["tools"][0]["name"] == RECORD_OUTCOME_TOOL_NAME


def test_configure_fails_with_the_service_message() -> None:
    async def scenario():
        ws = FakeWS(
            [{"type": "session.created", "session": {}}],
            {"session.update": [[{"type": "error", "error": {"message": "bad voice"}}]]},
        )
        await VoiceLiveConnection(ws).configure(SESSION, timeout=1)

    with pytest.raises(AgentError, match="bad voice"):
        asyncio.run(scenario())


def test_events_are_renamed_and_audio_is_base64() -> None:
    async def scenario():
        ws = FakeWS(
            [
                {"type": "response.audio.delta", "delta": "AA=="},
                {"type": "response.audio_transcript.done", "transcript": "Hi"},
                {"type": "response.text.done", "text": "Hi"},
                {"type": "input_audio_buffer.speech_started"},
            ]
        )
        conn = VoiceLiveConnection(ws)
        await conn.input_audio_buffer.append(audio=b"\x01\x02")
        await conn.send({"type": "session.update", "session": {"type": "realtime", "tools": []}})
        await conn.response.create()
        ws.close_now()
        return ws, [e["type"] async for e in conn]

    ws, kinds = asyncio.run(scenario())
    assert kinds == [
        "response.output_audio.delta",
        "response.output_audio_transcript.done",
        "response.output_text.done",
        "input_audio_buffer.speech_started",
    ]
    assert ws.sent == [
        {"type": "input_audio_buffer.append", "audio": base64.b64encode(b"\x01\x02").decode()},
        {"type": "session.update", "session": {"tools": []}},
        {"type": "response.create"},
    ]


def test_live_session_runs_a_typed_turn_and_tool_call_over_voice_live() -> None:
    """The existing LiveAgentSession works unchanged on a Voice Live connection."""

    async def scenario():
        initial, replies = created_and_updated()
        replies["response.create"] = [
            # Opening line.
            [
                {"type": "response.created"},
                {"type": "response.audio_transcript.done", "transcript": "Hello Asha."},
                {"type": "response.done", "response": {"status": "completed", "output": []}},
            ],
            # Customer reply: the model records the outcome first ...
            [
                {"type": "response.created"},
                {
                    "type": "response.done",
                    "response": {
                        "status": "completed",
                        "output": [
                            {
                                "type": "function_call",
                                "call_id": "c1",
                                "name": RECORD_OUTCOME_TOOL_NAME,
                                "arguments": '{"outcome": "reported_paid"}',
                            }
                        ],
                    },
                },
            ],
            # ... then answers.
            [
                {"type": "response.created"},
                {"type": "response.audio_transcript.done", "transcript": "Thank you."},
                {"type": "response.done", "response": {"status": "completed", "output": []}},
            ],
        ]
        ws = FakeWS(initial, replies)

        class Manager:
            async def __aenter__(self):
                conn = VoiceLiveConnection(ws)
                await conn.configure(SESSION, timeout=1)
                return conn

            async def __aexit__(self, *exc):
                ws.close_now()

        turns, tools = [], []

        async def on_turn(speaker, text_, at):
            turns.append((speaker, text_))

        async def on_tool_call(name, args):
            tools.append((name, json.loads(args)))
            return json.dumps({"recorded": True})

        session = LiveAgentSession(
            Manager, context="CONTEXT", on_turn=on_turn, on_tool_call=on_tool_call, timeout_seconds=2
        )
        await session.start()
        opening = await session.request_reply(None)
        reply = await session.request_reply("I already paid")
        info = session.session_info
        await session.close()
        return ws, opening, reply, turns, tools, info

    ws, opening, reply, turns, tools, info = asyncio.run(scenario())
    assert opening == "Hello Asha."
    assert reply == "Thank you."
    assert turns == [("agent", "Hello Asha."), ("agent", "Thank you.")]
    assert tools == [(RECORD_OUTCOME_TOOL_NAME, {"outcome": "reported_paid"})]
    assert info["model"] == "gpt-realtime-2.1-mini"
    assert info["tools"] == [RECORD_OUTCOME_TOOL_NAME]
    # The tool came with the model's settings, so no second session.update.
    assert [e["type"] for e in ws.sent].count("session.update") == 1
    assert {"type": "conversation.item.create", "item": {
        "type": "function_call_output", "call_id": "c1", "output": '{"recorded": true}'
    }} in ws.sent


def test_handshake_errors_explain_the_fix() -> None:
    assert "Cognitive Services User" in _handshake_error(401, "Unauthorized")
    assert "AZURE_AI_MODEL" in _handshake_error(404, "Not Found")


def _settings(**values) -> Settings:
    return Settings(_env_file=None, azure_auth_method="default", **values)


def test_model_setting_selects_the_voice_live_connector() -> None:
    model = _settings(
        azure_ai_project_endpoint=ENDPOINT,
        azure_ai_agent_name="calling-agent",
        azure_ai_model="gpt-realtime-2.1-mini",
    )
    assert model.uses_model and model.agent_configured
    connector = build_connector(model)
    assert isinstance(connector, VoiceLiveModelConnector)
    assert "model=gpt-realtime-2.1-mini" in connector.url

    agent = _settings(azure_ai_project_endpoint=ENDPOINT, azure_ai_agent_name="calling-agent")
    assert not agent.uses_model and agent.agent_configured
    assert isinstance(build_connector(agent), FoundryAgentConnector)

    # A realtime model keeps the OpenAI default voice.
    assert connector._session["voice"] == {"name": "alloy", "type": "openai"}

    model_only = _settings(azure_ai_project_endpoint=ENDPOINT, azure_ai_model="m")
    assert model_only.agent_configured
    assert not _settings(azure_ai_model="m").agent_configured


AVA = ("en-US-Ava:DragonHDLatestNeural", "azure-standard")


@pytest.mark.parametrize(
    ("model", "voice", "voice_type", "expected"),
    [
        # Nothing set: chosen from the model.
        ("gpt-realtime-2.1-mini", None, None, ("alloy", "openai")),
        ("gpt-4o-realtime-preview", None, None, ("alloy", "openai")),
        ("gpt-4.1-mini", None, None, AVA),
        ("gpt-5", "", "", AVA),
        # A valid configured voice is kept; its type is inferred from the name.
        ("gpt-realtime", "marin", None, ("marin", "openai")),
        ("gpt-realtime", "en-IN-NeerjaNeural", None, ("en-IN-NeerjaNeural", "azure-standard")),
        ("gpt-4.1-mini", "en-IN-NeerjaNeural", None, ("en-IN-NeerjaNeural", "azure-standard")),
        ("gpt-4.1-mini", "en-IN-NeerjaNeural", "azure-standard", ("en-IN-NeerjaNeural", "azure-standard")),
        ("gpt-4.1-mini", None, "azure-custom", ("en-US-Ava:DragonHDLatestNeural", "azure-custom")),
        # An OpenAI voice cannot be used by a text model: the Azure default instead.
        ("gpt-4.1-mini", "alloy", "openai", AVA),
        ("gpt-4.1-mini", "alloy", None, AVA),
        ("gpt-4.1-mini", None, "openai", AVA),
    ],
)
def test_voice_is_valid_for_the_model(model, voice, voice_type, expected) -> None:
    assert resolve_model_voice(model, voice, voice_type) == expected


def test_text_model_gets_an_azure_voice_in_its_session(caplog) -> None:
    connector = build_connector(
        _settings(azure_ai_project_endpoint=ENDPOINT, azure_ai_model="gpt-4.1-mini")
    )
    assert connector._session["voice"] == {"name": AVA[0], "type": AVA[1]}
    assert "cannot use the OpenAI voice" not in caplog.text

    with caplog.at_level("WARNING"):
        connector = build_connector(
            _settings(
                azure_ai_project_endpoint=ENDPOINT,
                azure_ai_model="gpt-4.1-mini",
                azure_ai_voice="alloy",
                azure_ai_voice_type="openai",
            )
        )
    assert connector._session["voice"] == {"name": AVA[0], "type": AVA[1]}
    assert "cannot use the OpenAI voice alloy" in caplog.text


def test_session_settings_limit_false_turns_and_reply_length() -> None:
    turn = SESSION["turn_detection"]
    assert turn["type"] == "azure_semantic_vad"
    assert turn["remove_filler_words"] is False  # fillers must not delay barge-in
    assert turn["silence_duration_ms"] == 700
    assert SESSION["input_audio_noise_reduction"] == {"type": "azure_deep_noise_suppression"}
    assert SESSION["input_audio_echo_cancellation"] == {"type": "server_echo_cancellation"}
    assert SESSION["max_response_output_tokens"] == 200

    uncapped = build_model_session(
        organization="Acme",
        voice="alloy",
        voice_type="openai",
        transcription_model="azure-speech",
        max_response_output_tokens=0,
    )
    assert "max_response_output_tokens" not in uncapped


def test_speech_recognizer_expects_short_answers() -> None:
    transcription = SESSION["input_audio_transcription"]
    assert transcription["model"] == "azure-speech"
    assert transcription["language"] == "en-IN"
    phrases = transcription["phrase_list"]
    assert {"yes", "no", "already paid", "Acme"} <= set(phrases)
    assert len(phrases) == len({p.lower() for p in phrases})  # no duplicates

    # Other speech models take no phrase list.
    other = build_model_session(
        organization="Acme",
        voice="alloy",
        voice_type="openai",
        transcription_model="gpt-4o-transcribe",
        transcription_language="en-US",
    )["input_audio_transcription"]
    assert other == {"model": "gpt-4o-transcribe", "language": "en-US"}


def test_transcription_settings_reach_the_session() -> None:
    connector = build_connector(
        _settings(
            azure_ai_project_endpoint=ENDPOINT,
            azure_ai_model="gpt-4.1-mini",
            azure_ai_transcription_language="en-AU",
            azure_ai_transcription_phrases="Exigotech, INV-9004 , ",
        )
    )
    transcription = connector._session["input_audio_transcription"]
    assert transcription["language"] == "en-AU"
    assert {"Exigotech", "INV-9004"} <= set(transcription["phrase_list"])
    assert "" not in transcription["phrase_list"]


def test_outcome_tool_lets_the_agent_end_the_call() -> None:
    tool = SESSION["tools"][0]
    assert tool["parameters"]["properties"]["end_call"]["type"] == "boolean"
    assert "end_call" not in tool["parameters"]["required"]


def test_reply_cap_setting_reaches_the_session() -> None:
    connector = build_connector(
        _settings(
            azure_ai_project_endpoint=ENDPOINT,
            azure_ai_model="gpt-4.1-mini",
            azure_ai_max_response_output_tokens=120,
        )
    )
    assert connector._session["max_response_output_tokens"] == 120
