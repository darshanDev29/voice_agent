/**
 * Instant barge-in on the browser side.
 *
 * The server's turn detection (Voice Live) decides when the customer really
 * started speaking, but its `speech_started` event comes back over the network
 * relay and, with filler-word filtering, only after a word is recognised. Until
 * then the agent keeps talking over the customer.
 *
 * This detector watches the microphone level locally. When the customer starts
 * speaking while the agent is talking, the agent's audio is ducked (turned
 * almost silent) at once; the server's `speech_started` then stops it for good
 * (`confirm()`). A sound the server does not confirm (a cough, a click, echo)
 * only ducks, and the agent's volume comes back.
 *
 * Optional hard stop (`stopFrames` > 0, off by default): if the customer keeps
 * talking, the browser stops the agent itself ("stop") without waiting for the
 * server. Only safe with a headset: through speakers the agent's own voice can
 * reach the microphone and would stop the agent mid-sentence.
 */

export type BargeInAction = "duck" | "restore" | "stop" | null;

export interface BargeInOptions {
  /** Lowest RMS level (0..1) counted as speech, whatever the noise floor. */
  minLevel: number;
  /** Speech must be this many times louder than the background noise floor. */
  floorRatio: number;
  /** Consecutive loud frames (~43 ms each) needed before ducking. */
  onsetFrames: number;
  /** Loud frames after ducking that stop the agent (hard stop); 0 turns it off. */
  stopFrames: number;
  /** Restore the agent's volume after this long without a loud frame... */
  quietRestoreMs: number;
  /** ...or after this long in total, if the server has not confirmed speech. */
  maxDuckMs: number;
  /** After a false alarm, wait this long before ducking again. */
  cooldownMs: number;
}

export const DEFAULT_BARGE_IN: BargeInOptions = {
  minLevel: 0.015,
  floorRatio: 3,
  onsetFrames: 2,
  stopFrames: 0, // hard stop off: see HARD_STOP_FRAMES
  quietRestoreMs: 600,
  maxDuckMs: 2500,
  cooldownMs: 1000,
};

/** Hard stop after ~300 ms more voice: about 0.4 s after the customer starts. */
export const HARD_STOP_FRAMES = 7;

const FLOOR_MIN = 0.001;
const FLOOR_MAX = 0.05;
const FLOOR_SMOOTHING = 0.05; // share of each quiet frame in the noise floor
/** Each false alarm raises the bar (echo through speakers), up to this factor. */
const MAX_FALSE_ALARM_BOOST = 2;

export function rmsLevel(frame: Float32Array): number {
  if (frame.length === 0) return 0;
  let sum = 0;
  for (let i = 0; i < frame.length; i++) sum += frame[i] * frame[i];
  return Math.sqrt(sum / frame.length);
}

export class BargeInDetector {
  private floor = FLOOR_MIN;
  private loudFrames = 0;
  private ducked = false;
  private duckedAt = 0;
  private lastLoudAt = 0;
  private loudSinceDuck = 0;
  private cooldownUntil = 0;
  private boost = 1;

  constructor(private readonly options: BargeInOptions = DEFAULT_BARGE_IN) {}

  get isDucked(): boolean {
    return this.ducked;
  }

  /** Current level a frame must reach to count as speech. */
  get threshold(): number {
    return Math.max(this.options.minLevel, this.floor * this.options.floorRatio) * this.boost;
  }

  /**
   * Feed one microphone frame. `now` is in milliseconds; `agentSpeaking` says
   * whether agent audio is playing. Returns what to do with the agent's audio.
   */
  onFrame(frame: Float32Array, now: number, agentSpeaking: boolean): BargeInAction {
    const level = rmsLevel(frame);
    const loud = level >= this.threshold;
    if (loud) {
      this.loudFrames += 1;
      this.lastLoudAt = now;
    } else {
      this.loudFrames = 0;
      const floor = this.floor * (1 - FLOOR_SMOOTHING) + level * FLOOR_SMOOTHING;
      this.floor = Math.min(FLOOR_MAX, Math.max(FLOOR_MIN, floor));
    }

    if (this.ducked) {
      if (loud) this.loudSinceDuck += 1;
      if (!agentSpeaking) {
        // The agent finished (or was flushed): play the next reply normally.
        this.ducked = false;
        return "restore";
      }
      const quietFor = now - this.lastLoudAt;
      if (quietFor >= this.options.quietRestoreMs || now - this.duckedAt >= this.options.maxDuckMs) {
        // The server never confirmed speech: a false alarm.
        this.ducked = false;
        this.cooldownUntil = now + this.options.cooldownMs;
        this.boost = Math.min(MAX_FALSE_ALARM_BOOST, this.boost * 1.5);
        return "restore";
      }
      if (this.options.stopFrames > 0 && this.loudSinceDuck >= this.options.stopFrames) {
        // The customer is clearly talking: stop the agent.
        this.confirm();
        return "stop";
      }
      return null;
    }

    if (agentSpeaking && this.loudFrames >= this.options.onsetFrames && now >= this.cooldownUntil) {
      this.ducked = true;
      this.duckedAt = now;
      this.loudSinceDuck = 0;
      return "duck";
    }
    return null;
  }

  /** The customer is speaking (agent audio was flushed): start afresh. */
  confirm(): void {
    this.ducked = false;
    this.boost = 1;
    this.cooldownUntil = 0;
  }
}
