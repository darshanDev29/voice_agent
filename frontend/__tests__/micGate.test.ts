import { describe, expect, it } from "vitest";

import { DEFAULT_MIC_GATE, MicGate } from "@/lib/voice/micGate";

const FRAME_MS = 43; // 2048 samples at 48 kHz

function tone(level: number, length = 2048): Float32Array {
  // A square wave has an RMS equal to its amplitude.
  return Float32Array.from({ length }, (_, i) => (i % 2 === 0 ? level : -level));
}

const QUIET = tone(0.002);
const CLOSE_VOICE = tone(0.1); // the person at the microphone
const ROOM_VOICE = tone(0.025); // a colleague a few metres away

function isSilent(frame: Float32Array): boolean {
  return frame.every((s) => s === 0);
}

/** Feed frames in order; returns everything the gate sends and the time reached. */
function feed(gate: MicGate, frames: Float32Array[], start = 0): { sent: Float32Array[]; now: number } {
  let now = start;
  const sent: Float32Array[] = [];
  for (const frame of frames) {
    now += FRAME_MS;
    sent.push(...gate.process(frame, now));
  }
  return { sent, now };
}

const many = (frame: Float32Array, count: number) => Array<Float32Array>(count).fill(frame);

describe("MicGate", () => {
  it("sends silence while nobody is speaking", () => {
    const gate = new MicGate();
    const { sent } = feed(gate, many(QUIET, 20));
    expect(sent.length).toBe(20);
    expect(sent.every(isSilent)).toBe(true);
    expect(gate.isOpen).toBe(false);
  });

  it("opens for the speaker and sends the start of the word that came before", () => {
    const gate = new MicGate();
    const { sent } = feed(gate, [...many(QUIET, 10), ...many(CLOSE_VOICE, 5)]);
    expect(gate.isOpen).toBe(true);
    // 10 quiet + 1 onset frame went out as silence, then pre-roll + the rest.
    const audible = sent.filter((f) => !isSilent(f));
    expect(audible.length).toBe(DEFAULT_MIC_GATE.preRollFrames + 1 + 3);
    expect(audible).toContain(CLOSE_VOICE);
  });

  it("stays open through short pauses and closes after the hold time", () => {
    const gate = new MicGate();
    let { now } = feed(gate, many(CLOSE_VOICE, 10));
    ({ now } = feed(gate, many(QUIET, 5), now)); // ~215 ms pause
    expect(gate.isOpen).toBe(true);
    feed(gate, many(QUIET, 10), now);
    expect(gate.isOpen).toBe(false);
  });

  it("learns the speaker's level and then keeps a colleague across the room out", () => {
    const gate = new MicGate();
    // Before the speaker is heard, only the minimum level applies.
    let { now } = feed(gate, many(ROOM_VOICE, 4));
    expect(gate.isOpen).toBe(true);
    ({ now } = feed(gate, many(QUIET, 15), now));

    ({ now } = feed(gate, many(CLOSE_VOICE, 20), now)); // the customer speaks
    ({ now } = feed(gate, many(QUIET, 15), now));
    expect(gate.speakerLevel).toBeGreaterThan(0.05);

    const { sent } = feed(gate, many(ROOM_VOICE, 30), now);
    expect(gate.isOpen).toBe(false);
    expect(sent.every(isSilent)).toBe(true);

    // ...while the customer still gets through at once.
    feed(gate, many(CLOSE_VOICE, 3), now + 30 * FRAME_MS);
    expect(gate.isOpen).toBe(true);
  });

  it("does not learn from a short sound such as a cough", () => {
    const gate = new MicGate();
    let { now } = feed(gate, many(tone(0.5), 3));
    ({ now } = feed(gate, many(QUIET, 15), now));
    expect(gate.speakerLevel).toBe(0);
    feed(gate, many(tone(0.03), 3), now);
    expect(gate.isOpen).toBe(true);
  });

  it("never needs more than the maximum level to open", () => {
    const gate = new MicGate();
    let { now } = feed(gate, many(tone(0.9), 20)); // shouting
    ({ now } = feed(gate, many(QUIET, 15), now));
    expect(gate.threshold).toBe(DEFAULT_MIC_GATE.maxLevel);
    feed(gate, many(tone(0.06), 3), now);
    expect(gate.isOpen).toBe(true);
  });
});
