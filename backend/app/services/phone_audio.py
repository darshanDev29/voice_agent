"""Audio conversion between a 3CX phone line and the voice agent.

3CX streams a call participant's audio as raw PCM16 little-endian mono at
8 kHz (the rate of a phone line); the voice agent (Voice Live) takes and
returns PCM16 mono at 24 kHz. 24 kHz is exactly three times 8 kHz, so:

  * phone -> agent: linear interpolation, three output samples per input;
  * agent -> phone: the average of each three samples (a simple low-pass that
    keeps the speech band and avoids most aliasing).

Both converters keep state between chunks, so audio arriving in arbitrary
pieces (even an odd number of bytes) converts exactly as if it came in one.
"""

from array import array

PHONE_SAMPLE_RATE = 8_000
AGENT_SAMPLE_RATE = 24_000
RATIO = AGENT_SAMPLE_RATE // PHONE_SAMPLE_RATE  # 3
# 20 ms of phone audio (PCM16 mono at 8 kHz), the usual telephony frame.
PHONE_FRAME_BYTES = PHONE_SAMPLE_RATE * 2 // 50  # 320
PHONE_BYTES_PER_SECOND = PHONE_SAMPLE_RATE * 2


def _samples(data: bytes) -> array:
    samples = array("h")
    samples.frombytes(data)
    return samples  # little-endian hosts only (x86/ARM), like the browser path


def _clamp(value: int) -> int:
    return max(-32768, min(value, 32767))


class PhoneToAgent:
    """8 kHz phone audio -> 24 kHz agent audio."""

    def __init__(self) -> None:
        self._last: int | None = None  # last sample of the previous chunk
        self._odd = b""  # a byte left over from a chunk of odd length

    def convert(self, data: bytes) -> bytes:
        data = self._odd + data
        cut = len(data) - len(data) % 2
        self._odd = data[cut:]
        samples = _samples(data[:cut])
        if not samples:
            return b""
        out = array("h")
        previous = self._last if self._last is not None else samples[0]
        for sample in samples:
            # Fill from the previous sample up to this one: 1/3, 2/3, 3/3.
            step = sample - previous
            out.append(_clamp(previous + step // 3))
            out.append(_clamp(previous + (2 * step) // 3))
            out.append(sample)
            previous = sample
        self._last = previous
        return out.tobytes()


class AgentToPhone:
    """24 kHz agent audio -> 8 kHz phone audio."""

    def __init__(self) -> None:
        self._pending = array("h")  # 0-2 samples left over from the last chunk
        self._odd = b""

    def convert(self, data: bytes) -> bytes:
        data = self._odd + data
        cut = len(data) - len(data) % 2
        self._odd = data[cut:]
        samples = self._pending + _samples(data[:cut])
        usable = len(samples) - len(samples) % RATIO
        out = array(
            "h",
            (
                (samples[i] + samples[i + 1] + samples[i + 2]) // RATIO
                for i in range(0, usable, RATIO)
            ),
        )
        self._pending = samples[usable:]
        return out.tobytes()

    def reset(self) -> None:
        """Forget partial audio (the agent was interrupted)."""
        self._pending = array("h")
        self._odd = b""


def silence(duration_bytes: int = PHONE_FRAME_BYTES) -> bytes:
    return b"\x00" * duration_bytes
