"""Thread Requests API schemas."""

from typing import Literal, Optional

from pydantic import BaseModel, Field, field_validator

from .chat import ClaimedClient


# The four ledger states (``core/thread_requests.py``), plus the two answers
# that mean no request was recorded.
ThreadRequestStatus = Literal["open", "replied", "failed", "expired", "busy", "error"]


class ThreadRequestCreate(BaseModel):
    """A request to one of the caller's callable threads, from outside."""

    # A thread id or a callable name; resolved among the caller's OWN
    # callable threads only.
    target: str = Field(..., min_length=1, max_length=200)
    task: str = Field(..., min_length=1, max_length=100_000)
    # Clamped server-side to ``callable_wait_max_seconds``; the bound here
    # only rejects nonsense.
    wait_seconds: int = Field(default=0, ge=0, le=3600)
    if_busy: Literal["queue", "error"] = "queue"
    # How the caller wants to be named to the target. Display only, and cut
    # to one short line server-side, so the bound here is generous: a long
    # label must not cost the caller its whole request.
    from_name: Optional[str] = Field(default=None, max_length=2000)
    # The client the request came through ("mcp"), for the target's trigger
    # line. Context only; an unknown or absent value reads as a plain API call.
    client: ClaimedClient = None

    @field_validator("target", "task")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be blank")
        return value


class ThreadRequestWait(BaseModel):
    """Wait for, or check on, the reply to a request made from outside."""

    timeout_seconds: int = Field(default=0, ge=0, le=3600)
    steps: int = Field(default=5, ge=1, le=20)


class ThreadRequestResponse(BaseModel):
    """One request's state. ``text`` is the model-facing block (the receipt,
    the reply, a ``[Waiting]`` status, or a ``[NoReply]``/``[Busy]`` notice)
    and is the primary payload; ``status`` is its machine-readable summary.

    ``busy`` and ``error`` mean nothing was recorded (``request_id`` is null).
    """

    status: ThreadRequestStatus
    text: str
    request_id: Optional[str] = None
    target_thread_id: Optional[str] = None
    callable_name: Optional[str] = None


class ThreadRequestSummary(BaseModel):
    """One row of the caller's own requests: enough to recognise a request
    and collect it, never the reply itself (that is the wait route's job)."""

    request_id: str
    status: Literal["open", "replied", "failed", "expired"]
    # The callable name the request was sent to, and that thread's id.
    thread: str
    thread_id: str
    from_name: Optional[str] = None
    # A one-line preview of the task the caller sent.
    task: str
    opened_at: str
    closed_at: Optional[str] = None


class ThreadRequestList(BaseModel):
    """The caller's requests from outside that are still on record, newest
    first. ``total`` and ``open`` count every one of them; ``requests`` is
    capped (all the open ones, then the newest closed ones), so ``total``
    can exceed its length. ``open`` counts against ``open_limit``."""

    requests: list[ThreadRequestSummary]
    total: int
    open: int
    open_limit: int
