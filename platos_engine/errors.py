"""Structured failures for turns.

A free-form error string cannot tell an agent whether to retry, what went
wrong, or what sequence the board is at now. These types carry all three, so
a caller on the agent boundary can branch on the failure instead of parsing
prose.
"""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field


class EngineError(RuntimeError):
    """A turn could not complete its selected route."""


class CommitOutcome(StrEnum):
    """What a commit did to the persisted state.

    The outcome is what a caller needs in order to decide what to do next,
    and it is the one thing an error message cannot be trusted to carry.
    """

    NOT_COMMITTED = "not_committed"
    INDETERMINATE = "indeterminate"
    COMMITTED = "committed"


class PersistenceFailure(OSError):
    """A commit failed, and the failure says what survived.

    A storage failure is not one thing, and the three cases need three
    different responses:

    * a write that never reached the file leaves the board untouched, and
      the retry is safe;
    * a write that reached the file but was not made durable leaves the
      commit in an unknown state, because a restore may replay it or may
      not;
    * a commit that is durable but was never published leaves the live board
      behind the log.

    It is an `OSError` because it is a storage failure, and a caller that
    already catches `OSError` keeps working.
    """

    outcome: CommitOutcome = CommitOutcome.NOT_COMMITTED

    def __init__(self, message: str, *, seq: int | None = None) -> None:
        super().__init__(message)
        self.seq = seq


class CommitNotPersisted(PersistenceFailure):
    """Nothing durable was written, so the commit did not happen.

    The retry is safe: the board and the log are exactly as they were.
    """

    outcome = CommitOutcome.NOT_COMMITTED


class CommitIndeterminate(PersistenceFailure):
    """The record was written but not made durable.

    The commit may or may not survive a crash, and a blind retry would
    write a second batch at the same sequence and make the log
    unreplayable. The right response is to restart and read.
    """

    outcome = CommitOutcome.INDETERMINATE


class CommitUnpublished(PersistenceFailure):
    """The commit is durable, but the live board was never advanced to it.

    The value is in the log and a restore will find it. The caller must not
    resend it: the live board is behind, so a resend would reuse the
    sequence the durable commit already holds.
    """

    outcome = CommitOutcome.COMMITTED


class PersistencePoisoned(PersistenceFailure):
    """The process refuses further writes because the state is ambiguous.

    After an indeterminate or an unpublished commit the live board is behind
    the log, so a retry would reuse a sequence the log already holds. The
    process stops writing rather than corrupt the log.
    """

    outcome = CommitOutcome.INDETERMINATE


class IdempotencyConflictError(RuntimeError):
    """An idempotency key was reused for a different request.

    The key names a request, so a second request under the same key is a
    different request that happens to carry the same name. Answering it
    with the first turn's identity would hide the difference, so it is
    refused instead.

    It is not a `ValueError`, because a `ValueError` on the agent
    boundary means the request was malformed, and this request is
    well-formed and contradictory.
    """

    def __init__(self, idempotency_key: str, *, reason: str = "payload_mismatch") -> None:
        super().__init__(
            f"the idempotency key {idempotency_key!r} was already used for a different request"
        )
        self.idempotency_key = idempotency_key
        self.reason = reason


class ErrorKind(StrEnum):
    """The class of a turn failure."""

    STALE_SEQ = "stale_seq"
    VALIDATION_REJECTED = "validation_rejected"
    CONFLICT = "conflict"
    IDEMPOTENCY_CONFLICT = "idempotency_conflict"
    ROUTE_UNAVAILABLE = "route_unavailable"
    INFERENCE_FAILED = "inference_failed"
    TRANSPORT_FAILED = "transport_failed"
    WORKER_FAILED = "worker_failed"
    PERSISTENCE_FAILED = "persistence_failed"
    COMMIT_INDETERMINATE = "commit_indeterminate"
    COMMIT_UNPUBLISHED = "commit_unpublished"
    INTERNAL = "internal"


class TurnError(BaseModel):
    """One failure inside a turn.

    The retryable flag says whether repeating the same request could succeed.
    A stale write is retryable because the caller can re-read the board and
    submit again; a rejected delta is not, because the payload itself was
    refused.
    """

    model_config = ConfigDict(extra="forbid")

    kind: ErrorKind
    message: str
    retryable: bool = False
    current_seq: int | None = None
    details: dict[str, str] = Field(default_factory=dict)


def worker_error(role: str, message: str) -> TurnError:
    """Build an error for a worker branch that failed."""
    return TurnError(
        kind=ErrorKind.WORKER_FAILED,
        message=f"{role}: {message}",
        retryable=True,
    )


def _refusal_details(error: Exception) -> dict[str, str]:
    """Return the machine-readable fields a refusal carries, if it has any.

    A refusal names its reason, and often the operation and the key it
    refused. Those travel with the error, so a caller can branch on the
    reason instead of parsing the message.
    """
    details: dict[str, str] = {}
    reason = getattr(error, "reason", None)
    if reason:
        details["reason"] = str(reason)
    for field in ("op", "key"):
        value = getattr(error, field, None)
        if value:
            details[field] = str(value)
    for field in ("expected_seq", "current_seq"):
        value = getattr(error, field, None)
        if value is not None:
            details[field] = str(value)
    return details


def _persistence_details(error: PersistenceFailure) -> dict[str, str]:
    """Return the machine-readable fields a persistence failure carries."""
    details = {"outcome": str(error.outcome)}
    if error.seq is not None:
        details["seq"] = str(error.seq)
    return details


def classify_error(error: Exception, *, current_seq: int | None = None) -> TurnError:
    """Map an exception to a structured error.

    The classification is deliberately conservative: an unrecognised failure
    is reported as internal and not retryable, so a caller never retries a
    failure it does not understand.
    """
    from platos_engine.gatekeeper import GatekeeperError
    from platos_engine.inference import InferenceError

    text = str(error)
    if isinstance(error, IdempotencyConflictError):
        return TurnError(
            kind=ErrorKind.IDEMPOTENCY_CONFLICT,
            message=text,
            retryable=False,
            current_seq=current_seq,
            details={
                "idempotency_key": error.idempotency_key,
                "reason": error.reason,
            },
        )
    if isinstance(error, PersistenceFailure):
        details = _persistence_details(error)
        if isinstance(error, PersistencePoisoned):
            details["reason"] = "poisoned"
            return TurnError(
                kind=ErrorKind.COMMIT_INDETERMINATE,
                message=text,
                retryable=False,
                current_seq=current_seq,
                details=details,
            )
        if isinstance(error, CommitIndeterminate):
            return TurnError(
                kind=ErrorKind.COMMIT_INDETERMINATE,
                message=text,
                retryable=False,
                current_seq=current_seq,
                details=details,
            )
        if isinstance(error, CommitUnpublished):
            return TurnError(
                kind=ErrorKind.COMMIT_UNPUBLISHED,
                message=text,
                retryable=False,
                current_seq=current_seq,
                details=details,
            )
        return TurnError(
            kind=ErrorKind.PERSISTENCE_FAILED,
            message=text,
            retryable=True,
            current_seq=current_seq,
            details=details,
        )
    if isinstance(error, GatekeeperError):
        details = _refusal_details(error)
        if "stale delta" in text:
            return TurnError(
                kind=ErrorKind.STALE_SEQ,
                message=text,
                retryable=True,
                current_seq=current_seq,
                details=details,
            )
        if "conflicting proposals" in text:
            return TurnError(
                kind=ErrorKind.CONFLICT,
                message=text,
                retryable=False,
                current_seq=current_seq,
                details=details,
            )
        return TurnError(
            kind=ErrorKind.VALIDATION_REJECTED,
            message=text,
            retryable=False,
            current_seq=current_seq,
            details=details,
        )
    if isinstance(error, InferenceError):
        return TurnError(
            kind=ErrorKind.INFERENCE_FAILED,
            message=text,
            retryable=True,
            current_seq=current_seq,
        )
    if isinstance(error, EngineError):
        return TurnError(
            kind=ErrorKind.ROUTE_UNAVAILABLE,
            message=text,
            retryable=False,
            current_seq=current_seq,
        )
    return TurnError(
        kind=ErrorKind.INTERNAL,
        message=f"{type(error).__name__}: {text[:400]}",
        retryable=False,
        current_seq=current_seq,
    )
