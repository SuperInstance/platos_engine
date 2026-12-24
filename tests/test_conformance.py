"""Tests for the shared conformance corpus.

The corpus is the contract the sibling transports are checked against. Two
things are tested here: that the corpus itself says something coherent, and
that the core keeps every answer it states. The transports check themselves
against the same corpus in their own repositories.
"""

from __future__ import annotations

import pytest

from platos_engine.conformance import (
    CORPUS_VERSION,
    DELIVERIES,
    OUTCOMES,
    cases,
    check,
    expectations,
    load_corpus,
    run_core_case,
)
from platos_engine.engine import Engine
from platos_engine.gatekeeper import Gatekeeper
from platos_engine.router import RouteAction, RouterAssessment, RoutingDecision
from platos_engine.sdk import PlatoSDK
from platos_engine.state import Blackboard, MissionFrame


class _Router:
    """A router that decides locally. No model is contacted."""

    async def route(self, turn: str, board: Blackboard) -> RoutingDecision:
        return RoutingDecision(
            action=RouteAction.LOCAL,
            assessment=RouterAssessment(
                confidence=0.9,
                ambiguity=0.1,
                quantitative=False,
                rationale="conformance router",
            ),
            base_seq=board.seq,
            rule="conformance_rule",
        )


class _Responder:
    """A responder that answers from the board. No model is contacted."""

    async def respond(self, turn: str, board: Blackboard) -> str:
        return f"answer at seq {board.seq}"


def make_sdk() -> PlatoSDK:
    """Return an SDK over a fresh board."""
    board = Blackboard(mission=MissionFrame(goal="conformance"))
    engine = Engine(
        board=board,
        gatekeeper=Gatekeeper(),
        router=_Router(),
        responder=_Responder(),
    )
    return PlatoSDK(engine=engine, gatekeeper=engine.gatekeeper, board=board)


def test_the_corpus_is_well_formed() -> None:
    corpus = load_corpus()
    assert corpus["version"] == CORPUS_VERSION

    names = [entry["name"] for entry in cases()]
    assert names, "the corpus is empty"
    assert len(names) == len(set(names)), "two cases share a name"

    for entry in cases():
        assert entry["op"], f"{entry['name']} names no operation"
        assert entry.get("expect"), f"{entry['name']} states no expectation"
        for transport, overrides in (entry.get("expect_by_transport") or {}).items():
            assert transport in {"core", "mcp", "http"}, transport
            assert overrides, f"{entry['name']} has an empty override for {transport}"
        for transport in ("core", "mcp", "http"):
            stated = expectations(entry, transport)
            assert stated.get("outcome") in OUTCOMES, entry["name"]
            assert stated.get("delivery") in DELIVERIES, entry["name"]
            if transport != "http":
                assert "http_status" not in stated, entry["name"]


@pytest.mark.parametrize("entry", cases(), ids=lambda entry: entry["name"])
async def test_the_core_keeps_every_answer_the_corpus_states(entry: dict) -> None:
    replies = await run_core_case(make_sdk(), entry)
    failures = check(replies, entry, transport="core")
    assert not failures, f"{entry['name']}: " + "; ".join(failures)
