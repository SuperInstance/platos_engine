"""The Gatekeeper: deterministic reducer enforcing drift and size invariants."""

from __future__ import annotations

from pathlib import Path

from platos_engine.state import Blackboard, Delta, DeltaProposal

_RESERVED_GOAL_KEYS = frozenset({"goal", "mission", "mission_frame", "constraints", "success_criteria"})


class GatekeeperError(ValueError):
    """Raised when a proposed delta violates blackboard invariants."""


class Gatekeeper:
    """Validates and commits structured deltas onto the authoritative Blackboard."""

    def __init__(
        self,
        *,
        enforce_goal_immutability: bool = True,
        reject_prose_transcripts: bool = True,
        max_delta_bytes: int = 4096,
        max_history_deltas: int = 25,
        storage_dir: Path | None = None,
    ) -> None:
        self.enforce_goal_immutability = enforce_goal_immutability
        self.reject_prose_transcripts = reject_prose_transcripts
        self.max_delta_bytes = max_delta_bytes
        self.max_history_deltas = max_history_deltas
        self.storage_dir = storage_dir

    def validate(self, proposal: DeltaProposal) -> None:
        if self.enforce_goal_immutability and proposal.key.lower() in _RESERVED_GOAL_KEYS:
            raise GatekeeperError(
                f"Rejected delta for reserved key '{proposal.key}': mission frame is immutable."
            )

        if proposal.byte_size() > self.max_delta_bytes:
            raise GatekeeperError(
                f"Rejected delta '{proposal.key}': {proposal.byte_size()} bytes exceeds "
                f"limit of {self.max_delta_bytes}."
            )

        if self.reject_prose_transcripts and isinstance(proposal.value, str):
            # Reject multi-line chat/transcript dumps; values should be compact structured facts
            if proposal.value.count("\n") > 6 or len(proposal.value) > 512:
                raise GatekeeperError(
                    f"Rejected delta '{proposal.key}': looks like a raw prose transcript."
                )

    def commit(self, board: Blackboard, proposal: DeltaProposal) -> Delta:
        """Validate and apply a single delta atomically."""
        self.validate(proposal)

        next_seq = board.seq + 1
        committed = Delta(seq=next_seq, **proposal.model_dump())

        if proposal.op == "set_fact":
            board.facts[proposal.key] = proposal.value
        elif proposal.op == "record_sim_result":
            board.sim_results[proposal.key] = proposal.value
        elif proposal.op == "set_open_question":
            board.open_questions[proposal.key] = str(proposal.value)
        elif proposal.op == "add_constraint_note":
            board.notes[proposal.key] = str(proposal.value)

        board.seq = next_seq
        board.history.append(committed)
        if len(board.history) > self.max_history_deltas:
            board.history = board.history[-self.max_history_deltas :]

        if self.storage_dir is not None:
            self.persist_snapshot(board)

        return committed

    def persist_snapshot(self, board: Blackboard) -> Path:
        assert self.storage_dir is not None
        self.storage_dir.mkdir(parents=True, exist_ok=True)
        path = self.storage_dir / "blackboard.latest.json"
        path.write_text(board.model_dump_json(indent=2), encoding="utf-8")
        return path
