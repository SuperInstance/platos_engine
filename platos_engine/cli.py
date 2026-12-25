"""Live text CLI for Plato's Engine."""

from __future__ import annotations

import argparse
import asyncio
import sys
import warnings
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from platos_engine.config import load_config, load_env_file
from platos_engine.engine import Engine, TurnResult
from platos_engine.gatekeeper import Gatekeeper
from platos_engine.inference import OpenAICompatibleClient
from platos_engine.memory import MemoryHandler
from platos_engine.persistence import RestoreReport, restore_board
from platos_engine.prompts import PromptFactory
from platos_engine.recall import RecallHandler
from platos_engine.router import RouterAssessment, RuleRouter, StructuredRouter
from platos_engine.routes import InspectHandler, RouteRegistry, RouteRule, build_registry
from platos_engine.schema import prepare_schema
from platos_engine.state import BOARD_SECTIONS, Blackboard, MissionFrame
from platos_engine.verify import VerifyHandler
from platos_engine.workers.cloud import CloudWorker
from platos_engine.workers.common import ModelDelta
from platos_engine.workers.fanout import FanoutRole, FanoutWorker
from platos_engine.workers.local import LocalResponder
from platos_engine.workers.sandbox import SandboxWorker


@dataclass
class Runtime:
    engine: Engine
    local_client: OpenAICompatibleClient
    cloud_client: OpenAICompatibleClient | None
    restore_report: RestoreReport | None = None

    async def aclose(self) -> None:
        await self.engine.wait_idle()
        await self.local_client.aclose()
        if self.cloud_client is not None:
            await self.cloud_client.aclose()


def build_runtime(
    cfg: dict[str, Any],
    *,
    goal: str,
    rule_router: bool = False,
    on_result: Any = None,
    routes: Mapping[str, Any] | None = None,
) -> Runtime:
    """Construct the live runtime; no requests are made until a turn starts."""
    local_cfg = cfg["local_inference"]
    router_cfg = cfg.get("router", {})
    gatekeeper_cfg = cfg.get("gatekeeper", {})
    board_cfg = cfg.get("blackboard", {})
    prompts = PromptFactory(
        max_state_chars=int(local_cfg.get("prefix_cache", {}).get("max_state_diff_chars", 12000))
    )
    local_client = OpenAICompatibleClient(
        api_base=local_cfg["api_base"],
        model=local_cfg["model"],
        api_key=local_cfg.get("api_key"),
        timeout_sec=float(local_cfg.get("request_timeout_sec", 15.0)),
        max_tokens=int(local_cfg.get("max_tokens", 512)),
        temperature=float(local_cfg.get("temperature", 0.4)),
        prefer_strict_schema=bool(local_cfg.get("prefer_strict_schema", True)),
    )
    max_history_deltas = int(board_cfg.get("max_history_deltas", 25))
    storage_dir = Path(board_cfg["storage_dir"]) if board_cfg.get("persistence") else None
    board = Blackboard(mission=MissionFrame(goal=goal))
    restore_report: RestoreReport | None = None
    if storage_dir is not None:
        # Persistence is a load as well as a write: a board that was left
        # behind by an earlier run is restored, and a run that finds nothing
        # persisted starts a mission and records it.
        board, restore_report = restore_board(
            storage_dir,
            goal=goal,
            max_history_deltas=max_history_deltas,
        )
        notes = (
            restore_report.discarded
            + restore_report.rejected_snapshots
            + restore_report.gaps
            + restore_report.warnings
        )
        for note in notes:
            warnings.warn(note, stacklevel=2)
    gatekeeper = Gatekeeper(
        enforce_goal_immutability=bool(gatekeeper_cfg.get("enforce_goal_immutability", True)),
        reject_prose_transcripts=bool(gatekeeper_cfg.get("reject_prose_transcripts", True)),
        max_delta_bytes=int(gatekeeper_cfg.get("max_delta_bytes", 4096)),
        max_history_deltas=max_history_deltas,
        storage_dir=storage_dir,
        require_expected_seq=bool(gatekeeper_cfg.get("require_expected_seq", True)),
        conflict_policy=gatekeeper_cfg.get("conflict_policy", "last_write_wins"),
        snapshot_every_commits=int(board_cfg.get("snapshot_every_commits", 10)),
    )
    confidence_threshold = float(router_cfg.get("confidence_threshold", 0.72))
    ambiguity_threshold = float(router_cfg.get("ambiguity_threshold", 0.65))
    require_sim_for_quantitative = bool(router_cfg.get("require_sim_for_quantitative", True))
    registry = _build_route_registry(cfg, routes)
    router = (
        RuleRouter(
            confidence_threshold=confidence_threshold,
            ambiguity_threshold=ambiguity_threshold,
            require_sim_for_quantitative=require_sim_for_quantitative,
            routes=registry,
        )
        if rule_router
        else StructuredRouter(
            local_client,
            prompts=prompts,
            confidence_threshold=confidence_threshold,
            ambiguity_threshold=ambiguity_threshold,
            require_sim_for_quantitative=require_sim_for_quantitative,
            routes=registry,
        )
    )
    cloud_client = None
    cloud = None
    cloud_cfg = cfg.get("cloud_escalation", {})
    if cloud_cfg.get("enabled"):
        cloud_client = OpenAICompatibleClient(
            api_base=cloud_cfg["api_base"],
            model=cloud_cfg["model"],
            api_key=cloud_cfg.get("api_key"),
            timeout_sec=float(cloud_cfg.get("timeout_sec", 30.0)),
            max_tokens=768,
            temperature=0.1,
            prefer_strict_schema=bool(cloud_cfg.get("prefer_strict_schema", True)),
        )
        cloud = CloudWorker(
            cloud_client,
            filler_phrase=cloud_cfg.get("filler_phrase", "Checking that now."),
            prompts=prompts,
        )
    fanout = None
    fanout_cfg = cfg.get("fanout", {})
    if fanout_cfg.get("enabled"):
        fanout = FanoutWorker(
            local_client,
            [FanoutRole.model_validate(role) for role in fanout_cfg.get("roles", [])],
            max_branches=int(fanout_cfg.get("max_branches", 4)),
            branch_max_tokens=int(fanout_cfg.get("branch_max_tokens", 384)),
            temperature=float(fanout_cfg.get("temperature", 0.7)),
            prompts=prompts,
        )
    sandbox = None
    simulation_cfg = cfg.get("simulation", {})
    if simulation_cfg.get("enabled"):
        sandbox = SandboxWorker(
            container_name=simulation_cfg.get("container_name", "sim-sandbox"),
            exec_timeout_sec=float(simulation_cfg.get("exec_timeout_sec", 20)),
            max_stdout_bytes=int(simulation_cfg.get("max_stdout_bytes", 8192)),
            max_script_bytes=int(simulation_cfg.get("max_script_bytes", 16000)),
            allow_network=bool(simulation_cfg.get("allow_network", False)),
        )
    engine = Engine(
        board=board,
        gatekeeper=gatekeeper,
        router=router,
        responder=LocalResponder(local_client, prompts),
        cloud=cloud,
        fanout=fanout,
        sandbox=sandbox,
        emit_filler_on_async=bool(cloud_cfg.get("emit_filler_on_async", True)),
        on_result=on_result,
        routes=registry,
    )
    return Runtime(
        engine=engine,
        local_client=local_client,
        cloud_client=cloud_client,
        restore_report=restore_report,
    )


def _build_route_registry(
    cfg: dict[str, Any],
    handlers: Mapping[str, Any] | None = None,
) -> RouteRegistry | None:
    """Build the route registry from configuration and installed handlers.

    Rules are consulted before the built-in precedence. A rule whose route
    is not registered is skipped, so a configuration may name a route that an
    application has not installed.

    A handler is installed in code, by the deployment, and passed here. The
    configuration selects among the installed handlers and can disable one;
    it cannot install one, and it imports nothing.
    """
    router_cfg = cfg.get("router", {}) or {}
    routes_cfg = cfg.get("routes", {}) or {}
    rules = [RouteRule.model_validate(rule) for rule in router_cfg.get("rules", []) or []]
    prefixes = _prefixes_by_action(rules)
    installed: dict[str, Any] = dict(handlers or {})
    disabled: set[str] = set()
    for name, handler_cfg in routes_cfg.items():
        if not isinstance(handler_cfg, dict):
            continue
        if not bool(handler_cfg.get("enabled", True)):
            # A route the configuration turns off is not missing, so it is
            # not reported as one.
            disabled.add(name)
            installed.pop(name, None)
            continue
        if name == "inspect":
            installed[name] = InspectHandler()
        elif name == "recall":
            installed[name] = RecallHandler(prefix=prefixes.get("recall", "recall "))
        elif name == "verify":
            installed[name] = VerifyHandler(
                prefix=prefixes.get("verify", "verify "),
                sections=tuple(handler_cfg.get("sections", BOARD_SECTIONS)),
                max_expected_bytes=int(handler_cfg.get("max_expected_bytes", 4096)),
                max_value_bytes=int(handler_cfg.get("max_value_bytes", 4096)),
            )
        elif name == "memory":
            installed[name] = MemoryHandler(
                prefix=prefixes.get("memory", "remember "),
                readback=bool(handler_cfg.get("readback", True)),
                json_values=bool(handler_cfg.get("json_values", True)),
            )
    for name in routes_cfg:
        if name not in installed and name not in disabled:
            warnings.warn(
                f"route {name!r} is named in the configuration but no handler is installed, "
                "so the rules that select it are skipped",
                stacklevel=2,
            )
    if not rules and not installed:
        return None
    return build_registry(rules, installed)


def _prefixes_by_action(rules: Sequence[RouteRule]) -> dict[str, str]:
    """Return the prefix each action's rule matches on.

    The rule is the single source of truth about which part of a turn is a
    command, so a handler is built with the prefix of the rule that selects
    it. A handler that disagrees with its rule would silently parse the
    wrong text.
    """
    prefixes: dict[str, str] = {}
    for rule in rules:
        if rule.when == "prefix" and rule.prefix and rule.action not in prefixes:
            prefixes[rule.action] = rule.prefix
    return prefixes


def _print_result(result: TurnResult) -> None:
    for error in result.errors:
        print(f"worker warning: {error.kind.value}: {error.message}", file=sys.stderr)
    for delta in result.committed:
        print(f"committed seq={delta.seq} {delta.op} {delta.key}")
    if result.answer:
        print(f"platos> {result.answer}")


async def _run(args: argparse.Namespace) -> int:
    load_env_file(args.env_file)
    cfg = load_config(args.config)
    runtime = build_runtime(
        cfg,
        goal=args.goal,
        rule_router=args.rule_router,
        on_result=None if args.once else _print_result,
    )
    if args.check:
        local = cfg["local_inference"]
        print(f"Config valid: {args.config}")
        print(f"Local model: {local['model']}")
        print(f"Local endpoint: {local['api_base']}")
        print(
            "Prefix cache requested: "
            f"{local.get('prefix_cache', {}).get('enabled', False)} "
            "(server cache hits are not measured by this check)"
        )
        router_schema, router_strict = prepare_schema(RouterAssessment.model_json_schema())
        delta_schema, delta_strict = prepare_schema(ModelDelta.model_json_schema())
        print(
            "Structured output: "
            f"router={'strict' if router_strict else 'loose'}, "
            f"deltas={'strict' if delta_strict else 'loose'} "
            "(loose means the provider schema cannot express free-form JSON values; "
            "the local model still validates the response)"
        )
        await runtime.aclose()
        return 0
    try:
        if args.once:
            handle = await runtime.engine.start_turn(args.once)
            print(f"route={handle.decision.action} rule={handle.decision.rule}")
            if handle.filler_phrase:
                print(f"platos> {handle.filler_phrase}")
            result = await handle.task
            _print_result(result)
            return 1 if result.errors else 0
        print("Plato's Engine text loop. Type 'exit' to quit; workers may finish in background.")
        while True:
            try:
                turn = await asyncio.to_thread(input, "you> ")
            except EOFError:
                break
            if turn.strip().lower() in {"exit", "quit"}:
                break
            if not turn.strip():
                continue
            handle = await runtime.engine.start_turn(turn)
            print(f"route={handle.decision.action} rule={handle.decision.rule}")
            if handle.filler_phrase:
                print(f"platos> {handle.filler_phrase}")
        return 0
    finally:
        await runtime.aclose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="platos", description="Plato's Engine orchestrator")
    parser.add_argument("--config", type=Path, default=Path("configs/thor_128gb.yaml"))
    parser.add_argument("--env-file", type=Path, default=Path(".env"))
    parser.add_argument(
        "--goal",
        default="Maintain coherent, low-latency multi-agent execution.",
        help="Pinned top-level mission goal",
    )
    parser.add_argument("--once", help="Process one turn and exit")
    parser.add_argument("--check", action="store_true", help="Validate and summarize configuration")
    parser.add_argument(
        "--rule-router",
        action="store_true",
        help="Use transparent development heuristics instead of the structured model router",
    )
    args = parser.parse_args(argv)
    try:
        return asyncio.run(_run(args))
    except (FileNotFoundError, KeyError, TypeError, ValueError) as error:
        print(f"configuration error: {error}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
