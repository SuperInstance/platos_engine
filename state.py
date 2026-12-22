"""The Forms: authoritative shared-state schema and structured deltas."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, Field


class DeltaSource(str, Enum):
    LOCAL = "local"
    CLOUD = "cloud"
    FANOUT = "fanout"
    SIMULATION = "simulation"
    HUMAN = "human"


class MissionFrame(BaseModel, frozen=True):
    """Immutable top-level goal frame. Pinned at token 0 for prefix caching."""

    goal: str
    constraints: tuple[str, ...] = ()
    success_criteria: tuple[str, ...] = ()

    def render_prefix(self) -> str:
        """Deterministic text rendering so KV prefix cache hashes stay identical."""
        lines = [
            "=== PINNED MISSION FRAME (IMMUTABLE) ===",
            f"GOAL: {self.goal}",
        ]
        if self.constraints:
            lines.append("CONSTRAINTS:")
            lines.extend(f"- {c}" for c in self.constraints)
        if self.success_criteria:
            lines.append("SUCCESS CRITERIA:")
            lines.extend(f"- {s}" for s in self.success_criteria)
        lines.append("=== END PINNED MISSION FRAME ===")
        return "\n".join(lines)


class DeltaProposal(BaseModel):
    """Structured update proposed by any worker (never raw prose transcripts)."""

    source: DeltaSource
    agent_id: str
    op: Literal["set_fact", "add_constraint_note", "record_sim_result", "set_open_question"]
    key: str = Field(..., min_length=1, max_length=64)
    value: Any
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    evidence_ref: str | None = None

    def byte_size(self) -> int:
        return len(json.dumps(self.model_dump(mode="json"), separators=(",", ":")).encode("utf-8"))


class Delta(DeltaProposal):
    """Committed delta accepted by the Gatekeeper."""

    seq: int
    committed_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class Blackboard(BaseModel):
    """Authoritative shared state read by all agents via compact projections."""

    mission: MissionFrame
    facts: dict[str, Any] = Field(default_factory=dict)
    sim_results: dict[str, Any] = Field(default_factory=dict)
    open_questions: dict[str, str] = Field(default_factory=dict)
    notes: dict[str, str] = Field(default_factory=dict)
    history: list[Delta] = Field(default_factory=list)
    seq: int = 0

    def render_state_diff(self, max_recent_deltas: int = 5) -> str:
        """Compact, fixed-shape projection kept small for sub-second TTFT."""
        payload = {
            "seq": self.seq,
            "facts": self.facts,
            "sim_results": self.sim_results,
            "open_questions": self.open_questions,
            "recent_deltas": [
                {"seq": d.seq, "source": d.source.value, "op": d.op, "key": d.key}
                for d in self.history[-max_recent_deltas:]
            ],
        }
        return json.dumps(payload, indent=2, sort_keys=True)
