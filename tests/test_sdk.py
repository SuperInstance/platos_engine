"""Tests for the agent-facing SDK facade.

The facade is the seam other front-ends call. These tests pin the contract
an agent depends on: turn identity, structured errors, provenance that a
caller cannot forge, and the completeness flag on the bounded projection.
"""

from __future__ import annotations

import asyncio

import pytest

from platos_engine.engine import Engine
from platos_engine.gatekeeper import Gatekeeper
from platos_engine.protocol import (
    PROTOCOL_VERSION,
    Envelope,
    ErrorCode,
    Retryability,
)
from platos_engine.router import RouteAction, RouterAssessment, RoutingDecision
from platos_engine.sdk import PlatoSDK
from platos_engine.state import Blackboard, DeltaSource


class _Router:
    def __init__(self, action: RouteAction = RouteAction.LOCAL) -> None:
        self.action = action

    async def route(self, turn: str, board: Blackboard) -> RoutingDecision:
        return RoutingDecision(
            action=self.action,
            assessment=RouterAssessment(
                confidence=0.9,
                ambiguity=0.1,
                quantitative=False,
                rationale="test router",
            ),
            base_seq=board.seq,
            rule="test_rule",
        )


class _BarrierRouter:
    """A router that parks both callers, so the race window is open.

    The point is to hold a second caller between the first caller's cache
    consult and its cache write. The timeout keeps a correct
    implementation from hanging: the second caller never reaches the
    router at all.
    """

    def __init__(self) -> None:
        self.barrier = asyncio.Barrier(2)
        self.calls = 0

    async def route(self, turn: str, board: Blackboard) -> RoutingDecision:
        self.calls += 1
        try:
            await asyncio.wait_for(self.barrier.wait(), 0.25)
        except (TimeoutError, asyncio.BrokenBarrierError):
            pass
        return RoutingDecision(
            action=RouteAction.LOCAL,
            assessment=RouterAssessment(
                confidence=0.9,
                ambiguity=0.1,
                quantitative=False,
                rationale="test router",
            ),
            base_seq=board.seq,
            rule="test_rule",
        )


class _Responder:
    async def respond(self, turn: str, board: Blackboard) -> str:
        return f"answer at seq {board.seq}"


def make_sdk(board: Blackboard) -> PlatoSDK:
    engine = Engine(
        board=board,
        gatekeeper=Gatekeeper(),
        router=_Router(),
        responder=_Responder(),
    )
    return PlatoSDK(engine=engine, gatekeeper=engine.gatekeeper, board=board)


async def test_submit_turn_returns_identity_and_decision(board: Blackboard) -> None:
    sdk = make_sdk(board)
    response = await sdk.submit_turn("hello")
    assert response.turn_id
    assert response.status == "running"
    assert response.action == "local"
    assert response.rule == "test_rule"
    assert response.base_seq == 0

    settled = await sdk.read_turn(response.turn_id)
    assert settled.status == "completed"
    assert settled.answer == "answer at seq 0"
    assert settled.final_seq == 0


async def test_read_turn_of_an_unknown_turn_is_not_found(board: Blackboard) -> None:
    sdk = make_sdk(board)
    settled = await sdk.read_turn("nope")
    assert settled.status == "unknown"
    assert settled.errors[0].code == ErrorCode.NOT_FOUND
    assert settled.errors[0].retryable == Retryability.TERMINAL


async def test_an_idempotency_key_reuses_the_same_turn(board: Blackboard) -> None:
    sdk = make_sdk(board)
    first = await sdk.submit_turn("hello", idempotency_key="k1")
    second = await sdk.submit_turn("hello", idempotency_key="k1")
    assert first.turn_id == second.turn_id


async def test_read_state_returns_the_whole_board(board: Blackboard) -> None:
    sdk = make_sdk(board)
    state = sdk.read_state()
    assert state.session_id == "default"
    assert state.seq == 0
    assert state.mission["goal"] == board.mission.goal
    assert state.complete is True


async def test_read_diff_reports_completeness(board: Blackboard) -> None:
    sdk = make_sdk(board)
    assert sdk.read_diff().complete is True

    gatekeeper = Gatekeeper()
    for index in range(10):
        gatekeeper.commit(
            board,
            _fact(f"fact-{index}", index, expected_seq=index),
        )
    bounded = sdk.read_diff(max_items_per_section=2)
    assert bounded.complete is False
    assert bounded.omitted["facts"] == 8
    assert bounded.seq == 10


async def test_propose_delta_commits_with_assigned_provenance(board: Blackboard) -> None:
    sdk = make_sdk(board)
    outcome = await sdk.propose_delta(
        {"op": "set_fact", "key": "peer_fact", "value": 7, "expected_seq": 0},
        agent_id="peer-1",
    )
    assert outcome.status == "committed"
    assert outcome.seq == 1
    assert outcome.applied is True
    assert outcome.delta["source"] == DeltaSource.AGENT.value
    assert outcome.delta["agent_id"] == "peer-1"
    assert board.facts["peer_fact"] == 7


async def test_propose_delta_rejects_forged_provenance(board: Blackboard) -> None:
    sdk = make_sdk(board)
    outcome = await sdk.propose_delta(
        {
            "op": "set_fact",
            "key": "peer_fact",
            "value": 7,
            "expected_seq": 0,
            "source": "cloud",
        },
        agent_id="peer-1",
    )
    assert outcome.status == "rejected"
    assert outcome.error.code == ErrorCode.INVALID_REQUEST
    assert board.facts == {}


async def test_a_stale_proposal_reports_the_current_sequence(board: Blackboard) -> None:
    sdk = make_sdk(board)
    gatekeeper = Gatekeeper()
    gatekeeper.commit(board, _fact("first", 1, expected_seq=0))
    outcome = await sdk.propose_delta(
        {"op": "set_fact", "key": "peer_fact", "value": 7, "expected_seq": 0},
        agent_id="peer-1",
    )
    assert outcome.status == "rejected"
    assert outcome.error.code == ErrorCode.STALE_SEQ
    assert outcome.error.retryable == Retryability.RETRYABLE
    assert outcome.error.current_seq == 1
    assert board.seq == 1


async def test_dispatch_handles_each_operation(board: Blackboard) -> None:
    sdk = make_sdk(board)

    submitted = await sdk.dispatch(
        Envelope(id="m1", kind="request", op="submit_turn", payload={"text": "hello"})
    )
    assert submitted.kind == "response"
    assert submitted.op == "submit_turn"
    assert submitted.causation_id == "m1"
    turn_id = submitted.payload["turn_id"]

    state = await sdk.dispatch(Envelope(id="m2", kind="request", op="read_state"))
    assert state.kind == "response"
    assert state.payload["seq"] == 0

    diff = await sdk.dispatch(Envelope(id="m3", kind="request", op="read_diff"))
    assert diff.kind == "response"
    assert diff.payload["complete"] is True

    proposed = await sdk.dispatch(
        Envelope(
            id="m4",
            kind="request",
            op="propose_delta",
            agent_id="peer-1",
            payload={"proposal": {"op": "set_fact", "key": "k", "value": 1, "expected_seq": 0}},
        )
    )
    assert proposed.kind == "response"
    assert proposed.payload["status"] == "committed"

    read = await sdk.dispatch(
        Envelope(id="m5", kind="request", op="read_turn", payload={"turn_id": turn_id})
    )
    assert read.kind == "response"
    assert read.payload["status"] == "completed"


async def test_dispatch_rejects_an_unknown_operation(board: Blackboard) -> None:
    sdk = make_sdk(board)
    envelope = await sdk.dispatch(Envelope(id="m1", kind="request", op="nope"))
    assert envelope.kind == "error"
    assert envelope.error.code == ErrorCode.INVALID_REQUEST


async def test_dispatch_rejects_an_unsupported_version(board: Blackboard) -> None:
    sdk = make_sdk(board)
    envelope = await sdk.dispatch(Envelope(id="m1", kind="request", op="read_state", v="99"))
    assert envelope.kind == "error"
    assert envelope.error.code == ErrorCode.UNSUPPORTED_VERSION


async def test_dispatch_rejects_a_non_request_envelope(board: Blackboard) -> None:
    sdk = make_sdk(board)
    envelope = await sdk.dispatch(Envelope(id="m1", kind="response", op="read_state"))
    assert envelope.kind == "error"
    assert envelope.error.code == ErrorCode.INVALID_REQUEST


def test_tool_specs_are_well_formed(board: Blackboard) -> None:
    sdk = make_sdk(board)
    specs = sdk.tool_specs()
    names = [spec["name"] for spec in specs]
    assert len(names) == len(set(names))
    assert {"submit_turn", "read_state", "read_diff", "propose_delta", "read_turn"} <= set(names)
    for spec in specs:
        assert spec["description"]
        assert spec["inputSchema"]["type"] == "object"
        assert spec["inputSchema"]["additionalProperties"] is False


def test_the_protocol_version_is_exported() -> None:
    assert PROTOCOL_VERSION == "1"


def _fact(key: str, value: object, *, expected_seq: int):
    from platos_engine.state import DeltaProposal

    return DeltaProposal(
        source=DeltaSource.LOCAL,
        agent_id="tester",
        op="set_fact",
        key=key,
        value=value,
        expected_seq=expected_seq,
    )


async def test_a_proposal_may_be_nested_or_flat_in_a_dispatch_payload(board: Blackboard) -> None:
    sdk = make_sdk(board)
    nested = await sdk.dispatch(
        Envelope(
            id="m1",
            kind="request",
            op="propose_delta",
            agent_id="peer-1",
            payload={"proposal": {"op": "set_fact", "key": "a", "value": 1, "expected_seq": 0}},
        )
    )
    assert nested.kind == "response"
    assert nested.payload["status"] == "committed"

    flat = await sdk.dispatch(
        Envelope(
            id="m2",
            kind="request",
            op="propose_delta",
            agent_id="peer-1",
            payload={"op": "set_fact", "key": "b", "value": 2, "expected_seq": 1},
        )
    )
    assert flat.kind == "response"
    assert flat.payload["status"] == "committed"
    assert board.facts == {"a": 1, "b": 2}


async def test_a_dispatch_payload_may_carry_the_idempotency_key(board: Blackboard) -> None:
    sdk = make_sdk(board)
    first = await sdk.dispatch(
        Envelope(
            id="m1",
            kind="request",
            op="submit_turn",
            payload={"text": "hello", "idempotency_key": "k1"},
        )
    )
    second = await sdk.dispatch(
        Envelope(
            id="m2",
            kind="request",
            op="submit_turn",
            payload={"text": "hello", "idempotency_key": "k1"},
        )
    )
    assert first.payload["turn_id"] == second.payload["turn_id"]


async def test_one_idempotency_key_starts_one_turn_when_the_calls_overlap(
    board: Blackboard,
) -> None:
    """A key used twice at once must not start two turns.

    The two calls miss the cache at the same time, so both would start a
    turn unless the facade coordinates them. The router holds both callers
    in the window where the race lives.
    """
    router = _BarrierRouter()
    engine = Engine(
        board=board,
        gatekeeper=Gatekeeper(),
        router=router,
        responder=_Responder(),
    )
    sdk = PlatoSDK(engine=engine, gatekeeper=engine.gatekeeper, board=board)

    first, second = await asyncio.gather(
        sdk.submit_turn("hello", idempotency_key="k1"),
        sdk.submit_turn("hello", idempotency_key="k1"),
    )

    assert router.calls == 1
    assert first.turn_id == second.turn_id


async def test_the_idempotency_cache_is_bounded(board: Blackboard) -> None:
    sdk = make_sdk(board)
    first = await sdk.submit_turn("turn 0", idempotency_key="k0")
    for index in range(1, 80):
        await sdk.submit_turn(f"turn {index}", idempotency_key=f"k{index}")
    repeat = await sdk.submit_turn("turn 0", idempotency_key="k0")
    assert repeat.turn_id != first.turn_id, "the earliest key must have been evicted"


async def test_a_flat_proposal_carrying_provenance_is_refused(board: Blackboard) -> None:
    """The flat spelling refused provenance by dropping it.

    The nested spelling refused it, and the specification said both did. The
    flat spelling filtered the fields out, so a caller that supplied a forged
    source was told nothing and its proposal committed. It now fails the same
    way the nested spelling fails.
    """
    sdk = make_sdk(board)
    response = await sdk.dispatch(
        Envelope(
            id="m1",
            kind="request",
            op="propose_delta",
            agent_id="peer-1",
            payload={
                "op": "set_fact",
                "key": "k",
                "value": 1,
                "expected_seq": 0,
                "source": "cloud",
            },
        )
    )
    assert response.kind == "response"
    assert response.payload["status"] == "rejected"
    assert response.payload["error"]["code"] == "invalid_request"
    assert board.facts == {}


async def test_subscribe_reports_the_current_sequence_without_waiting(board: Blackboard) -> None:
    sdk = make_sdk(board)
    result = await sdk.subscribe(after_seq=0)
    assert result.seq == 0
    assert result.advanced is False
    assert result.timed_out is False
    assert result.polls == 0
    assert result.source == "polling"


async def test_subscribe_returns_when_the_board_advances(board: Blackboard) -> None:
    sdk = make_sdk(board)

    async def commit_soon() -> None:
        await asyncio.sleep(0.02)
        board.facts["written"] = True
        board.seq = 1

    task = asyncio.create_task(commit_soon())
    result = await sdk.subscribe(after_seq=0, wait=True, timeout_ms=2000, poll_interval_ms=10)
    await task
    assert result.advanced is True
    assert result.seq >= 1
    assert result.timed_out is False
    assert result.polls >= 1


async def test_subscribe_times_out_when_the_board_does_not_advance(board: Blackboard) -> None:
    sdk = make_sdk(board)
    result = await sdk.subscribe(after_seq=0, wait=True, timeout_ms=60, poll_interval_ms=10)
    assert result.timed_out is True
    assert result.advanced is False
    assert result.seq == 0


async def test_a_wait_needs_a_timeout(board: Blackboard) -> None:
    """A wait is always bounded, so no call can block forever."""
    sdk = make_sdk(board)
    with pytest.raises(ValueError):
        await sdk.subscribe(after_seq=0, wait=True)


async def test_a_subscribe_with_bad_arguments_is_an_invalid_request(board: Blackboard) -> None:
    sdk = make_sdk(board)
    response = await sdk.dispatch(
        Envelope(
            id="m1",
            kind="request",
            op="subscribe",
            payload={"after_seq": -1},
        )
    )
    assert response.kind == "error"
    assert response.error.code == "invalid_request"
    assert response.error.retryable == "terminal"


async def test_subscribe_is_dispatched_over_the_wire(board: Blackboard) -> None:
    sdk = make_sdk(board)
    response = await sdk.dispatch(
        Envelope(
            id="m2",
            kind="request",
            op="subscribe",
            payload={"after_seq": 0, "wait": False},
        )
    )
    assert response.kind == "response"
    assert response.payload["source"] == "polling"
    assert response.payload["advanced"] is False
    assert response.payload["seq"] == 0
