"""Commit deltas in a process that dies at a chosen point.

A crash test is only worth something if the process really dies, so the state
on disk is whatever the filesystem was given rather than what a mock says.
This script is run as a subprocess by the persistence tests.

The crash points are the seams in the write path:

* "before_log" — the commit never reached the log, so it did not happen.
* "after_log" — the batch is durable, but neither the snapshot nor the live
  board ever saw it.
* "after_snapshot" — the batch and the snapshot are durable, and only the
  live board is behind.

Each exits with a distinct code, so a test can tell the crash points apart.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from platos_engine.gatekeeper import Gatekeeper
from platos_engine.state import Blackboard, DeltaProposal, DeltaSource, MissionFrame


class _CrashBeforeLog(Gatekeeper):
    """Die before the batch reaches the log."""

    def _persist(self, board, candidate, committed) -> None:
        os._exit(91)


class _CrashAfterLog(Gatekeeper):
    """Die after the batch is durable, before the compaction."""

    def _compact(self, candidate) -> None:
        os._exit(92)


class _CrashAfterSnapshot(Gatekeeper):
    """Die after the snapshot is written, before the live board is published."""

    @staticmethod
    def _publish(board, candidate) -> None:
        os._exit(93)


_GATEKEEPERS = {
    "before_log": _CrashBeforeLog,
    "after_log": _CrashAfterLog,
    "after_snapshot": _CrashAfterSnapshot,
}


def main(argv: list[str]) -> int:
    """Commit one batch and die at the requested point."""
    storage_dir = Path(argv[0])
    crash_at = argv[1]
    goal = argv[2]
    board = Blackboard(mission=MissionFrame(goal=goal))
    gatekeeper = _GATEKEEPERS[crash_at](storage_dir=storage_dir, snapshot_every_commits=1)
    gatekeeper.commit(
        board,
        DeltaProposal(
            source=DeltaSource.AGENT,
            agent_id="peer",
            op="set_fact",
            key="crashed",
            value="written before the crash",
            expected_seq=0,
        ),
    )
    print("committed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
