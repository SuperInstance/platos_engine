"""Tests for what a commit says about what it did.

A storage failure is not one thing. A write that never reached the file
leaves the board untouched and the retry safe. A write that reached the
file but was not made durable leaves the commit in an unknown state, and a
blind retry would corrupt the log. A failure after the commit point cannot
undo the commit, so it is a warning and the commit stands.

These tests make a specific storage failure happen and assert what the
caller is told and what the persisted state ends up holding. They write to
a temporary directory and read it back. They contact no model, cloud,
container, or network.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

from platos_engine import persistence as persistence_module
from platos_engine.engine import Engine
from platos_engine.errors import (
    CommitIndeterminate,
    CommitNotPersisted,
    CommitOutcome,
    CommitUnpublished,
    ErrorKind,
    PersistencePoisoned,
    classify_error,
)
from platos_engine.gatekeeper import Gatekeeper
from platos_engine.memory import MemoryHandler
from platos_engine.persistence import (
    WAL_NAME,
    WriteAheadLog,
    WriteError,
    restore_board,
)
from platos_engine.protocol import ErrorCode
from platos_engine.router import (
    RouteAction,
    RouterAssessment,
    RoutingDecision,
    RuleRouter,
)
from platos_engine.routes import RouteRegistry, RouteRule
from platos_engine.sdk import PlatoSDK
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


class _PartialWriter:
    """A handle that writes part of a record and then fails.

    The failure is the one a full disk gives: the bytes reach the file and
    the write does not finish.
    """

    def __init__(self, handle: Any) -> None:
        self._handle = handle

    def write(self, text: str) -> int:
        self._handle.write(text[: max(1, len(text) // 2)])
        raise OSError("the disk gave up half way through")

    def flush(self) -> None:
        self._handle.flush()

    def fileno(self) -> int:
        return self._handle.fileno()

    def __enter__(self) -> _PartialWriter:
        return self

    def __exit__(self, *exc: object) -> None:
        self._handle.close()


class _FailingFsync:
    """The os module with a sync that does not confirm the write."""

    def __init__(self, real: Any) -> None:
        self._real = real

    def fsync(self, fd: int) -> None:
        raise OSError("the disk did not confirm the write")

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)


def test_a_write_that_never_reached_the_log_leaves_the_commit_unmade(tmp_path: Path) -> None:
    """Nothing reached the log, so nothing was committed."""
    board = make_board()
    gatekeeper = Gatekeeper(storage_dir=tmp_path)

    def fail(record: dict[str, Any]) -> None:
        raise WriteError("wal.jsonl: the record could not be written: disk full")

    gatekeeper._wal.append = fail  # type: ignore[method-assign]
    with pytest.raises(CommitNotPersisted) as caught:
        gatekeeper.commit(board, make_proposal("k", 1, expected_seq=0))

    assert caught.value.outcome == CommitOutcome.NOT_COMMITTED
    assert board.seq == 0
    assert board.facts == {}
    restored, _ = restore_board(tmp_path, goal="persist")
    assert restored.seq == 0
    assert restored.facts == {}


def test_a_partial_write_is_rolled_back_so_the_next_record_is_clean(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Half a record left behind would corrupt the record after it."""
    board = make_board()
    gatekeeper = Gatekeeper(storage_dir=tmp_path)
    real_open = Path.open

    def failing_open(self: Path, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        handle = real_open(self, mode, *args, **kwargs)
        if "a" in mode and self.name == WAL_NAME:
            return _PartialWriter(handle)
        return handle

    monkeypatch.setattr(Path, "open", failing_open)
    with pytest.raises(CommitNotPersisted):
        gatekeeper.commit(board, make_proposal("k", 1, expected_seq=0))
    assert board.seq == 0
    assert (tmp_path / WAL_NAME).read_bytes() == b""

    monkeypatch.undo()
    gatekeeper.commit(board, make_proposal("k", 1, expected_seq=0))
    records, notes = WriteAheadLog(tmp_path / WAL_NAME).read_records()
    assert notes == []
    assert [record["type"] for record in records] == ["batch"]


def test_a_write_that_was_not_made_durable_is_reported_as_indeterminate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The record is in the file, but nothing promised it would survive."""
    board = make_board()
    gatekeeper = Gatekeeper(storage_dir=tmp_path)
    gatekeeper.commit(board, make_proposal("first", 1, expected_seq=0))

    monkeypatch.setattr(persistence_module, "os", _FailingFsync(os))
    with pytest.raises(CommitIndeterminate) as caught:
        gatekeeper.commit(board, make_proposal("second", 2, expected_seq=1))

    assert caught.value.outcome == CommitOutcome.INDETERMINATE
    assert caught.value.seq == 2
    assert board.seq == 1


def test_a_process_that_cannot_say_what_happened_stops_writing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A retry would reuse the sequence the durable commit already holds."""
    board = make_board()
    gatekeeper = Gatekeeper(storage_dir=tmp_path)
    gatekeeper.commit(board, make_proposal("first", 1, expected_seq=0))

    monkeypatch.setattr(persistence_module, "os", _FailingFsync(os))
    with pytest.raises(CommitIndeterminate):
        gatekeeper.commit(board, make_proposal("second", 2, expected_seq=1))

    with pytest.raises(PersistencePoisoned) as caught:
        gatekeeper.commit(board, make_proposal("third", 3, expected_seq=1))
    assert caught.value.outcome == CommitOutcome.INDETERMINATE
    assert board.seq == 1
    records, _ = WriteAheadLog(tmp_path / WAL_NAME).read_records()
    # The indeterminate batch is in the file: it may or may not survive a
    # crash. A retry would have written a second batch at sequence 2, and
    # the restore would have stopped at the gap and dropped the retried
    # value without saying so.
    assert [record["type"] for record in records] == ["batch", "batch"]
    assert records[1]["seq_from"] == 2


def test_a_failed_audit_write_leaves_the_commit_made_and_publishes_the_board(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The commit is durable, so the board must show it.

    The audit trail is downstream of the commit point. A failure there
    leaves a hole in the audit, not a hole in the board.
    """
    board = make_board()
    gatekeeper = Gatekeeper(storage_dir=tmp_path, snapshot_every_commits=10)

    def fail(event: dict[str, Any]) -> None:
        raise OSError("the audit trail is unavailable")

    monkeypatch.setattr(gatekeeper._events, "append", fail)
    report = gatekeeper.commit_many_reported(board, [make_proposal("k", 1, expected_seq=0)])

    assert report.outcome == CommitOutcome.COMMITTED
    assert [delta.seq for delta in report.committed] == [1]
    assert report.warnings
    assert "audit trail" in report.warnings[0]
    assert board.seq == 1
    assert board.facts == {"k": 1}

    restored, restore_report = restore_board(tmp_path, goal="persist")
    assert restored.facts == {"k": 1}
    assert any("the audit trail has a hole" in note for note in restore_report.warnings)


def test_a_failed_compaction_leaves_the_commit_made_and_publishes_the_board(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A compaction that fails is a warning; the commit still stands."""
    board = make_board()
    gatekeeper = Gatekeeper(storage_dir=tmp_path, snapshot_every_commits=1)

    def fail(candidate: Blackboard) -> Path:
        raise OSError("the snapshot could not be written")

    monkeypatch.setattr(gatekeeper, "_write_snapshot", fail)
    report = gatekeeper.commit_many_reported(board, [make_proposal("k", 1, expected_seq=0)])

    assert board.seq == 1
    assert report.warnings
    assert "compaction snapshot" in report.warnings[0]
    restored, _ = restore_board(tmp_path, goal="persist")
    assert restored.facts == {"k": 1}


def test_the_log_is_not_truncated_past_a_commit_the_audit_trail_does_not_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The log's records are the only evidence that an unaudited commit exists."""
    board = make_board()
    gatekeeper = Gatekeeper(storage_dir=tmp_path, snapshot_every_commits=1)
    real_append = gatekeeper._events.append

    def fail(event: dict[str, Any]) -> None:
        if event.get("type") == "committed":
            raise OSError("the audit trail is unavailable")
        real_append(event)

    monkeypatch.setattr(gatekeeper._events, "append", fail)
    report = gatekeeper.commit_many_reported(board, [make_proposal("k", 1, expected_seq=0)])

    assert board.seq == 1
    assert any("truncated through sequence 0" in note for note in report.warnings)
    records, _ = WriteAheadLog(tmp_path / WAL_NAME).read_records()
    assert [record["type"] for record in records] == ["batch", "snapshot"]

    restored, restore_report = restore_board(tmp_path, goal="persist")
    assert restored.facts == {"k": 1}
    assert any("the audit trail has a hole" in note for note in restore_report.warnings)


def test_a_commit_that_cannot_be_published_is_reported_as_durable_and_unpublished(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The commit stands; the live board is behind it."""
    board = make_board()
    gatekeeper = Gatekeeper(storage_dir=tmp_path)

    def fail(*args: Any) -> None:
        raise OSError("the board could not be advanced")

    monkeypatch.setattr(Gatekeeper, "_publish", fail)
    with pytest.raises(CommitUnpublished) as caught:
        gatekeeper.commit(board, make_proposal("k", 1, expected_seq=0))

    assert caught.value.outcome == CommitOutcome.COMMITTED
    assert board.seq == 0
    restored, _ = restore_board(tmp_path, goal="persist")
    assert restored.facts == {"k": 1}


def test_the_failures_carry_the_outcome_the_caller_needs() -> None:
    """Each failure says what survived, and whether a retry is safe."""
    not_persisted = classify_error(
        CommitNotPersisted("the batch did not reach the log", seq=4), current_seq=3
    )
    assert not_persisted.kind == ErrorKind.PERSISTENCE_FAILED
    assert not_persisted.retryable is True
    assert not_persisted.details["outcome"] == "not_committed"
    assert not_persisted.details["seq"] == "4"

    indeterminate = classify_error(
        CommitIndeterminate("the batch was written but not made durable", seq=4), current_seq=3
    )
    assert indeterminate.kind == ErrorKind.COMMIT_INDETERMINATE
    assert indeterminate.retryable is False
    assert indeterminate.details["outcome"] == "indeterminate"

    unpublished = classify_error(
        CommitUnpublished("the board was not advanced", seq=4), current_seq=3
    )
    assert unpublished.kind == ErrorKind.COMMIT_UNPUBLISHED
    assert unpublished.retryable is False
    assert unpublished.details["outcome"] == "committed"


def test_the_outcome_reaches_the_wire_as_its_own_code() -> None:
    """A caller branches on the code, so each outcome needs its own."""
    from platos_engine.sdk import _wire_code

    assert _wire_code(ErrorKind.PERSISTENCE_FAILED) == ErrorCode.PERSISTENCE_FAILED
    assert _wire_code(ErrorKind.COMMIT_INDETERMINATE) == ErrorCode.COMMIT_INDETERMINATE
    assert _wire_code(ErrorKind.COMMIT_UNPUBLISHED) == ErrorCode.COMMIT_UNPUBLISHED


class _Router:
    async def route(self, turn: str, board: Blackboard) -> RoutingDecision:
        return RoutingDecision(
            action=RouteAction.LOCAL,
            assessment=RouterAssessment(
                confidence=0.9,
                ambiguity=0.1,
                quantitative=False,
                rationale="test router",
            ),
            base_seq=board.seq,
            rule="test_rule",
        )


class _Responder:
    async def respond(self, turn: str, board: Blackboard) -> str:
        return "answer"


async def test_a_proposal_that_could_not_be_persisted_says_so_on_the_wire(
    tmp_path: Path,
) -> None:
    """The caller is told the commit did not happen, and that a retry is safe."""
    board = make_board()
    gatekeeper = Gatekeeper(storage_dir=tmp_path)
    engine = Engine(board=board, gatekeeper=gatekeeper, router=_Router(), responder=_Responder())
    sdk = PlatoSDK(engine=engine, gatekeeper=gatekeeper, board=board)

    def fail(record: dict[str, Any]) -> None:
        raise WriteError("wal.jsonl: the record could not be written: disk full")

    gatekeeper._wal.append = fail  # type: ignore[method-assign]
    outcome = await sdk.propose_delta(
        {"op": "set_fact", "key": "peer_fact", "value": 7, "expected_seq": 0},
        agent_id="peer-1",
    )

    assert outcome.status == "rejected"
    assert outcome.error is not None
    assert outcome.error.code == ErrorCode.PERSISTENCE_FAILED
    assert outcome.error.details["outcome"] == "not_committed"


async def test_a_turn_that_committed_with_a_hole_in_the_audit_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The warning travels with the turn, so the caller is not left guessing."""
    board = make_board()
    gatekeeper = Gatekeeper(storage_dir=tmp_path, snapshot_every_commits=10)
    registry = RouteRegistry(
        [RouteRule(action="memory", when="prefix", prefix="remember ", requires=["memory"])],
        {"memory": MemoryHandler()},
    )
    engine = Engine(
        board=board,
        gatekeeper=gatekeeper,
        router=RuleRouter(routes=registry),
        responder=_Responder(),
        routes=registry,
    )
    sdk = PlatoSDK(engine=engine, gatekeeper=gatekeeper, board=board)

    def fail(event: dict[str, Any]) -> None:
        raise OSError("the audit trail is unavailable")

    monkeypatch.setattr(gatekeeper._events, "append", fail)
    response = await sdk.submit_turn("remember note_0 = value 0")
    settled = await sdk.read_turn(response.turn_id)

    assert settled.warnings
    assert "audit trail" in settled.warnings[0]
    assert board.seq == 1
