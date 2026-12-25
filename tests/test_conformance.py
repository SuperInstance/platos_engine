"""Tests for the shared conformance corpus.

The corpus is the contract the sibling transports are checked against. Two
things are tested here: that the corpus itself says something coherent, and
that the core keeps every answer it states. The transports check themselves
against the same corpus in their own repositories.
"""

from __future__ import annotations

import json

import pytest

from platos_engine.conformance import (
    CORPUS_VERSION,
    DELIVERIES,
    OUTCOMES,
    CorpusVersionError,
    case,
    cases,
    check,
    expectations,
    gatekeeper_options,
    load_corpus,
    parse_corpus,
    run_core_case,
)
from platos_engine.engine import Engine
from platos_engine.gatekeeper import Gatekeeper
from platos_engine.router import RouteAction, RouterAssessment, RoutingDecision
from platos_engine.sdk import PlatoSDK, core_tool_specs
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


def make_sdk(entry: dict) -> PlatoSDK:
    """Return an SDK over a fresh board, with the configuration the case states."""
    board = Blackboard(mission=MissionFrame(goal="conformance"))
    engine = Engine(
        board=board,
        gatekeeper=Gatekeeper(**gatekeeper_options(entry)),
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
    replies = await run_core_case(make_sdk(entry), entry)
    failures = check(replies, entry, transport="core")
    assert not failures, f"{entry['name']}: " + "; ".join(failures)


def test_the_corpus_covers_every_operation_the_core_dispatches() -> None:
    """Every operation the core dispatches has a case in the corpus.

    An operation with no case is an operation nobody checked. The core's tools
    are the operations a front-end calls; `subscribe` is dispatched by the
    core and served over HTTP, but it is not one of the MCP tools.
    """
    ops = {entry["op"] for entry in cases()}
    dispatched = {spec["name"] for spec in core_tool_specs()} | {"subscribe"}
    assert dispatched <= ops, f"operations with no corpus case: {sorted(dispatched - ops)}"


def test_a_corpus_in_a_format_this_reader_does_not_know_is_refused() -> None:
    """An unfamiliar corpus is refused, not guessed at."""
    with pytest.raises(CorpusVersionError):
        parse_corpus(json.dumps({"version": "999", "cases": []}))


def test_the_corpus_in_this_package_is_a_format_this_reader_knows() -> None:
    assert load_corpus()["version"] == CORPUS_VERSION


def test_every_case_names_a_gatekeeper_configuration_that_exists() -> None:
    """A case that states a configuration states a real one."""
    for entry in cases():
        options = gatekeeper_options(entry)
        if options:
            Gatekeeper(**options)


def test_the_cases_that_depend_on_the_freshness_rule_say_so() -> None:
    """The freshness answers hold only under the configuration the cases state."""
    for name in (
        "propose_delta_requires_the_freshness_declaration",
        "propose_delta_with_a_null_sequence_is_rejected",
    ):
        assert gatekeeper_options(case(name)) == {"require_expected_seq": True}
