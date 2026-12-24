"""Deterministic, serialized reducer for authoritative blackboard changes."""

from __future__ import annotations

import asyncio
import math
import os
import tempfile
import threading
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any, Literal

from platos_engine.state import Blackboard, Delta, DeltaProposal

_RESERVED_GOAL_KEYS = frozenset(
    {"goal", "mission", "mission_frame", "constraints", "success_criteria"}
)

ConflictPolicy = Literal["last_write_wins", "first_write_wins", "reject"]

#: The blackboard section each delta op writes to. Two proposals conflict when
#: they target the same section and key within a single batch.
_SECTION_BY_OP = {
    "set_fact": "facts",
    "record_sim_result": "sim_results",
    "set_open_question": "open_questions",
    "add_constraint_note": "notes",
}


class GatekeeperError(ValueError):
    """Raised when a proposed delta violates blackboard invariants."""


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
    ) -> None:
        if max_delta_bytes < 1 or max_history_deltas < 1:
            raise ValueError("delta and history limits must be positive")
        if conflict_policy not in ("last_write_wins", "first_write_wins", "reject"):
            raise ValueError(f"unknown conflict policy '{conflict_policy}'")
        self.enforce_goal_immutability = enforce_goal_immutability
        self.reject_prose_transcripts = reject_prose_transcripts
        self.max_delta_bytes = max_delta_bytes
        self.max_history_deltas = max_history_deltas
        self.storage_dir = storage_dir
        self.require_expected_seq = require_expected_seq
        self.conflict_policy = conflict_policy
        self._lock = threading.RLock()

    @staticmethod
    def _values(value: Any, depth: int = 0) -> Iterator[Any]:
        if depth > 12:
            raise GatekeeperError("Rejected delta: nested value exceeds depth 12.")
        yield value
        if isinstance(value, dict):
            for key, item in value.items():
                if not isinstance(key, str):
                    raise GatekeeperError("Rejected delta: JSON object keys must be strings.")
                yield from Gatekeeper._values(item, depth + 1)
        elif isinstance(value, (list, tuple)):
            for item in value:
                yield from Gatekeeper._values(item, depth + 1)

    def validate(self, proposal: DeltaProposal) -> None:
        if self.require_expected_seq and proposal.expected_seq is None:
            raise GatekeeperError(
                f"Rejected delta '{proposal.key}': expected_seq is required, so freshness "
                "is enforced rather than assumed. Pass require_expected_seq=False to "
                "allow deliberately unconditional writes."
            )
        if self.enforce_goal_immutability and proposal.key.lower() in _RESERVED_GOAL_KEYS:
            raise GatekeeperError(
                f"Rejected delta for reserved key '{proposal.key}': mission frame is immutable."
            )
        values: list[Any] = []
        for value in self._values(proposal.value):
            values.append(value)
            if len(values) > 256:
                raise GatekeeperError(f"Rejected delta '{proposal.key}': too many nested values.")
        if self.reject_prose_transcripts:
            for value in values:
                if isinstance(value, str) and (value.count("\n") > 6 or len(value) > 512):
                    raise GatekeeperError(
                        f"Rejected delta '{proposal.key}': looks like a raw prose transcript."
                    )
        for value in values:
            if isinstance(value, float) and not math.isfinite(value):
                raise GatekeeperError(f"Rejected delta '{proposal.key}': non-finite number.")
        try:
            size = proposal.byte_size()
        except (TypeError, ValueError) as error:
            raise GatekeeperError(
                f"Rejected delta '{proposal.key}': value is not strict JSON."
            ) from error
        if size > self.max_delta_bytes:
            raise GatekeeperError(
                f"Rejected delta '{proposal.key}': {size} bytes exceeds "
                f"limit of {self.max_delta_bytes}."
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
        section = _SECTION_BY_OP[proposal.op]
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
        """
        items = list(proposals)
        if not items:
            raise ValueError("commit_many requires at least one proposal")
        with self._lock:
            for proposal in items:
                self.validate(proposal)
                if proposal.expected_seq is not None and proposal.expected_seq != board.seq:
                    raise GatekeeperError(
                        f"Rejected stale delta '{proposal.key}': expected board seq "
                        f"{proposal.expected_seq}, current seq {board.seq}."
                    )
            if self.conflict_policy == "reject":
                seen: dict[str, set[str]] = {}
                for proposal in items:
                    section = _SECTION_BY_OP[proposal.op]
                    keys = seen.setdefault(section, set())
                    if proposal.key in keys:
                        raise GatekeeperError(
                            f"Rejected batch: conflicting proposals target key "
                            f"'{proposal.key}' in section '{section}'."
                        )
                    keys.add(proposal.key)
            candidate = board.model_copy(deep=True)
            written: dict[str, set[str]] = {}
            committed = [
                self._apply(candidate, proposal, board.seq + index, written)
                for index, proposal in enumerate(items, start=1)
            ]
            candidate.history = candidate.history[-self.max_history_deltas :]
            if self.storage_dir is not None:
                self.persist_snapshot(candidate)
            self._publish(board, candidate)
            return committed

    def commit(self, board: Blackboard, proposal: DeltaProposal) -> Delta:
        """Validate and apply one delta atomically."""
        return self.commit_many(board, [proposal])[0]

    async def commit_async(self, board: Blackboard, proposal: DeltaProposal) -> Delta:
        """Commit without blocking the event loop on snapshot persistence."""
        return await asyncio.to_thread(self.commit, board, proposal)

    async def commit_many_async(
        self, board: Blackboard, proposals: Iterable[DeltaProposal]
    ) -> list[Delta]:
        """Commit a batch without blocking the event loop on snapshot persistence."""
        items = list(proposals)
        return await asyncio.to_thread(self.commit_many, board, items)

    def persist_snapshot(self, board: Blackboard) -> Path:
        """Write a snapshot using same-directory atomic replacement."""
        if self.storage_dir is None:
            raise ValueError("snapshot persistence is not configured")
        with self._lock:
            self.storage_dir.mkdir(parents=True, exist_ok=True)
            path = self.storage_dir / "blackboard.latest.json"
            temporary: Path | None = None
            try:
                with tempfile.NamedTemporaryFile(
                    mode="w",
                    encoding="utf-8",
                    dir=self.storage_dir,
                    prefix=".blackboard.",
                    suffix=".tmp",
                    delete=False,
                ) as handle:
                    temporary = Path(handle.name)
                    handle.write(board.model_dump_json(indent=2))
                    handle.flush()
                    os.fsync(handle.fileno())
                temporary.replace(path)
            finally:
                if temporary is not None and temporary.exists():
                    temporary.unlink()
            return path
