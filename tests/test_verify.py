"""Tests for the model-free verification route.

A verification route is the cheapest read-only capability an application can
add, and its guarantees are worth pinning precisely: it must not write, it
must not invent, it must not coerce, and it must never claim to be
exhaustive.
"""

from __future__ import annotations

import asyncio
import json

from platos_engine.engine import Engine
from platos_engine.gatekeeper import Gatekeeper
from platos_engine.router import RuleRouter
from platos_engine.routes import RouteRegistry, RouteRule
from platos_engine.state import Blackboard, DeltaProposal, DeltaSource
from platos_engine.verify import NOTE, REASONS, VERDICTS, VerifyHandler


class _NoModel:
    """A responder that fails if it is ever reached."""

    async def respond(self, turn: str, board: Blackboard) -> str:
        raise AssertionError("the verification route must not reach the responder")


def make_engine(board: Blackboard, registry: RouteRegistry) -> Engine:
    return Engine(
        board=board,
        gatekeeper=Gatekeeper(),
        router=RuleRouter(routes=registry),
        responder=_NoModel(),
        routes=registry,
    )


def registry(handler: VerifyHandler | None = None) -> RouteRegistry:
    return RouteRegistry(
        [RouteRule(action="verify", when="prefix", prefix="verify ", requires=["verify"])],
        {"verify": handler or VerifyHandler()},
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


def verify(board: Blackboard, turn: str, handler: VerifyHandler | None = None) -> dict:
    engine = make_engine(board, registry(handler))
    result = asyncio.run(engine.process_turn(turn))
    assert result.decision.action == "verify"
    assert result.answer is not None
    return json.loads(result.answer)


def test_a_verify_answers_from_the_board_without_a_model_call(board: Blackboard) -> None:
    commit(board, "latency_budget", 250, expected_seq=0)
    payload = verify(board, "verify latency_budget")
    assert payload["verdict"] == "observed"
    assert payload["occurrences"] == 1
    assert payload["base_seq"] == 1


def test_a_verify_never_writes_to_the_board(board: Blackboard) -> None:
    commit(board, "latency_budget", 250, expected_seq=0)
    before = board.seq
    payload = verify(board, "verify latency_budget")
    assert board.seq == before
    assert board.facts == {"latency_budget": 250}
    assert payload["verdict"] == "observed"


def test_a_verify_reports_a_value_verbatim(board: Blackboard) -> None:
    commit(board, "latency_budget", {"target_ms": 250, "p99_ms": 400}, expected_seq=0)
    payload = verify(board, "verify latency_budget")
    assert payload["observed"][0]["value"] == {"target_ms": 250, "p99_ms": 400}
    assert payload["observed"][0]["json_type"] == "object"


def test_a_verify_matches_an_equal_value(board: Blackboard) -> None:
    commit(board, "latency_budget", 250, expected_seq=0)
    payload = verify(board, "verify latency_budget = 250")
    assert payload["verdict"] == "match"
    assert payload["comparison"] == "canonical_json"


def test_a_verify_never_coerces_a_value(board: Blackboard) -> None:
    """The string "250" is not the number 250."""
    commit(board, "latency_budget", 250, expected_seq=0)
    payload = verify(board, 'verify latency_budget = "250"')
    assert payload["verdict"] == "mismatch"
    assert payload["observed"][0]["value"] == 250
    assert payload["observed"][0]["json_type"] == "number"
    assert payload["expected"]["json_type"] == "string"


def test_a_verify_reports_a_mismatch_without_coercing_the_board(board: Blackboard) -> None:
    commit(board, "latency_budget", 250, expected_seq=0)
    payload = verify(board, "verify latency_budget = 300")
    assert payload["verdict"] == "mismatch"
    assert payload["observed"][0]["value"] == 250


def test_a_verify_reports_an_absent_key(board: Blackboard) -> None:
    commit(board, "latency_budget", 250, expected_seq=0)
    payload = verify(board, "verify latency")
    assert payload["verdict"] == "absent"
    assert payload["occurrences"] == 0
    assert payload["observed"] == []


def test_a_verify_reports_a_key_holding_null_as_present(board: Blackboard) -> None:
    commit(board, "latency_budget", None, expected_seq=0)
    payload = verify(board, "verify latency_budget = null")
    assert payload["verdict"] == "match"
    assert payload["observed"][0]["json_type"] == "null"


def test_a_verify_reports_a_key_in_two_sections_as_ambiguous(board: Blackboard) -> None:
    commit(board, "latency_budget", 250, expected_seq=0)
    Gatekeeper().commit(
        board,
        DeltaProposal(
            source=DeltaSource.AGENT,
            agent_id="tester",
            op="add_constraint_note",
            key="latency_budget",
            value="250ms",
            expected_seq=1,
        ),
    )
    payload = verify(board, "verify latency_budget = 250")
    assert payload["verdict"] == "ambiguous"
    assert payload["reason"] == "multiple_sections"
    assert payload["occurrences"] == 2


def test_a_verify_refuses_a_reserved_mission_key(board: Blackboard) -> None:
    payload = verify(board, "verify goal")
    assert payload["verdict"] == "unknown"
    assert payload["reason"] == "reserved_key"
    assert payload["occurrences"] == 0


def test_a_verify_refuses_a_key_the_board_could_never_hold(board: Blackboard) -> None:
    payload = verify(board, "verify Latency Budget")
    assert payload["verdict"] == "unknown"
    assert payload["reason"] == "invalid_key"


def test_a_verify_refuses_an_expectation_that_is_not_json(board: Blackboard) -> None:
    commit(board, "latency_budget", 250, expected_seq=0)
    payload = verify(board, "verify latency_budget = soon")
    assert payload["verdict"] == "unknown"
    assert payload["reason"] == "expected_not_json"


def test_a_verify_refuses_an_expectation_that_repeats_a_key(board: Blackboard) -> None:
    payload = verify(board, 'verify latency_budget = {"a": 1, "a": 2}')
    assert payload["verdict"] == "unknown"
    assert payload["reason"] == "expected_duplicate_key"


def test_a_verify_refuses_a_non_finite_expectation(board: Blackboard) -> None:
    payload = verify(board, "verify latency_budget = NaN")
    assert payload["verdict"] == "unknown"
    assert payload["reason"] == "expected_non_finite"


def test_a_verify_refuses_an_oversized_expectation(board: Blackboard) -> None:
    payload = verify(board, "verify latency_budget = " + ("x" * 5000))
    assert payload["verdict"] == "unknown"
    assert payload["reason"] == "expected_too_large"


def test_a_verify_refuses_a_request_with_no_key(board: Blackboard) -> None:
    payload = verify(board, "verify ")
    assert payload["verdict"] == "unknown"
    assert payload["reason"] == "key_missing"


def test_a_verify_reports_the_sequence_a_write_landed_at(board: Blackboard) -> None:
    commit(board, "latency_budget", 250, expected_seq=0)
    payload = verify(board, "verify latency_budget")
    assert payload["observed"][0]["last_write_seq"] == 1
    assert payload["observed"][0]["last_applied_seq"] == 1


def test_a_verify_reports_an_unknown_sequence_when_the_history_is_trimmed(
    board: Blackboard,
) -> None:
    """The history is trimmed, so a sequence can be unknown. It is not guessed."""
    commit(board, "latency_budget", 250, expected_seq=0)
    for index in range(30):
        commit(board, f"other_{index}", index, expected_seq=index + 1)
    payload = verify(board, "verify latency_budget")
    assert payload["observed"][0]["last_write_seq"] is None
    assert payload["limitations"] == ["history_trimmed"]
    assert payload["truncated"] is True
    assert payload["observed"][0]["value"] == 250


def test_a_verify_reads_the_sections_and_not_the_projection(board: Blackboard) -> None:
    """A projection drops entries; the board does not."""
    for index in range(30):
        commit(board, f"fact_{index:02d}", index, expected_seq=index)
    payload = verify(board, "verify fact_00")
    assert payload["verdict"] == "observed"
    assert payload["occurrences"] == 1


def test_a_verify_says_what_it_did_not_check(board: Blackboard) -> None:
    payload = verify(board, "verify latency_budget", VerifyHandler(sections=("facts",)))
    assert payload["omitted"] == {"sections": 3}
    assert payload["truncated"] is True
    assert payload["complete"] is False


def test_a_verify_is_never_exhaustive_and_says_so(board: Blackboard) -> None:
    payload = verify(board, "verify latency_budget")
    assert payload["complete"] is False
    assert payload["note"] == NOTE
    assert "does not establish that the recorded value is correct" in payload["note"]


def test_the_verdict_and_reason_vocabularies_are_closed() -> None:
    assert VERDICTS == ("match", "mismatch", "absent", "observed", "ambiguous", "unknown")
    assert "expected_not_json" in REASONS
    assert "multiple_sections" in REASONS


def test_the_verify_handler_is_installed_by_configuration() -> None:
    from platos_engine.cli import _build_route_registry

    built = _build_route_registry(
        {
            "router": {"rules": [{"action": "verify", "when": "prefix", "prefix": "verify "}]},
            "routes": {"verify": {"enabled": True}},
        },
    )
    assert built is not None
    assert built.handler("verify") is not None
    decision = built.precheck("verify latency_budget", base_seq=0)
    assert decision is not None
    assert decision.action == "verify"


def test_a_configuration_that_renames_the_prefix_still_parses(board: Blackboard) -> None:
    """The rule's prefix wins, so a renamed command still works."""
    built = RouteRegistry(
        [RouteRule(action="verify", when="prefix", prefix="!check ")],
        {"verify": VerifyHandler()},
    )
    engine = make_engine(board, built)
    result = asyncio.run(engine.process_turn("!check latency_budget"))
    payload = json.loads(result.answer)
    assert payload["key"] == "latency_budget"
