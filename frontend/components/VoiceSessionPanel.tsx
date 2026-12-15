import { formatDate, humanize } from "@/lib/format";
import type { OutcomeProposal, PhoneCall, ReviewFlag, UiSessionStatus } from "@/lib/types";

import { ReviewFlags } from "./ReviewFlags";
import { SessionTimer } from "./SessionTimer";

const STATUS_LABEL: Record<UiSessionStatus, string> = {
  idle: "Ready",
  connecting: "Connecting…",
  active: "Active",
  ending: "Saving transcript…",
  completed: "Completed",
  failed: "Failed",
};

export type SessionMode = "voice" | "text" | "phone" | null;

export interface AudioState {
  muted: boolean;
  userSpeaking: boolean;
  agentSpeaking: boolean;
}

interface Props {
  status: UiSessionStatus;
  mode: SessionMode;
  audio: AudioState;
  canStart: boolean;
  canEnd: boolean;
  endLabel?: string;
  offerTypedFallback: boolean;
  queueCompleted: boolean;
  proposal: OutcomeProposal | null;
  flags?: ReviewFlag[];
  startedAt?: string | null;
  error: string | null;
  /** 3CX is configured: offer "Call by phone". */
  phoneEnabled?: boolean;
  /** The phone call in progress (mode "phone"). */
  phoneCall?: PhoneCall | null;
  onStart: () => void;
  onStartPhone?: () => void;
  onStartTyped: () => void;
  onEnd: () => void;
  onToggleMute: () => void;
}

function phoneLabel(call: PhoneCall | null | undefined, status: UiSessionStatus): string {
  if (!call) return status === "connecting" ? "Placing the call…" : "Starting…";
  if (status === "ending" || call.state === "ended") return "Hanging up…";
  if (call.state === "dialing") return `Ringing ${call.number}…`;
  return `Connected to ${call.number}`;
}

function micLabel(status: UiSessionStatus, mode: SessionMode, audio: AudioState): string {
  if (mode === "text") return "Off (typed conversation)";
  if (mode !== "voice" || status !== "active") return "Off";
  if (audio.muted) return "Muted";
  if (audio.userSpeaking) return "Customer speaking…";
  if (audio.agentSpeaking) return "Agent speaking…";
  return "Listening";
}

export function VoiceSessionPanel({
  status,
  mode,
  audio,
  canStart,
  canEnd,
  endLabel = "End Session",
  offerTypedFallback,
  queueCompleted,
  proposal,
  flags = [],
  startedAt = null,
  error,
  phoneEnabled = false,
  phoneCall = null,
  onStart,
  onStartPhone,
  onStartTyped,
  onEnd,
  onToggleMute,
}: Props) {
  const voiceLive = mode === "voice" && status === "active";
  const phoneLive = mode === "phone" && phoneCall?.state === "connected";
  return (
    <section className="card session" aria-label="Agent session">
      <div className="session-header">
        <p className="eyebrow">Agent session</p>
        <span className={`status status-${status}`} data-testid="session-status">
          {STATUS_LABEL[status]}
        </span>
      </div>

      <div
        className={`orb ${voiceLive && !audio.muted ? (audio.userSpeaking || audio.agentSpeaking ? "orb-speaking" : "orb-live") : phoneLive ? "orb-live" : (mode === "text" || mode === "phone") && status === "active" ? "orb-text" : ""}`}
        aria-hidden="true"
      >
        <svg width="30" height="30" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round">
          <rect x="9" y="3" width="6" height="11" rx="3" />
          <path d="M5 11a7 7 0 0 0 14 0M12 18v3" />
        </svg>
      </div>

      <div className="session-actions">
        <button type="button" className="btn btn-primary" onClick={onStart} disabled={!canStart}>
          Start Agent
        </button>
        {phoneEnabled && onStartPhone && (
          <button
            type="button"
            className="btn"
            onClick={onStartPhone}
            disabled={!canStart}
            title="The agent phones the current customer through 3CX"
          >
            Call by phone
          </button>
        )}
        <button type="button" className="btn btn-danger" onClick={onEnd} disabled={!canEnd}>
          {mode === "phone" ? "Hang up" : endLabel}
        </button>
        {voiceLive && (
          <button type="button" className="btn" onClick={onToggleMute} aria-pressed={audio.muted}>
            {audio.muted ? "Unmute" : "Mute"}
          </button>
        )}
      </div>

      {startedAt && <SessionTimer startedAt={startedAt} />}

      {mode === "phone" ? (
        <p className="mic-state small" data-testid="phone-state">
          <span className={`mic-dot ${phoneLive ? "mic-dot-live" : ""}`} aria-hidden />
          Phone: {phoneLabel(phoneCall, status)}
        </p>
      ) : (
        <p className="mic-state small" data-testid="mic-state">
          <span className={`mic-dot ${voiceLive && !audio.muted ? "mic-dot-live" : ""}`} aria-hidden />
          Microphone: {micLabel(status, mode, audio)}
        </p>
      )}

      {proposal && (
        <p className="proposal" data-testid="proposed-outcome">
          Detected outcome: <strong>{humanize(proposal.outcome)}</strong>
          {proposal.promised_payment_date && ` · ${formatDate(proposal.promised_payment_date)}`}
        </p>
      )}

      <ReviewFlags flags={flags} />

      {queueCompleted && <p className="notice">All customers completed.</p>}
      {error && (
        <div className="error" role="alert">
          <p>{error}</p>
          {offerTypedFallback && (
            <button type="button" className="btn btn-small" onClick={onStartTyped} disabled={!canStart}>
              Continue with typed chat
            </button>
          )}
        </div>
      )}
    </section>
  );
}
