"""Crash-safe tests for the memory route.

A route that writes is the seam's first writing path, so its crash
behaviour is worth pinning with a process that really dies: what is on disk
is whatever the filesystem was given, not what a mock says.

The write-ahead log's seams are the route's seams. A crash before the log's
`fsync` leaves the note undone; a crash after it leaves a durable record,
and the restore rebuilds the board with the note even though no caller ever
saw an answer. One window is newer: a crash between the log and the event
log leaves a commit the audit trail does not record, and the restore says so
rather than leaving an audit trail that looks complete and is not.
"""

from __future__ import annotations

import asyncio
import subprocess
import sys
from pathlib import Path

from platos_engine.engine import Engine
from platos_engine.gatekeeper import Gatekeeper
from platos_engine.memory import MemoryHandler
from platos_engine.persistence import EventLog, restore_board
from platos_engine.router import RuleRouter
from platos_engine.routes import RouteRegistry, RouteRule
from platos_engine.state import Blackboard, MissionFrame

CRASH_SCRIPT = Path(__file__).with_name("crash_memory_writer.py")


class _NoModel:
    """A responder that is never reached."""

    async def respond(self, turn: str, board: Blackboard) -> str:
        return "default answer"


def memory_engine(board: Blackboard, tmp_path: Path, handler=None) -> Engine:
    """Build an engine whose only route is the memory route."""
    registry = RouteRegistry(
        [RouteRule(action="memory", when="prefix", prefix="remember ", requires=["memory"])],
        {"memory": handler or MemoryHandler()},
    )
    return Engine(
        board=board,
        gatekeeper=Gatekeeper(storage_dir=tmp_path),
        router=RuleRouter(routes=registry),
        responder=_NoModel(),
        routes=registry,
    )


def crash(
    tmp_path: Path,
    point: str,
    *,
    goal: str = "memory mission",
    count: int = 1,
    crash_on: int | None = None,
) -> subprocess.CompletedProcess:
    """Run the crash script in a subprocess and return its result."""
    return subprocess.run(
        [
            sys.executable,
            str(CRASH_SCRIPT),
            str(tmp_path),
            point,
            goal,
            str(count),
            str(count if crash_on is None else crash_on),
        ],
        capture_output=True,
        text=True,
        check=False,
    )


def test_a_memory_write_lost_before_the_log_is_absent_after_restore(tmp_path: Path) -> None:
    """A note that never reached the log did not happen."""
    result = crash(tmp_path, "before_log")
    assert result.returncode == 91

    restored, report = restore_board(tmp_path, goal="memory mission")
    assert restored.notes == {}
    assert restored.seq == 0
    assert report.replayed_deltas == 0
    assert EventLog(tmp_path / "events.jsonl").event_counts() == {}


def test_a_memory_write_survives_a_crash_after_the_log(tmp_path: Path) -> None:
    """A note that reached the log survived the crash.

    The batch is durable before the live board is published, so a restore
    rebuilds the board with the note even though the process that wrote it
    died before anyone saw it.
    """
    result = crash(tmp_path, "after_log")
    assert result.returncode == 92

    restored, report = restore_board(tmp_path, goal="memory mission")
    assert restored.notes == {"note_0": "value 0"}
    assert restored.seq == 1
    assert report.replayed_deltas == 1


def test_a_memory_write_survives_a_crash_after_the_event(tmp_path: Path) -> None:
    result = crash(tmp_path, "after_event")
    assert result.returncode == 93

    restored, _ = restore_board(tmp_path, goal="memory mission")
    assert restored.notes == {"note_0": "value 0"}
    assert restored.seq == 1


def test_a_memory_write_survives_a_crash_after_the_snapshot(tmp_path: Path) -> None:
    result = crash(tmp_path, "after_snapshot")
    assert result.returncode == 94

    restored, _ = restore_board(tmp_path, goal="memory mission")
    assert restored.notes == {"note_0": "value 0"}
    assert restored.seq == 1


def test_a_crash_between_the_log_and_the_audit_leaves_a_reported_hole(tmp_path: Path) -> None:
    """The board is rebuilt from the log, and the audit trail says it has a hole."""
    result = crash(tmp_path, "after_log")
    assert result.returncode == 92

    restored, report = restore_board(tmp_path, goal="memory mission")
    assert restored.notes == {"note_0": "value 0"}
    assert any("the audit trail has a hole" in note for note in report.warnings)
    assert EventLog(tmp_path / "events.jsonl").event_counts() == {}


def test_a_crash_after_the_audit_leaves_no_hole(tmp_path: Path) -> None:
    result = crash(tmp_path, "after_event")
    assert result.returncode == 93

    _, report = restore_board(tmp_path, goal="memory mission")
    assert not any("the audit trail has a hole" in note for note in report.warnings)
    assert EventLog(tmp_path / "events.jsonl").event_counts()["committed"] == 1


def test_a_crash_before_the_log_on_the_third_note_keeps_the_first_two(
    tmp_path: Path,
) -> None:
    """A crash before the third note reaches the log loses that note and keeps the rest."""
    result = crash(tmp_path, "before_log", count=3, crash_on=3)
    assert result.returncode == 91

    restored, report = restore_board(tmp_path, goal="memory mission")
    assert restored.notes == {"note_0": "value 0", "note_1": "value 1"}
    assert restored.seq == 2
    # The first two notes were in the snapshot; the third never reached the
    # log, so nothing was replayed for it.
    assert report.snapshot_seq == 2
    assert report.replayed_deltas == 0


def test_a_crash_after_the_log_on_the_third_note_keeps_all_three(tmp_path: Path) -> None:
    """The third note reached the log, so it survives the crash that followed."""
    result = crash(tmp_path, "after_log", count=3, crash_on=3)
    assert result.returncode == 92

    restored, report = restore_board(tmp_path, goal="memory mission")
    assert restored.notes == {"note_0": "value 0", "note_1": "value 1", "note_2": "value 2"}
    assert restored.seq == 3
    # The first two notes were in the snapshot; the third came from the log.
    assert report.snapshot_seq == 2
    assert report.replayed_deltas == 1
    assert any("the audit trail has a hole" in note for note in report.warnings)


def test_a_crash_before_the_log_on_the_first_note_leaves_nothing(tmp_path: Path) -> None:
    result = crash(tmp_path, "before_log", count=3, crash_on=1)
    assert result.returncode == 91

    restored, report = restore_board(tmp_path, goal="memory mission")
    assert restored.notes == {}
    assert restored.seq == 0
    assert report.replayed_deltas == 0


def test_a_route_that_fails_leaves_no_trace(tmp_path: Path) -> None:
    """A route that raises before it proposes writes nothing at all."""

    class _Failing(MemoryHandler):
        async def run(self, turn, snapshot, decision):
            raise RuntimeError("the route failed")

    board = Blackboard(mission=MissionFrame(goal="memory mission"))
    engine = memory_engine(board, tmp_path, _Failing())
    result = asyncio.run(engine.process_turn("remember note_0 = value 0"))
    assert result.answer is None
    assert result.errors
    assert board.seq == 0
    assert board.notes == {}
    assert not (tmp_path / "wal.jsonl").exists()


def test_a_refused_memory_write_is_recorded_once_and_carries_no_value(tmp_path: Path) -> None:
    """The Gatekeeper's refusal is audited, and the audit discloses no value."""
    board = Blackboard(mission=MissionFrame(goal="memory mission"))
    engine = memory_engine(board, tmp_path)
    result = asyncio.run(engine.process_turn("remember goal = a secret new goal"))
    assert result.errors
    assert board.seq == 0

    events = EventLog(tmp_path / "events.jsonl").read_events()
    rejected = [event for event in events if event.get("type") == "rejected"]
    assert len(rejected) == 1
    assert rejected[0]["reason"] == "immutable"
    assert "secret" not in str(rejected[0])


def test_a_restore_reports_a_corrupt_audit_trail_instead_of_failing(tmp_path: Path) -> None:
    """The board can be rebuilt from the log even when the audit cannot be read."""
    board = Blackboard(mission=MissionFrame(goal="memory mission"))
    engine = memory_engine(board, tmp_path)
    asyncio.run(engine.process_turn("remember note_0 = value 0"))
    (tmp_path / "events.jsonl").write_text("this is not json\n", encoding="utf-8")

    restored, report = restore_board(tmp_path, goal="memory mission")
    assert restored.notes == {"note_0": "value 0"}
    assert any("the audit trail could not be read" in note for note in report.warnings)
