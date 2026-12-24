"""Durable persistence for the authoritative board.

Three files live in the storage directory, and each has one job:

- `wal.jsonl` — the write-ahead log. One line per committed batch, carrying
  the values, so a board can be rebuilt after a crash. It is truncated when
  a snapshot subsumes it.
- `events.jsonl` — the event log. One line per thing that happened: a
  commit, a rejection, a snapshot. It carries metadata and **no values**, so
  an audit trail does not disclose what a mission holds. It is never
  truncated: the audit outlives the compaction that discards the log's
  committed records.
- `blackboard.snapshot.<seq>.json` and `blackboard.latest.json` — the
  snapshots. The numbered file is the compaction point, and the latest copy
  is the convenience name the runtime already used.

The write order inside one commit is what makes a crash safe:

1. the batch is appended to the log and made durable — **this is the commit
   point**;
2. the commit is recorded in the event log;
3. when a snapshot is due, the snapshot is written, the log is marked, and
   the log is truncated;
4. the live board is published.

A crash before step 1 leaves no trace: the commit did not happen. A crash
after step 1 leaves a durable record, and a restore rebuilds the board from
it, so the commit survives even though the live board never saw it.

Two limits are worth stating. A crash *during* step 1 can leave a partial
line, which a restore discards and reports; because a batch is one line, it
can never leave half a batch. And a value that Python distinguishes but JSON
does not — a tuple, say — comes back from a restore in its JSON form, since
the log is JSON.

The restore has one rule: the log has the last word on what exists. A
snapshot is authoritative only up to the sequence the log accounts for —
the newest batch's sequence, or the newest snapshot marker's sequence when
the log was compacted. A snapshot above that was persisted, but the log
does not vouch for it, so the restore refuses rather than trusting it. The
snapshot with the highest sequence is the one that is restored, and every
candidate that was not taken is named in the report.
"""

from __future__ import annotations

import json
import os
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, ValidationError

from platos_engine.state import Blackboard, Delta

#: The write-ahead log: committed batches and snapshot markers.
WAL_NAME = "wal.jsonl"

#: The event log: one metadata-only event per thing that happened.
EVENTS_NAME = "events.jsonl"

#: The convenience copy of the newest snapshot.
LATEST_NAME = "blackboard.latest.json"

#: The prefix and suffix of the numbered snapshot files.
SNAPSHOT_PREFIX = "blackboard.snapshot."
SNAPSHOT_SUFFIX = ".json"

#: How many numbered snapshots are kept. One older copy is kept so that a
#: corrupt newest snapshot has a fallback.
SNAPSHOTS_KEPT = 2


class RestoreError(RuntimeError):
    """Raised when the persisted state cannot be trusted."""


class RestoreReport(BaseModel):
    """What a restore did, and what it could not do.

    Nothing here is silent. A discarded record, a snapshot that was not
    taken, a gap in the sequence, and a mission that differs from the
    configured one are all reported.
    """

    model_config = ConfigDict(extra="forbid")

    restored: bool = False
    initialized: bool = False
    snapshot_seq: int | None = None
    replayed_batches: int = 0
    replayed_deltas: int = 0
    discarded: list[str] = []
    rejected_snapshots: list[str] = []
    gaps: list[str] = []
    warnings: list[str] = []


def timestamp() -> str:
    """Return the current time as an ISO-8601 UTC string."""
    return datetime.now(UTC).isoformat()


def _atomic_write(path: Path, text: str) -> None:
    """Write a file through a temporary and an atomic rename."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temporary = Path(handle.name)
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        temporary.replace(path)
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()


class WriteError(OSError):
    """Raised when a record could not be written.

    The file does not hold the record, or holds it only in part: a partial
    line has no newline, and a restore discards it.
    """


class SyncError(OSError):
    """Raised when a record was written but not made durable.

    The bytes reached the file, so a reader may see the record even though
    the writer could not promise that it survives a crash. The state is
    indeterminate, not absent.
    """


def _file_size(path: Path) -> int:
    """Return the size of a file, or zero when it does not exist."""
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _append_line(path: Path, record: dict[str, Any]) -> None:
    """Append one JSON line and make it durable.

    The write and the sync are separate steps, and they fail differently: a
    write that fails leaves no record, while a sync that fails leaves a
    record that may or may not survive a crash. The caller has to be able to
    tell the two apart.

    A write that fails part way through can leave half a line behind, and
    half a line is worse than no line: the next append would join onto it
    and corrupt the record after it. So a failed write is rolled back to
    the size the file had before the append. If the rollback itself fails,
    the file's contents are unknown, and the failure is reported as the
    indeterminate one it is.
    """
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise WriteError(f"{path.name}: the log directory could not be created: {error}") from error
    line = json.dumps(record, separators=(",", ":"), sort_keys=True, default=str)
    original = _file_size(path)
    try:
        handle = path.open("a", encoding="utf-8")
    except OSError as error:
        raise WriteError(
            f"{path.name}: the record could not be opened for writing: {error}"
        ) from error
    failed: OSError | None = None
    try:
        with handle:
            try:
                handle.write(line + "\n")
                handle.flush()
            except OSError as error:
                failed = error
            else:
                try:
                    os.fsync(handle.fileno())
                except OSError as error:
                    raise SyncError(
                        f"{path.name}: the record was written but not made durable: {error}"
                    ) from error
    except (WriteError, SyncError):
        raise
    except OSError as error:
        raise SyncError(
            f"{path.name}: the record was written but the file could not be closed: {error}"
        ) from error
    if failed is not None:
        try:
            os.truncate(path, original)
        except OSError as rollback_error:
            raise SyncError(
                f"{path.name}: the record could not be written ({failed}) and the partial "
                f"write could not be rolled back ({rollback_error}), so the file's contents "
                "are unknown"
            ) from rollback_error
        raise WriteError(f"{path.name}: the record could not be written: {failed}") from failed


def _read_lines(path: Path) -> tuple[list[str], list[str]]:
    """Return the complete lines of a file and the notes about the rest.

    A file that does not end with a newline has a partial last line: that is
    a write that did not finish, and it is discarded and reported. A line in
    the middle that does not parse is corruption, and it is not silently
    skipped.
    """
    if not path.exists():
        return [], []
    raw = path.read_text(encoding="utf-8")
    if not raw:
        return [], []
    parts = raw.split("\n")
    trailing = parts.pop() if parts else ""
    notes: list[str] = []
    if trailing:
        notes.append(f"{path.name}: the last line was incomplete and was discarded")
    return [part for part in parts if part.strip()], notes


class WriteAheadLog:
    """The append-only log of committed batches.

    One line per batch, so a batch is atomic on disk: a crash during the
    write leaves a partial line, and never half a batch.
    """

    def __init__(self, path: Path) -> None:
        self.path = path

    def append(self, record: dict[str, Any]) -> None:
        """Append one record and make it durable."""
        _append_line(self.path, record)

    def read_records(self) -> tuple[list[dict[str, Any]], list[str]]:
        """Return the records and the notes about what was discarded."""
        lines, notes = _read_lines(self.path)
        records: list[dict[str, Any]] = []
        for index, line in enumerate(lines, start=1):
            try:
                record = json.loads(line)
            except json.JSONDecodeError as error:
                raise RestoreError(
                    f"{self.path.name} is corrupt at line {index}: {error}"
                ) from error
            if not isinstance(record, dict):
                raise RestoreError(
                    f"{self.path.name} is corrupt at line {index}: a record must be an object"
                )
            records.append(record)
        return records, notes

    def truncate_through(self, seq: int, *, marker_seq: int | None = None) -> None:
        """Drop the records a snapshot subsumes, keeping its marker.

        The marker is the record that says the log was truncated, so it is
        kept even when the truncation stops short of the snapshot's own
        sequence: the marker says a snapshot exists, and the records above
        the truncation limit are what is still in the log.
        """
        records, _ = self.read_records()
        keep_marker = seq if marker_seq is None else marker_seq
        kept = [record for record in records if _keeps(record, seq, keep_marker)]
        lines = [
            json.dumps(record, separators=(",", ":"), sort_keys=True, default=str)
            for record in kept
        ]
        text = "".join(f"{line}\n" for line in lines)
        _atomic_write(self.path, text)


def _keeps(record: dict[str, Any], seq: int, marker_seq: int) -> bool:
    """Return whether a record survives a compaction at a sequence."""
    kind = record.get("type")
    if kind == "batch":
        return int(record.get("seq_to", 0)) > seq
    if kind == "snapshot":
        return int(record.get("seq", 0)) == marker_seq
    return False


def lowest_unaudited(
    records: list[dict[str, Any]],
    recorded: set[int],
) -> int | None:
    """Return the lowest sequence the log holds that the audit trail does not record.

    The write-ahead log's records are the only evidence that such a commit
    exists. Once they are dropped by a compaction, the hole in the audit
    trail becomes invisible, and a restore would report an audit trail that
    looks complete and is not.
    """
    lowest: int | None = None
    for record in records:
        if record.get("type") != "batch":
            continue
        for payload in record.get("deltas", []):
            seq = payload.get("seq")
            if seq is None:
                continue
            value = int(seq)
            if value in recorded:
                continue
            lowest = value if lowest is None else min(lowest, value)
    return lowest


class EventLog:
    """The append-only log of what happened, without the values.

    The event log is never truncated. It is the audit trail, and it outlives
    the compaction that discards the write-ahead log's committed records.
    """

    def __init__(self, path: Path) -> None:
        self.path = path

    def append(self, event: dict[str, Any]) -> None:
        """Append one event and make it durable."""
        _append_line(self.path, event)

    def read_events(self) -> list[dict[str, Any]]:
        """Return the events, discarding a partial last line."""
        lines, _ = _read_lines(self.path)
        events: list[dict[str, Any]] = []
        for index, line in enumerate(lines, start=1):
            try:
                event = json.loads(line)
            except json.JSONDecodeError as error:
                raise RestoreError(
                    f"{self.path.name} is corrupt at line {index}: {error}"
                ) from error
            if not isinstance(event, dict):
                raise RestoreError(
                    f"{self.path.name} is corrupt at line {index}: an event must be an object"
                )
            events.append(event)
        return events

    def recorded_sequences(self) -> set[int]:
        """Return the sequences the audit trail records as committed."""
        return {
            int(event["seq"])
            for event in self.read_events()
            if event.get("type") == "committed" and "seq" in event
        }

    def counters(self) -> dict[str, int]:
        """Return the number of rejections, by reason."""
        counts: dict[str, int] = {}
        for event in self.read_events():
            if event.get("type") != "rejected":
                continue
            reason = str(event.get("reason") or "unknown")
            counts[reason] = counts.get(reason, 0) + 1
        return counts

    def event_counts(self) -> dict[str, int]:
        """Return the number of events, by type."""
        counts: dict[str, int] = {}
        for event in self.read_events():
            kind = str(event.get("type") or "unknown")
            counts[kind] = counts.get(kind, 0) + 1
        return counts


def write_snapshot(board: Blackboard, storage_dir: Path) -> Path:
    """Write the board as a snapshot and update the convenience copy.

    The numbered file is the compaction point; the latest copy keeps the
    name the runtime already used.
    """
    storage_dir.mkdir(parents=True, exist_ok=True)
    numbered = storage_dir / f"{SNAPSHOT_PREFIX}{board.seq:06d}{SNAPSHOT_SUFFIX}"
    payload = board.model_dump_json(indent=2)
    _atomic_write(numbered, payload)
    _atomic_write(storage_dir / LATEST_NAME, payload)
    _prune_snapshots(storage_dir)
    return numbered


def _snapshot_sequence(path: Path) -> int:
    """Return the sequence a numbered snapshot's name carries.

    The names are padded, but the padding is a minimum rather than a fixed
    width: a board past a million commits has a seven-digit name. Sorting
    the names as text would then put the newest snapshot first, and the
    prune would delete it. The sequence is parsed and compared as a number.
    """
    middle = path.name[len(SNAPSHOT_PREFIX) : -len(SNAPSHOT_SUFFIX)]
    try:
        return int(middle)
    except ValueError:
        return -1


def _prune_snapshots(storage_dir: Path) -> None:
    """Keep the newest numbered snapshots and discard the older ones."""
    numbered = sorted(
        (path for path in storage_dir.glob(f"{SNAPSHOT_PREFIX}*{SNAPSHOT_SUFFIX}")),
        key=_snapshot_sequence,
    )
    for path in numbered[:-SNAPSHOTS_KEPT]:
        path.unlink(missing_ok=True)


def _read_snapshot_candidates(storage_dir: Path) -> tuple[Blackboard | None, list[str]]:
    """Return the snapshot to restore from, and the candidates that were rejected.

    The snapshot with the highest sequence wins, not the convenience copy.
    The copy is written after the numbered file, so a failure between the
    two leaves the copy behind, and restoring from it would roll the board
    back without saying so.
    """
    rejected: list[str] = []
    candidates: list[tuple[int, Path, Blackboard]] = []
    paths = [storage_dir / LATEST_NAME]
    paths.extend(
        sorted(
            (path for path in storage_dir.glob(f"{SNAPSHOT_PREFIX}*{SNAPSHOT_SUFFIX}")),
            key=_snapshot_sequence,
            reverse=True,
        )
    )
    for path in paths:
        if not path.exists():
            continue
        try:
            board = Blackboard.model_validate_json(path.read_text(encoding="utf-8"))
        except (ValidationError, OSError, ValueError) as error:
            rejected.append(
                f"{path.name}: the snapshot could not be read and was discarded ({error})"
            )
            continue
        candidates.append((board.seq, path, board))
    if not candidates:
        return None, rejected
    newest = max(seq for seq, _, _ in candidates)
    at_newest = [item for item in candidates if item[0] == newest]
    if len({item[2].model_dump_json() for item in at_newest}) > 1:
        names = ", ".join(item[1].name for item in at_newest)
        raise RestoreError(
            f"two snapshots at sequence {newest} disagree ({names}), so the persisted state "
            "cannot be trusted and the restore is refused"
        )
    chosen = at_newest[0]
    chosen_payload = chosen[2].model_dump_json()
    for seq, path, board in candidates:
        if path == chosen[1]:
            continue
        if seq == newest and board.model_dump_json() == chosen_payload:
            # The convenience copy of the snapshot that was chosen. It is
            # the same board, so it is not a rejection worth reporting.
            continue
        rejected.append(
            f"{path.name}: the snapshot at sequence {seq} was not used; the restore took the "
            f"snapshot at sequence {newest}"
        )
    return chosen[2], rejected


def read_snapshot(storage_dir: Path) -> Blackboard | None:
    """Return the newest readable snapshot, or None when there is none.

    The snapshot with the highest sequence wins, not the convenience copy.
    """
    board, _ = _read_snapshot_candidates(storage_dir)
    return board


def _accounted_sequence(records: list[dict[str, Any]]) -> int:
    """Return the highest sequence the log accounts for.

    A batch accounts for the sequences it carries. A snapshot marker
    accounts for its own sequence: it says the log was truncated through
    it, so the records it dropped are the ones the snapshot subsumes.
    """
    accounted = 0
    for record in records:
        kind = record.get("type")
        field = "seq_to" if kind == "batch" else "seq" if kind == "snapshot" else None
        if field is None:
            continue
        value = record.get(field)
        if isinstance(value, int) and not isinstance(value, bool):
            accounted = max(accounted, value)
    return accounted


def _record_int(record: dict[str, Any], field: str) -> int:
    """Return a record's sequence field, or refuse the record."""
    value = record.get(field)
    if not isinstance(value, int) or isinstance(value, bool):
        raise RestoreError(f"the log holds a record whose '{field}' is not a sequence: {value!r}")
    return value


def _check_batch(seq_from: int, seq_to: int, deltas: Any) -> None:
    """Check that a batch is internally consistent before it is replayed.

    A batch is one line, so it cannot be half written, but it can be
    written wrongly. A batch whose sequences do not match its deltas is not
    a batch the chain can be rebuilt from.
    """
    if not isinstance(deltas, list):
        raise RestoreError(
            f"the log holds a batch at sequence {seq_from} whose deltas are not a list"
        )
    if not deltas:
        raise RestoreError(f"the log holds an empty batch at sequence {seq_from}")
    if seq_to != seq_from + len(deltas) - 1:
        raise RestoreError(
            f"the log holds a batch from sequence {seq_from} to {seq_to} carrying "
            f"{len(deltas)} deltas; the sequences do not match, so the chain cannot be "
            "trusted"
        )
    for offset, payload in enumerate(deltas):
        if not isinstance(payload, dict):
            raise RestoreError(
                f"the log holds a delta at sequence {seq_from + offset} that is not an object"
            )
        if payload.get("seq") != seq_from + offset:
            raise RestoreError(
                f"the log holds a delta at sequence {payload.get('seq')!r} inside a batch "
                f"that starts at sequence {seq_from}; the sequences do not match, so the "
                "chain cannot be trusted"
            )


def _restore_delta(payload: dict[str, Any]) -> Delta:
    """Return one delta from the log, or refuse the log."""
    try:
        return Delta.model_validate(payload)
    except ValidationError as error:
        raise RestoreError(
            f"the log holds a delta that does not match the persisted format: {error}"
        ) from error


def restore_board(
    storage_dir: Path,
    *,
    goal: str,
    max_history_deltas: int = 25,
) -> tuple[Blackboard, RestoreReport]:
    """Rebuild the board from the persisted state.

    The restore is a load and never a write path. It returns the board and a
    report of what it did, what it discarded, and what it could not explain.

    The log has the last word on what exists. A snapshot is authoritative
    only up to the sequence the log accounts for: the newest batch's
    sequence, or the newest snapshot marker's sequence when the log was
    compacted. A snapshot above that was persisted, but the log does not
    vouch for it, so the restore refuses rather than trusting it.
    """
    report = RestoreReport()
    wal = WriteAheadLog(storage_dir / WAL_NAME)
    records, notes = wal.read_records()
    report.discarded.extend(notes)

    snapshot, rejected = _read_snapshot_candidates(storage_dir)
    report.rejected_snapshots.extend(rejected)
    if snapshot is None:
        if records:
            raise RestoreError(
                f"{storage_dir} holds a log but no readable snapshot, so the mission frame "
                "cannot be recovered. Restore is refused rather than starting a mission with "
                "the wrong frame."
            )
        board = Blackboard(mission=_mission(goal))
        write_snapshot(board, storage_dir)
        report.initialized = True
        return board, report

    accounted = _accounted_sequence(records)
    if snapshot.seq > accounted:
        raise RestoreError(
            f"{storage_dir} holds a snapshot at sequence {snapshot.seq}, but the log accounts "
            f"for sequence {accounted}. The snapshot is ahead of the log, so the persisted "
            "state cannot be trusted, and the restore is refused rather than starting a "
            "mission with state the log does not vouch for."
        )

    board = snapshot
    report.restored = True
    report.snapshot_seq = snapshot.seq
    if snapshot.mission.goal != goal:
        report.warnings.append(
            f"the persisted mission goal {snapshot.mission.goal!r} differs from the "
            f"configured goal {goal!r}; the persisted mission was kept, because a mission "
            "frame is fixed for the life of a mission"
        )

    expected = snapshot.seq + 1
    for record in records:
        if record.get("type") != "batch":
            continue
        seq_to = _record_int(record, "seq_to")
        if seq_to <= snapshot.seq:
            continue
        seq_from = _record_int(record, "seq_from")
        deltas = record.get("deltas", [])
        if seq_from > expected:
            report.gaps.append(
                f"the log jumps from sequence {expected - 1} to {seq_from}; the replay stopped "
                "there, so the board is at the last sequence that could be verified"
            )
            break
        if seq_from < expected:
            raise RestoreError(
                f"the log holds a batch at sequence {seq_from} after sequence {expected - 1}. "
                "The chain overlaps, so it cannot be trusted, and the restore is refused."
            )
        _check_batch(seq_from, seq_to, deltas)
        for payload in deltas:
            delta = _restore_delta(payload)
            if delta.applied:
                _replay(board, delta)
            board.history.append(delta)
            board.seq = delta.seq
        report.replayed_batches += 1
        report.replayed_deltas += len(deltas)
        expected = seq_to + 1

    board.history = board.history[-max_history_deltas:]
    if board.seq < accounted:
        report.warnings.append(
            f"the board was restored to sequence {board.seq}, but the log accounts for sequence "
            f"{accounted}. The records between the two were not available, so that part of "
            "the state is not in the restored board."
        )
    report.warnings.extend(_audit_gaps(storage_dir, records))
    return board, report


def _audit_gaps(storage_dir: Path, records: list[dict[str, Any]]) -> list[str]:
    """Return the commits the log holds that the event log does not record.

    The write-ahead log is made durable before the event log is written, so
    a crash between the two leaves a commit the audit trail does not record.
    The board is still rebuilt from the log; the audit trail cannot be
    repaired, so the hole is reported.
    """
    events = EventLog(storage_dir / EVENTS_NAME)
    try:
        recorded = {
            int(event["seq"])
            for event in events.read_events()
            if event.get("type") == "committed" and "seq" in event
        }
    except (RestoreError, OSError, ValueError, TypeError) as error:
        return [f"the audit trail could not be read, so it was not checked: {error}"]
    gaps: list[str] = []
    for record in records:
        if record.get("type") != "batch":
            continue
        for payload in record.get("deltas", []):
            seq = payload.get("seq")
            if not isinstance(seq, int) or isinstance(seq, bool):
                continue
            if seq in recorded:
                continue
            gaps.append(
                f"the write-ahead log holds a commit at sequence {seq} that the event log "
                "does not record; the board was rebuilt from the log, and the audit trail "
                "has a hole at that sequence"
            )
    return gaps


def _replay(board: Blackboard, delta: Delta) -> None:
    """Apply one committed delta to a restored board.

    The section keeps update recency as its insertion order, exactly as the
    live write path does: a rewritten key moves to the end of its section.
    """
    from platos_engine.gatekeeper import SECTION_BY_OP

    section = SECTION_BY_OP[delta.op]
    target: dict[str, Any] = getattr(board, section)
    target.pop(delta.key, None)
    target[delta.key] = delta.value


def _mission(goal: str) -> Any:
    """Return a mission frame for a new board."""
    from platos_engine.state import MissionFrame

    return MissionFrame(goal=goal)
