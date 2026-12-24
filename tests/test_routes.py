"""Tests for the route seam.

A route seam must let an application add a route without editing the
engine's routing branches, and it must not weaken the single-writer
invariant: a route's proposals are committed by the Gatekeeper, like any
other proposal.
"""

from __future__ import annotations

import asyncio

import pytest

from platos_engine.engine import Engine
from platos_engine.errors import ErrorKind, TurnError
from platos_engine.gatekeeper import Gatekeeper
from platos_engine.router import (
    RouteAction,
    RouterAssessment,
    RoutingDecision,
    RuleRouter,
)
from platos_engine.routes import (
    InspectHandler,
    RouteOutcome,
    RouteRegistry,
    RouteRule,
)
from platos_engine.state import Blackboard, DeltaProposal, DeltaSource


class _Recorder:
    """A handler that records the turn and proposes one fact."""

    name = "recorder"

    def __init__(self) -> None:
        self.turns: list[str] = []
        self.snapshots: list[Blackboard] = []

    async def run(self, turn, snapshot, decision):
        self.turns.append(turn)
        self.snapshots.append(snapshot)
        return RouteOutcome(
            proposals=(
                DeltaProposal(
                    source=DeltaSource.AGENT,
                    agent_id="recorder",
                    op="set_fact",
                    key="recorded",
                    value=turn,
                    expected_seq=snapshot.seq,
                ),
            ),
            answer="recorded",
        )


class _Failing:
    name = "failing"

    async def run(self, turn, snapshot, decision):
        return RouteOutcome(
            errors=(
                TurnError(kind=ErrorKind.WORKER_FAILED, message="route failed", retryable=True),
            )
        )


def make_engine(board: Blackboard, registry: RouteRegistry | None) -> Engine:
    return Engine(
        board=board,
        gatekeeper=Gatekeeper(),
        router=RuleRouter(routes=registry),
        responder=_Responder(),
        routes=registry,
    )


class _Responder:
    async def respond(self, turn: str, board: Blackboard) -> str:
        return "default answer"


def test_a_prefix_rule_selects_a_route_without_a_model_call(board: Blackboard) -> None:
    registry = RouteRegistry(
        [RouteRule(action="inspect", when="prefix", prefix="!state", requires=["inspect"])],
        {"inspect": InspectHandler()},
    )
    decision = registry.precheck("!state please", base_seq=board.seq)
    assert decision is not None
    assert decision.action == "inspect"
    assert decision.rule == "custom:prefix"
    assert decision.assessment is None


def test_a_prefix_rule_that_does_not_match_returns_nothing(board: Blackboard) -> None:
    registry = RouteRegistry(
        [RouteRule(action="inspect", when="prefix", prefix="!state")],
        {"inspect": InspectHandler()},
    )
    assert registry.precheck("hello", base_seq=board.seq) is None


def test_a_rule_whose_route_is_not_registered_is_skipped(board: Blackboard) -> None:
    registry = RouteRegistry(
        [
            RouteRule(action="absent", when="prefix", prefix="!x", requires=["absent"]),
            RouteRule(action="inspect", when="prefix", prefix="!x", requires=["inspect"]),
        ],
        {"inspect": InspectHandler()},
    )
    decision = registry.precheck("!x", base_seq=board.seq)
    assert decision is not None
    assert decision.action == "inspect"


def test_no_rules_means_the_built_in_precedence_is_unchanged(board: Blackboard) -> None:
    engine = make_engine(board, None)
    decision = asyncio.run(engine.router.route("state the goal", board))
    assert decision.action == RouteAction.LOCAL
    assert decision.rule == "local_thresholds_satisfied"


def test_a_registered_route_is_dispatched_by_the_engine(board: Blackboard) -> None:
    recorder = _Recorder()
    registry = RouteRegistry(
        [RouteRule(action="recorder", when="prefix", prefix="!record")],
        {"recorder": recorder},
    )
    engine = make_engine(board, registry)
    result = asyncio.run(engine.process_turn("!record hello"))
    assert result.decision.action == "recorder"
    assert result.answer == "recorded"
    assert not result.errors
    assert recorder.turns == ["!record hello"]


def test_a_route_proposal_is_committed_through_the_gatekeeper(board: Blackboard) -> None:
    recorder = _Recorder()
    registry = RouteRegistry(
        [RouteRule(action="recorder", when="prefix", prefix="!record")],
        {"recorder": recorder},
    )
    engine = make_engine(board, registry)
    result = asyncio.run(engine.process_turn("!record hello"))
    assert board.facts["recorded"] == "!record hello"
    assert board.seq == 1
    assert result.committed[0].source is DeltaSource.AGENT


def test_a_route_receives_a_snapshot_not_the_live_board(board: Blackboard) -> None:
    recorder = _Recorder()
    registry = RouteRegistry(
        [RouteRule(action="recorder", when="prefix", prefix="!record")],
        {"recorder": recorder},
    )
    engine = make_engine(board, registry)
    asyncio.run(engine.process_turn("!record hello"))
    snapshot = recorder.snapshots[0]
    snapshot.facts["injected"] = True
    assert "injected" not in board.facts


def test_a_failing_route_reports_its_error_and_commits_nothing(board: Blackboard) -> None:
    registry = RouteRegistry(
        [RouteRule(action="failing", when="prefix", prefix="!fail")],
        {"failing": _Failing()},
    )
    engine = make_engine(board, registry)
    result = asyncio.run(engine.process_turn("!fail now"))
    assert result.answer is None
    assert result.errors[0].kind is ErrorKind.WORKER_FAILED
    assert board.seq == 0


def test_the_inspect_route_costs_no_model_call(board: Blackboard) -> None:
    registry = RouteRegistry(
        [RouteRule(action="inspect", when="prefix", prefix="!state")],
        {"inspect": InspectHandler()},
    )
    engine = make_engine(board, registry)
    result = asyncio.run(engine.process_turn("!state"))
    assert result.answer is not None
    assert "State at seq 0" in result.answer
    assert board.seq == 0


def test_a_built_in_decision_still_compares_equal_to_its_route_action() -> None:
    decision = RoutingDecision(
        action=RouteAction.LOCAL,
        assessment=RouterAssessment(
            confidence=0.9, ambiguity=0.1, quantitative=False, rationale="test"
        ),
        base_seq=0,
        rule="local_thresholds_satisfied",
    )
    assert decision.action == RouteAction.LOCAL
    assert decision.action == "local"


def test_an_unregistered_action_is_rejected_by_the_decision_model() -> None:
    with pytest.raises(ValueError):
        RoutingDecision(action="", base_seq=0, rule="x")
