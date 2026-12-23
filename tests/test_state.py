import json

import pytest
from pydantic import ValidationError

from platos_engine.state import Blackboard, Delta, DeltaProposal, DeltaSource


def test_mission_prefix_is_deterministic_and_frozen(board: Blackboard) -> None:
    expected = (
        "=== PINNED MISSION FRAME (IMMUTABLE) ===\n"
        "GOAL: Build a reliable shared-state router.\n"
        "CONSTRAINTS:\n"
        "- Workers cannot write state directly\n"
        "SUCCESS CRITERIA:\n"
        "- Every committed change is a structured delta\n"
        "=== END PINNED MISSION FRAME ==="
    )
    assert board.mission.render_prefix() == expected
    with pytest.raises(ValidationError):
        board.mission.goal = "changed"


def test_delta_rejects_unknown_fields_and_non_finite_json() -> None:
    with pytest.raises(ValidationError):
        DeltaProposal.model_validate(
            {
                "source": "cloud",
                "agent_id": "cloud-1",
                "op": "set_fact",
                "key": "fact",
                "value": 1,
                "unexpected": True,
            }
        )
    proposal = DeltaProposal(
        source=DeltaSource.CLOUD,
        agent_id="cloud-1",
        op="set_fact",
        key="fact",
        value=float("inf"),
    )
    with pytest.raises(ValueError):
        proposal.byte_size()


def test_delta_size_counts_utf8_bytes() -> None:
    proposal = DeltaProposal(
        source=DeltaSource.HUMAN,
        agent_id="human-1",
        op="set_fact",
        key="greeting",
        value="π",
    )
    expected = (
        '{"agent_id":"human-1","confidence":1.0,"evidence_ref":null,'
        '"expected_seq":null,"key":"greeting","op":"set_fact",'
        '"source":"human","value":"π"}'
    )
    assert proposal.byte_size() == len(expected.encode())


def test_state_projection_is_bounded_and_reports_omissions(board: Blackboard) -> None:
    board.facts = {f"fact-{index:03d}": "x" * 200 for index in range(100)}
    board.history = [
        Delta(
            seq=index,
            source=DeltaSource.LOCAL,
            agent_id="local-1",
            op="set_fact",
            key=f"fact-{index:03d}",
            value=index,
        )
        for index in range(1, 101)
    ]
    board.seq = 100

    rendered = board.render_state_diff(
        max_recent_deltas=10,
        max_items_per_section=30,
        max_chars=1800,
    )
    payload = json.loads(rendered)
    assert len(rendered) <= 1800
    assert payload["seq"] == 100
    assert payload["omitted"]["facts"] > 0
    assert payload["omitted"]["recent_deltas"] > 0
    assert all(delta["seq"] >= 91 for delta in payload["recent_deltas"])


def test_state_projection_can_disable_optional_sections(board: Blackboard) -> None:
    board.facts = {"a": 1}
    payload = json.loads(
        board.render_state_diff(max_recent_deltas=0, max_items_per_section=0)
    )
    assert payload["facts"] == {}
    assert payload["recent_deltas"] == []
    assert payload["omitted"]["facts"] == 1
    with pytest.raises(ValueError):
        board.render_state_diff(max_chars=127)
