from __future__ import annotations

import pytest

from platos_engine.state import Blackboard, DeltaProposal, DeltaSource, MissionFrame


@pytest.fixture
def board() -> Blackboard:
    return Blackboard(
        mission=MissionFrame(
            goal="Build a reliable shared-state router.",
            constraints=("Workers cannot write state directly",),
            success_criteria=("Every committed change is a structured delta",),
        )
    )


@pytest.fixture
def make_proposal():
    def factory(
        key: str = "observation",
        value: object = "ready",
        *,
        expected_seq: int | None = None,
        op: str = "set_fact",
    ) -> DeltaProposal:
        return DeltaProposal(
            source=DeltaSource.CLOUD,
            agent_id="cloud-1",
            op=op,
            key=key,
            value=value,
            expected_seq=expected_seq,
        )

    return factory
