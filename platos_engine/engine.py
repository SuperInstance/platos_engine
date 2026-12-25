"""Async turn orchestration with explicit background results and state commits."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol
from uuid import uuid4

from platos_engine.errors import EngineError, TurnError, classify_error, worker_error
from platos_engine.gatekeeper import Gatekeeper, GatekeeperError
from platos_engine.router import RouteAction, Router, RoutingDecision
from platos_engine.routes import MAX_ROUTE_PROPOSALS, RouteHandler
from platos_engine.state import Blackboard, Delta, DeltaProposal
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
    warnings: tuple[str, ...] = ()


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
        warnings: list[str] = []
        try:
            handler = None
            if self.routes is not None:
                handler = self.routes.handler(str(decision.action))
            if handler is not None:
                outcome = await handler.run(turn, snapshot, decision)
                errors.extend(outcome.errors)
                route_committed: tuple[Delta, ...] = ()
                refusal: TurnError | None = None
                if outcome.proposals:
                    try:
                        self._check_route_proposals(handler, outcome.proposals, snapshot)
                        report = await self.gatekeeper.commit_many_reported_async(
                            self.board, outcome.proposals
                        )
                        route_committed = report.committed
                        warnings.extend(report.warnings)
                    except Exception as error:
                        # A refused route write keeps the route's answer, so
                        # the caller can see what was attempted alongside the
                        # reason it did not happen.
                        refusal = classify_error(error, current_seq=self.board.seq)
                committed.extend(route_committed)
                answer = outcome.answer
                reporter = getattr(handler, "report_outcome", None)
                if reporter is not None:
                    reported = await reporter(
                        turn,
                        self.gatekeeper.snapshot(self.board),
                        decision,
                        route_committed,
                        tuple(errors) + ((refusal,) if refusal is not None else ()),
                    )
                    if reported is not None:
                        answer = reported
                if refusal is not None:
                    errors.append(refusal)
                if answer is None and not errors:
                    answer = await self.responder.respond(
                        turn, self.gatekeeper.snapshot(self.board)
                    )
                return TurnResult(
                    turn_id=turn_id,
                    decision=decision,
                    answer=answer,
                    committed=tuple(committed),
                    errors=tuple(errors),
                    warnings=tuple(warnings),
                )
            if decision.action == RouteAction.LOCAL:
                answer = await self.responder.respond(turn, snapshot)
            elif decision.action == RouteAction.PHONE_A_FRIEND:
                if self.cloud is None:
                    raise EngineError("cloud escalation is not configured")
                proposal = await self.cloud.propose(turn, snapshot)
                report = await self.gatekeeper.commit_many_reported_async(self.board, [proposal])
                committed.extend(report.committed)
                warnings.extend(report.warnings)
                answer = await self.responder.respond(turn, self.gatekeeper.snapshot(self.board))
            elif decision.action == RouteAction.FAN_OUT:
                if self.fanout is None:
                    raise EngineError("fan-out is not configured")
                fanout_outcome = await self.fanout.propose(turn, snapshot)
                errors.extend(
                    worker_error(failure.role, failure.error) for failure in fanout_outcome.failures
                )
                if not fanout_outcome.proposals:
                    raise EngineError("every fan-out branch failed validation or transport")
                report = await self.gatekeeper.commit_many_reported_async(
                    self.board, fanout_outcome.proposals
                )
                committed.extend(report.committed)
                warnings.extend(report.warnings)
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
                report = await self.gatekeeper.commit_many_reported_async(
                    self.board, [result.proposal]
                )
                committed.extend(report.committed)
                warnings.extend(report.warnings)
                answer = await self.responder.respond(turn, self.gatekeeper.snapshot(self.board))
            else:
                raise EngineError(f"unsupported route {decision.action}")
            return TurnResult(
                turn_id=turn_id,
                decision=decision,
                answer=answer,
                committed=tuple(committed),
                errors=tuple(errors),
                warnings=tuple(warnings),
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

    @staticmethod
    def _check_route_proposals(
        handler: RouteHandler,
        proposals: tuple[DeltaProposal, ...],
        snapshot: Blackboard,
    ) -> None:
        """Refuse a route's proposals that break the seam's guarantees.

        The Gatekeeper checks the values. These three belong to the seam: a
        route writes against the sequence it read, a route writes only as
        itself, and a route turn is bounded.
        """
        if len(proposals) > MAX_ROUTE_PROPOSALS:
            raise GatekeeperError(
                f"route {handler.name!r} proposed {len(proposals)} deltas; the limit is "
                f"{MAX_ROUTE_PROPOSALS}"
            )
        for proposal in proposals:
            if proposal.expected_seq != snapshot.seq:
                raise GatekeeperError(
                    f"route {handler.name!r} proposed delta {proposal.key!r} for sequence "
                    f"{proposal.expected_seq}, but it read the board at {snapshot.seq}"
                )
            if proposal.agent_id != handler.name:
                raise GatekeeperError(
                    f"route {handler.name!r} proposed delta {proposal.key!r} stamped with "
                    f"writer {proposal.agent_id!r}; a route may only write as itself"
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
