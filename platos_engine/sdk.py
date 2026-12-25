"""A transport-agnostic facade for agent callers.

The engine is written for an in-process Python caller. A front-end that runs
in another process, another language, or another framework needs three things
this module provides:

* data in, data out, with no asyncio objects or live board references in the
  return values;
* a stable identity for a turn, so a caller can start work and collect the
  outcome later;
* structured errors that say whether retrying could help and what the board
  sequence is now.

Everything the caller can do still goes through the same Gatekeeper. This
module does not add a second write path, and it never lets a caller choose
provenance: the source and agent id are assigned here, from the identity the
front-end authenticated.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections import deque
from dataclasses import dataclass
from functools import partial
from typing import Any

from pydantic import ValidationError

from platos_engine.engine import Engine, TurnHandle
from platos_engine.errors import (
    ErrorKind,
    IdempotencyConflictError,
    PersistenceFailure,
    TurnError,
    classify_error,
)
from platos_engine.gatekeeper import Gatekeeper, GatekeeperError
from platos_engine.protocol import (
    PROTOCOL_VERSION,
    Envelope,
    ErrorCode,
    ProposeDeltaResponse,
    ReadDiffResponse,
    ReadStateResponse,
    ReadTurnResponse,
    Retryability,
    SubmitTurnResponse,
    SubscribeResponse,
    WireError,
)
from platos_engine.state import Blackboard, DeltaProposal, DeltaSource

_SECTION_KEYS = ("facts", "sim_results", "open_questions", "notes")

#: How many idempotency keys are remembered. The cache is per process, so it
#: is bounded rather than allowed to grow for the life of a server.
_IDEMPOTENT_CACHE_LIMIT = 64

#: How many turns are remembered. A turn that is still running is never
#: forgotten: the engine holds it until it completes, so forgetting it
#: would make the outcome unreadable while its writes still land on the
#: board.
_TURN_REGISTRY_LIMIT = 256

#: How many forgotten turn ids are remembered, so that a turn that was
#: forgotten can be told from one that never existed.
_EXPIRED_TURN_LIMIT = 256


@dataclass(frozen=True)
class _IdempotentEntry:
    """What an idempotency key is bound to, and the answer it was given."""

    fingerprint: str
    response: SubmitTurnResponse


@dataclass(frozen=True)
class _InFlight:
    """A key that is being acted on right now.

    The task is the turn's submission. A caller that arrives while it is
    running waits for it rather than starting a second turn.
    """

    fingerprint: str
    task: asyncio.Task[SubmitTurnResponse]


def _fingerprint(text: str, agent_id: str | None) -> str:
    """Return the digest of the request an idempotency key is bound to.

    A key names a request, so the same key under a different request is a
    conflict rather than a replay. The digest is of the request — the
    text and the agent that sent it — and not of the key, because the key
    is what is being looked up.
    """
    canonical = json.dumps(
        {"v": PROTOCOL_VERSION, "agent_id": agent_id, "text": text},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _submission(handle: TurnHandle) -> SubmitTurnResponse:
    """Return the wire answer for a turn that has just started."""
    return SubmitTurnResponse(
        turn_id=handle.turn_id,
        status="running",
        action=handle.decision.action,
        rule=handle.decision.rule,
        base_seq=handle.decision.base_seq,
        filler_phrase=handle.filler_phrase,
    )


def _to_wire(error: TurnError) -> WireError:
    """Convert a core turn error into its wire form."""
    return WireError(
        code=_wire_code(error.kind),
        retryable=Retryability.RETRYABLE if error.retryable else Retryability.TERMINAL,
        message=error.message,
        details=dict(error.details),
        current_seq=error.current_seq,
    )


def _wire_code(kind: ErrorKind) -> ErrorCode:
    """Map a core error kind onto a wire error code."""
    mapping = {
        ErrorKind.STALE_SEQ: ErrorCode.STALE_SEQ,
        ErrorKind.VALIDATION_REJECTED: ErrorCode.VALIDATION_REJECTED,
        ErrorKind.CONFLICT: ErrorCode.CONFLICT,
        ErrorKind.IDEMPOTENCY_CONFLICT: ErrorCode.IDEMPOTENCY_CONFLICT,
        ErrorKind.ROUTE_UNAVAILABLE: ErrorCode.ROUTE_UNAVAILABLE,
        ErrorKind.INFERENCE_FAILED: ErrorCode.INFERENCE_FAILED,
        ErrorKind.TRANSPORT_FAILED: ErrorCode.TRANSPORT_FAILED,
        ErrorKind.WORKER_FAILED: ErrorCode.INFERENCE_FAILED,
        ErrorKind.PERSISTENCE_FAILED: ErrorCode.PERSISTENCE_FAILED,
        ErrorKind.COMMIT_INDETERMINATE: ErrorCode.COMMIT_INDETERMINATE,
        ErrorKind.COMMIT_UNPUBLISHED: ErrorCode.COMMIT_UNPUBLISHED,
        ErrorKind.INTERNAL: ErrorCode.INTERNAL,
    }
    return mapping.get(kind, ErrorCode.INTERNAL)


def core_tool_specs() -> list[dict[str, Any]]:
    """Return the tool definitions for an MCP or function-calling front-end.

    The definitions are a property of the core, not of an engine, so they can
    be read without building one. A stand-in for the core publishes the contract
    the core publishes, rather than a hand-written copy of it that can drift
    from the core without anyone noticing.
    """
    return [
        {
            "name": "submit_turn",
            "description": (
                "Start a turn against the shared blackboard. Returns a turn id and the "
                "routing decision; the answer is collected later with read_turn."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": "The user turn."},
                    "idempotency_key": {
                        "type": ["string", "null"],
                        "description": (
                            "Optional key. Repeating a submit with the same key returns the "
                            "same turn instead of starting another one."
                        ),
                    },
                },
                "required": ["text"],
                "additionalProperties": False,
            },
        },
        {
            "name": "read_state",
            "description": (
                "Read the whole authoritative board: mission, facts, simulation results, "
                "open questions, notes, and bounded delta history."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            },
        },
        {
            "name": "read_diff",
            "description": (
                "Read the bounded state projection used to build model prompts, with "
                "explicit omission counts and a completeness flag."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "max_items_per_section": {"type": "integer", "minimum": 0},
                    "max_recent_deltas": {"type": "integer", "minimum": 0},
                    "max_chars": {"type": "integer", "minimum": 128},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "propose_delta",
            "description": (
                "Propose one structured change to the shared blackboard. The expected_seq "
                "must be the board sequence that was read. Provenance is assigned by the "
                "core and cannot be supplied."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "op": {
                        "type": "string",
                        "enum": [
                            "set_fact",
                            "add_constraint_note",
                            "record_sim_result",
                            "set_open_question",
                        ],
                    },
                    "key": {"type": "string"},
                    "value": {},
                    "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                    "evidence_ref": {"type": ["string", "null"]},
                    "expected_seq": {
                        "type": "integer",
                        "minimum": 0,
                        "description": (
                            "The board sequence that was read. The core rejects the "
                            "proposal if the board has advanced since."
                        ),
                    },
                },
                "required": ["op", "key", "value", "expected_seq"],
                "additionalProperties": False,
            },
        },
        {
            "name": "read_turn",
            "description": "Collect the settled outcome of a turn started by submit_turn.",
            "inputSchema": {
                "type": "object",
                "properties": {"turn_id": {"type": "string"}},
                "required": ["turn_id"],
                "additionalProperties": False,
            },
        },
    ]


class PlatoSDK:
    """One object an agent-facing front-end calls."""

    def __init__(
        self,
        *,
        engine: Engine,
        gatekeeper: Gatekeeper,
        board: Blackboard,
        session_id: str = "default",
    ) -> None:
        self.engine = engine
        self.gatekeeper = gatekeeper
        self.board = board
        self.session_id = session_id
        self._turns: dict[str, TurnHandle] = {}
        self._turn_order: list[str] = []
        self._expired_turns: deque[str] = deque(maxlen=_EXPIRED_TURN_LIMIT)
        self._idempotent: dict[str, _IdempotentEntry] = {}
        self._in_flight: dict[str, _InFlight] = {}
        self._owners: set[asyncio.Task[SubmitTurnResponse]] = set()

    async def submit_turn(
        self,
        text: str,
        *,
        agent_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> SubmitTurnResponse:
        """Start a turn and return immediately with its identity and decision.

        A repeated key returns the same turn, whether the repeat arrives
        after the first call finished or while it is still running: the
        second caller waits for the first rather than starting a second
        turn.

        A repeated key under a *different* request is refused. The key
        names the request, so this is a different request that happens to
        carry the same name, and answering it with the first turn's
        identity would hide the difference.

        A key that is blank is no key at all: it is not remembered, and it
        does not bind a request.
        """
        key = idempotency_key.strip() if idempotency_key is not None else ""
        if not key:
            handle = await self.engine.start_turn(text)
            self._remember_turn(handle)
            return _submission(handle)

        fingerprint = _fingerprint(text, agent_id)
        settled = self._idempotent.get(key)
        if settled is not None:
            if settled.fingerprint != fingerprint:
                raise IdempotencyConflictError(key)
            return settled.response

        in_flight = self._in_flight.get(key)
        if in_flight is not None:
            if in_flight.fingerprint != fingerprint:
                raise IdempotencyConflictError(key)
            return await asyncio.shield(in_flight.task)

        # The key is taken before anything is awaited, so a caller that
        # arrives now waits for this one instead of starting a second
        # turn. The turn is started in its own task, so a caller that
        # gives up does not cancel the turn the other callers are waiting
        # for.
        task = asyncio.create_task(self._submit_once(text, key, fingerprint))
        self._in_flight[key] = _InFlight(fingerprint, task)
        self._owners.add(task)
        task.add_done_callback(partial(self._submit_finished, key=key))
        return await asyncio.shield(task)

    async def _submit_once(
        self,
        text: str,
        key: str,
        fingerprint: str,
    ) -> SubmitTurnResponse:
        """Start one turn, and record what the key was given."""
        handle = await self.engine.start_turn(text)
        self._remember_turn(handle)
        response = _submission(handle)
        self._idempotent[key] = _IdempotentEntry(fingerprint, response)
        self._trim_idempotent_cache()
        return response

    def _submit_finished(self, task: asyncio.Task[SubmitTurnResponse], *, key: str) -> None:
        """Release the key, and make sure a failure is not reported twice."""
        self._owners.discard(task)
        entry = self._in_flight.get(key)
        if entry is not None and entry.task is task:
            del self._in_flight[key]
        if not task.cancelled():
            # The failure is delivered to the callers that await the task.
            # Reading it here keeps a failure nobody awaited from being
            # reported as an unhandled task exception.
            task.exception()

    def _trim_idempotent_cache(self) -> None:
        """Forget the oldest keys, so the cache does not grow for the life of a server."""
        while len(self._idempotent) > _IDEMPOTENT_CACHE_LIMIT:
            oldest = next(iter(self._idempotent))
            del self._idempotent[oldest]

    def _remember_turn(self, handle: TurnHandle) -> None:
        """Keep the handle, so the turn's outcome can be collected later."""
        self._turns[handle.turn_id] = handle
        self._turn_order.append(handle.turn_id)
        self._forget_settled_turns()

    def _forget_settled_turns(self) -> None:
        """Forget the oldest settled turns, and remember that they were forgotten.

        A turn that is still running is never forgotten. The engine holds
        it until it completes, so forgetting it would make the outcome
        unreadable while its writes still land on the board.
        """
        while len(self._turns) > _TURN_REGISTRY_LIMIT:
            for index, turn_id in enumerate(self._turn_order):
                handle = self._turns.get(turn_id)
                if handle is None:
                    self._turn_order.pop(index)
                    continue
                if handle.task.done():
                    self._turn_order.pop(index)
                    del self._turns[turn_id]
                    self._expired_turns.append(turn_id)
                    break
            else:
                return

    def read_state(self) -> ReadStateResponse:
        """Read the whole authoritative board, not the bounded projection."""
        board = self.gatekeeper.snapshot(self.board)
        return ReadStateResponse(
            session_id=self.session_id,
            seq=board.seq,
            mission=board.mission.model_dump(mode="json"),
            facts=board.facts,
            sim_results=board.sim_results,
            open_questions=board.open_questions,
            notes=board.notes,
            history=[delta.model_dump(mode="json") for delta in board.history],
            complete=True,
        )

    def read_diff(
        self,
        *,
        max_items_per_section: int = 20,
        max_recent_deltas: int = 5,
        max_chars: int = 12000,
    ) -> ReadDiffResponse:
        """Read the bounded projection, with an explicit completeness flag."""
        board = self.gatekeeper.snapshot(self.board)
        payload = json.loads(
            board.render_state_diff(
                max_items_per_section=max_items_per_section,
                max_recent_deltas=max_recent_deltas,
                max_chars=max_chars,
            )
        )
        omitted = payload.get("omitted", {})
        return ReadDiffResponse(
            seq=payload["seq"],
            projected={key: payload.get(key, {}) for key in _SECTION_KEYS},
            recent_deltas=payload.get("recent_deltas", []),
            omitted=omitted,
            complete=not any(omitted.values()),
        )

    async def propose_delta(
        self,
        proposal: dict[str, Any],
        *,
        agent_id: str,
    ) -> ProposeDeltaResponse:
        """Commit a delta proposed by an agent peer.

        The caller supplies the proposal body and the sequence it read. The
        source and agent id are assigned here, so a caller cannot impersonate
        another worker.
        """
        body = dict(proposal)
        for reserved in ("source", "agent_id"):
            if reserved in body:
                return ProposeDeltaResponse(
                    status="rejected",
                    error=WireError(
                        code=ErrorCode.INVALID_REQUEST,
                        retryable=Retryability.TERMINAL,
                        message=f"'{reserved}' is assigned by the core and cannot be supplied",
                    ),
                )
        body["source"] = DeltaSource.AGENT
        body["agent_id"] = agent_id
        try:
            parsed = DeltaProposal.model_validate(body)
        except ValidationError as error:
            return ProposeDeltaResponse(
                status="rejected",
                error=WireError(
                    code=ErrorCode.INVALID_REQUEST,
                    retryable=Retryability.TERMINAL,
                    message=str(error)[:400],
                ),
            )
        try:
            report = await self.gatekeeper.commit_many_reported_async(self.board, [parsed])
        except GatekeeperError as error:
            return ProposeDeltaResponse(
                status="rejected",
                error=_to_wire(classify_error(error, current_seq=self.board.seq)),
            )
        except PersistenceFailure as error:
            # The commit's outcome is in the error, not in the status: the
            # status says the write did not produce a delta, and the error
            # says whether the commit happened, is in an unknown state, or
            # stands without the board having been advanced to it.
            return ProposeDeltaResponse(
                status="rejected",
                error=_to_wire(classify_error(error, current_seq=self.board.seq)),
            )
        delta = report.committed[0]
        return ProposeDeltaResponse(
            status="committed",
            seq=delta.seq,
            applied=delta.applied,
            delta=delta.model_dump(mode="json"),
            warnings=list(report.warnings),
        )

    async def subscribe(
        self,
        *,
        after_seq: int = 0,
        wait: bool = False,
        timeout_ms: int = 0,
        poll_interval_ms: int = 250,
    ) -> SubscribeResponse:
        """Wait for the board to advance past a sequence, by polling.

        The core has no push. Nothing calls back when the board changes, and
        a front-end in another process cannot hold a subscription here. The
        honest implementation reads the board sequence on an interval, and
        the answer says which it was.

        A wait is always bounded: a caller that asks to wait has to say for
        how long, so no call can block forever.
        """
        if after_seq < 0:
            raise ValueError("the sequence to wait past cannot be negative")
        if poll_interval_ms < 0:
            raise ValueError("the poll interval cannot be negative")
        if timeout_ms < 0:
            raise ValueError("the timeout cannot be negative")
        if wait and timeout_ms < 1:
            raise ValueError("a wait needs a timeout of at least one millisecond")
        if wait and poll_interval_ms < 1:
            raise ValueError("a wait needs a poll interval of at least one millisecond")
        if not isinstance(wait, bool):
            raise ValueError("'wait' must be a boolean")

        seq = self.board.seq
        if not wait:
            return SubscribeResponse(
                seq=seq,
                from_seq=after_seq,
                advanced=seq > after_seq,
                polls=0,
                timed_out=False,
            )

        loop = asyncio.get_running_loop()
        deadline = loop.time() + (timeout_ms / 1000)
        polls = 0
        while True:
            await asyncio.sleep(poll_interval_ms / 1000)
            polls += 1
            seq = self.board.seq
            if seq > after_seq:
                return SubscribeResponse(
                    seq=seq,
                    from_seq=after_seq,
                    advanced=True,
                    polls=polls,
                    timed_out=False,
                )
            if loop.time() >= deadline:
                return SubscribeResponse(
                    seq=seq,
                    from_seq=after_seq,
                    advanced=False,
                    polls=polls,
                    timed_out=True,
                )

    async def read_turn(self, turn_id: str) -> ReadTurnResponse:
        """Collect the settled outcome of a turn started through this facade.

        The wait is shielded: a caller that gives up does not cancel the
        turn, because the turn's writes still land on the board.
        """
        handle = self._turns.get(turn_id)
        if handle is None:
            return self._missing_turn(turn_id)
        result = await asyncio.shield(handle.task)
        return ReadTurnResponse(
            turn_id=turn_id,
            status="completed" if not result.errors else "failed",
            answer=result.answer,
            committed=[delta.model_dump(mode="json") for delta in result.committed],
            errors=[_to_wire(error) for error in result.errors],
            warnings=list(result.warnings),
            final_seq=self.board.seq,
        )

    def _missing_turn(self, turn_id: str) -> ReadTurnResponse:
        """Answer for a turn this facade does not hold.

        A turn that was forgotten is told apart from one that never
        existed: the first was real, and its outcome is simply no longer
        available.
        """
        if turn_id in self._expired_turns:
            return ReadTurnResponse(
                turn_id=turn_id,
                status="expired",
                final_seq=self.board.seq,
                errors=[
                    WireError(
                        code=ErrorCode.NOT_FOUND,
                        retryable=Retryability.TERMINAL,
                        message=(
                            f"the turn with id '{turn_id}' was collected and forgotten, so its "
                            "outcome is no longer available"
                        ),
                        details={"reason": "expired"},
                    )
                ],
            )
        return ReadTurnResponse(
            turn_id=turn_id,
            status="unknown",
            final_seq=self.board.seq,
            errors=[
                WireError(
                    code=ErrorCode.NOT_FOUND,
                    retryable=Retryability.TERMINAL,
                    message=f"no turn with id '{turn_id}' is known to this session",
                )
            ],
        )

    def tool_specs(self) -> list[dict[str, Any]]:
        """Return tool definitions for an MCP or function-calling front-end."""
        return core_tool_specs()

    async def dispatch(self, envelope: Envelope) -> Envelope:
        """Handle one request envelope and return one response or error envelope."""
        if envelope.v != PROTOCOL_VERSION:
            return _error_envelope(
                envelope,
                WireError(
                    code=ErrorCode.UNSUPPORTED_VERSION,
                    retryable=Retryability.TERMINAL,
                    message=f"protocol version '{envelope.v}' is not supported",
                ),
            )
        if envelope.kind != "request":
            return _error_envelope(
                envelope,
                WireError(
                    code=ErrorCode.INVALID_REQUEST,
                    retryable=Retryability.TERMINAL,
                    message="only request envelopes can be dispatched",
                ),
            )
        op = envelope.op
        payload = envelope.payload
        body: (
            SubmitTurnResponse
            | ReadStateResponse
            | ReadDiffResponse
            | ProposeDeltaResponse
            | SubscribeResponse
            | ReadTurnResponse
        )
        try:
            if op == "submit_turn":
                body = await self.submit_turn(
                    str(payload.get("text", "")),
                    agent_id=envelope.agent_id,
                    idempotency_key=envelope.idempotency_key or payload.get("idempotency_key"),
                )
            elif op == "read_state":
                body = self.read_state()
            elif op == "read_diff":
                body = self.read_diff(
                    max_items_per_section=int(payload.get("max_items_per_section", 20)),
                    max_recent_deltas=int(payload.get("max_recent_deltas", 5)),
                    max_chars=int(payload.get("max_chars", 12000)),
                )
            elif op == "propose_delta":
                body = await self.propose_delta(
                    _proposal_from(payload),
                    agent_id=envelope.agent_id or "agent",
                )
            elif op == "subscribe":
                body = await self.subscribe(
                    after_seq=int(payload.get("after_seq", 0)),
                    wait=payload.get("wait", False),
                    timeout_ms=int(payload.get("timeout_ms", 0)),
                    poll_interval_ms=int(payload.get("poll_interval_ms", 250)),
                )
            elif op == "read_turn":
                body = await self.read_turn(str(payload.get("turn_id", "")))
            else:
                return _error_envelope(
                    envelope,
                    WireError(
                        code=ErrorCode.INVALID_REQUEST,
                        retryable=Retryability.TERMINAL,
                        message=f"unknown operation '{op}'",
                    ),
                )
        except ValueError as error:
            return _error_envelope(
                envelope,
                WireError(
                    code=ErrorCode.INVALID_REQUEST,
                    retryable=Retryability.TERMINAL,
                    message=str(error),
                ),
            )
        except Exception as error:
            return _error_envelope(
                envelope,
                _to_wire(classify_error(error, current_seq=self.board.seq)),
            )
        return Envelope(
            v=PROTOCOL_VERSION,
            id=envelope.id,
            kind="response",
            op=op,
            session_id=envelope.session_id or self.session_id,
            agent_id=envelope.agent_id,
            causation_id=envelope.id,
            payload=body.model_dump(mode="json"),
        )


def _proposal_from(payload: dict[str, Any]) -> dict[str, Any]:
    """Read a proposal body from a dispatch payload.

    The proposal may be nested under a "proposal" key or carried directly in
    the payload. Both spellings are accepted so that a front-end generated
    from the tool schema and one generated by hand both work.
    """
    nested = payload.get("proposal")
    if isinstance(nested, dict):
        return dict(nested)
    # The flat spelling is filtered to the known proposal fields, so a
    # forged source or agent id would be dropped rather than refused. The
    # reserved fields are carried through instead, so the core refuses them
    # exactly as it refuses them in the nested spelling: a caller that
    # supplies provenance gets the same answer either way.
    return {
        key: value
        for key, value in payload.items()
        if key
        in (
            "op",
            "key",
            "value",
            "confidence",
            "evidence_ref",
            "expected_seq",
            "source",
            "agent_id",
        )
    }


def _error_envelope(request: Envelope, error: WireError) -> Envelope:
    """Build the error envelope that answers a request."""
    return Envelope(
        v=PROTOCOL_VERSION,
        id=request.id,
        kind="error",
        op=request.op,
        session_id=request.session_id,
        agent_id=request.agent_id,
        causation_id=request.id,
        error=error,
    )
