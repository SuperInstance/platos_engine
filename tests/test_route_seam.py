"""Tests for the guarantees the route seam makes for itself.

The Gatekeeper checks the values a route proposes. The seam makes three
further promises, and this file pins them: a route writes against the
sequence it read, a route writes only as itself, and a route turn is
bounded.

The prefix plumbing is pinned here too. A handler used to strip a prefix it
was given by hand, while the rule that selected it carried its own. A
configuration that renamed the rule's prefix therefore made the handler
parse the wrong text, and nothing said so.
"""

from __future__ import annotations

import asyncio
import json
import warnings

from platos_engine.engine import Engine
from platos_engine.errors import ErrorKind
from platos_engine.gatekeeper import Gatekeeper
from platos_engine.recall import RecallHandler
from platos_engine.router import RuleRouter
from platos_engine.routes import (
    MAX_ROUTE_PROPOSALS,
    RouteOutcome,
    RouteRegistry,
    RouteRule,
    strip_route_prefix,
)
from platos_engine.state import Blackboard, Delta, DeltaProposal, DeltaSource


class _Responder:
    async def respond(self, turn: str, board: Blackboard) -> str:
        return "default answer"


def make_engine(board: Blackboard, registry: RouteRegistry) -> Engine:
    return Engine(
        board=board,
        gatekeeper=Gatekeeper(),
        router=RuleRouter(routes=registry),
        responder=_Responder(),
        routes=registry,
    )


class _Writer:
    """A route that proposes deltas and reports what happened to them."""

    name = "writer"

    def __init__(
        self,
        *,
        agent_id: str = "writer",
        expected_seq: int | None = None,
        proposals: int = 1,
    ) -> None:
        self.agent_id = agent_id
        self.expected_seq = expected_seq
        self.proposals = proposals
        self.reported: tuple[tuple[Delta, ...], tuple] | None = None

    async def run(self, turn, snapshot, decision):
        return RouteOutcome(
            proposals=tuple(
                DeltaProposal(
                    source=DeltaSource.AGENT,
                    agent_id=self.agent_id,
                    op="set_fact",
                    key=f"note_{index}",
                    value=index,
                    expected_seq=(snapshot.seq if self.expected_seq is None else self.expected_seq),
                )
                for index in range(self.proposals)
            ),
            answer="written",
        )

    async def report_outcome(self, turn, snapshot, decision, committed, errors):
        self.reported = (committed, errors)
        return json.dumps(
            {
                "committed": [delta.seq for delta in committed],
                "errors": [error.kind.value for error in errors],
            }
        )


def test_the_rule_prefix_reaches_the_handler(board: Blackboard) -> None:
    """The rule is the single source of truth about the command prefix."""
    seen: list[str] = []

    class _Echo:
        name = "echo"

        async def run(self, turn, snapshot, decision):
            seen.append(strip_route_prefix(turn, decision, "echo "))
            return RouteOutcome(answer="ok")

    registry = RouteRegistry(
        [RouteRule(action="echo", when="prefix", prefix="!echo ")],
        {"echo": _Echo()},
    )
    engine = make_engine(board, registry)
    result = asyncio.run(engine.process_turn("!echo now"))
    assert result.decision.action == "echo"
    assert seen == ["now"]


def test_a_recall_route_strips_the_prefix_its_rule_matched(board: Blackboard) -> None:
    """A rule that renames the prefix must not leave it in the query.

    The handler used to strip a prefix of its own, so a rule that matched
    on a different text left the prefix inside the query and the route
    answered about the command instead of about the board.
    """
    registry = RouteRegistry(
        [RouteRule(action="recall", when="prefix", prefix="!recall ")],
        {"recall": RecallHandler()},
    )
    engine = make_engine(board, registry)
    result = asyncio.run(engine.process_turn("!recall latency"))
    payload = json.loads(result.answer)
    assert payload["query"] == "latency"


def test_a_route_cannot_write_as_another_writer(board: Blackboard) -> None:
    """A route writes as itself, or it does not write."""
    writer = _Writer(agent_id="someone-else")
    registry = RouteRegistry([RouteRule(action="writer", when="always")], {"writer": writer})
    engine = make_engine(board, registry)
    result = asyncio.run(engine.process_turn("write"))
    assert result.committed == ()
    assert board.seq == 0
    assert result.errors[0].kind is ErrorKind.VALIDATION_REJECTED
    assert "may only write as itself" in result.errors[0].message


def test_a_route_must_write_against_the_sequence_it_read(board: Blackboard) -> None:
    """A route writes against the sequence it read, not another one."""
    writer = _Writer(expected_seq=7)
    registry = RouteRegistry([RouteRule(action="writer", when="always")], {"writer": writer})
    engine = make_engine(board, registry)
    result = asyncio.run(engine.process_turn("write"))
    assert result.committed == ()
    assert board.seq == 0
    assert "it read the board at 0" in result.errors[0].message


def test_a_route_batch_is_bounded(board: Blackboard) -> None:
    """One route turn cannot add an unbounded number of deltas."""
    writer = _Writer(proposals=MAX_ROUTE_PROPOSALS + 1)
    registry = RouteRegistry([RouteRule(action="writer", when="always")], {"writer": writer})
    engine = make_engine(board, registry)
    result = asyncio.run(engine.process_turn("write"))
    assert result.committed == ()
    assert board.seq == 0
    assert f"the limit is {MAX_ROUTE_PROPOSALS}" in result.errors[0].message


def test_a_route_reports_the_outcome_of_its_own_write(board: Blackboard) -> None:
    """A writing route can say what committed, because it is asked after."""
    writer = _Writer()
    registry = RouteRegistry([RouteRule(action="writer", when="always")], {"writer": writer})
    engine = make_engine(board, registry)
    result = asyncio.run(engine.process_turn("write"))
    payload = json.loads(result.answer)
    assert payload["committed"] == [1]
    assert payload["errors"] == []
    assert writer.reported is not None
    assert board.facts["note_0"] == 0


def test_a_refused_route_write_keeps_the_route_answer(board: Blackboard) -> None:
    """A refused write still explains what was attempted."""
    writer = _Writer(agent_id="someone-else")
    registry = RouteRegistry([RouteRule(action="writer", when="always")], {"writer": writer})
    engine = make_engine(board, registry)
    result = asyncio.run(engine.process_turn("write"))
    assert result.answer is not None
    assert result.errors
    payload = json.loads(result.answer)
    assert payload["committed"] == []
    assert payload["errors"] == ["validation_rejected"]


def test_a_refusal_carries_its_machine_readable_reason(board: Blackboard) -> None:
    """The reason travels with the error, so a caller can branch on it."""

    class _Reserved:
        name = "reserved"

        async def run(self, turn, snapshot, decision):
            return RouteOutcome(
                proposals=(
                    DeltaProposal(
                        source=DeltaSource.AGENT,
                        agent_id="reserved",
                        op="set_fact",
                        key="goal",
                        value="x",
                        expected_seq=snapshot.seq,
                    ),
                ),
                answer="attempted",
            )

    registry = RouteRegistry(
        [RouteRule(action="reserved", when="always")],
        {"reserved": _Reserved()},
    )
    engine = make_engine(board, registry)
    result = asyncio.run(engine.process_turn("write"))
    assert result.committed == ()
    assert result.errors[0].details["reason"] == "immutable"
    assert result.errors[0].details["key"] == "goal"


def test_a_disabled_route_is_not_reported_as_missing() -> None:
    """A route the configuration turns off is not a missing route."""
    from platos_engine.cli import _build_route_registry

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        registry = _build_route_registry({"routes": {"recall": {"enabled": False}}}, {})
    assert registry is None
