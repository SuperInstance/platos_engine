"""Tests for durable persistence and restore.

The exit criterion for this tranche: a deterministic test kills a process and
rebuilds an identical board from the log plus the snapshot, and every
rejection is a structured event.

These tests write to a temporary directory and read it back. They contact no
model, cloud, container, or network.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from platos_engine.cli import build_runtime
from platos_engine.config import load_config
from platos_engine.gatekeeper import Gatekeeper, GatekeeperError
from platos_engine.persistence import (
    EVENTS_NAME,
    WAL_NAME,
    EventLog,
    RestoreError,
    WriteAheadLog,
    restore_board,
)
from platos_engine.state import Blackboard, DeltaProposal, DeltaSource, MissionFrame

CRASH_SCRIPT = Path(__file__).parent / "crash_writer.py"
CONFIG_PATH = Path(__file__).resolve().parent.parent / "configs" / "thor_128gb.yaml"


def make_proposal(
    key: str,
    value: object,
    *,
    expected_seq: int,
    op: str = "set_fact",
) -> DeltaProposal:
    """Return one proposal for a peer agent."""
    return DeltaProposal(
        source=DeltaSource.AGENT,
        agent_id="peer",
        op=op,
        key=key,
        value=value,
        expected_seq=expected_seq,
    )


def make_board(goal: str = "persist") -> Blackboard:
    """Return a board with a mission frame."""
    return Blackboard(
        mission=MissionFrame(
            goal=goal,
            constraints=("workers cannot write state directly",),
            success_criteria=("every committed change is a structured delta",),
        )
    )


def test_a_commit_reaches_the_log_and_the_event_log(tmp_path: Path) -> None:
    """The log carries the value; the event log does not.

    The write-ahead log is what a restore rebuilds from, so it holds the
    value. The event log is the audit trail, so it holds the metadata and no
    value: reading it does not disclose what a mission holds.
    """
    board = make_board()
    gatekeeper = Gatekeeper(storage_dir=tmp_path, snapshot_every_commits=10)
    gatekeeper.commit(board, make_proposal("k", 1, expected_seq=0))

    records, notes = WriteAheadLog(tmp_path / WAL_NAME).read_records()
    assert notes == []
    assert [record["type"] for record in records] == ["batch"]
    assert records[0]["deltas"][0]["value"] == 1

    events = EventLog(tmp_path / EVENTS_NAME).read_events()
    assert [event["type"] for event in events] == ["committed"]
    assert "value" not in events[0]
    assert events[0]["key"] == "k"
    assert events[0]["seq"] == 1


def test_a_restored_board_equals_the_original_board(tmp_path: Path) -> None:
    """The exit criterion: rebuild an identical board after a crash.

    The batch includes a supersession under first_write_wins and a rejected
    proposal, because a restore that only handles the easy case is not a
    restore. The comparison is on the JSON forms, which is the honest
    comparison for a JSON log.
    """
    board = make_board()
    gatekeeper = Gatekeeper(
        storage_dir=tmp_path,
        snapshot_every_commits=3,
        conflict_policy="first_write_wins",
    )
    for index in range(6):
        gatekeeper.commit(board, make_proposal(f"fact-{index}", index, expected_seq=index))
    gatekeeper.commit_many(
        board,
        [
            make_proposal("winner", "first", expected_seq=6),
            make_proposal("winner", "second", expected_seq=6),
        ],
    )
    with pytest.raises(GatekeeperError):
        gatekeeper.commit(board, make_proposal("stale", 1, expected_seq=0))

    original = board.model_dump(mode="json")
    restored, report = restore_board(tmp_path, goal="persist", max_history_deltas=25)

    assert restored.model_dump(mode="json") == original
    assert report.restored is True
    assert report.gaps == []
    assert report.discarded == []


def test_the_restored_board_keeps_the_update_recency_order(tmp_path: Path) -> None:
    board = make_board()
    gatekeeper = Gatekeeper(storage_dir=tmp_path, snapshot_every_commits=10)
    gatekeeper.commit(board, make_proposal("aaa", 1, expected_seq=0))
    gatekeeper.commit(board, make_proposal("bbb", 2, expected_seq=1))
    gatekeeper.commit(board, make_proposal("aaa", 3, expected_seq=2))
    assert list(board.facts) == ["bbb", "aaa"]

    restored, _ = restore_board(tmp_path, goal="persist")
    assert list(restored.facts) == ["bbb", "aaa"]


def test_the_restored_mission_frame_is_the_original_one(tmp_path: Path) -> None:
    board = make_board()
    gatekeeper = Gatekeeper(storage_dir=tmp_path)
    gatekeeper.commit(board, make_proposal("k", 1, expected_seq=0))

    restored, _ = restore_board(tmp_path, goal="persist")
    assert restored.mission == board.mission


def test_a_rejection_is_recorded_once_with_a_reason_and_no_value(tmp_path: Path) -> None:
    board = make_board()
    gatekeeper = Gatekeeper(storage_dir=tmp_path)
    with pytest.raises(GatekeeperError):
        gatekeeper.commit(board, make_proposal("goal", 1, expected_seq=0))

    events = EventLog(tmp_path / EVENTS_NAME).read_events()
    rejected = [event for event in events if event["type"] == "rejected"]
    assert len(rejected) == 1
    event = rejected[0]
    assert event["reason"] == "immutable"
    assert event["op"] == "set_fact"
    assert event["key"] == "goal"
    assert event["expected_seq"] == 0
    assert event["current_seq"] == 0
    assert "value" not in event


def test_the_rejection_counters_count_by_reason(tmp_path: Path) -> None:
    board = make_board()
    gatekeeper = Gatekeeper(storage_dir=tmp_path)
    with pytest.raises(GatekeeperError):
        gatekeeper.commit(board, make_proposal("goal", 1, expected_seq=0))
    gatekeeper.commit(board, make_proposal("k", 1, expected_seq=0))
    with pytest.raises(GatekeeperError):
        gatekeeper.commit(board, make_proposal("other", 1, expected_seq=0))

    assert gatekeeper.rejection_counts == {"immutable": 1, "stale_seq": 1}
    assert EventLog(tmp_path / EVENTS_NAME).counters() == {"immutable": 1, "stale_seq": 1}


def test_a_failed_audit_write_does_not_report_the_commit_as_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The commit is durable, so a failure in the audit trail is not a failure.

    The event log is written after the commit point, so a failure there
    leaves a hole in the audit trail, not a hole in the board. The plain
    commit path has to report it that way: a caller told the commit failed
    would retry, and the retry would reuse a sequence the log already
    holds.
    """
    board = make_board()
    gatekeeper = Gatekeeper(storage_dir=tmp_path, snapshot_every_commits=10)

    def fail(event: dict[str, object]) -> None:
        raise OSError("the audit trail is unavailable")

    monkeypatch.setattr(gatekeeper._events, "append", fail)
    gatekeeper.commit(board, make_proposal("k", 1, expected_seq=0))

    assert board.seq == 1
    assert board.facts == {"k": 1}
    restored, report = restore_board(tmp_path, goal="persist")
    assert restored.facts == {"k": 1}
    assert any("the audit trail has a hole" in note for note in report.warnings)


def test_a_snapshot_compacts_the_log(tmp_path: Path) -> None:
    board = make_board()
    gatekeeper = Gatekeeper(storage_dir=tmp_path, snapshot_every_commits=2)
    gatekeeper.commit(board, make_proposal("one", 1, expected_seq=0))
    gatekeeper.commit(board, make_proposal("two", 2, expected_seq=1))

    records, _ = WriteAheadLog(tmp_path / WAL_NAME).read_records()
    assert [record["type"] for record in records] == ["snapshot"]

    gatekeeper.commit(board, make_proposal("three", 3, expected_seq=2))
    records, _ = WriteAheadLog(tmp_path / WAL_NAME).read_records()
    assert [record["type"] for record in records] == ["snapshot", "batch"]


def test_the_event_log_survives_compaction(tmp_path: Path) -> None:
    board = make_board()
    gatekeeper = Gatekeeper(storage_dir=tmp_path, snapshot_every_commits=2)
    gatekeeper.commit(board, make_proposal("one", 1, expected_seq=0))
    gatekeeper.commit(board, make_proposal("two", 2, expected_seq=1))

    events = EventLog(tmp_path / EVENTS_NAME).read_events()
    assert [event["type"] for event in events] == ["committed", "committed", "snapshot"]
    assert EventLog(tmp_path / EVENTS_NAME).event_counts() == {"committed": 2, "snapshot": 1}


def test_a_truncated_log_tail_is_discarded_and_reported(tmp_path: Path) -> None:
    board = make_board()
    gatekeeper = Gatekeeper(storage_dir=tmp_path, snapshot_every_commits=10)
    gatekeeper.commit(board, make_proposal("k", 1, expected_seq=0))
    with (tmp_path / WAL_NAME).open("a", encoding="utf-8") as handle:
        handle.write('{"type":"batch","seq_from":2')

    restored, report = restore_board(tmp_path, goal="persist")
    assert report.discarded
    assert restored.facts == {"k": 1}
    assert restored.seq == 1


def test_a_corrupt_log_line_is_refused(tmp_path: Path) -> None:
    board = make_board()
    gatekeeper = Gatekeeper(storage_dir=tmp_path, snapshot_every_commits=10)
    gatekeeper.commit(board, make_proposal("k", 1, expected_seq=0))
    with (tmp_path / WAL_NAME).open("a", encoding="utf-8") as handle:
        handle.write("not json at all\n")

    with pytest.raises(RestoreError):
        restore_board(tmp_path, goal="persist")


def test_a_gap_in_the_log_is_reported_and_the_replay_stops(tmp_path: Path) -> None:
    board = make_board()
    gatekeeper = Gatekeeper(storage_dir=tmp_path, snapshot_every_commits=10)
    gatekeeper.commit(board, make_proposal("k", 1, expected_seq=0))
    gap = json.dumps({"type": "batch", "seq_from": 3, "seq_to": 3, "deltas": []})
    with (tmp_path / WAL_NAME).open("a", encoding="utf-8") as handle:
        handle.write(gap + "\n")

    restored, report = restore_board(tmp_path, goal="persist")
    assert report.gaps
    assert restored.seq == 1


def test_a_log_without_a_snapshot_is_refused(tmp_path: Path) -> None:
    record = json.dumps({"type": "batch", "seq_from": 1, "seq_to": 1, "deltas": []})
    (tmp_path / WAL_NAME).write_text(record + "\n", encoding="utf-8")
    with pytest.raises(RestoreError, match="mission frame"):
        restore_board(tmp_path, goal="persist")


def test_a_restored_board_rejects_a_proposal_that_predates_the_restore(tmp_path: Path) -> None:
    board = make_board()
    gatekeeper = Gatekeeper(storage_dir=tmp_path)
    gatekeeper.commit(board, make_proposal("k", 1, expected_seq=0))

    restored, _ = restore_board(tmp_path, goal="persist")
    fresh = Gatekeeper(storage_dir=tmp_path)
    with pytest.raises(GatekeeperError):
        fresh.commit(restored, make_proposal("later", 2, expected_seq=0))


def test_a_gatekeeper_without_persistence_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    board = make_board()
    gatekeeper = Gatekeeper()
    gatekeeper.commit(board, make_proposal("k", 1, expected_seq=0))
    assert board.facts == {"k": 1}
    assert list(tmp_path.iterdir()) == []


def test_a_different_configured_goal_is_reported(tmp_path: Path) -> None:
    board = make_board("the original goal")
    gatekeeper = Gatekeeper(storage_dir=tmp_path)
    gatekeeper.commit(board, make_proposal("k", 1, expected_seq=0))

    restored, report = restore_board(tmp_path, goal="a different goal")
    assert any("differs from the configured goal" in note for note in report.warnings)
    assert restored.mission.goal == "the original goal"


def _crash(tmp_path: Path, point: str, goal: str = "crash mission") -> subprocess.CompletedProcess:
    """Run the crash script in a subprocess and return its result."""
    return subprocess.run(
        [sys.executable, str(CRASH_SCRIPT), str(tmp_path), point, goal],
        capture_output=True,
        text=True,
        check=False,
    )


def test_a_crash_before_the_log_leaves_the_commit_behind(tmp_path: Path) -> None:
    """A commit that never reached the log did not happen."""
    result = _crash(tmp_path, "before_log")
    assert result.returncode == 91

    restored, report = restore_board(tmp_path, goal="crash mission")
    assert restored.facts == {}
    assert restored.seq == 0
    assert report.replayed_deltas == 0


def test_a_crash_after_the_log_keeps_the_commit(tmp_path: Path) -> None:
    """A commit that reached the log survived the crash.

    The batch is durable before the live board is published, so a restore
    rebuilds the board with the committed value even though the process that
    committed it died before anyone saw it.
    """
    result = _crash(tmp_path, "after_log")
    assert result.returncode == 92

    restored, report = restore_board(tmp_path, goal="crash mission")
    assert restored.facts == {"crashed": "written before the crash"}
    assert restored.seq == 1
    assert report.replayed_deltas == 1


def test_a_crash_after_the_snapshot_keeps_the_commit(tmp_path: Path) -> None:
    result = _crash(tmp_path, "after_snapshot")
    assert result.returncode == 93

    restored, report = restore_board(tmp_path, goal="crash mission")
    assert restored.facts == {"crashed": "written before the crash"}
    assert restored.seq == 1


async def test_a_runtime_restores_the_board_an_earlier_runtime_left(tmp_path: Path) -> None:
    """A second runtime picks up where the first one left off."""
    config = load_config(CONFIG_PATH)
    config["blackboard"]["storage_dir"] = str(tmp_path)

    first = build_runtime(config, goal="restored mission")
    first.engine.gatekeeper.commit(
        first.engine.board,
        make_proposal("k", "v", expected_seq=0),
    )
    await first.aclose()

    second = build_runtime(config, goal="restored mission")
    assert second.engine.board.facts == {"k": "v"}
    assert second.restore_report is not None
    assert second.restore_report.restored is True
    await second.aclose()
