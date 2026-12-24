"""Tests for the model-free recall route.

A recall route is the cheapest capability an application can add: it answers
from the board without contacting a model. That makes its guarantees worth
pinning precisely — it must not write, it must not invent, and it must not
claim to be exhaustive.
"""

from __future__ import annotations

import asyncio
import json

from platos_engine.engine import Engine
from platos_engine.gatekeeper import Gatekeeper
from platos_engine.recall import RecallHandler
from platos_engine.router import RuleRouter
from platos_engine.routes import RouteRegistry, RouteRule
from platos_engine.state import Blackboard, DeltaProposal, DeltaSource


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


def commit(board: Blackboard, key: str, value: object, *, expected_seq: int) -> None:
    Gatekeeper().commit(
        board,
        DeltaProposal(
            source=DeltaSource.AGENT,
            agent_id="tester",
            op="set_fact",
            key=key,
            value=value,
            expected_seq=expected_seq,
        ),
    )


def test_a_recall_answers_from_the_board_without_a_model_call(board: Blackboard) -> None:
    commit(board, "latency_budget", {"target_ms": 250}, expected_seq=0)
    registry = RouteRegistry(
        [RouteRule(action="recall", when="prefix", prefix="recall ", requires=["recall"])],
        {"recall": RecallHandler()},
    )
    engine = make_engine(board, registry)
    result = asyncio.run(engine.process_turn("recall latency"))
    assert result.decision.action == "recall"
    assert not result.errors
    payload = json.loads(result.answer)
    assert payload["query"] == "latency"
    assert payload["base_seq"] == 1
    assert payload["matches"][0]["key"] == "latency_budget"


def test_a_recall_reports_values_verbatim(board: Blackboard) -> None:
    commit(board, "latency_budget", {"target_ms": 250, "p99_ms": 400}, expected_seq=0)
    registry = RouteRegistry(
        [RouteRule(action="recall", when="prefix", prefix="recall ", requires=["recall"])],
        {"recall": RecallHandler()},
    )
    engine = make_engine(board, registry)
    result = asyncio.run(engine.process_turn("recall latency"))
    payload = json.loads(result.answer)
    assert payload["matches"][0]["value"] == {"target_ms": 250, "p99_ms": 400}


def test_a_recall_never_writes_to_the_board(board: Blackboard) -> None:
    commit(board, "latency_budget", 250, expected_seq=0)
    registry = RouteRegistry(
        [RouteRule(action="recall", when="prefix", prefix="recall ", requires=["recall"])],
        {"recall": RecallHandler()},
    )
    engine = make_engine(board, registry)
    before = board.seq
    asyncio.run(engine.process_turn("recall latency"))
    assert board.seq == before
    assert board.facts == {"latency_budget": 250}


def test_a_recall_is_never_exhaustive_and_says_so(board: Blackboard) -> None:
    commit(board, "latency_budget", 250, expected_seq=0)
    registry = RouteRegistry(
        [RouteRule(action="recall", when="prefix", prefix="recall ", requires=["recall"])],
        {"recall": RecallHandler()},
    )
    engine = make_engine(board, registry)
    result = asyncio.run(engine.process_turn("recall latency"))
    payload = json.loads(result.answer)
    assert payload["complete"] is False
    assert "omitted" in payload
    assert "not exhaustive" in payload["note"]


def test_a_recall_reports_the_history_it_searched(board: Blackboard) -> None:
    commit(board, "latency_budget", 250, expected_seq=0)
    registry = RouteRegistry(
        [RouteRule(action="recall", when="prefix", prefix="recall ", requires=["recall"])],
        {"recall": RecallHandler()},
    )
    engine = make_engine(board, registry)
    result = asyncio.run(engine.process_turn("recall latency"))
    payload = json.loads(result.answer)
    assert payload["history_matches"][0]["key"] == "latency_budget"
    assert payload["history_matches"][0]["applied"] is True
    assert payload["history_matches"][0]["source"] == "agent"


def test_a_recall_that_matches_nothing_answers_with_no_matches(board: Blackboard) -> None:
    commit(board, "latency_budget", 250, expected_seq=0)
    registry = RouteRegistry(
        [RouteRule(action="recall", when="prefix", prefix="recall ", requires=["recall"])],
        {"recall": RecallHandler()},
    )
    engine = make_engine(board, registry)
    result = asyncio.run(engine.process_turn("recall nothing here"))
    assert not result.errors
    payload = json.loads(result.answer)
    assert payload["matches"] == []
    assert payload["history_matches"] == []


def test_a_recall_reports_when_it_left_matches_out(board: Blackboard) -> None:
    for index in range(4):
        commit(board, f"latency_{index}", index, expected_seq=index)
    registry = RouteRegistry(
        [RouteRule(action="recall", when="prefix", prefix="recall ", requires=["recall"])],
        {"recall": RecallHandler(max_matches=2)},
    )
    engine = make_engine(board, registry)
    result = asyncio.run(engine.process_turn("recall latency"))
    payload = json.loads(result.answer)
    assert len(payload["matches"]) == 2
    assert payload["omitted"]["matches"] == 2
    assert payload["truncated"] is True


def test_the_recall_handler_is_installed_by_configuration() -> None:
    from platos_engine.cli import _build_route_registry

    registry = _build_route_registry(
        {
            "router": {"rules": [{"action": "recall", "when": "prefix", "prefix": "recall "}]},
            "routes": {"recall": {"enabled": True}},
        },
    )
    assert registry is not None
    assert registry.handler("recall") is not None
    decision = registry.precheck("recall latency", base_seq=0)
    assert decision is not None
    assert decision.action == "recall"
