"""Authoritative shared state, structured deltas, and bounded projections."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class DeltaSource(StrEnum):
    LOCAL = "local"
    CLOUD = "cloud"
    FANOUT = "fanout"
    SIMULATION = "simulation"
    HUMAN = "human"
    AGENT = "agent"


class MissionFrame(BaseModel):
    """Immutable mission data rendered first in every model prompt."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    goal: str = Field(min_length=1, max_length=4000)
    constraints: tuple[str, ...] = Field(default=(), max_length=64)
    success_criteria: tuple[str, ...] = Field(default=(), max_length=64)

    def render_prefix(self) -> str:
        """Return deterministic prompt text; this alone does not prove a server cache hit."""
        lines = [
            "=== PINNED MISSION FRAME (IMMUTABLE) ===",
            f"GOAL: {self.goal}",
        ]
        if self.constraints:
            lines.append("CONSTRAINTS:")
            lines.extend(f"- {constraint}" for constraint in self.constraints)
        if self.success_criteria:
            lines.append("SUCCESS CRITERIA:")
            lines.extend(f"- {criterion}" for criterion in self.success_criteria)
        lines.append("=== END PINNED MISSION FRAME ===")
        return "\n".join(lines)


class DeltaProposal(BaseModel):
    """A structured state update proposed by a worker.

    ``expected_seq`` is local concurrency metadata. When present, the Gatekeeper
    rejects the proposal if the board has advanced since the worker read it.
    """

    model_config = ConfigDict(extra="forbid")

    source: DeltaSource
    agent_id: str = Field(pattern=r"^[a-z][a-z0-9_.-]{0,63}$")
    op: Literal["set_fact", "add_constraint_note", "record_sim_result", "set_open_question"]
    key: str = Field(pattern=r"^[a-z][a-z0-9_.-]{0,63}$")
    value: Any
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    evidence_ref: str | None = Field(default=None, max_length=256)
    expected_seq: int | None = Field(default=None, ge=0)

    def byte_size(self) -> int:
        """Return the strict canonical JSON size, rejecting non-finite numbers."""
        encoded = json.dumps(
            self.model_dump(mode="python"),
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
            sort_keys=True,
        )
        return len(encoded.encode("utf-8"))


class Delta(DeltaProposal):
    """A delta accepted by the Gatekeeper.

    `applied` records whether the proposal's value reached the board. A
    proposal superseded inside a batch under a first-write-wins conflict policy
    is still recorded in history, because it was genuinely proposed, but its
    value was not applied. A replay of history must therefore skip deltas whose
    `applied` flag is false.
    """

    seq: int = Field(ge=1)
    applied: bool = True
    committed_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


#: The board's data sections, in the order the projection renders them. A
#: route that searches the board searches these, and says how many it did not.
BOARD_SECTIONS: tuple[str, ...] = ("facts", "sim_results", "open_questions", "notes")


class Blackboard(BaseModel):
    """Authoritative state. Workers receive snapshots, not mutable references.

    The mission frame is frozen: ordinary attribute assignment cannot
    replace it, so the pinned goal cannot be swapped by a holder of the board.
    That is a boundary on assignment syntax, not a capability system: a caller
    holding the board can still mutate the section dictionaries in place, and
    pydantic's `model_copy(update=...)` bypasses field validation entirely.

    Each section dictionary keeps *update recency* as its insertion order. The
    Gatekeeper moves a rewritten key to the end of its section, so the bounded
    projection retains the most recently written values rather than the most
    recently created ones. Any code path that rebuilds a section must preserve
    that order.
    """

    model_config = ConfigDict(extra="forbid", validate_assignment=True)

    mission: MissionFrame = Field(frozen=True)
    facts: dict[str, Any] = Field(default_factory=dict)
    sim_results: dict[str, Any] = Field(default_factory=dict)
    open_questions: dict[str, Any] = Field(default_factory=dict)
    notes: dict[str, Any] = Field(default_factory=dict)
    history: list[Delta] = Field(default_factory=list)
    seq: int = Field(default=0, ge=0)

    def render_state_diff(
        self,
        max_recent_deltas: int = 5,
        max_items_per_section: int = 20,
        max_chars: int = 12000,
    ) -> str:
        """Render a deterministic, bounded JSON projection.

        Entries are retained by *update recency*: the most recently written
        values in each section survive the item limit, because the Gatekeeper
        moves a rewritten key to the end of its section. Omissions are counted
        explicitly, but the counts do not identify which entries were dropped.
        Character limits are a transport safeguard, not a tokenizer-specific
        token limit.
        """
        if max_recent_deltas < 0 or max_items_per_section < 0 or max_chars < 128:
            raise ValueError("projection limits must be non-negative and max_chars >= 128")

        sections = {
            "facts": self.facts,
            "sim_results": self.sim_results,
            "open_questions": self.open_questions,
            "notes": self.notes,
        }

        def build(item_limit: int, delta_limit: int) -> str:
            projected: dict[str, Any] = {}
            omitted: dict[str, int] = {}
            for name, values in sections.items():
                entries = list(values.items())
                projected[name] = dict(entries[-item_limit:] if item_limit else [])
                omitted[name] = len(entries) - len(projected[name])
            payload = {
                "seq": self.seq,
                **projected,
                "recent_deltas": [
                    {
                        "seq": delta.seq,
                        "source": delta.source.value,
                        "op": delta.op,
                        "key": delta.key,
                        "applied": delta.applied,
                    }
                    for delta in self.history[-delta_limit:]
                ]
                if delta_limit
                else [],
                "omitted": {
                    **omitted,
                    "recent_deltas": max(0, len(self.history) - delta_limit),
                },
            }
            return json.dumps(
                payload,
                ensure_ascii=False,
                allow_nan=False,
                separators=(",", ":"),
                sort_keys=True,
            )

        for item_limit in range(max_items_per_section, -1, -1):
            delta_limit = min(max_recent_deltas, item_limit)
            rendered = build(item_limit, delta_limit)
            if len(rendered) <= max_chars:
                return rendered
        raise ValueError("max_chars is too small for projection metadata")
