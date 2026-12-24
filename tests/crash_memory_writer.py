"""Record memories in a process that dies at a chosen point.

A crash test is only worth something if the process really dies, so what is
on disk is whatever the filesystem was given rather than what a mock says.
This script runs real turns through the memory route, so the crash happens
on the path an application takes, not on a direct commit.

The crash points are the seams in the write path, and a route's write has
the same seams as any other write:

* "before_log" — the note never reached the log, so it did not happen.
* "after_log" — the batch is durable, but the audit trail and the live board
  never saw it.
* "after_event" — the batch and its audit event are durable; the snapshot
  and the live board have not seen it.
* "after_snapshot" — the batch, the event, and the snapshot are durable, and
  only the live board is behind.

Each exits with a distinct code, so a test can tell the crash points apart.
The crash can be aimed at a chosen write, so a test can ask what survives
when the process dies partway through a run of notes.
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

from platos_engine.engine import Engine
from platos_engine.gatekeeper import Gatekeeper
from platos_engine.memory import MemoryHandler
from platos_engine.router import RuleRouter
from platos_engine.routes import RouteRegistry, RouteRule
from platos_engine.state import Blackboard, MissionFrame


class _NoModel:
    """A responder that fails if it is ever reached."""

    async def respond(self, turn: str, board: Blackboard) -> str:
        raise AssertionError("the memory route must not reach the responder")


class _Crashy(Gatekeeper):
    """A gatekeeper that counts its writes and dies at a chosen seam."""

    def __init__(self, *, crash_on: int = 1, **kwargs: object) -> None:
        super().__init__(**kwargs)  # type: ignore[arg-type]
        self.crash_on = crash_on
        self.writes = 0

    def _persist(self, board, candidate, committed) -> None:
        self.writes += 1
        super()._persist(board, candidate, committed)


class _CrashBeforeLog(_Crashy):
    """Die before the batch reaches the log."""

    def _append_batch(self, committed) -> None:
        if self.writes >= self.crash_on:
            os._exit(91)
        super()._append_batch(committed)


class _CrashAfterLog(_Crashy):
    """Die after the batch is durable, before the audit event is written."""

    def _append_commit_events(self, committed) -> None:
        if self.writes >= self.crash_on:
            os._exit(92)
        super()._append_commit_events(committed)


class _CrashAfterEvent(_Crashy):
    """Die after the audit event, before the compaction."""

    def _compact(self, candidate) -> None:
        if self.writes >= self.crash_on:
            os._exit(93)
        super()._compact(candidate)


class _CrashAfterSnapshot(_Crashy):
    """Die after the snapshot is written, before the live board is published."""

    def _publish(self, board, candidate) -> None:
        if self.writes >= self.crash_on:
            os._exit(94)
        super()._publish(board, candidate)


_GATEKEEPERS = {
    "before_log": _CrashBeforeLog,
    "after_log": _CrashAfterLog,
    "after_event": _CrashAfterEvent,
    "after_snapshot": _CrashAfterSnapshot,
}


def main(argv: list[str]) -> int:
    """Record notes through the route and die at the requested point."""
    storage_dir = Path(argv[0])
    crash_at = argv[1]
    goal = argv[2]
    count = int(argv[3]) if len(argv) > 3 else 1
    crash_on = int(argv[4]) if len(argv) > 4 else count
    board = Blackboard(mission=MissionFrame(goal=goal))
    gatekeeper = _GATEKEEPERS[crash_at](
        storage_dir=storage_dir,
        crash_on=crash_on,
        snapshot_every_commits=1,
    )
    registry = RouteRegistry(
        [RouteRule(action="memory", when="prefix", prefix="remember ", requires=["memory"])],
        {"memory": MemoryHandler()},
    )
    engine = Engine(
        board=board,
        gatekeeper=gatekeeper,
        router=RuleRouter(routes=registry),
        responder=_NoModel(),
        routes=registry,
    )

    async def run() -> None:
        for index in range(count):
            await engine.process_turn(f"remember note_{index} = value {index}")

    asyncio.run(run())
    print("recorded")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
