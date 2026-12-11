import { AGENT_SAMPLE_RATE, pcm16ToFloat } from "./pcm";

/**
 * Plays agent PCM16 (24 kHz) chunks back-to-back on an AudioContext.
 * AudioBuffers are created at 24 kHz and the browser resamples to the
 * context rate. `flush()` stops everything immediately (barge-in); `duck()`
 * turns the agent almost silent while a possible interruption is checked.
 */
/** Agent volume while ducked: quiet enough not to talk over the customer. */
export const DUCK_GAIN = 0.1;
const GAIN_TIME_CONSTANT_S = 0.02; // fast, but without an audible click

export class PcmPlayer {
  private nextStart = 0;
  private readonly sources = new Set<AudioBufferSourceNode>();
  private speaking = false;
  private readonly output: GainNode;

  constructor(
    private readonly ctx: AudioContext,
    private readonly onSpeakingChange: (speaking: boolean) => void = () => {},
  ) {
    this.output = ctx.createGain();
    this.output.connect(ctx.destination);
  }

  get isSpeaking(): boolean {
    return this.speaking;
  }

  /** Turn the agent almost silent at once (the customer may be interrupting). */
  duck(): void {
    this.setGain(DUCK_GAIN);
  }

  /** Back to full volume (a false alarm, or the agent's next reply). */
  restore(): void {
    this.setGain(1);
  }

  enqueue(pcm: ArrayBuffer): void {
    const samples = pcm16ToFloat(pcm);
    if (samples.length === 0) return;

    const buffer = this.ctx.createBuffer(1, samples.length, AGENT_SAMPLE_RATE);
    buffer.copyToChannel(samples, 0);
    const source = this.ctx.createBufferSource();
    source.buffer = buffer;
    source.connect(this.output);

    const startAt = Math.max(this.ctx.currentTime + 0.02, this.nextStart);
    source.start(startAt);
    this.nextStart = startAt + buffer.duration;
    this.sources.add(source);
    this.setSpeaking(true);

    source.onended = () => {
      this.sources.delete(source);
      if (this.sources.size === 0) this.setSpeaking(false);
    };
  }

  flush(): void {
    for (const source of this.sources) {
      try {
        source.onended = null;
        source.stop();
      } catch {
        // already stopped
      }
    }
    this.sources.clear();
    this.nextStart = 0;
    this.setSpeaking(false);
    this.restore(); // the next reply plays at full volume
  }

  private setGain(value: number): void {
    const gain = this.output.gain;
    gain.cancelScheduledValues(this.ctx.currentTime);
    gain.setTargetAtTime(value, this.ctx.currentTime, GAIN_TIME_CONSTANT_S);
  }

  private setSpeaking(speaking: boolean): void {
    if (speaking !== this.speaking) {
      this.speaking = speaking;
      this.onSpeakingChange(speaking);
    }
  }
}
