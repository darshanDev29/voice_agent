"""Real outbound phone calls through 3CX (see app/services/phone_calls.py)."""

from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, Field

from app.api.deps import SessionManagerDep
from app.schemas.session import OutcomeProposal, ReviewFlag, TranscriptTurn
from app.services.customer_queue import QueueError
from app.services.phone_calls import (
    PhoneCall,
    PhoneCallError,
    PhoneCallNotAllowedError,
    PhoneCallService,
    PhoneCallsNotConfiguredError,
    PhoneDialError,
)
from app.services.session_manager import (
    SessionNotActiveError,
    SessionNotFoundError,
    SessionStartError,
)

router = APIRouter(prefix="/phone-calls", tags=["phone calls"])


async def get_phone_calls(request: Request) -> PhoneCallService:
    return request.app.state.phone_calls


PhoneCallsDep = Annotated[PhoneCallService, Depends(get_phone_calls)]


class StartPhoneCallRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Optional guard: refuse if the queue's current customer is someone else.
    expected_customer_id: str | None = Field(default=None, max_length=64)


class PhoneCallView(BaseModel):
    session_id: str
    customer_id: str
    number: str = Field(description="The dialled number, masked to its last 3 digits")
    state: Literal["dialing", "connected", "ended"]
    started_at: datetime
    answered_at: datetime | None
    ended_at: datetime | None
    end_reason: str | None


class PhoneCallDetail(PhoneCallView):
    """A call with its conversation so far (while the session is open)."""

    transcript: list[TranscriptTurn] = Field(default_factory=list)
    proposed_outcome: OutcomeProposal | None = None
    review_flags: list[ReviewFlag] = Field(default_factory=list)


def _view(call: PhoneCall) -> PhoneCallView:
    return PhoneCallView(**call.view())


@router.post("", response_model=PhoneCallView, status_code=status.HTTP_201_CREATED)
async def start_phone_call(
    phone_calls: PhoneCallsDep, body: StartPhoneCallRequest | None = None
) -> PhoneCallView:
    """Phone the current customer in the queue; the agent talks once they answer."""
    try:
        call = await phone_calls.start_call(body.expected_customer_id if body else None)
    except PhoneCallsNotConfiguredError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
    except PhoneCallNotAllowedError as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(exc)) from exc
    except PhoneDialError as exc:
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY, f"3CX could not place the call: {exc}"
        ) from exc
    except (PhoneCallError, QueueError) as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    except SessionStartError as exc:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            f"The session could not be recorded ({exc}); nothing was dialled",
        ) from exc
    return _view(call)


@router.get("", response_model=list[PhoneCallView])
async def list_phone_calls(phone_calls: PhoneCallsDep) -> list[PhoneCallView]:
    """Phone calls placed since the backend started, newest first."""
    return [_view(c) for c in phone_calls.list_calls()]


@router.get("/{session_id}", response_model=PhoneCallDetail)
async def get_phone_call(
    session_id: str, phone_calls: PhoneCallsDep, manager: SessionManagerDep
) -> PhoneCallDetail:
    """The call's state and, while it is in progress, the live transcript.

    Once the call has ended the session is saved: read its transcript from
    GET /api/sessions/{session_id}/transcript.
    """
    call = phone_calls.get(session_id)
    if call is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Phone call not found")
    detail = PhoneCallDetail(**call.view())
    if call.state != "ended":
        try:
            snapshot = await manager.get_conversation(session_id)
        except (SessionNotFoundError, SessionNotActiveError):
            return detail  # being saved right now
        detail.transcript = list(snapshot.turns)
        detail.proposed_outcome = snapshot.proposal
        detail.review_flags = list(snapshot.flags)
    return detail


@router.post("/{session_id}/hangup", response_model=PhoneCallView)
async def hang_up_phone_call(
    session_id: str, phone_calls: PhoneCallsDep
) -> PhoneCallView:
    """End the call now; the session is saved as the call ends."""
    try:
        return _view(await phone_calls.hang_up(session_id))
    except KeyError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Phone call not found") from exc
