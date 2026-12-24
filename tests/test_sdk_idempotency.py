"""Tests for the SDK's idempotency and turn retention.

A repeated idempotency key must mean one turn, whether the repeat
arrives after the first call finished or while it is still running. A
repeated key under a *different* request is a different request that
happens to carry the same name, and it is refused rather than answered
with the first turn's identity.

These tests contact no model, cloud, container, or network. The router and
the responder are local stand-ins.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from platos_engine.engine import Engine
from platos_engine.errors import ErrorKind, IdempotencyConflictError
from platos_engine.gatekeeper import Gatekeeper
from platos_engine.protocol import Envelope, ErrorCode, Retryability
from platos_engine.router import RouteAction, RouterAssessment, RoutingDecision
from platos_engine.sdk import PlatoSDK, _wire_code
from platos_engine.state import Blackboard


class _Router:
    """A router that answers at once."""

    async def route(self, turn: str, board: Blackboard) -> RoutingDecision:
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


class _BarrierRouter:
    """A router that parks every caller inside the submit path.

    The point is to hold a second caller in the window between the first
    caller's cache consult and its cache write, which is where the race
    lives. The timeout keeps a correct implementation from hanging: the
    second caller never reaches the router at all.
    """

    def __init__(self, parties: int = 2) -> None:
        self.barrier = asyncio.Barrier(parties)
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
    """A responder that answers at once."""

    async def respond(self, turn: str, board: Blackboard) -> str:
        return "answer"


class _FirstTurnSlowResponder:
    """A responder that holds the first turn open and answers the rest."""

    def __init__(self) -> None:
        self.release = asyncio.Event()
        self.calls = 0

    async def respond(self, turn: str, board: Blackboard) -> str:
        self.calls += 1
        if self.calls == 1:
            await self.release.wait()
        return "answer"


def make_sdk(
    board: Blackboard,
    router: Any | None = None,
    responder: Any | None = None,
) -> PlatoSDK:
    """Return an SDK whose engine never reaches a model."""
    engine = Engine(
        board=board,
        gatekeeper=Gatekeeper(),
        router=router or _Router(),
        responder=responder or _Responder(),
    )
    return PlatoSDK(engine=engine, gatekeeper=engine.gatekeeper, board=board)


async def test_two_concurrent_submits_with_one_key_start_one_turn(
    board: Blackboard,
) -> None:
    """One key means one turn, even when the calls overlap."""
    router = _BarrierRouter()
    sdk = make_sdk(board, router)

    first, second = await asyncio.gather(
        sdk.submit_turn("hello", idempotency_key="k1"),
        sdk.submit_turn("hello", idempotency_key="k1"),
    )

    assert router.calls == 1
    assert first.turn_id == second.turn_id


async def test_a_concurrent_duplicate_gets_the_first_turn_id(board: Blackboard) -> None:
    """The duplicate is answered with the turn that was already started."""
    router = _BarrierRouter()
    sdk = make_sdk(board, router)

    responses = await asyncio.gather(
        sdk.submit_turn("hello", idempotency_key="k1"),
        sdk.submit_turn("hello", idempotency_key="k1"),
        sdk.submit_turn("hello", idempotency_key="k1"),
    )

    assert len({response.turn_id for response in responses}) == 1
    assert router.calls == 1


async def test_a_concurrent_same_key_different_text_is_a_conflict(
    board: Blackboard,
) -> None:
    """A different request under the same key starts no second turn."""
    router = _BarrierRouter()
    sdk = make_sdk(board, router)

    results = await asyncio.gather(
        sdk.submit_turn("hello", idempotency_key="k1"),
        sdk.submit_turn("goodbye", idempotency_key="k1"),
        return_exceptions=True,
    )

    conflicts = [result for result in results if isinstance(result, IdempotencyConflictError)]
    assert len(conflicts) == 1
    assert router.calls == 1


async def test_a_sequential_replay_with_a_different_payload_is_a_conflict(
    board: Blackboard,
) -> None:
    """The conflict is not only for calls that overlap."""
    sdk = make_sdk(board)
    first = await sdk.submit_turn("hello", idempotency_key="k1")

    with pytest.raises(IdempotencyConflictError):
        await sdk.submit_turn("goodbye", idempotency_key="k1")

    repeat = await sdk.submit_turn("hello", idempotency_key="k1")
    assert repeat.turn_id == first.turn_id


async def test_a_failed_submission_leaves_the_key_reusable(board: Blackboard) -> None:
    """A submission that failed never claimed the key."""
    sdk = make_sdk(board)
    with pytest.raises(ValueError):
        await sdk.submit_turn("", idempotency_key="k1")

    response = await sdk.submit_turn("hello", idempotency_key="k1")
    assert response.turn_id


async def test_cancelling_the_first_caller_still_lets_the_second_finish(
    board: Blackboard,
) -> None:
    """A caller that gives up does not cancel the turn another is waiting for."""
    router = _BarrierRouter()
    sdk = make_sdk(board, router)

    first = asyncio.create_task(sdk.submit_turn("hello", idempotency_key="k1"))
    await asyncio.sleep(0.01)
    second = asyncio.create_task(sdk.submit_turn("hello", idempotency_key="k1"))
    await asyncio.sleep(0.01)

    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first

    response = await second
    assert response.turn_id
    assert router.calls == 1


async def test_a_cancelled_read_turn_does_not_cancel_the_turn(board: Blackboard) -> None:
    """The turn's writes land on the board whatever the reader does."""
    responder = _FirstTurnSlowResponder()
    sdk = make_sdk(board, _Router(), responder)
    started = await sdk.submit_turn("hello")

    reader = asyncio.create_task(sdk.read_turn(started.turn_id))
    await asyncio.sleep(0.01)
    reader.cancel()
    with pytest.raises(asyncio.CancelledError):
        await reader

    responder.release.set()
    settled = await sdk.read_turn(started.turn_id)
    assert settled.status == "completed"


async def test_the_idempotency_cache_holds_every_recent_key(board: Blackboard) -> None:
    """A repeated key must not push another key out of the cache."""
    sdk = make_sdk(board)
    firsts: dict[str, str] = {}
    for index in range(64):
        key = f"k{index}"
        response = await sdk.submit_turn(f"turn {index}", idempotency_key=key)
        firsts[key] = response.turn_id
        await sdk.submit_turn(f"turn {index}", idempotency_key=key)

    for index, (key, turn_id) in enumerate(firsts.items()):
        repeat = await sdk.submit_turn(f"turn {index}", idempotency_key=key)
        assert repeat.turn_id == turn_id, f"the key {key} was pushed out of the cache"


async def test_an_expired_turn_is_distinguishable_from_an_unknown_one(
    board: Blackboard,
) -> None:
    """A turn that was forgotten is not the same as one that never existed."""
    sdk = make_sdk(board)
    first = await sdk.submit_turn("hello")
    for index in range(300):
        await sdk.submit_turn(f"turn {index}")
        # Let the turn settle: a turn that is still running is never
        # forgotten, so the registry cannot shrink until it has.
        await asyncio.sleep(0)

    expired = await sdk.read_turn(first.turn_id)
    assert expired.status == "expired"
    assert expired.errors[0].code == ErrorCode.NOT_FOUND
    assert expired.errors[0].details["reason"] == "expired"

    unknown = await sdk.read_turn("never-existed")
    assert unknown.status == "unknown"
    assert unknown.errors[0].code == ErrorCode.NOT_FOUND
    assert unknown.errors[0].details == {}


async def test_a_running_turn_is_never_evicted(board: Blackboard) -> None:
    """A turn that has not settled is still readable."""
    responder = _FirstTurnSlowResponder()
    sdk = make_sdk(board, _Router(), responder)
    running = await sdk.submit_turn("hello")
    for index in range(300):
        await sdk.submit_turn(f"turn {index}")
        await asyncio.sleep(0)

    responder.release.set()
    settled = await sdk.read_turn(running.turn_id)
    assert settled.status == "completed"


def test_the_conflict_error_maps_to_its_wire_code() -> None:
    """A kind with no wire code would be reported as an internal error."""
    assert _wire_code(ErrorKind.IDEMPOTENCY_CONFLICT) == ErrorCode.IDEMPOTENCY_CONFLICT


async def test_the_dispatch_conflict_is_an_error_envelope(board: Blackboard) -> None:
    """The conflict travels as an error, not as a response with the wrong turn."""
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
            payload={"text": "goodbye", "idempotency_key": "k1"},
        )
    )

    assert first.kind == "response"
    assert second.kind == "error"
    assert second.error is not None
    assert second.error.code == ErrorCode.IDEMPOTENCY_CONFLICT
    assert second.error.retryable == Retryability.TERMINAL
    assert second.error.details["reason"] == "payload_mismatch"
    assert second.error.details["idempotency_key"] == "k1"


async def test_a_blank_key_is_no_key_at_all(board: Blackboard) -> None:
    """A blank key does not bind a request, and does not bind other callers."""
    sdk = make_sdk(board)
    first = await sdk.submit_turn("hello", idempotency_key="  ")
    second = await sdk.submit_turn("hello", idempotency_key="  ")
    assert first.turn_id != second.turn_id
