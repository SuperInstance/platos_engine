"""Tests for what a restore is allowed to trust.

The log has the last word on what exists. A snapshot is authoritative only
up to the sequence the log accounts for: the newest batch's sequence, or
the newest snapshot marker's sequence when the log was compacted. A
snapshot above that was persisted, but the log does not vouch for it.

These tests write to a temporary directory and read it back. They contact
no model, cloud, container, or network.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from platos_engine.gatekeeper import Gatekeeper
from platos_engine.persistence import (
    LATEST_NAME,
    WAL_NAME,
    RestoreError,
    WriteAheadLog,
    restore_board,
    write_snapshot,
)
from platos_engine.state import Blackboard, DeltaProposal, DeltaSource, MissionFrame


def make_board(goal: str = "persist") -> Blackboard:
    """Return a board with a mission frame."""
    return Blackboard(mission=MissionFrame(goal=goal))


def make_proposal(key: str, value: object, *, expected_seq: int) -> DeltaProposal:
    """Return one proposal for a peer agent."""
    return DeltaProposal(
        source=DeltaSource.AGENT,
        agent_id="peer",
        op="set_fact",
        key=key,
        value=value,
        expected_seq=expected_seq,
    )


def read_records(tmp_path: Path) -> list[dict[str, Any]]:
    """Return the write-ahead log's records."""
    records, _ = WriteAheadLog(tmp_path / WAL_NAME).read_records()
    return records


def write_records(tmp_path: Path, records: list[dict[str, Any]]) -> None:
    """Replace the write-ahead log's records."""
    lines = [
        json.dumps(record, separators=(",", ":"), sort_keys=True, default=str) + "\n"
        for record in records
    ]
    (tmp_path / WAL_NAME).write_text("".join(lines), encoding="utf-8")


def test_a_snapshot_the_log_does_not_vouch_for_is_refused(tmp_path: Path) -> None:
    """A snapshot with nothing behind it is not a board anyone can trust."""
    board = make_board()
    write_snapshot(Blackboard(mission=board.mission, seq=1, facts={"k": 1}), tmp_path)

    with pytest.raises(RestoreError, match="ahead of the log"):
        restore_board(tmp_path, goal="persist")


def test_a_snapshot_above_the_log_is_refused(tmp_path: Path) -> None:
    """The log accounts for sequence 1; a snapshot at 3 is not backed by it."""
    board = make_board()
    gatekeeper = Gatekeeper(storage_dir=tmp_path, snapshot_every_commits=10)
    gatekeeper.commit(board, make_proposal("k", 1, expected_seq=0))
    write_snapshot(Blackboard(mission=board.mission, seq=3), tmp_path)

    with pytest.raises(RestoreError, match="ahead of the log"):
        restore_board(tmp_path, goal="persist")


def test_the_snapshot_with_the_highest_sequence_wins(tmp_path: Path) -> None:
    """The convenience copy can be stale, and a stale copy must not win."""
    board = make_board()
    gatekeeper = Gatekeeper(storage_dir=tmp_path, snapshot_every_commits=1)
    gatekeeper.commit(board, make_proposal("k", 1, expected_seq=0))
    gatekeeper.commit(board, make_proposal("j", 2, expected_seq=1))

    stale = Blackboard(mission=board.mission, seq=0)
    (tmp_path / LATEST_NAME).write_text(stale.model_dump_json(), encoding="utf-8")

    restored, report = restore_board(tmp_path, goal="persist")
    assert restored.seq == 2
    assert restored.facts == {"k": 1, "j": 2}
    assert any(LATEST_NAME in note for note in report.rejected_snapshots)


def test_two_snapshots_at_the_same_sequence_that_disagree_are_refused(tmp_path: Path) -> None:
    """Two boards claiming the same sequence cannot both be the board."""
    board = make_board()
    gatekeeper = Gatekeeper(storage_dir=tmp_path, snapshot_every_commits=10)
    gatekeeper.commit(board, make_proposal("k", 1, expected_seq=0))
    other = Blackboard(mission=board.mission, seq=0, facts={"other": 1})
    (tmp_path / "blackboard.snapshot.000000.json").write_text(
        other.model_dump_json(), encoding="utf-8"
    )

    with pytest.raises(RestoreError, match="disagree"):
        restore_board(tmp_path, goal="persist")


def test_the_prune_keeps_the_newest_snapshot_past_a_million_commits(tmp_path: Path) -> None:
    """The names are padded, but a board past a million has seven digits."""
    for seq in (888888, 999999, 1000000):
        write_snapshot(Blackboard(mission=MissionFrame(goal="persist"), seq=seq), tmp_path)

    names = {path.name for path in tmp_path.glob("blackboard.snapshot.*.json")}
    assert names == {
        "blackboard.snapshot.999999.json",
        "blackboard.snapshot.1000000.json",
    }


def test_a_batch_whose_sequences_do_not_match_its_deltas_is_refused(tmp_path: Path) -> None:
    """A batch that spans three sequences and carries one delta is not a batch."""
    board = make_board()
    gatekeeper = Gatekeeper(storage_dir=tmp_path, snapshot_every_commits=10)
    gatekeeper.commit(board, make_proposal("k", 1, expected_seq=0))
    records = read_records(tmp_path)
    records[0]["seq_to"] = 3
    write_records(tmp_path, records)

    with pytest.raises(RestoreError, match="sequences do not match"):
        restore_board(tmp_path, goal="persist")


def test_a_delta_whose_sequence_does_not_match_its_batch_is_refused(tmp_path: Path) -> None:
    """The deltas in a batch carry the sequences they were committed at."""
    board = make_board()
    gatekeeper = Gatekeeper(storage_dir=tmp_path, snapshot_every_commits=10)
    gatekeeper.commit(board, make_proposal("k", 1, expected_seq=0))
    records = read_records(tmp_path)
    records[0]["deltas"][0]["seq"] = 2
    write_records(tmp_path, records)

    with pytest.raises(RestoreError, match="sequences do not match"):
        restore_board(tmp_path, goal="persist")


def test_a_log_record_whose_sequence_is_not_a_sequence_is_refused(tmp_path: Path) -> None:
    """A record that does not say which sequence it is cannot be replayed."""
    board = make_board()
    gatekeeper = Gatekeeper(storage_dir=tmp_path, snapshot_every_commits=10)
    gatekeeper.commit(board, make_proposal("k", 1, expected_seq=0))
    records = read_records(tmp_path)
    records[0]["seq_from"] = "one"
    write_records(tmp_path, records)

    with pytest.raises(RestoreError, match="not a sequence"):
        restore_board(tmp_path, goal="persist")


def test_a_delta_that_does_not_match_the_persisted_format_is_refused(tmp_path: Path) -> None:
    """A malformed delta is refused, not raised as a validation error."""
    board = make_board()
    gatekeeper = Gatekeeper(storage_dir=tmp_path, snapshot_every_commits=10)
    gatekeeper.commit(board, make_proposal("k", 1, expected_seq=0))
    records = read_records(tmp_path)
    records[0]["deltas"][0].pop("op")
    write_records(tmp_path, records)

    with pytest.raises(RestoreError, match="persisted format"):
        restore_board(tmp_path, goal="persist")


def test_a_chain_that_overlaps_itself_is_refused(tmp_path: Path) -> None:
    """Two batches at the same sequence mean the log was written twice."""
    board = make_board()
    gatekeeper = Gatekeeper(storage_dir=tmp_path, snapshot_every_commits=10)
    gatekeeper.commit(board, make_proposal("k", 1, expected_seq=0))
    gatekeeper.commit(board, make_proposal("j", 2, expected_seq=1))
    records = read_records(tmp_path)
    records[1]["seq_from"] = 1
    records[1]["deltas"][0]["seq"] = 1
    write_records(tmp_path, records)

    with pytest.raises(RestoreError, match="overlaps"):
        restore_board(tmp_path, goal="persist")


def test_the_restore_reports_a_board_that_is_behind_the_log(tmp_path: Path) -> None:
    """The records between the snapshot and the log are gone, and it is said."""
    board = make_board()
    gatekeeper = Gatekeeper(storage_dir=tmp_path, snapshot_every_commits=1)
    for index in range(3):
        gatekeeper.commit(board, make_proposal(f"k{index}", index, expected_seq=index))

    older = Blackboard(mission=board.mission, seq=1, facts={"k0": 0})
    (tmp_path / LATEST_NAME).write_text(older.model_dump_json(), encoding="utf-8")
    for path in tmp_path.glob("blackboard.snapshot.*.json"):
        path.unlink()

    restored, report = restore_board(tmp_path, goal="persist")
    assert restored.seq == 1
    assert any("the log accounts for sequence 3" in note for note in report.warnings)


def test_a_fresh_storage_directory_still_starts_at_sequence_zero(tmp_path: Path) -> None:
    """The ordinary case: nothing persisted, so a mission begins."""
    restored, report = restore_board(tmp_path, goal="persist")
    assert restored.seq == 0
    assert restored.mission.goal == "persist"
    assert report.initialized is True
