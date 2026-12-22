"""CLI entrypoint for Plato's Engine."""

from __future__ import annotations

import argparse
import os
import re
from pathlib import Path
from typing import Any

import yaml

from platos_engine.gatekeeper import Gatekeeper
from platos_engine.state import Blackboard, MissionFrame

_ENV_PATTERN = re.compile(r"\$\{([A-Z0-9_]+)(?::-(.*?))?\}")


def _expand_env(value: Any) -> Any:
    if isinstance(value, str):
        return _ENV_PATTERN.sub(
            lambda m: os.environ.get(m.group(1)) or (m.group(2) or ""), value
        )
    if isinstance(value, dict):
        return {k: _expand_env(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_expand_env(v) for v in value]
    return value


def load_config(path: Path) -> dict[str, Any]:
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    return _expand_env(raw)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="platos", description="Plato's Engine orchestrator")
    parser.add_argument(
        "--config",
        type=Path,
        default=Path("configs/thor_128gb.yaml"),
        help="Path to YAML configuration file",
    )
    parser.add_argument(
        "--goal",
        type=str,
        default="Maintain coherent, low-latency multi-agent execution.",
        help="Pinned top-level mission goal",
    )
    args = parser.parse_args(argv)

    cfg = load_config(args.config)
    gk_cfg = cfg.get("gatekeeper", {})
    bb_cfg = cfg.get("blackboard", {})

    gatekeeper = Gatekeeper(
        enforce_goal_immutability=gk_cfg.get("enforce_goal_immutability", True),
        reject_prose_transcripts=gk_cfg.get("reject_prose_transcripts", True),
        max_delta_bytes=gk_cfg.get("max_delta_bytes", 4096),
        max_history_deltas=bb_cfg.get("max_history_deltas", 25),
        storage_dir=Path(bb_cfg["storage_dir"]) if bb_cfg.get("persist_snapshots") else None,
    )

    board = Blackboard(mission=MissionFrame(goal=args.goal))
    print(board.mission.render_prefix())
    print(f"\nLoaded config: {args.config}")
    print(f"Local endpoint: {cfg['local_inference']['api_base']}")
    print(f"Prefix cache enabled: {cfg['local_inference']['prefix_cache']['enabled']}")
    print(f"Gatekeeper active (max_delta_bytes={gatekeeper.max_delta_bytes})")
    return 0
