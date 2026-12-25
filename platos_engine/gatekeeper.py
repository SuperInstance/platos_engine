"""Deterministic, serialized reducer for authoritative blackboard changes."""

from __future__ import annotations

import asyncio
import math
import threading
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from platos_engine.errors import (
    CommitIndeterminate,
    CommitNotPersisted,
    CommitOutcome,
    CommitUnpublished,
    PersistencePoisoned,
)
from platos_engine.persistence import (
    EVENTS_NAME,
    WAL_NAME,
    EventLog,
    RestoreError,
    SyncError,
    WriteAheadLog,
    WriteError,
    lowest_unaudited,
    timestamp,
    write_snapshot,
)
from platos_engine.state import Blackboard, Delta, DeltaProposal

#: The keys the mission frame owns. A proposal for one of them is refused,
#: and a route that looks one up reports it as reserved rather than absent.
RESERVED_MISSION_KEYS = frozenset(
    {"goal", "mission", "mission_frame", "constraints", "success_criteria"}
)

ConflictPolicy = Literal["last_write_wins", "first_write_wins", "reject"]

#: The blackboard section each delta op writes to. Two proposals conflict when
#: they target the same section and key within a single batch.
SECTION_BY_OP = {
    "set_fact": "facts",
    "record_sim_result": "sim_results",
    "set_open_question": "open_questions",
    "add_constraint_note": "notes",
}


@dataclass(frozen=True)
class CommitReport:
    """What one commit did.

    The deltas are the commit. The warnings are the things that did not
    happen after it — an audit trail with a hole in it, a compaction that
    failed — and they do not undo it. A commit that carries warnings is a
    commit that stands.
    """

    committed: tuple[Delta, ...]
    outcome: CommitOutcome
    seq: int | None = None
    warnings: tuple[str, ...] = ()


class GatekeeperError(ValueError):
    """Raised when a proposed delta violates blackboard invariants."""


class RejectedDelta(GatekeeperError):
    """A refusal with a machine-readable reason and the proposal it refused.

    The reason is what the event log counts and what an operator reads, so it
    travels in the error rather than being inferred from the message. The
    message stays the human-readable part.
    """

    def __init__(
        self,
        message: str,
        *,
        reason: str,
        op: str | None = None,
        key: str | None = None,
        expected_seq: int | None = None,
        current_seq: int | None = None,
    ) -> None:
        super().__init__(message)
        self.reason = reason
        self.op = op
        self.key = key
        self.expected_seq = expected_seq
        self.current_seq = current_seq

    def for_proposal(self, proposal: DeltaProposal) -> RejectedDelta:
        """Return the same refusal with the proposal it refused attached."""
        if self.op is not None and self.key is not None:
            return self
        return RejectedDelta(
            str(self),
            reason=self.reason,
            op=proposal.op,
            key=proposal.key,
            expected_seq=(
                self.expected_seq if self.expected_seq is not None else proposal.expected_seq
            ),
            current_seq=self.current_seq,
        )


class Gatekeeper:
    """Validate and atomically commit structured deltas.

    A lock serializes writers. Work is applied to a deep-copy candidate and
    persisted before the live board is replaced, so validation and storage
    failures do not leave partial state behind.
    """

    def __init__(
        self,
        *,
        enforce_goal_immutability: bool = True,
        reject_prose_transcripts: bool = True,
        max_delta_bytes: int = 4096,
        max_history_deltas: int = 25,
        storage_dir: Path | None = None,
        require_expected_seq: bool = True,
        conflict_policy: ConflictPolicy = "last_write_wins",
        snapshot_every_commits: int = 10,
    ) -> None:
        if max_delta_bytes < 1 or max_history_deltas < 1:
            raise ValueError("delta and history limits must be positive")
        if snapshot_every_commits < 1:
            raise ValueError("the snapshot interval must be positive")
        if conflict_policy not in ("last_write_wins", "first_write_wins", "reject"):
            raise ValueError(f"unknown conflict policy '{conflict_policy}'")
        self.enforce_goal_immutability = enforce_goal_immutability
        self.reject_prose_transcripts = reject_prose_transcripts
        self.max_delta_bytes = max_delta_bytes
        self.max_history_deltas = max_history_deltas
        self.storage_dir = storage_dir
        self.require_expected_seq = require_expected_seq
        self.conflict_policy = conflict_policy
        self.snapshot_every_commits = snapshot_every_commits
        self._lock = threading.RLock()
        self._wal = WriteAheadLog(storage_dir / WAL_NAME) if storage_dir is not None else None
        self._events = EventLog(storage_dir / EVENTS_NAME) if storage_dir is not None else None
        self._commits_since_snapshot = 0
        self._snapshot_written = False
        self._rejection_counts: dict[str, int] = {}
        self._poisoned: str | None = None

    @staticmethod
    def _values(value: Any, depth: int = 0) -> Iterator[Any]:
        if depth > 12:
            raise RejectedDelta(
                "Rejected delta: nested value exceeds depth 12.", reason="deeply_nested"
            )
        yield value
        if isinstance(value, dict):
            for key, item in value.items():
                if not isinstance(key, str):
                    raise RejectedDelta(
                        "Rejected delta: JSON object keys must be strings.", reason="non_json"
                    )
                yield from Gatekeeper._values(item, depth + 1)
        elif isinstance(value, (list, tuple)):
            for item in value:
                yield from Gatekeeper._values(item, depth + 1)

    def validate(self, proposal: DeltaProposal) -> None:
        """Reject a proposal that violates the blackboard's invariants.

        A refusal carries a machine-readable reason, so the event log can
        count it and an operator can read it without parsing prose.
        """
        try:
            self._validate(proposal)
        except RejectedDelta as error:
            raise error.for_proposal(proposal) from None

    def _validate(self, proposal: DeltaProposal) -> None:
        if self.require_expected_seq and proposal.expected_seq is None:
            raise RejectedDelta(
                f"Rejected delta '{proposal.key}': expected_seq is required, so freshness "
                "is enforced rather than assumed. Pass require_expected_seq=False to "
                "allow deliberately unconditional writes.",
                reason="freshness_required",
            )
        if self.enforce_goal_immutability and proposal.key.lower() in RESERVED_MISSION_KEYS:
            raise RejectedDelta(
                f"Rejected delta for reserved key '{proposal.key}': mission frame is immutable.",
                reason="immutable",
            )
        values: list[Any] = []
        for value in self._values(proposal.value):
            values.append(value)
            if len(values) > 256:
                raise RejectedDelta(
                    f"Rejected delta '{proposal.key}': too many nested values.",
                    reason="too_many_nodes",
                )
        if self.reject_prose_transcripts:
            for value in values:
                if isinstance(value, str) and (value.count("\n") > 6 or len(value) > 512):
                    raise RejectedDelta(
                        f"Rejected delta '{proposal.key}': looks like a raw prose transcript.",
                        reason="prose_transcript",
                    )
        for value in values:
            if isinstance(value, float) and not math.isfinite(value):
                raise RejectedDelta(
                    f"Rejected delta '{proposal.key}': non-finite number.", reason="non_finite"
                )
        try:
            size = proposal.byte_size()
        except (TypeError, ValueError) as error:
            raise RejectedDelta(
                f"Rejected delta '{proposal.key}': value is not strict JSON.", reason="non_json"
            ) from error
        if size > self.max_delta_bytes:
            raise RejectedDelta(
                f"Rejected delta '{proposal.key}': {size} bytes exceeds "
                f"limit of {self.max_delta_bytes}.",
                reason="oversized",
            )

    def snapshot(self, board: Blackboard) -> Blackboard:
        """Return a consistent deep copy for routing or prompt construction."""
        with self._lock:
            return board.model_copy(deep=True)

    def _apply(
        self,
        candidate: Blackboard,
        proposal: DeltaProposal,
        seq: int,
        written: dict[str, set[str]],
    ) -> Delta:
        """Apply one proposal to the candidate board.

        The value is stored verbatim: no coercion, no repr formatting, so the
        committed state is exactly what was validated.

        Each section keeps update recency as its insertion order. A rewritten
        key is moved to the end of its section so that bounded projections
        retain the most recently written values.

        A proposal superseded inside its batch under a first-write-wins policy
        is still recorded in history, because it was genuinely proposed, but
        its value is not applied. The committed delta carries applied=False so
        that a replay of history reproduces the board.
        """
        section = SECTION_BY_OP[proposal.op]
        target: dict[str, Any] = getattr(candidate, section)
        keys = written.setdefault(section, set())
        superseded = proposal.key in keys
        keys.add(proposal.key)
        applied = not (superseded and self.conflict_policy == "first_write_wins")
        if applied:
            target.pop(proposal.key, None)
            target[proposal.key] = proposal.value
        committed = Delta(seq=seq, applied=applied, **proposal.model_dump())
        candidate.seq = seq
        candidate.history.append(committed)
        return committed

    @staticmethod
    def _publish(board: Blackboard, candidate: Blackboard) -> None:
        board.facts = candidate.facts
        board.sim_results = candidate.sim_results
        board.open_questions = candidate.open_questions
        board.notes = candidate.notes
        board.history = candidate.history
        board.seq = candidate.seq

    def commit_many(
        self,
        board: Blackboard,
        proposals: Iterable[DeltaProposal],
    ) -> list[Delta]:
        """Validate and commit a batch atomically, preserving proposal order.

        When two proposals in one batch target the same section and key, the
        configured conflict policy decides the surviving value: the default
        keeps the last proposal in proposal order, "first_write_wins" keeps
        the first, and "reject" refuses the whole batch. The order is always
        the proposal order, never the completion order of concurrent workers.

        A storage failure raises, and the exception says what survived: the
        commit did not happen, the commit is in an unknown state, or the
        commit stands and the board was not advanced to it. The caller never
        has to guess, and never has to treat a failed write as a failed
        commit.
        """
        return list(self.commit_many_reported(board, proposals).committed)

    def commit_many_reported(
        self,
        board: Blackboard,
        proposals: Iterable[DeltaProposal],
    ) -> CommitReport:
        """Commit a batch and report what the commit did.

        The report carries the deltas that were committed, the outcome, and
        the warnings the commit left behind. A warning is not a failure: the
        commit stands, the board is published, and the caller is told what
        is missing from the persisted state.
        """
        items = list(proposals)
        if not items:
            raise ValueError("commit_many requires at least one proposal")
        with self._lock:
            self._refuse_if_poisoned()
            try:
                for proposal in items:
                    self.validate(proposal)
                    if proposal.expected_seq is not None and proposal.expected_seq != board.seq:
                        raise RejectedDelta(
                            f"Rejected stale delta '{proposal.key}': expected board seq "
                            f"{proposal.expected_seq}, current seq {board.seq}.",
                            reason="stale_seq",
                            op=proposal.op,
                            key=proposal.key,
                            expected_seq=proposal.expected_seq,
                            current_seq=board.seq,
                        )
                if self.conflict_policy == "reject":
                    seen: dict[str, set[str]] = {}
                    for proposal in items:
                        section = SECTION_BY_OP[proposal.op]
                        keys = seen.setdefault(section, set())
                        if proposal.key in keys:
                            raise RejectedDelta(
                                f"Rejected batch: conflicting proposals target key "
                                f"'{proposal.key}' in section '{section}'.",
                                reason="conflict_reject",
                                op=proposal.op,
                                key=proposal.key,
                                expected_seq=proposal.expected_seq,
                                current_seq=board.seq,
                            )
                        keys.add(proposal.key)
            except GatekeeperError as error:
                self._record_rejection(error, board)
                raise
            candidate = board.model_copy(deep=True)
            written: dict[str, set[str]] = {}
            committed = [
                self._apply(candidate, proposal, board.seq + index, written)
                for index, proposal in enumerate(items, start=1)
            ]
            candidate.history = candidate.history[-self.max_history_deltas :]
            warnings: list[str] = []
            if self.storage_dir is not None:
                warnings.extend(self._persist(board, candidate, committed))
            try:
                self._publish(board, candidate)
            except Exception as error:
                self._poison(
                    f"the commit at sequence {candidate.seq} is durable but the live board "
                    f"was not advanced to it ({error})"
                )
                raise CommitUnpublished(
                    f"the commit at sequence {candidate.seq} is durable, but the live board was "
                    f"not advanced to it ({error}). Do not resend it: restart and read the "
                    "board instead.",
                    seq=candidate.seq,
                ) from error
            return CommitReport(
                committed=tuple(committed),
                outcome=CommitOutcome.COMMITTED,
                seq=board.seq,
                warnings=tuple(warnings),
            )

    def commit(self, board: Blackboard, proposal: DeltaProposal) -> Delta:
        """Validate and apply one delta atomically."""
        return self.commit_many_reported(board, [proposal]).committed[0]

    async def commit_async(self, board: Blackboard, proposal: DeltaProposal) -> Delta:
        """Commit without blocking the event loop on snapshot persistence."""
        return await asyncio.to_thread(self.commit, board, proposal)

    async def commit_many_async(
        self, board: Blackboard, proposals: Iterable[DeltaProposal]
    ) -> list[Delta]:
        """Commit a batch without blocking the event loop on snapshot persistence."""
        items = list(proposals)
        return await asyncio.to_thread(self.commit_many, board, items)

    async def commit_many_reported_async(
        self, board: Blackboard, proposals: Iterable[DeltaProposal]
    ) -> CommitReport:
        """Commit a batch without blocking the event loop, and report the outcome."""
        items = list(proposals)
        return await asyncio.to_thread(self.commit_many_reported, board, items)

    def persist_snapshot(self, board: Blackboard) -> Path:
        """Write a snapshot using same-directory atomic replacement.

        The snapshot is the compaction point: it holds the whole board, so the
        log's records at or below its sequence can be dropped.
        """
        if self.storage_dir is None:
            raise ValueError("snapshot persistence is not configured")
        with self._lock:
            return write_snapshot(board, self.storage_dir)

    @property
    def rejection_counts(self) -> dict[str, int]:
        """Return the refusals this instance made, by reason.

        These are the counts since this process started. The durable counts,
        which survive a restart, are the event log's.
        """
        return dict(self._rejection_counts)

    def _record_rejection(self, error: GatekeeperError, board: Blackboard) -> None:
        """Record one refusal in the event log.

        The event carries the reason, the operation, the key, the sequence
        the writer read, and the sequence the board is at. It carries no
        value, so an audit trail does not disclose what a mission holds.
        """
        reason = getattr(error, "reason", "validation")
        self._rejection_counts[reason] = self._rejection_counts.get(reason, 0) + 1
        if self._events is None:
            return
        event = {
            "type": "rejected",
            "code": reason,
            "reason": reason,
            "op": getattr(error, "op", None),
            "key": getattr(error, "key", None),
            "message": str(error),
            "expected_seq": getattr(error, "expected_seq", None),
            "current_seq": board.seq,
            "ts": timestamp(),
        }
        try:
            self._events.append(event)
        except OSError as failure:
            raise GatekeeperError(
                f"{error} (and the rejection could not be recorded: {failure})"
            ) from error

    def _persist(
        self,
        board: Blackboard,
        candidate: Blackboard,
        committed: list[Delta],
    ) -> list[str]:
        """Make a commit durable, then compact it into a snapshot.

        The order is what makes a crash safe. The batch reaches the log and
        is made durable first: that is the commit point. A crash before it
        leaves no trace and the commit did not happen. A crash after it
        leaves a record, and a restore rebuilds the board from it, so the
        commit survives even though the live board never saw it.

        The failures are separated by the commit point, because the caller
        has to be able to tell them apart. Before the commit point a
        failure means the commit did not happen and the retry is safe. At
        the commit point a write that did not reach the file means the same
        thing, while a write that reached the file but was not made durable
        leaves the commit in an unknown state. After the commit point
        nothing can undo the commit, so a failure there is a warning: the
        commit stands, the board is published, and the caller is told what
        is missing.
        """
        if self._wal is None or self._events is None:  # pragma: no cover - guarded by the caller
            return []
        warnings: list[str] = []
        if not self._snapshot_written:
            # The mission frame has to be durable before any commit, or a
            # restore cannot rebuild the board it was given: the log holds
            # the changes, and the snapshot holds the frame.
            try:
                self._write_mission_snapshot(board)
            except OSError as error:
                raise CommitNotPersisted(
                    f"the mission frame could not be written, so the commit was not made: {error}"
                ) from error
            self._snapshot_written = True
        sequence = committed[-1].seq
        try:
            self._append_batch(committed)
        except WriteError as error:
            raise CommitNotPersisted(
                f"the batch at sequence {sequence} did not reach the log, so the commit was "
                f"not made: {error}. The retry is safe.",
                seq=sequence,
            ) from error
        except SyncError as error:
            self._poison(
                f"the batch at sequence {sequence} was written but not made durable ({error})"
            )
            raise CommitIndeterminate(
                f"the batch at sequence {sequence} was written but not made durable, so the "
                f"commit is in an unknown state: {error}. Do not resend it: restart and read "
                "the board instead.",
                seq=sequence,
            ) from error
        except OSError as error:
            # An unclassified storage failure cannot prove that the record
            # was not written, and claiming otherwise would let a retry
            # write a second batch at the same sequence.
            self._poison(f"the batch at sequence {sequence} failed in an unknown way ({error})")
            raise CommitIndeterminate(
                f"the batch at sequence {sequence} failed in a way that does not say whether "
                f"it was written: {error}. Do not resend it: restart and read the board "
                "instead.",
                seq=sequence,
            ) from error
        # Past the commit point. The commit stands from here on.
        try:
            self._append_commit_events(committed)
        except OSError as error:
            warnings.append(
                f"the commit at sequence {sequence} is durable, but the audit trail could not "
                f"record it: {error}. The audit trail has a hole at that sequence, and the "
                "write-ahead log is kept back so the hole stays visible."
            )
        self._commits_since_snapshot += 1
        if self._commits_since_snapshot >= self.snapshot_every_commits:
            warnings.extend(self._compact(candidate))
        return warnings

    def _require_wal(self) -> WriteAheadLog:
        """Return the write-ahead log, or refuse.

        The log is the commit point: a commit that cannot be written to it
        is not a commit. Every caller of this is already guarded by the
        storage configuration, so reaching the refusal means the guard and
        the log disagree, which is a fault rather than a state a caller can
        ask for.
        """
        wal = self._wal
        if wal is None:
            raise ValueError("persistence is not configured: there is no write-ahead log")
        return wal

    def _require_events(self) -> EventLog:
        """Return the event log, or refuse: there is nowhere to record."""
        events = self._events
        if events is None:
            raise ValueError("persistence is not configured: there is no event log")
        return events

    def _require_storage_dir(self) -> Path:
        """Return the storage directory, or refuse: there is nowhere to write."""
        storage_dir = self.storage_dir
        if storage_dir is None:
            raise ValueError("snapshot persistence is not configured")
        return storage_dir

    def _append_batch(self, committed: list[Delta]) -> None:
        """Append the batch to the log and make it durable.

        This is the commit point. The batch is one line, so a crash during
        the write leaves a partial line and never half a batch.
        """
        batch = {
            "type": "batch",
            "seq_from": committed[0].seq,
            "seq_to": committed[-1].seq,
            "ts": timestamp(),
            "deltas": [delta.model_dump(mode="json") for delta in committed],
        }
        self._require_wal().append(batch)

    def _write_mission_snapshot(self, board: Blackboard) -> None:
        """Write the board's mission frame, before the first commit."""
        write_snapshot(board, self._require_storage_dir())

    def _append_commit_event(self, delta: Delta) -> None:
        """Record one committed delta in the event log."""
        self._require_events().append(
            {
                "type": "committed",
                "seq": delta.seq,
                "op": delta.op,
                "key": delta.key,
                "source": getattr(delta.source, "value", delta.source),
                "agent_id": delta.agent_id,
                "applied": delta.applied,
                "ts": timestamp(),
            }
        )

    def _append_commit_events(self, committed: list[Delta]) -> None:
        """Record the commit in the event log.

        The event log is written after the log, so a crash between the two
        leaves a durable commit that the audit trail does not record. The
        board can still be rebuilt from the log; the audit cannot be
        repaired, so the restore reports the gap rather than leaving an
        audit trail that looks complete and is not.
        """
        for delta in committed:
            self._append_commit_event(delta)

    def _compact(self, candidate: Blackboard) -> list[str]:
        """Write a snapshot, mark it in the log, and drop what it subsumes.

        A compaction that fails is a warning, not a failure. The commit it
        was compacting stands, and the log simply stays longer than it
        needed to.
        """
        if self._wal is None or self._events is None:  # pragma: no cover - guarded by the caller
            return []
        warnings: list[str] = []
        try:
            path = self._write_snapshot(candidate)
        except (OSError, RestoreError) as error:
            return [
                f"the commit is durable, but the compaction snapshot could not be written: "
                f"{error}. The log was not truncated."
            ]
        limit, note = self._truncation_limit(candidate.seq)
        if note is not None:
            warnings.append(note)
        marker_note = self._append_snapshot_marker(candidate, path)
        if marker_note is not None:
            warnings.append(marker_note)
            return warnings
        try:
            self._truncate_log(limit, marker_seq=candidate.seq)
        except (OSError, RestoreError) as error:
            warnings.append(f"the commit is durable, but the log could not be truncated: {error}.")
        self._commits_since_snapshot = 0
        return warnings

    def _write_snapshot(self, candidate: Blackboard) -> Path:
        """Write the compaction snapshot."""
        return write_snapshot(candidate, self._require_storage_dir())

    def _append_snapshot_marker(self, candidate: Blackboard, path: Path) -> str | None:
        """Mark the compaction in both logs.

        The write-ahead log's marker is what a restore reads, so it is the
        one that has to be written. The audit trail's copy is a
        convenience, and a failure to write it is a warning.
        """
        marker = {
            "type": "snapshot",
            "seq": candidate.seq,
            "file": path.name,
            "ts": timestamp(),
        }
        self._require_wal().append(marker)
        try:
            self._require_events().append(marker)
        except OSError as error:
            return f"the compaction marker could not be recorded in the audit trail: {error}."
        return None

    def _truncation_limit(self, seq: int) -> tuple[int, str | None]:
        """Return how far the log may be truncated, and why it may not be further.

        The log must not be truncated past a commit the audit trail does not
        record. The write-ahead log's records are the only evidence that
        such a commit exists: once they are dropped, the hole in the audit
        trail becomes invisible, and a restore would report an audit trail
        that looks complete and is not.
        """
        records, _ = self._require_wal().read_records()
        try:
            recorded = self._require_events().recorded_sequences()
        except (RestoreError, OSError) as error:
            return seq, (
                f"the log was not truncated: the audit trail could not be read, so it is not "
                f"known whether every commit was recorded ({error})"
            )
        unaudited = lowest_unaudited(records, recorded)
        if unaudited is None:
            return seq, None
        limit = min(seq, unaudited - 1)
        return limit, (
            f"the log was truncated through sequence {limit} instead of {seq}: the audit trail "
            f"does not record the commit at sequence {unaudited}, and truncating past it "
            "would erase the only evidence that the audit trail has a hole there"
        )

    def _truncate_log(self, seq: int, *, marker_seq: int | None = None) -> None:
        """Drop the records the snapshot subsumes."""
        self._require_wal().truncate_through(seq, marker_seq=marker_seq)

    def _poison(self, reason: str) -> None:
        """Stop this instance from writing again.

        After an indeterminate or an unpublished commit the live board is
        behind the log. A retry would reuse the sequence the durable commit
        already holds, and the log would hold two batches at that sequence,
        so a restore would stop at the gap and drop the retried value
        without saying so. Refusing to write is the only safe answer: the
        operator restarts and reads the board instead.
        """
        self._poisoned = reason

    def _refuse_if_poisoned(self) -> None:
        """Refuse a write when an earlier commit left the state ambiguous."""
        if self._poisoned is None:
            return
        raise PersistencePoisoned(
            f"this process refused the write because an earlier commit left the persisted "
            f"state ambiguous: {self._poisoned}. Do not resend it: restart and read the board "
            "instead."
        )
