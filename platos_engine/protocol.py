"""Wire types for the Plato's Engine agent boundary.

These types are pure data: no I/O, no locks, no asyncio objects, and no
dependency on the engine internals. A sibling front-end in another language
can implement the same shapes without reading the Python source.

The boundary carries three things: a request envelope, a response or error
envelope, and the board state itself. Nothing in this module is a promise
about a provider, a model, or a deployment.
"""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

PROTOCOL_VERSION = "1"


class ErrorCode(StrEnum):
    """Machine-readable failure classes an agent can branch on."""

    INVALID_REQUEST = "invalid_request"
    SESSION_NOT_FOUND = "session_not_found"
    STALE_SEQ = "stale_seq"
    CONFLICT = "conflict"
    IDEMPOTENCY_CONFLICT = "idempotency_conflict"
    VALIDATION_REJECTED = "validation_rejected"
    ROUTE_UNAVAILABLE = "route_unavailable"
    INFERENCE_FAILED = "inference_failed"
    TRANSPORT_FAILED = "transport_failed"
    NOT_FOUND = "not_found"
    UNSUPPORTED_VERSION = "unsupported_version"
    PERSISTENCE_FAILED = "persistence_failed"
    COMMIT_INDETERMINATE = "commit_indeterminate"
    COMMIT_UNPUBLISHED = "commit_unpublished"
    INTERNAL = "internal"


class Retryability(StrEnum):
    """Whether repeating the same request could succeed."""

    RETRYABLE = "retryable"
    TERMINAL = "terminal"


class WireError(BaseModel):
    """A failure with enough structure for an agent to decide what to do."""

    model_config = ConfigDict(extra="forbid")

    code: ErrorCode
    retryable: Retryability
    message: str
    details: dict[str, Any] = Field(default_factory=dict)
    current_seq: int | None = None


class Envelope(BaseModel):
    """One message on the agent boundary."""

    model_config = ConfigDict(extra="forbid")

    v: str = PROTOCOL_VERSION
    id: str
    ts: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())
    kind: Literal["request", "response", "event", "error"]
    op: str | None = None
    session_id: str | None = None
    agent_id: str | None = None
    causation_id: str | None = None
    idempotency_key: str | None = None
    payload: dict[str, Any] = Field(default_factory=dict)
    error: WireError | None = None


class SubmitTurnResponse(BaseModel):
    """The outcome of starting a turn, before the turn completes."""

    model_config = ConfigDict(extra="forbid")

    turn_id: str
    status: str = "running"
    action: str
    rule: str
    base_seq: int
    filler_phrase: str | None = None


class ReadStateResponse(BaseModel):
    """The whole authoritative board, not the bounded projection."""

    model_config = ConfigDict(extra="forbid")

    session_id: str
    seq: int
    mission: dict[str, Any]
    facts: dict[str, Any]
    sim_results: dict[str, Any]
    open_questions: dict[str, Any]
    notes: dict[str, Any]
    history: list[dict[str, Any]]
    complete: bool = True


class ReadDiffResponse(BaseModel):
    """The bounded projection, with an explicit completeness flag."""

    model_config = ConfigDict(extra="forbid")

    seq: int
    projected: dict[str, Any]
    recent_deltas: list[dict[str, Any]]
    omitted: dict[str, int]
    complete: bool


class ProposeDeltaResponse(BaseModel):
    """The outcome of an agent-authored delta.

    The warnings say what is missing from the persisted state after the
    commit. They do not undo it: a commit with a warning is a commit that
    stands.
    """

    model_config = ConfigDict(extra="forbid")

    status: Literal["committed", "rejected"]
    seq: int | None = None
    applied: bool | None = None
    delta: dict[str, Any] | None = None
    error: WireError | None = None
    warnings: list[str] = Field(default_factory=list)


class SubscribeResponse(BaseModel):
    """The outcome of one wait for the board to advance.

    The core does not push. There is no callback to register and no
    subscription to hold, so this is a cursor over the board sequence, read by
    polling. The source field says so, so a client cannot mistake a poll for
    a push.
    """

    model_config = ConfigDict(extra="forbid")

    seq: int
    from_seq: int
    advanced: bool
    timed_out: bool = False
    polls: int = 0
    source: Literal["polling"] = "polling"
    complete: bool = True


class ReadTurnResponse(BaseModel):
    """The settled outcome of a turn."""

    model_config = ConfigDict(extra="forbid")

    turn_id: str
    status: str
    answer: str | None = None
    committed: list[dict[str, Any]] = Field(default_factory=list)
    errors: list[WireError] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    final_seq: int
