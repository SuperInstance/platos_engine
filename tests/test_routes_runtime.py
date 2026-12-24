"""The routes, driven through the real runtime, with no model in reach.

The unit tests build their own engine. This one builds the runtime the way
a deployment does — from the shipped configuration — and drives every route
through it.

The local model endpoint is not running, and nothing here mocks it. A route
that reached for inference would fail to connect, so a turn that completes
is the proof that the route contacted no model.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from platos_engine.cli import build_runtime
from platos_engine.config import load_config

CONFIG = Path(__file__).resolve().parents[1] / "configs" / "thor_128gb.yaml"


def build(tmp_path: Path):
    """Build the runtime the shipped configuration describes."""
    config = load_config(CONFIG)
    config["blackboard"]["storage_dir"] = str(tmp_path)
    return build_runtime(config, goal="Drive the routes with no model in reach.")


def test_every_route_in_the_shipped_configuration_answers_without_a_model(
    tmp_path: Path,
) -> None:
    runtime = build(tmp_path)

    async def drive() -> dict[str, object]:
        results = {}
        for turn in (
            "!state",
            "recall power",
            "verify power_budget = 65",
            "remember thor.power_budget = 65W sustained",
            'verify thor.power_budget = "65W sustained"',
        ):
            results[turn] = await runtime.engine.process_turn(turn)
        return results

    try:
        results = asyncio.run(drive())
    finally:
        asyncio.run(runtime.aclose())

    assert results["!state"].decision.action == "inspect"
    assert results["recall power"].decision.action == "recall"
    assert results["verify power_budget = 65"].decision.action == "verify"
    assert results["remember thor.power_budget = 65W sustained"].decision.action == "memory"
    for result in results.values():
        assert not result.errors
        assert result.answer is not None


def test_the_memory_route_writes_through_the_runtime(tmp_path: Path) -> None:
    runtime = build(tmp_path)

    async def drive():
        return await runtime.engine.process_turn("remember thor.power_budget = 65W sustained")

    try:
        result = asyncio.run(drive())
    finally:
        asyncio.run(runtime.aclose())

    assert result.committed[0].key == "thor.power_budget"
    assert runtime.engine.board.notes["thor.power_budget"] == "65W sustained"
    payload = json.loads(result.answer)
    assert payload["status"] == "recorded"
    assert payload["committed_seq"] == 1


def test_a_verify_turn_after_a_memory_turn_sees_the_note(tmp_path: Path) -> None:
    runtime = build(tmp_path)

    async def drive():
        await runtime.engine.process_turn("remember thor.power_budget = 65W sustained")
        return await runtime.engine.process_turn('verify thor.power_budget = "65W sustained"')

    try:
        result = asyncio.run(drive())
    finally:
        asyncio.run(runtime.aclose())

    payload = json.loads(result.answer)
    assert payload["verdict"] == "match"
    assert payload["observed"][0]["section"] == "notes"
