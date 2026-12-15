/**
 * Close-talk gate: only the person at this microphone reaches the agent.
 *
 * A laptop microphone also picks up colleagues talking across the room. The
 * service transcribes that as the customer ("Valid scenarios."), its turn
 * detection stops the agent mid-sentence, and the barge-in detector turns the
 * agent's volume down. Noise suppression does not help: it is speech.
 *
 * The person at the microphone is much louder than voices a few metres away.
 * The gate learns how loud that person is (the average level of their longer
 * bursts of speech) and sends silence instead of anything clearly quieter.
 * Until it has heard them, only a minimum level applies. The stream stays
 * continuous (silence frames), and when the gate opens the last few frames
 * are sent too, so the first syllable is not cut off.
 *
 * Turn it off with localStorage.micGateOff = "1"; log its decisions with
 * localStorage.micGateDebug = "1".
 */

import { rmsLevel } from "./bargeIn";

export interface MicGateOptions {
  /** Lowest RMS level (0..1) that can open the gate, before any learning. */
  minLevel: number;
  /** Highest opening level, however loud the speaker has been. */
  maxLevel: number;
  /** Opening level as a share of the speaker's learned level (0.35 ~ -9 dB). */
  ratio: number;
  /** Consecutive loud frames (~43 ms each) that open the gate. */
  onsetFrames: number;
  /** Stay open this long after the last loud frame (word ends, short pauses). */
  holdMs: number;
  /** Frames from before the opening that are sent along (start of the word). */
  preRollFrames: number;
  /** Loud frames a burst needs before it teaches the speaker's level (not a cough). */
  learnFrames: number;
}

export const DEFAULT_MIC_GATE: MicGateOptions = {
  minLevel: 0.01,
  maxLevel: 0.05,
  ratio: 0.35,
  onsetFrames: 2,
  holdMs: 450,
  preRollFrames: 4,
  learnFrames: 8,
};

/** Once open, frames this much quieter than the opening level still count. */
const HOLD_HYSTERESIS = 0.6;

export class MicGate {
  private open = false;
  private loudRun = 0;
  private lastLoudAt = 0;
  private recent: Float32Array[] = [];
  private burstSum = 0;
  private burstFrames = 0;
  private speaker = 0;

  constructor(private readonly options: MicGateOptions = DEFAULT_MIC_GATE) {}

  get isOpen(): boolean {
    return this.open;
  }

  /** The learned level of the person at the microphone (0 until heard). */
  get speakerLevel(): number {
    return this.speaker;
  }

  /** Level a frame must reach to open the gate. */
  get threshold(): number {
    const { minLevel, maxLevel, ratio } = this.options;
    return Math.min(maxLevel, Math.max(minLevel, this.speaker * ratio));
  }

  /**
   * Feed one microphone frame; returns the frames to send in its place:
   * silence while closed, the frame itself while open, and the buffered start
   * of the speech plus the frame at the moment the gate opens.
   */
  process(frame: Float32Array, now: number): Float32Array[] {
    const level = rmsLevel(frame);
    const threshold = this.threshold;

    if (this.open) {
      if (level >= threshold * HOLD_HYSTERESIS) {
        this.lastLoudAt = now;
        if (level >= threshold) {
          this.burstSum += level;
          this.burstFrames += 1;
        }
      } else if (now - this.lastLoudAt >= this.options.holdMs) {
        this.close();
        this.remember(frame);
        return [new Float32Array(frame.length)];
      }
      return [frame];
    }

    this.loudRun = level >= threshold ? this.loudRun + 1 : 0;
    if (this.loudRun >= this.options.onsetFrames) {
      this.open = true;
      this.lastLoudAt = now;
      this.burstSum = level;
      this.burstFrames = 1;
      const start = this.recent;
      this.recent = [];
      return [...start, frame];
    }
    this.remember(frame);
    return [new Float32Array(frame.length)];
  }

  private remember(frame: Float32Array): void {
    this.recent.push(frame);
    if (this.recent.length > this.options.preRollFrames) this.recent.shift();
  }

  private close(): void {
    this.open = false;
    this.loudRun = 0;
    if (this.burstFrames >= this.options.learnFrames) {
      // Rise quickly to a louder speaker, settle slowly to a quieter one.
      const level = this.burstSum / this.burstFrames;
      const weight = level > this.speaker ? 0.5 : 0.2;
      this.speaker = this.speaker === 0 ? level : this.speaker * (1 - weight) + level * weight;
    }
    this.burstSum = 0;
    this.burstFrames = 0;
  }
}
