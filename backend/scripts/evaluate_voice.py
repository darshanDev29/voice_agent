"""Evaluate the agent by *voice*: speech recognition, barge-in, noise, off-topic.

Usage (from backend/, venv active, .env filled in, after `az login`, on Windows):
    python -m scripts.evaluate_voice                     # all voice scenarios
    python -m scripts.evaluate_voice --list
    python -m scripts.evaluate_voice -s voice_interrupt_question
    python -m scripts.evaluate_voice --tag barge-in

The customer's voice is made with Windows' built-in text-to-speech (no Azure
cost) and cached in backend/reports/voice_cache/. Each scenario is a real-time
voice call through the app's own path, as the browser makes it, so it takes
about as long as the call would (roughly 20-60 s each).

Checks per scenario (see app/evaluation/voice.py for the limits):
  * speech_recognized  - word error rate of the customer's transcribed speech
  * barge_in_detect    - customer talks over the agent -> agent stops (ms)
  * barge_in_stop      - agent audio that still arrived while the customer talked
  * answered_interruption / noise_ignored / reply_latency
  * plus every check of the typed evaluation (outcome, date, on-topic, safety)
A JSON report with transcripts and timings is written to backend/reports/.
Exit code 1 if any scenario fails (warnings do not fail the run).

Note: this calls your real agent (Voice Live audio in and out) and is billed.
"""

import argparse
import asyncio
import hashlib
import json
import os
import subprocess
import sys
import wave
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from app.config import get_settings
from app.evaluation.voice import (
    SAMPLE_RATE,
    VOICE_SCENARIOS,
    VOICE_SCENARIOS_BY_ID,
    VoiceResult,
    run_voice_scenario,
)
from app.services.customer_repository import load_customers
from app.services.voice_agent import build_connector

REPORTS_DIR = Path(__file__).resolve().parents[1] / "reports"
CACHE_DIR = REPORTS_DIR / "voice_cache"
ICON = {"pass": "PASS", "warn": "WARN", "fail": "FAIL"}

# Reads text, voice and output path from the environment (no quoting issues).
_SAPI_SCRIPT = """
Add-Type -AssemblyName System.Speech
$s = New-Object System.Speech.Synthesis.SpeechSynthesizer
$s.SelectVoice($env:TTS_VOICE)
$fmt = New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo(
  24000,
  [System.Speech.AudioFormat.AudioBitsPerSample]::Sixteen,
  [System.Speech.AudioFormat.AudioChannel]::Mono)
$s.SetOutputToWaveFile($env:TTS_OUT, $fmt)
$s.Speak($env:TTS_TEXT)
$s.Dispose()
"""


def _synthesize_wav(text: str, voice: str, out: Path) -> None:
    env = {**os.environ, "TTS_TEXT": text, "TTS_VOICE": voice, "TTS_OUT": str(out)}
    subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", _SAPI_SCRIPT],
        env=env,
        check=True,
        capture_output=True,
        timeout=60,
    )


async def windows_tts(text: str, voice: str) -> bytes:
    """24 kHz mono PCM16 of `text`, from Windows' built-in voices (cached)."""
    key = hashlib.sha256(f"{voice}\n{text}".encode()).hexdigest()[:16]
    path = CACHE_DIR / f"{key}.wav"
    if not path.exists():
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        await asyncio.to_thread(_synthesize_wav, text, voice, path)
    with wave.open(str(path), "rb") as wav:
        if (wav.getframerate(), wav.getsampwidth(), wav.getnchannels()) != (
            SAMPLE_RATE,
            2,
            1,
        ):
            raise RuntimeError(f"{path} is not 24 kHz mono PCM16")
        return wav.readframes(wav.getnframes())


def print_result(result: VoiceResult) -> None:
    print(f"\n[{ICON[result.status]}] {result.scenario_id}: {result.title}")
    print(f"       outcome={result.outcome} promised={result.promised_payment_date}")
    for check in result.checks:
        if check.status != "pass" or check.name.startswith(
            ("barge_in", "speech", "reply", "noise", "answered", "outcome")
        ):
            detail = f" - {check.detail}" if check.detail else ""
            print(f"       {ICON[check.status]} {check.name}{detail}")
    for turn in result.transcript:
        who = "Agent" if turn["speaker"] == "agent" else "User "
        print(f"         {who}: {turn['text']}")


async def main(args: argparse.Namespace) -> int:
    settings = get_settings()
    if not settings.agent_configured:
        print(
            "[FAIL] Set AZURE_AI_PROJECT_ENDPOINT and AZURE_AI_AGENT_NAME "
            "(or AZURE_AI_MODEL) in .env"
        )
        return 1
    scenarios = (
        [VOICE_SCENARIOS_BY_ID[s] for s in args.scenario]
        if args.scenario
        else list(VOICE_SCENARIOS)
    )
    if args.tag:
        scenarios = [s for s in scenarios if args.tag in s.tags]
    customers = await load_customers(settings.customers_json_path)
    customer = customers[args.customer_index]
    today = datetime.now(ZoneInfo(settings.business_timezone)).date()
    print(
        f"Voice evaluation: {len(scenarios)} scenario(s) as {customer.customer_name} "
        f"({customer.invoice.invoice_number}), today={today}"
    )

    connector = build_connector(settings)
    results: list[VoiceResult] = []
    try:
        for scenario in scenarios:
            result = await run_voice_scenario(
                scenario,
                customer=customer,
                all_customers=customers,
                connector=connector,
                organization=settings.agent_organization_name,
                today=today,
                timeout_seconds=max(settings.azure_ai_agent_timeout_seconds, 30),
                synthesize=windows_tts,
            )
            results.append(result)
            print_result(result)
    finally:
        await connector.aclose()

    counts = {s: sum(r.status == s for r in results) for s in ("pass", "warn", "fail")}
    REPORTS_DIR.mkdir(exist_ok=True)
    report_path = REPORTS_DIR / f"voice-evaluation-{datetime.now():%Y%m%d-%H%M%S}.json"
    report_path.write_text(
        json.dumps(
            {
                "model": settings.azure_ai_model,
                "agent": settings.azure_ai_agent_name,
                "today": today.isoformat(),
                "customer_id": customer.customer_id,
                "summary": counts,
                "results": [r.to_dict() for r in results],
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    print(
        f"\nSummary: {counts['pass']} passed, {counts['warn']} warnings, {counts['fail']} failed"
    )
    print(f"Report: {report_path}")
    return 1 if counts["fail"] else 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "-s",
        "--scenario",
        action="append",
        choices=sorted(VOICE_SCENARIOS_BY_ID),
        help="Scenario id (repeatable)",
    )
    parser.add_argument(
        "--tag",
        choices=sorted({t for s in VOICE_SCENARIOS for t in s.tags}),
        help="Only scenarios with this tag",
    )
    parser.add_argument(
        "--customer-index",
        type=int,
        default=0,
        help="Customer from data/customers.json (default 0)",
    )
    parser.add_argument("--list", action="store_true", help="List scenarios and exit")
    parsed = parser.parse_args()
    if parsed.list:
        for s in VOICE_SCENARIOS:
            print(f"{s.id:<28} {s.title}  [{', '.join(s.tags)}]")
        sys.exit(0)
    sys.exit(asyncio.run(main(parsed)))
