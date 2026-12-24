"""Async turn orchestration with explicit background results and state commits."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol
from uuid import uuid4

from platos_engine.errors import EngineError, TurnError, classify_error, worker_error
from platos_engine.gatekeeper import Gatekeeper
from platos_engine.router import RouteAction, Router, RoutingDecision
from platos_engine.state import Blackboard, Delta
from platos_engine.workers.cloud import CloudWorker
from platos_engine.workers.fanout import FanoutWorker
from platos_engine.workers.sandbox import SandboxWorker

if TYPE_CHECKING:
    from platos_engine.routes import RouteRegistry


@dataclass(frozen=True)
class TurnResult:
    turn_id: str
    decision: RoutingDecision
    answer: str | None
    committed: tuple[Delta, ...] = ()
    errors: tuple[TurnError, ...] = ()


@dataclass(frozen=True)
class TurnHandle:
    turn_id: str
    decision: RoutingDecision
    filler_phrase: str | None
    task: asyncio.Task[TurnResult]


class Responder(Protocol):
    async def respond(self, turn: str, board: Blackboard) -> str: ...


class Engine:
    """Coordinate workers while keeping all writes behind the Gatekeeper."""

    def __init__(
        self,
        *,
        board: Blackboard,
        gatekeeper: Gatekeeper,
        router: Router,
        responder: Responder,
        cloud: CloudWorker | None = None,
        fanout: FanoutWorker | None = None,
        sandbox: SandboxWorker | None = None,
        emit_filler_on_async: bool = True,
        on_result: Callable[[TurnResult], None] | None = None,
        routes: RouteRegistry | None = None,
    ) -> None:
        self.board = board
        self.gatekeeper = gatekeeper
        self.router = router
        self.responder = responder
        self.cloud = cloud
        self.fanout = fanout
        self.sandbox = sandbox
        self.emit_filler_on_async = emit_filler_on_async
        self.on_result = on_result
        self.routes = routes
        self._pending: set[asyncio.Task[TurnResult]] = set()

    async def start_turn(self, turn: str) -> TurnHandle:
        """Route and start work; cloud filler is available before worker completion."""
        if not turn.strip() or len(turn) > 16000:
            raise ValueError("turn must contain 1–16000 characters")
        snapshot = self.gatekeeper.snapshot(self.board)
        decision = await self.router.route(turn, snapshot)
        if decision.base_seq != snapshot.seq:
            raise EngineError("router returned a decision for a different board sequence")
        filler = None
        if (
            decision.action == RouteAction.PHONE_A_FRIEND
            and self.emit_filler_on_async
            and self.cloud is not None
        ):
            filler = self.cloud.filler_phrase
        turn_id = uuid4().hex
        task = asyncio.create_task(self._execute(turn, snapshot, decision, turn_id))
        self._pending.add(task)
        task.add_done_callback(self._completed)
        return TurnHandle(turn_id=turn_id, decision=decision, filler_phrase=filler, task=task)

    def _completed(self, task: asyncio.Task[TurnResult]) -> None:
        self._pending.discard(task)
        if task.cancelled() or self.on_result is None:
            return
        result = task.result()
        self.on_result(result)

    async def _execute(
        self,
        turn: str,
        snapshot: Blackboard,
        decision: RoutingDecision,
        turn_id: str,
    ) -> TurnResult:
        committed: list[Delta] = []
        errors: list[TurnError] = []
        try:
            handler = None
            if self.routes is not None:
                handler = self.routes.handler(str(decision.action))
            if handler is not None:
                outcome = await handler.run(turn, snapshot, decision)
                errors.extend(outcome.errors)
                if outcome.proposals:
                    committed.extend(
                        await self.gatekeeper.commit_many_async(self.board, outcome.proposals)
                    )
                answer = outcome.answer
                if answer is None and not outcome.errors:
                    answer = await self.responder.respond(
                        turn, self.gatekeeper.snapshot(self.board)
                    )
                return TurnResult(
                    turn_id=turn_id,
                    decision=decision,
                    answer=answer,
                    committed=tuple(committed),
                    errors=tuple(errors),
                )
            if decision.action == RouteAction.LOCAL:
                answer = await self.responder.respond(turn, snapshot)
            elif decision.action == RouteAction.PHONE_A_FRIEND:
                if self.cloud is None:
                    raise EngineError("cloud escalation is not configured")
                proposal = await self.cloud.propose(turn, snapshot)
                committed.append(await self.gatekeeper.commit_async(self.board, proposal))
                answer = await self.responder.respond(turn, self.gatekeeper.snapshot(self.board))
            elif decision.action == RouteAction.FAN_OUT:
                if self.fanout is None:
                    raise EngineError("fan-out is not configured")
                outcome = await self.fanout.propose(turn, snapshot)
                errors.extend(
                    worker_error(failure.role, failure.error) for failure in outcome.failures
                )
                if not outcome.proposals:
                    raise EngineError("every fan-out branch failed validation or transport")
                committed.extend(
                    await self.gatekeeper.commit_many_async(self.board, outcome.proposals)
                )
                answer = await self.responder.respond(turn, self.gatekeeper.snapshot(self.board))
            elif decision.action == RouteAction.SIMULATE:
                if self.sandbox is None:
                    raise EngineError("simulation is not configured")
                if decision.assessment is None or decision.assessment.simulation_script is None:
                    raise EngineError("simulation route did not provide a script")
                result = await self.sandbox.run(
                    decision.assessment.simulation_script,
                    snapshot.seq,
                )
                committed.append(await self.gatekeeper.commit_async(self.board, result.proposal))
                answer = await self.responder.respond(turn, self.gatekeeper.snapshot(self.board))
            else:  # pragma: no cover - exhaustive enum guard
                raise EngineError(f"unsupported route {decision.action}")
            return TurnResult(
                turn_id=turn_id,
                decision=decision,
                answer=answer,
                committed=tuple(committed),
                errors=tuple(errors),
            )
        except Exception as error:
            errors.append(classify_error(error, current_seq=self.board.seq))
            return TurnResult(
                turn_id=turn_id,
                decision=decision,
                answer=None,
                committed=tuple(committed),
                errors=tuple(errors),
            )

    async def process_turn(self, turn: str) -> TurnResult:
        """Convenience API for one-shot execution and integration tests."""
        handle = await self.start_turn(turn)
        return await handle.task

    async def wait_idle(self) -> None:
        """Wait until all currently started turns have completed."""
        while self._pending:
            await asyncio.gather(*tuple(self._pending), return_exceptions=True)

    async def aclose(self) -> None:
        """Cancel unfinished turns during shutdown."""
        for task in tuple(self._pending):
            task.cancel()
        if self._pending:
            await asyncio.gather(*tuple(self._pending), return_exceptions=True)
