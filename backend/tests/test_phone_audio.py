"""Audio conversion between the 8 kHz phone line and the 24 kHz agent."""

import math
from array import array

from app.services.phone_audio import (
    PHONE_FRAME_BYTES,
    AgentToPhone,
    PhoneToAgent,
    silence,
)


def pcm(*samples: int) -> bytes:
    return array("h", samples).tobytes()


def samples(data: bytes) -> list[int]:
    out = array("h")
    out.frombytes(data)
    return list(out)


def test_phone_to_agent_triples_the_rate_with_interpolation() -> None:
    out = samples(PhoneToAgent().convert(pcm(0, 300, -300)))
    assert len(out) == 9
    # First sample has no predecessor: held; then a smooth ramp to each sample.
    assert out[:3] == [0, 0, 0]
    assert out[3:6] == [100, 200, 300]
    assert out[6:9] == [100, -100, -300]


def test_agent_to_phone_averages_each_three_samples() -> None:
    assert samples(AgentToPhone().convert(pcm(3, 6, 9, -3, -6, -9))) == [6, -6]


def test_chunks_of_any_size_convert_like_one_piece() -> None:
    audio = pcm(*range(-900, 900, 7))
    whole_in = PhoneToAgent().convert(audio)
    whole_out = AgentToPhone().convert(audio)

    up, down = PhoneToAgent(), AgentToPhone()
    pieces_in, pieces_out = b"", b""
    for i in range(0, len(audio), 5):  # odd sizes split samples in half
        pieces_in += up.convert(audio[i : i + 5])
        pieces_out += down.convert(audio[i : i + 5])
    assert pieces_in == whole_in
    assert pieces_out == whole_out


def test_round_trip_keeps_a_slow_signal() -> None:
    # 200 Hz, well inside the phone band (40 samples per cycle at 8 kHz).
    tone = pcm(*(int(8000 * math.sin(2 * math.pi * i / 40)) for i in range(400)))
    back = samples(AgentToPhone().convert(PhoneToAgent().convert(tone)))
    original = samples(tone)
    assert len(back) == len(original)
    assert max(abs(a - b) for a, b in zip(back, original, strict=True)) < 2000


def test_loud_audio_is_clamped_not_wrapped() -> None:
    out = samples(PhoneToAgent().convert(pcm(-32768, 32767)))
    assert min(out) >= -32768 and max(out) <= 32767


def test_reset_drops_partial_agent_audio() -> None:
    down = AgentToPhone()
    down.convert(pcm(100, 100))  # two samples wait for a third
    down.reset()
    assert samples(down.convert(pcm(30, 30, 30))) == [30]


def test_silence_is_one_20ms_frame() -> None:
    assert silence() == b"\x00" * PHONE_FRAME_BYTES == b"\x00" * 320
