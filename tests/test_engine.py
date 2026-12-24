import asyncio
import json

import httpx
import pytest

from platos_engine.engine import Engine, EngineError
from platos_engine.errors import ErrorKind
from platos_engine.gatekeeper import Gatekeeper
from platos_engine.inference import InferenceError, OpenAICompatibleClient
from platos_engine.router import (
    RouteAction,
    RouterAssessment,
    RoutingDecision,
    StructuredRouter,
)
from platos_engine.state import Blackboard, DeltaProposal, DeltaSource
from platos_engine.workers.cloud import CloudWorker
from platos_engine.workers.fanout import BranchFailure, FanoutOutcome
from platos_engine.workers.local import LocalResponder
from platos_engine.workers.sandbox import SandboxResult


def decision(action: RouteAction, base_seq: int = 0, script: str | None = None):
    return RoutingDecision(
        action=action,
        assessment=RouterAssessment(
            confidence=0.5,
            ambiguity=0.1,
            quantitative=action == RouteAction.SIMULATE,
            rationale="controlled test route",
            simulation_script=script,
        ),
        base_seq=base_seq,
        rule="test",
    )


class StaticRouter:
    def __init__(self, result: RoutingDecision) -> None:
        self.result = result

    async def route(self, turn: str, board: Blackboard) -> RoutingDecision:
        return self.result


class Responder:
    def __init__(self, fail: bool = False) -> None:
        self.boards = []
        self.fail = fail

    async def respond(self, turn: str, board: Blackboard) -> str:
        self.boards.append(board.model_copy(deep=True))
        if self.fail:
            raise RuntimeError("responder unavailable")
        return f"answer at seq {board.seq}"


class ControlledCloud:
    filler_phrase = "Checking asynchronously."

    def __init__(self, *, gated: bool = False, fail: bool = False) -> None:
        self.release = asyncio.Event()
        self.gated = gated
        self.fail = fail
        self.started = 0

    async def propose(self, turn: str, board: Blackboard) -> DeltaProposal:
        self.started += 1
        if self.gated:
            await self.release.wait()
        if self.fail:
            raise InferenceError("cloud unavailable")
        return DeltaProposal(
            source=DeltaSource.CLOUD,
            agent_id="cloud-1",
            op="set_fact",
            key=f"cloud-{self.started}",
            value={"turn": turn},
            expected_seq=board.seq,
        )


class ControlledFanout:
    def __init__(self, *, empty: bool = False) -> None:
        self.empty = empty

    async def propose(self, turn: str, board: Blackboard) -> FanoutOutcome:
        proposals = ()
        if not self.empty:
            proposals = (
                DeltaProposal(
                    source=DeltaSource.FANOUT,
                    agent_id="skeptic",
                    op="set_fact",
                    key="risk",
                    value="bounded",
                    expected_seq=board.seq,
                ),
                DeltaProposal(
                    source=DeltaSource.FANOUT,
                    agent_id="builder",
                    op="set_open_question",
                    key="next_step",
                    value="Validate on target hardware",
                    expected_seq=board.seq,
                ),
            )
        return FanoutOutcome(
            proposals=proposals,
            failures=(BranchFailure("verifier", "controlled failure"),),
            shared_prefix_sha256="test-hash",
        )


class ControlledSandbox:
    async def run(self, script: str, board_seq: int) -> SandboxResult:
        return SandboxResult(
            proposal=DeltaProposal(
                source=DeltaSource.SIMULATION,
                agent_id="sandbox-1",
                op="record_sim_result",
                key="calculation",
                value={"answer": 4},
                expected_seq=board_seq,
            ),
            duration_ms=1,
        )


def make_engine(board, action, worker=None, responder=None) -> Engine:
    kwargs = {}
    if action == RouteAction.PHONE_A_FRIEND:
        kwargs["cloud"] = worker
    elif action == RouteAction.FAN_OUT:
        kwargs["fanout"] = worker
    elif action == RouteAction.SIMULATE:
        kwargs["sandbox"] = worker
    return Engine(
        board=board,
        gatekeeper=Gatekeeper(),
        router=StaticRouter(decision(action, board.seq, "print('mock')")),
        responder=responder or Responder(),
        **kwargs,
    )


async def test_cloud_filler_is_available_before_worker_finishes(board: Blackboard) -> None:
    cloud = ControlledCloud(gated=True)
    engine = make_engine(board, RouteAction.PHONE_A_FRIEND, cloud)
    handle = await engine.start_turn("uncertain question")
    assert handle.filler_phrase == "Checking asynchronously."
    await asyncio.sleep(0)
    assert cloud.started == 1
    assert not handle.task.done()
    cloud.release.set()
    result = await handle.task
    assert result.answer == "answer at seq 1"
    assert len(result.committed) == 1
    assert board.seq == 1


async def test_worker_failure_cannot_commit_or_invent_answer(board: Blackboard) -> None:
    engine = make_engine(
        board,
        RouteAction.PHONE_A_FRIEND,
        ControlledCloud(fail=True),
    )
    result = await engine.process_turn("question")
    assert result.answer is None
    assert result.committed == ()
    assert "cloud unavailable" in result.errors[0].message
    assert result.errors[0].kind == ErrorKind.INFERENCE_FAILED
    assert result.errors[0].retryable is True
    assert board.seq == 0


async def test_fanout_commits_successful_branches_atomically(board: Blackboard) -> None:
    responder = Responder()
    engine = make_engine(board, RouteAction.FAN_OUT, ControlledFanout(), responder)
    result = await engine.process_turn("compare")
    assert [delta.seq for delta in result.committed] == [1, 2]
    assert board.facts["risk"] == "bounded"
    assert board.open_questions["next_step"] == "Validate on target hardware"
    assert responder.boards[0].seq == 2
    assert len(result.errors) == 1
    assert result.errors[0].message == "verifier: controlled failure"
    assert result.errors[0].kind == ErrorKind.WORKER_FAILED


async def test_all_fanout_failures_do_not_commit(board: Blackboard) -> None:
    engine = make_engine(board, RouteAction.FAN_OUT, ControlledFanout(empty=True))
    result = await engine.process_turn("compare")
    assert result.answer is None
    assert result.committed == ()
    assert board.seq == 0
    assert any("every fan-out branch failed" in error.message for error in result.errors)


async def test_simulation_commits_result_before_response(board: Blackboard) -> None:
    engine = make_engine(board, RouteAction.SIMULATE, ControlledSandbox())
    result = await engine.process_turn("calculate")
    assert result.answer == "answer at seq 1"
    assert board.sim_results["calculation"] == {"answer": 4}


async def test_response_failure_preserves_committed_evidence(board: Blackboard) -> None:
    engine = make_engine(
        board,
        RouteAction.PHONE_A_FRIEND,
        ControlledCloud(),
        Responder(fail=True),
    )
    result = await engine.process_turn("question")
    assert result.answer is None
    assert len(result.committed) == 1
    assert board.seq == 1
    assert "responder unavailable" in result.errors[-1].message


async def test_concurrent_stale_worker_cannot_overwrite_newer_turn(board: Blackboard) -> None:
    cloud = ControlledCloud(gated=True)
    engine = make_engine(board, RouteAction.PHONE_A_FRIEND, cloud)
    first = await engine.start_turn("first")
    second = await engine.start_turn("second")
    await asyncio.sleep(0)
    cloud.release.set()
    results = await asyncio.gather(first.task, second.task)
    assert sum(len(result.committed) for result in results) == 1
    assert (
        sum(
            "Rejected stale delta" in error.message for result in results for error in result.errors
        )
        == 1
    )
    assert board.seq == 1


async def test_router_sequence_mismatch_is_rejected(board: Blackboard) -> None:
    engine = Engine(
        board=board,
        gatekeeper=Gatekeeper(),
        router=StaticRouter(decision(RouteAction.LOCAL, base_seq=1)),
        responder=Responder(),
    )
    with pytest.raises(EngineError, match="different board sequence"):
        await engine.start_turn("question")


async def test_local_route_does_not_mutate_state(board: Blackboard) -> None:
    engine = make_engine(board, RouteAction.LOCAL)
    result = await engine.process_turn("question")
    assert result.answer == "answer at seq 0"
    assert result.committed == ()
    assert board.seq == 0


async def test_mocked_end_to_end_router_worker_commit_and_projection(
    board: Blackboard,
) -> None:
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        requests.append(payload)
        task = payload["messages"][-1]["content"]
        if task.startswith("Assess this turn"):
            content = json.dumps(
                {
                    "confidence": 0.2,
                    "ambiguity": 0.1,
                    "quantitative": False,
                    "rationale": "Controlled low-confidence assessment",
                    "simulation_script": None,
                }
            )
        elif task.startswith("Propose the most useful"):
            content = json.dumps(
                {
                    "op": "set_fact",
                    "key": "cloud_evidence",
                    "value": {"status": "mocked"},
                    "confidence": 0.9,
                    "evidence_ref": "test-transport",
                }
            )
        elif task.startswith("Provide the user-facing"):
            content = "Answer generated after the mocked commit."
        else:
            raise AssertionError(f"unexpected task: {task}")
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": content}, "finish_reason": "stop"}]},
        )

    transport = httpx.MockTransport(handler)
    local_http = httpx.AsyncClient(transport=transport)
    cloud_http = httpx.AsyncClient(transport=transport)
    local = OpenAICompatibleClient(
        api_base="http://local.test/v1", model="local", client=local_http
    )
    cloud = OpenAICompatibleClient(
        api_base="http://cloud.test/v1",
        model="cloud",
        api_key="test-only",
        client=cloud_http,
    )
    engine = Engine(
        board=board,
        gatekeeper=Gatekeeper(),
        router=StructuredRouter(local),
        responder=LocalResponder(local),
        cloud=CloudWorker(cloud),
    )
    try:
        result = await engine.process_turn("Use cloud evidence")
        assert result.decision.action == RouteAction.PHONE_A_FRIEND
        assert result.answer == "Answer generated after the mocked commit."
        assert not result.errors
        assert len(result.committed) == 1
        projection = json.loads(board.render_state_diff())
        assert projection["facts"]["cloud_evidence"] == {"status": "mocked"}
        assert projection["recent_deltas"] == [
            {
                "seq": 1,
                "source": "cloud",
                "op": "set_fact",
                "key": "cloud_evidence",
                "applied": True,
            }
        ]
        assert len(requests) == 3
        assert all(
            payload["messages"][0]["content"].startswith(board.mission.render_prefix())
            for payload in requests
        )
    finally:
        await local_http.aclose()
        await cloud_http.aclose()
