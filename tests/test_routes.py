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


def test_a_rule_naming_an_uninstalled_route_is_skipped_without_naming_it(board: Blackboard) -> None:
    """An empty requires field means the rule requires its own action.

    The rule table says a rule whose handler is not registered is skipped.
    That only held when the operator remembered to repeat the action name in
    requires, so a rule naming a route nobody installed sent the turn to a
    handler that did not exist and the turn failed.
    """
    registry = RouteRegistry([RouteRule(action="absent", when="prefix", prefix="!x")], {})
    assert registry.precheck("!x", base_seq=board.seq) is None


def test_a_rule_naming_an_uninstalled_route_is_skipped_when_it_decides(board: Blackboard) -> None:
    registry = RouteRegistry([RouteRule(action="absent", when="always")], {})
    assessment = RouterAssessment(
        confidence=0.9, ambiguity=0.1, quantitative=False, rationale="test"
    )
    assert (
        registry.decide(
            assessment,
            base_seq=board.seq,
            confidence_threshold=0.72,
            ambiguity_threshold=0.65,
            turn="hello",
        )
        is None
    )


def test_a_turn_whose_rule_names_an_uninstalled_route_uses_the_built_in_precedence(
    board: Blackboard,
) -> None:
    registry = RouteRegistry([RouteRule(action="absent", when="prefix", prefix="!x")], {})
    engine = make_engine(board, registry)
    result = asyncio.run(engine.process_turn("!x now"))
    assert result.decision.action == RouteAction.LOCAL
    assert not result.errors
    assert result.answer == "default answer"


def test_the_confidence_condition_matches_below_the_threshold(board: Blackboard) -> None:
    """A confidence rule selects the turns the router is least sure about."""
    registry = RouteRegistry(
        [RouteRule(action="recorder", when="confidence", threshold=0.5, requires=["recorder"])],
        {"recorder": _Recorder()},
    )
    unsure = RouterAssessment(confidence=0.4, ambiguity=0.1, quantitative=False, rationale="test")
    sure = RouterAssessment(confidence=0.9, ambiguity=0.1, quantitative=False, rationale="test")
    assert (
        registry.decide(
            unsure,
            base_seq=board.seq,
            confidence_threshold=0.72,
            ambiguity_threshold=0.65,
            turn="",
        )
        is not None
    )
    assert (
        registry.decide(
            sure,
            base_seq=board.seq,
            confidence_threshold=0.72,
            ambiguity_threshold=0.65,
            turn="",
        )
        is None
    )


def test_the_rule_router_consults_a_custom_rule_that_is_not_a_prefix_rule(
    board: Blackboard,
) -> None:
    """The development router consulted only prefix rules.

    Every other condition was silently ignored under --rule-router, so a
    deployment debugging with it saw different routing than in production.
    """
    registry = RouteRegistry(
        [RouteRule(action="recorder", when="always", requires=["recorder"])],
        {"recorder": _Recorder()},
    )
    router = RuleRouter(routes=registry)
    decision = asyncio.run(router.route("hello there", board))
    assert decision.action == "recorder"
    assert decision.rule == "custom:always"


def test_a_deployment_installs_a_handler_and_the_configuration_selects_it() -> None:
    """A handler is installed in code; the configuration only selects it."""
    from platos_engine.cli import _build_route_registry

    class _Installed:
        name = "installed"

    registry = _build_route_registry(
        {
            "router": {"rules": [{"action": "installed", "when": "prefix", "prefix": "!go"}]},
        },
        {"installed": _Installed()},
    )
    assert registry is not None
    assert registry.handler("installed") is not None
    decision = registry.precheck("!go", base_seq=0)
    assert decision is not None
    assert decision.action == "installed"


def test_a_configuration_naming_an_uninstalled_route_warns_and_does_not_install_it() -> None:
    from platos_engine.cli import _build_route_registry

    with pytest.warns(UserWarning, match="no handler is installed"):
        registry = _build_route_registry({"routes": {"absent": {"enabled": True}}}, {})
    assert registry is None
