"""Tests for the durable-memory route.

The memory route is the seam's first route that writes, so its guarantees are
worth pinning precisely: it writes through the Gatekeeper and nowhere else,
it writes as itself, it writes against the sequence it read, it never guesses
what a value is, and it keeps no state of its own.
"""

from __future__ import annotations

import asyncio
import json

from platos_engine.engine import Engine, TurnResult
from platos_engine.errors import ErrorKind
from platos_engine.gatekeeper import Gatekeeper
from platos_engine.memory import MemoryHandler
from platos_engine.router import RuleRouter
from platos_engine.routes import RouteRegistry, RouteRule
from platos_engine.state import Blackboard, DeltaProposal, DeltaSource


class _NoModel:
    """A responder that fails if it is ever reached."""

    async def respond(self, turn: str, board: Blackboard) -> str:
        raise AssertionError("the memory route must not reach the responder")


def make_engine(
    board: Blackboard,
    handler: MemoryHandler | None = None,
    *,
    gatekeeper: Gatekeeper | None = None,
    router=None,
) -> Engine:
    registry = RouteRegistry(
        [RouteRule(action="memory", when="prefix", prefix="remember ", requires=["memory"])],
        {"memory": handler or MemoryHandler()},
    )
    return Engine(
        board=board,
        gatekeeper=gatekeeper or Gatekeeper(),
        router=router or RuleRouter(routes=registry),
        responder=_NoModel(),
        routes=registry,
    )


def remember(
    board: Blackboard,
    turn: str,
    *,
    handler: MemoryHandler | None = None,
    gatekeeper: Gatekeeper | None = None,
    router=None,
) -> tuple[TurnResult, dict]:
    engine = make_engine(board, handler, gatekeeper=gatekeeper, router=router)
    result = asyncio.run(engine.process_turn(turn))
    assert result.decision.action == "memory"
    assert result.answer is not None
    return result, json.loads(result.answer)


def test_a_memory_records_a_note_through_the_gatekeeper(board: Blackboard) -> None:
    result, payload = remember(board, "remember thor.power_budget = 65W sustained")
    assert not result.errors
    assert payload["status"] == "recorded"
    assert board.notes["thor.power_budget"] == "65W sustained"
    assert board.seq == 1
    assert result.committed[0].op == "add_constraint_note"


def test_a_memory_writes_as_itself(board: Blackboard) -> None:
    """A route writes as itself, so the audit says who wrote the note."""
    result, _ = remember(board, "remember thor.power_budget = 65W sustained")
    delta = result.committed[0]
    assert delta.agent_id == "memory"
    assert delta.source is DeltaSource.AGENT


def test_a_memory_stores_the_value_verbatim(board: Blackboard) -> None:
    _, payload = remember(board, "remember thor.power_budget = 65W sustained")
    assert payload["value"] == "65W sustained"
    assert payload["value_type"] == "string"
    assert board.notes["thor.power_budget"] == "65W sustained"


def test_a_memory_stores_a_json_value_when_the_turn_asks_for_one(board: Blackboard) -> None:
    _, payload = remember(board, 'remember thor.budget := {"watts": 65}')
    assert payload["value"] == {"watts": 65}
    assert payload["value_type"] == "object"
    assert board.notes["thor.budget"] == {"watts": 65}


def test_a_memory_never_guesses_a_value(board: Blackboard) -> None:
    """A value asked for as JSON and is not JSON is refused, not stored."""
    result, payload = remember(board, "remember thor.budget := soon")
    assert payload["status"] == "refused"
    assert payload["refusal"]["reason"] == "invalid_json"
    assert board.notes == {}
    assert board.seq == 0
    assert result.errors[0].details["reason"] == "invalid_json"


def test_a_memory_refuses_a_key_the_board_could_never_hold(board: Blackboard) -> None:
    result, payload = remember(board, "remember Thor Budget = 65W")
    assert payload["status"] == "refused"
    assert payload["refusal"]["reason"] == "invalid_key"
    assert board.notes == {}


def test_a_memory_refuses_an_empty_value(board: Blackboard) -> None:
    _, payload = remember(board, "remember thor.budget =")
    assert payload["status"] == "refused"
    assert payload["refusal"]["reason"] == "empty_value"
    assert board.notes == {}


def test_a_memory_refuses_a_value_with_no_separator(board: Blackboard) -> None:
    _, payload = remember(board, "remember thor.budget 65W")
    assert payload["status"] == "refused"
    assert payload["refusal"]["reason"] == "bad_syntax"
    assert board.notes == {}


def test_a_memory_stores_the_value_and_not_the_turn(board: Blackboard) -> None:
    _, payload = remember(board, "remember thor.budget = 65W")
    assert payload["value"] == "65W"
    assert board.notes["thor.budget"] == "65W"


def test_a_memory_reports_the_sequence_it_committed(board: Blackboard) -> None:
    _, payload = remember(board, "remember thor.budget = 65W")
    assert payload["status"] == "recorded"
    assert payload["committed_seq"] == 1
    assert payload["applied"] is True
    assert payload["base_seq"] == 0


def test_a_memory_reports_a_refusal_the_gatekeeper_made(board: Blackboard) -> None:
    """A reserved key is refused by the Gatekeeper, and the refusal is reported."""
    result, payload = remember(board, "remember goal = a new goal")
    assert payload["status"] == "refused"
    assert payload["refusal"]["by"] == "gatekeeper"
    assert payload["refusal"]["reason"] == "immutable"
    assert result.errors[0].kind is ErrorKind.VALIDATION_REJECTED
    assert result.errors[0].details["reason"] == "immutable"
    assert board.notes == {}
    assert board.seq == 0


def test_a_memory_refuses_a_stale_write_rather_than_rebasing_it(board: Blackboard) -> None:
    """The board advances between the route's read and its write: the write is refused."""

    class _StalingRouter:
        """A router that commits something, so the route's snapshot goes stale."""

        def __init__(self, registry: RouteRegistry) -> None:
            self.inner = RuleRouter(routes=registry)

        async def route(self, turn, board):
            Gatekeeper().commit(
                board,
                DeltaProposal(
                    source=DeltaSource.AGENT,
                    agent_id="tester",
                    op="set_fact",
                    key="interloper",
                    value=1,
                    expected_seq=board.seq,
                ),
            )
            return await self.inner.route(turn, board)

    registry = RouteRegistry(
        [RouteRule(action="memory", when="prefix", prefix="remember ", requires=["memory"])],
        {"memory": MemoryHandler()},
    )
    result, payload = remember(board, "remember thor.budget = 65W", router=_StalingRouter(registry))
    assert payload["status"] == "refused"
    assert payload["refusal"]["reason"] == "stale_seq"
    assert result.errors[0].kind is ErrorKind.STALE_SEQ
    assert result.errors[0].retryable is True
    assert "thor.budget" not in board.notes


def test_a_memory_reads_a_note_back(board: Blackboard) -> None:
    remember(board, "remember thor.budget = 65W")
    _, payload = remember(board, "remember thor.budget")
    assert payload["status"] == "read"
    assert payload["found"] is True
    assert payload["value"] == "65W"


def test_a_memory_reports_a_note_it_does_not_hold(board: Blackboard) -> None:
    _, payload = remember(board, "remember thor.budget")
    assert payload["status"] == "read"
    assert payload["found"] is False
    assert payload["value"] is None


def test_a_memory_can_be_configured_without_a_readback(board: Blackboard) -> None:
    _, payload = remember(board, "remember thor.budget", handler=MemoryHandler(readback=False))
    assert payload["status"] == "refused"
    assert payload["refusal"]["reason"] == "readback_disabled"


def test_a_memory_can_be_configured_to_store_strings_only(board: Blackboard) -> None:
    _, payload = remember(
        board, "remember thor.budget := 65", handler=MemoryHandler(json_values=False)
    )
    assert payload["status"] == "refused"
    assert payload["refusal"]["reason"] == "json_disabled"


def test_a_memory_costs_no_model_call(board: Blackboard) -> None:
    """The route answers, so the turn never falls through to the responder."""
    result, _ = remember(board, "remember thor.budget = 65W")
    assert result.answer is not None


def test_a_retried_memory_turn_leaves_one_note(board: Blackboard) -> None:
    """A retry writes the same key, so the board holds one note and not two."""
    remember(board, "remember thor.budget = 65W")
    remember(board, "remember thor.budget = 65W")
    assert list(board.notes) == ["thor.budget"]
    assert board.seq == 2
    assert len(board.history) == 2


def test_the_memory_handler_is_installed_by_configuration() -> None:
    from platos_engine.cli import _build_route_registry

    built = _build_route_registry(
        {
            "router": {"rules": [{"action": "memory", "when": "prefix", "prefix": "remember "}]},
            "routes": {"memory": {"enabled": True}},
        },
    )
    assert built is not None
    assert built.handler("memory") is not None
    decision = built.precheck("remember thor.budget = 65W", base_seq=0)
    assert decision is not None
    assert decision.action == "memory"


def test_a_configuration_that_renames_the_prefix_still_parses(board: Blackboard) -> None:
    """The rule's prefix wins, so a renamed command still works."""
    registry = RouteRegistry(
        [RouteRule(action="memory", when="prefix", prefix="!note ")],
        {"memory": MemoryHandler()},
    )
    engine = Engine(
        board=board,
        gatekeeper=Gatekeeper(),
        router=RuleRouter(routes=registry),
        responder=_NoModel(),
        routes=registry,
    )
    result = asyncio.run(engine.process_turn("!note thor.budget = 65W"))
    payload = json.loads(result.answer)
    assert payload["key"] == "thor.budget"
    assert board.notes["thor.budget"] == "65W"
