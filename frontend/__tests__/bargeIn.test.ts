import { describe, expect, it } from "vitest";

import { BargeInDetector, DEFAULT_BARGE_IN, HARD_STOP_FRAMES, rmsLevel } from "@/lib/voice/bargeIn";

const FRAME_MS = 43; // 2048 samples at 48 kHz

function tone(level: number, length = 2048): Float32Array {
  // A square wave has an RMS equal to its amplitude.
  return Float32Array.from({ length }, (_, i) => (i % 2 === 0 ? level : -level));
}

const SILENCE = tone(0.002);
const SPEECH = tone(0.1);

/** Feed frames one after another; returns the actions and the time reached. */
function feed(
  detector: BargeInDetector,
  frames: Float32Array[],
  start: number,
  agentSpeaking = true,
): { actions: (string | null)[]; now: number } {
  let now = start;
  const actions = frames.map((frame) => {
    now += FRAME_MS;
    return detector.onFrame(frame, now, agentSpeaking);
  });
  return { actions, now };
}

function settle(detector: BargeInDetector): number {
  return feed(detector, Array(20).fill(SILENCE), 0).now; // learn the noise floor
}

describe("rmsLevel", () => {
  it("measures the level of a frame", () => {
    expect(rmsLevel(tone(0.25))).toBeCloseTo(0.25);
    expect(rmsLevel(new Float32Array(0))).toBe(0);
  });
});

describe("BargeInDetector", () => {
  it("ducks the agent as soon as the customer speaks over it", () => {
    const detector = new BargeInDetector();
    const now = settle(detector);
    const { actions } = feed(detector, [SPEECH, SPEECH], now);
    expect(actions).toEqual([null, "duck"]); // two frames, under 100 ms
    expect(detector.isDucked).toBe(true);
  });

  it("does nothing when the agent is not talking", () => {
    const detector = new BargeInDetector();
    const now = settle(detector);
    const { actions } = feed(detector, [SPEECH, SPEECH, SPEECH], now, false);
    expect(actions).toEqual([null, null, null]);
  });

  it("ignores a single click or pop", () => {
    const detector = new BargeInDetector();
    const now = settle(detector);
    const { actions } = feed(detector, [SPEECH, SILENCE, SPEECH, SILENCE], now);
    expect(actions.every((a) => a === null)).toBe(true);
  });

  it("ignores steady background noise once it has learned the noise floor", () => {
    const detector = new BargeInDetector();
    const hum = tone(0.012); // just under the minimum level
    const { now } = feed(detector, Array(100).fill(hum), 0);
    expect(detector.threshold).toBeGreaterThan(0.03); // three times the hum
    const { actions } = feed(detector, Array(10).fill(tone(0.02)), now);
    expect(actions.every((a) => a === null)).toBe(true);
  });

  it("keeps the agent ducked (not stopped) while the customer talks, by default", () => {
    const detector = new BargeInDetector();
    let now = settle(detector);
    now = feed(detector, [SPEECH, SPEECH], now).now;
    const { actions } = feed(detector, Array(20).fill(SPEECH), now);
    expect(actions.every((a) => a === null)).toBe(true); // the server's speech_started stops it
    expect(detector.isDucked).toBe(true);
  });

  it("with the hard stop on, stops the agent when the customer keeps talking", () => {
    const detector = new BargeInDetector({ ...DEFAULT_BARGE_IN, stopFrames: HARD_STOP_FRAMES });
    let now = settle(detector);
    now = feed(detector, [SPEECH, SPEECH], now).now; // ducked after ~90 ms
    const { actions } = feed(detector, Array(7).fill(SPEECH), now);
    expect(actions).toEqual([null, null, null, null, null, null, "stop"]); // ~0.4 s in all
    expect(detector.isDucked).toBe(false);
  });

  it("starts afresh when the server confirms the customer is speaking", () => {
    const detector = new BargeInDetector();
    let now = settle(detector);
    now = feed(detector, [SPEECH, SPEECH], now).now;
    detector.confirm(); // server speech_started: the agent audio was flushed
    expect(detector.isDucked).toBe(false);
    expect(feed(detector, [SPEECH], now, false).actions).toEqual([null]);
  });

  it("restores the agent's volume after a false alarm", () => {
    const detector = new BargeInDetector();
    let now = settle(detector);
    now = feed(detector, [SPEECH, SPEECH], now).now; // ducked
    const { actions } = feed(detector, Array(15).fill(SILENCE), now); // 645 ms quiet
    expect(actions.filter((a) => a !== null)).toEqual(["restore"]);
    expect(detector.isDucked).toBe(false);
  });

  it("never keeps the agent ducked longer than the limit without confirmation", () => {
    const detector = new BargeInDetector();
    let now = settle(detector);
    now = feed(detector, [SPEECH, SPEECH], now).now;
    // A short sound every ~0.5 s (e.g. echo): never quiet long enough, never a real voice.
    const blips = Array.from({ length: 6 }, () => [SPEECH, ...Array(10).fill(SILENCE)]).flat();
    const { actions } = feed(detector, blips, now);
    expect(actions.filter((a) => a !== null)).toEqual(["restore"]);
  });

  it("waits after a false alarm and then needs a louder voice (echo through speakers)", () => {
    const detector = new BargeInDetector();
    let now = settle(detector);
    const before = detector.threshold;
    now = feed(detector, [SPEECH, SPEECH], now).now;
    now = feed(detector, Array(15).fill(SILENCE), now).now; // false alarm
    expect(detector.threshold).toBeGreaterThan(before);
    expect(feed(detector, [SPEECH, SPEECH], now).actions).toEqual([null, null]); // cooldown
  });

  it("restores the volume once the agent has stopped talking", () => {
    const detector = new BargeInDetector();
    let now = settle(detector);
    now = feed(detector, [SPEECH, SPEECH], now).now;
    expect(feed(detector, [SPEECH], now, false).actions).toEqual(["restore"]);
  });
});
