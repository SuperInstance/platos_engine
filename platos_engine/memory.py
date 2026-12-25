"""A durable-memory route: the seam's first route that writes.

The route records a note on the authoritative board, and reads one back. It
is the first handler the route seam has run that proposes anything, and it
is written for that reason: everything the seam knows about a writing route
has to hold here.

Five rules keep it honest:

* **It writes through the Gatekeeper.** One proposal, one delta, the same
  validation, the same freshness check, the same atomic publish as a worker
  proposal. The route gets no second write path.
* **It writes as itself.** The proposal is stamped with the route's own
  name, and the engine refuses a route that stamps anything else.
* **It writes against the sequence it read.** A board that advanced in
  between is a stale write, and a stale write is refused rather than rebased.
* **It never guesses the value.** A value asked for as JSON and is not JSON
  is refused; it is never silently stored as a string. The two separators
  say which one is meant.
* **It keeps no state of its own.** Everything it needs is on the board or
  in the configuration, so a restart loses nothing. A retried turn writes
  the same key, so the board ends up with one note.

It writes to the notes section, with the board's existing note op. A
dedicated op was considered and rejected: the op vocabulary is persisted in
the write-ahead log and in the snapshots, so a new op would make a board
written by this core unreadable by an older one.
"""

from __future__ import annotations

import json
import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from platos_engine.errors import ErrorKind, TurnError
from platos_engine.router import RoutingDecision
from platos_engine.routes import RouteOutcome, strip_route_prefix
from platos_engine.state import Blackboard, Delta, DeltaProposal, DeltaSource

#: The board's key pattern, the same one the Gatekeeper's proposals use.
KEY_PATTERN = re.compile(r"^[a-z][a-z0-9_.-]{0,63}$")

#: The op the route writes with, and the section it writes to.
OP: Literal["add_constraint_note"] = "add_constraint_note"
SECTION = "notes"

#: The note every answer carries.
NOTE = (
    "The board write is durable once its batch is in the write-ahead log and the log has "
    "been made durable, which happens before the board is published. The answer is not "
    "durable: no turn registry survives a restart, so a retry re-runs the route and "
    "writes the same key again. A note is a note on the board, not a store of its own."
)

#: The closed status vocabulary.
STATUSES = ("attempted", "recorded", "refused", "read")


class _Request(BaseModel):
    """What the turn asked for, once it has been read."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["write", "read"]
    key: str
    value: Any = None
    value_type: str | None = None
    reason: str | None = None
    message: str | None = None


def _json_type(value: Any) -> str:
    """Return the JSON type name of a value."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, dict):
        return "object"
    if isinstance(value, (list, tuple)):
        return "array"
    return "unknown"


def _parse_json(text: str) -> tuple[Any, str | None]:
    """Return the parsed value, or None and the reason it could not be read."""
    try:
        value = json.loads(text, parse_constant=_reject_constant)
    except json.JSONDecodeError:
        return None, "invalid_json"
    except ValueError:
        return None, "invalid_json"
    return value, None


def _reject_constant(name: str) -> Any:
    """Refuse the non-finite constants JSON allows by default."""
    raise ValueError(f"{name} is not a finite number")


def _parse(text: str, *, readback: bool, json_values: bool) -> _Request:
    """Read the turn.

    The separators are explicit. A value with no separator is a read, and a
    value that is asked for as JSON and is not JSON is refused rather than
    stored as a string: the route does not guess which one was meant.
    """
    parts = text.split(maxsplit=1)
    if not parts:
        return _Request(kind="read", key="", reason="bad_syntax", message="remember needs a key")
    key = parts[0]
    if not KEY_PATTERN.match(key):
        return _Request(
            kind="write",
            key=key,
            reason="invalid_key",
            message=f"a board key matches {KEY_PATTERN.pattern}",
        )
    tail = parts[1].strip() if len(parts) > 1 else ""
    if not tail:
        if not readback:
            return _Request(
                kind="read",
                key=key,
                reason="readback_disabled",
                message="this route does not read notes back",
            )
        return _Request(kind="read", key=key)
    if tail.startswith(":="):
        if not json_values:
            return _Request(
                kind="write",
                key=key,
                reason="json_disabled",
                message="this route stores strings only",
            )
        value_text = tail[2:].strip()
        if not value_text:
            return _Request(
                kind="write", key=key, reason="empty_value", message="the value is empty"
            )
        value, reason = _parse_json(value_text)
        if reason:
            return _Request(
                kind="write",
                key=key,
                reason=reason,
                message="the value was asked for as JSON and is not JSON",
            )
        return _Request(kind="write", key=key, value=value, value_type=_json_type(value))
    if tail.startswith("="):
        value_text = tail[1:].strip()
        if not value_text:
            return _Request(
                kind="write", key=key, reason="empty_value", message="the value is empty"
            )
        return _Request(kind="write", key=key, value=value_text, value_type="string")
    return _Request(
        kind="write",
        key=key,
        reason="bad_syntax",
        message="expected '=' for a string or ':=' for a JSON value",
    )


class MemoryHandler:
    """A route that records a durable note on the board.

    The prefix is the text the selecting rule matches on, and it is stripped
    from the turn before the request is read. The rule's prefix wins; the
    handler's own prefix is only a fallback for a route selected by a rule
    that does not match on the turn text.
    """

    name = "memory"

    def __init__(
        self,
        *,
        prefix: str = "remember ",
        readback: bool = True,
        json_values: bool = True,
    ) -> None:
        self.prefix = prefix
        self.readback = readback
        self.json_values = json_values

    async def run(
        self,
        turn: str,
        snapshot: Blackboard,
        decision: RoutingDecision,
    ) -> RouteOutcome:
        """Propose one note, or read one back."""
        request = self._request(turn, decision)
        if request.reason is not None:
            return RouteOutcome(
                answer=self._answer(request, decision, committed=None, refusal=None),
                errors=(
                    TurnError(
                        kind=ErrorKind.VALIDATION_REJECTED,
                        message=request.message or "the request was refused",
                        retryable=False,
                        details={"reason": request.reason, "key": request.key},
                    ),
                ),
            )
        if request.kind == "read":
            return RouteOutcome(answer=self._read_answer(request, snapshot))
        proposal = DeltaProposal(
            source=DeltaSource.AGENT,
            agent_id=self.name,
            op=OP,
            key=request.key,
            value=request.value,
            expected_seq=snapshot.seq,
        )
        return RouteOutcome(
            proposals=(proposal,),
            answer=self._answer(request, decision, committed=None, refusal=None),
        )

    async def report_outcome(
        self,
        turn: str,
        snapshot: Blackboard,
        decision: RoutingDecision,
        committed: tuple[Delta, ...],
        errors: tuple[TurnError, ...],
    ) -> str | None:
        """Say what happened to the note.

        The handler could not know this when it answered: the engine commits
        a route's proposals after the handler returns.
        """
        request = self._request(turn, decision)
        if request.kind != "write" or request.reason is not None:
            return None
        refusal = None
        if errors:
            failure = errors[-1]
            refusal = {
                "reason": failure.details.get("reason", "rejected"),
                "by": "gatekeeper",
                "message": failure.message,
            }
        return self._answer(request, decision, committed=committed, refusal=refusal)

    def _request(self, turn: str, decision: RoutingDecision) -> _Request:
        """Read the turn into a request."""
        text = strip_route_prefix(turn, decision, self.prefix).strip()
        return _parse(text, readback=self.readback, json_values=self.json_values)

    def _read_answer(self, request: _Request, snapshot: Blackboard) -> str:
        """Answer a read of one stored note."""
        found = request.key in snapshot.notes
        value = snapshot.notes.get(request.key)
        payload = {
            "route": "memory",
            "status": "read",
            "key": request.key,
            "op": OP,
            "section": SECTION,
            "found": found,
            "value": value,
            "value_type": _json_type(value) if found else None,
            "base_seq": snapshot.seq,
            "committed_seq": None,
            "applied": None,
            "refusal": None,
            "note": NOTE,
        }
        return json.dumps(payload, indent=2, sort_keys=True, default=str)

    def _answer(
        self,
        request: _Request,
        decision: RoutingDecision,
        *,
        committed: tuple[Delta, ...] | None,
        refusal: dict[str, Any] | None,
    ) -> str:
        """Answer with what the turn asked for and what became of it."""
        if request.reason is not None:
            status = "refused"
            refusal = {
                "reason": request.reason,
                "by": "route",
                "message": request.message or "the request was refused",
            }
        elif committed:
            status = "recorded"
        elif refusal is not None:
            status = "refused"
        else:
            status = "attempted"
        payload = {
            "route": "memory",
            "status": status,
            "key": request.key,
            "op": OP,
            "section": SECTION,
            "value": request.value,
            "value_type": request.value_type,
            "base_seq": decision.base_seq,
            "committed_seq": committed[0].seq if committed else None,
            "applied": committed[0].applied if committed else None,
            "refusal": refusal,
            "note": NOTE,
        }
        return json.dumps(payload, indent=2, sort_keys=True, default=str)
