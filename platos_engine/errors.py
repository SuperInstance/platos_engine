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


class ErrorKind(StrEnum):
    """The class of a turn failure."""

    STALE_SEQ = "stale_seq"
    VALIDATION_REJECTED = "validation_rejected"
    CONFLICT = "conflict"
    ROUTE_UNAVAILABLE = "route_unavailable"
    INFERENCE_FAILED = "inference_failed"
    TRANSPORT_FAILED = "transport_failed"
    WORKER_FAILED = "worker_failed"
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


def classify_error(error: Exception, *, current_seq: int | None = None) -> TurnError:
    """Map an exception to a structured error.

    The classification is deliberately conservative: an unrecognised failure
    is reported as internal and not retryable, so a caller never retries a
    failure it does not understand.
    """
    from platos_engine.gatekeeper import GatekeeperError
    from platos_engine.inference import InferenceError

    text = str(error)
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
