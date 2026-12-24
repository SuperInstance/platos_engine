"""Deterministic offline vertical-slice demo using a mocked model transport."""

from __future__ import annotations

import asyncio
import json

import httpx

from platos_engine.engine import Engine, TurnResult
from platos_engine.gatekeeper import Gatekeeper
from platos_engine.inference import OpenAICompatibleClient
from platos_engine.router import StructuredRouter
from platos_engine.state import Blackboard, MissionFrame
from platos_engine.workers.cloud import CloudWorker
from platos_engine.workers.local import LocalResponder


def _completion(content: str) -> httpx.Response:
    return httpx.Response(
        200,
        json={"choices": [{"message": {"content": content}, "finish_reason": "stop"}]},
    )


def _mock_model(request: httpx.Request) -> httpx.Response:
    payload = json.loads(request.content)
    task = payload["messages"][-1]["content"]
    if task.startswith("Assess this turn"):
        return _completion(
            json.dumps(
                {
                    "confidence": 0.2,
                    "ambiguity": 0.1,
                    "quantitative": False,
                    "rationale": "Fixed demo assessment selects cloud escalation.",
                    "simulation_script": None,
                }
            )
        )
    if task.startswith("Propose the most useful"):
        return _completion(
            json.dumps(
                {
                    "op": "set_fact",
                    "key": "demo_evidence",
                    "value": {"transport": "mocked", "external_requests": 0},
                    "confidence": 1.0,
                    "evidence_ref": "offline-demo",
                }
            )
        )
    if task.startswith("Provide the user-facing"):
        return _completion("The structured demo delta is now authoritative state.")
    raise AssertionError(f"Unexpected demo task: {task}")


async def run_demo() -> tuple[TurnResult, Blackboard]:
    """Run router -> cloud worker -> Gatekeeper -> responder without network access."""
    transport = httpx.MockTransport(_mock_model)
    async with httpx.AsyncClient(transport=transport) as http_client:
        local = OpenAICompatibleClient(
            api_base="http://local.invalid/v1",
            model="offline-local",
            client=http_client,
        )
        cloud = OpenAICompatibleClient(
            api_base="http://cloud.invalid/v1",
            model="offline-cloud",
            api_key="not-a-real-key",
            client=http_client,
        )
        board = Blackboard(
            mission=MissionFrame(
                goal="Demonstrate a validated state commit without external services."
            )
        )
        engine = Engine(
            board=board,
            gatekeeper=Gatekeeper(),
            router=StructuredRouter(local),
            responder=LocalResponder(local),
            cloud=CloudWorker(cloud),
        )
        result = await engine.process_turn("Demonstrate asynchronous evidence injection.")
        return result, board


def main() -> int:
    result, board = asyncio.run(run_demo())
    print("Offline mocked demo: no model, cloud, Docker, or hardware requests were made.")
    print(f"route={result.decision.action.value} rule={result.decision.rule}")
    print(f"answer={result.answer}")
    print(f"errors={[(error.kind.value, error.message) for error in result.errors]}")
    print(board.render_state_diff())
    return 1 if result.errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
