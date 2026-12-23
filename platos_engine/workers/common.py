"""Structured worker output kept separate from local commit metadata."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from platos_engine.state import DeltaProposal, DeltaSource


class ModelDelta(BaseModel):
    """Fields a model may propose; source and freshness are assigned locally."""

    model_config = ConfigDict(extra="forbid")

    op: Literal["set_fact", "add_constraint_note", "set_open_question"]
    key: str = Field(pattern=r"^[a-z][a-z0-9_.-]{0,63}$")
    value: Any
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    evidence_ref: str | None = Field(default=None, max_length=256)

    def to_proposal(
        self,
        *,
        source: DeltaSource,
        agent_id: str,
        expected_seq: int,
    ) -> DeltaProposal:
        return DeltaProposal(
            **self.model_dump(),
            source=source,
            agent_id=agent_id,
            expected_seq=expected_seq,
        )
