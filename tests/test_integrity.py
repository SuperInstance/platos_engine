"""Regression tests for the integrity defects fixed on the T1 branch.

Each test names the defect it pins down. Before the fix these failed; after it
they lock the corrected behaviour so it cannot silently regress.

The four defects were confirmed by execution, not by reading:

1. `render_state_diff` selected section entries by dict insertion order while
   the Gatekeeper updated keys in place, so a just-written key could be dropped
   from the bounded projection that every model prompt is built from.
2. `Blackboard.mission` was assignable, contradicting the project's own claim
   that the mission frame is immutable and that the Gatekeeper is the only
   writer.
3. `set_open_question` and `add_constraint_note` stored `str(value)`, turning
   structured values into Python reprs such as `"{'a': 1}"`.
4. A proposal with `expected_seq=None` skipped the stale-write check, so
   freshness was enforced only by worker convention.
"""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor

import pytest
from pydantic import ValidationError

from platos_engine.gatekeeper import Gatekeeper, GatekeeperError
from platos_engine.state import Blackboard, Delta, DeltaProposal, DeltaSource
from platos_engine.workers.common import ModelDelta


def _proposal(
    key: str = "observation",
    value: object = "ready",
    *,
    expected_seq: int | None = 0,
    op: str = "set_fact",
    source: DeltaSource = DeltaSource.CLOUD,
) -> DeltaProposal:
    return DeltaProposal(
        source=source,
        agent_id="tester",
        op=op,
        key=key,
        value=value,
        expected_seq=expected_seq,
    )


# --- Defect 1: bounded projection dropped the most recently written key -----


def test_projection_retains_the_most_recently_written_key(board: Blackboard) -> None:
    gatekeeper = Gatekeeper()
    for key in ("aaa", "bbb", "ccc"):
        gatekeeper.commit(board, _proposal(key, key, expected_seq=board.seq))
    gatekeeper.commit(board, _proposal("aaa", "rewritten", expected_seq=board.seq))

    payload = json.loads(board.render_state_diff(max_recent_deltas=0, max_items_per_section=2))
    assert "aaa" in payload["facts"], "the key written last must survive the projection"
    assert "bbb" not in payload["facts"], "a stale key must be the one omitted"
    assert payload["omitted"]["facts"] == 1


def test_projection_omission_counts_match_retained_counts(board: Blackboard) -> None:
    gatekeeper = Gatekeeper()
    for index in range(10):
        gatekeeper.commit(board, _proposal(f"fact-{index}", index, expected_seq=board.seq))
    payload = json.loads(board.render_state_diff(max_recent_deltas=3, max_items_per_section=4))
    assert len(payload["facts"]) == 4
    assert payload["omitted"]["facts"] == 6
    assert len(payload["recent_deltas"]) == 3
    assert payload["omitted"]["recent_deltas"] == 7


def test_projection_limits_are_independent(board: Blackboard) -> None:
    board.facts = {f"fact-{index:03d}": index for index in range(100)}
    board.history = [
        Delta(
            seq=index,
            source=DeltaSource.LOCAL,
            agent_id="tester",
            op="set_fact",
            key=f"fact-{index:03d}",
            value=index,
        )
        for index in range(1, 51)
    ]
    board.seq = 50
    payload = json.loads(board.render_state_diff(max_recent_deltas=5, max_items_per_section=10))
    assert payload["omitted"]["facts"] == 90
    assert payload["omitted"]["recent_deltas"] == 45


# --- Defect 2: the mission frame was assignable ------------------------------


def test_mission_frame_cannot_be_reassigned(board: Blackboard) -> None:
    from platos_engine.state import MissionFrame

    with pytest.raises(ValidationError):
        board.mission = MissionFrame(goal="Hijacked")
    assert board.mission.goal == "Build a reliable shared-state router."


def test_mission_frame_survives_a_snapshot(board: Blackboard) -> None:
    snapshot = Gatekeeper().snapshot(board)
    assert snapshot.mission.goal == board.mission.goal
    with pytest.raises(ValidationError):
        snapshot.mission = board.mission.model_copy(update={"goal": "Hijacked"})


# --- Defect 3: values were coerced with str() --------------------------------


def test_open_question_value_is_stored_verbatim(board: Blackboard) -> None:
    Gatekeeper().commit(
        board,
        _proposal("q", {"detail": "keep me"}, op="set_open_question"),
    )
    assert board.open_questions["q"] == {"detail": "keep me"}
    assert isinstance(board.open_questions["q"], dict)


def test_constraint_note_value_is_stored_verbatim(board: Blackboard) -> None:
    Gatekeeper().commit(
        board,
        _proposal("n", ["a", "b"], op="add_constraint_note"),
    )
    assert board.notes["n"] == ["a", "b"]


def test_stored_value_round_trips_through_the_projection(board: Blackboard) -> None:
    Gatekeeper().commit(
        board,
        _proposal("q", {"detail": "keep me"}, op="set_open_question"),
    )
    payload = json.loads(board.render_state_diff(max_recent_deltas=0))
    assert payload["open_questions"] == {"q": {"detail": "keep me"}}


# --- Defect 4: freshness was fail-open ---------------------------------------


def test_missing_expected_seq_is_rejected_by_default(board: Blackboard) -> None:
    with pytest.raises(GatekeeperError, match="expected_seq is required"):
        Gatekeeper().commit(board, _proposal("fact", 1, expected_seq=None))
    assert board.seq == 0
    assert board.facts == {}


def test_unconditional_write_requires_an_explicit_opt_in(board: Blackboard) -> None:
    Gatekeeper(require_expected_seq=False).commit(board, _proposal("fact", 1, expected_seq=None))
    assert board.facts == {"fact": 1}
    assert board.seq == 1


def test_a_delivery_cannot_be_committed_twice(board: Blackboard) -> None:
    gatekeeper = Gatekeeper()
    proposal = _proposal("fact", 1, expected_seq=0)
    gatekeeper.commit(board, proposal)
    with pytest.raises(GatekeeperError, match="stale delta"):
        gatekeeper.commit(board, proposal)
    assert board.seq == 1


def test_only_one_concurrent_writer_with_the_same_snapshot_wins(board: Blackboard) -> None:
    gatekeeper = Gatekeeper()
    base = board.seq

    def write(index: int) -> str:
        try:
            gatekeeper.commit(board, _proposal(f"fact-{index}", index, expected_seq=base))
        except GatekeeperError as error:
            return str(error)
        return "committed"

    with ThreadPoolExecutor(max_workers=8) as executor:
        outcomes = list(executor.map(write, range(8)))
    assert outcomes.count("committed") == 1
    assert sum("stale delta" in outcome for outcome in outcomes) == 7
    assert board.seq == 1


# --- Explicit same-key conflict policy ---------------------------------------


def test_default_conflict_policy_keeps_the_last_proposal(board: Blackboard) -> None:
    Gatekeeper().commit_many(
        board,
        [
            _proposal("shared", "first", expected_seq=0),
            _proposal("shared", "second", expected_seq=0),
        ],
    )
    assert board.facts["shared"] == "second"
    assert board.seq == 2
    assert [delta.seq for delta in board.history] == [1, 2]


def test_first_write_wins_keeps_the_first_proposal(board: Blackboard) -> None:
    Gatekeeper(conflict_policy="first_write_wins").commit_many(
        board,
        [
            _proposal("shared", "first", expected_seq=0),
            _proposal("shared", "second", expected_seq=0),
        ],
    )
    assert board.facts["shared"] == "first"
    assert board.seq == 2


def test_reject_conflict_policy_refuses_the_whole_batch(board: Blackboard) -> None:
    with pytest.raises(GatekeeperError, match="conflicting proposals"):
        Gatekeeper(conflict_policy="reject").commit_many(
            board,
            [
                _proposal("shared", "first", expected_seq=0),
                _proposal("shared", "second", expected_seq=0),
            ],
        )
    assert board.seq == 0
    assert board.facts == {}
    assert board.history == []


def test_conflict_detection_is_scoped_to_one_section(board: Blackboard) -> None:
    Gatekeeper(conflict_policy="reject").commit_many(
        board,
        [
            _proposal("shared", "fact", expected_seq=0),
            _proposal("shared", "note", op="add_constraint_note", expected_seq=0),
        ],
    )
    assert board.facts["shared"] == "fact"
    assert board.notes["shared"] == "note"
    assert board.seq == 2


def test_unknown_conflict_policy_is_rejected() -> None:
    with pytest.raises(ValueError, match="unknown conflict policy"):
        Gatekeeper(conflict_policy="whatever")  # type: ignore[arg-type]


# --- Isolation and history invariants ---------------------------------------


def test_a_worker_cannot_mutate_the_live_board_through_its_snapshot(
    board: Blackboard,
) -> None:
    gatekeeper = Gatekeeper()
    gatekeeper.commit(board, _proposal("x", 1, expected_seq=0))
    snapshot = gatekeeper.snapshot(board)
    snapshot.facts["x"] = "corrupted"
    snapshot.facts["new"] = "injected"
    assert board.facts == {"x": 1}


def test_history_trimming_boundary(board: Blackboard) -> None:
    gatekeeper = Gatekeeper(max_history_deltas=1)
    gatekeeper.commit(board, _proposal("one", 1, expected_seq=0))
    assert len(board.history) == 1
    gatekeeper.commit(board, _proposal("two", 2, expected_seq=1))
    assert len(board.history) == 1
    assert board.history[0].seq == 2


def test_a_model_cannot_choose_its_own_provenance() -> None:
    with pytest.raises(ValidationError):
        ModelDelta.model_validate(
            {
                "op": "set_fact",
                "key": "fact",
                "value": 1,
                "source": "cloud",
                "agent_id": "impostor",
                "expected_seq": 0,
            }
        )


# --- History fidelity: a superseded proposal is recorded but not applied ----


def test_a_superseded_proposal_is_recorded_but_marked_unapplied(board: Blackboard) -> None:
    Gatekeeper(conflict_policy="first_write_wins").commit_many(
        board,
        [
            _proposal("shared", "first", expected_seq=0),
            _proposal("shared", "second", expected_seq=0),
        ],
    )
    assert board.facts["shared"] == "first"
    assert [delta.applied for delta in board.history] == [True, False]
    assert board.seq == 2


def test_replaying_applied_history_reproduces_the_board(board: Blackboard) -> None:
    gatekeeper = Gatekeeper(conflict_policy="first_write_wins")
    gatekeeper.commit_many(
        board,
        [
            _proposal("shared", "first", expected_seq=0),
            _proposal("shared", "second", expected_seq=0),
            _proposal("other", "kept", expected_seq=0),
        ],
    )

    replayed = Blackboard(
        mission=board.mission,
        facts={},
        sim_results={},
        open_questions={},
        notes={},
        history=[],
        seq=0,
    )
    for delta in board.history:
        if not delta.applied:
            continue
        if delta.op == "set_fact":
            replayed.facts[delta.key] = delta.value
        elif delta.op == "set_open_question":
            replayed.open_questions[delta.key] = delta.value
        elif delta.op == "add_constraint_note":
            replayed.notes[delta.key] = delta.value
        replayed.seq = delta.seq
    assert replayed.facts == board.facts
    assert replayed.open_questions == board.open_questions
    assert replayed.notes == board.notes
    assert replayed.seq == board.seq


def test_the_projection_reports_whether_a_delta_was_applied(board: Blackboard) -> None:
    Gatekeeper(conflict_policy="first_write_wins").commit_many(
        board,
        [
            _proposal("shared", "first", expected_seq=0),
            _proposal("shared", "second", expected_seq=0),
        ],
    )
    payload = json.loads(board.render_state_diff(max_recent_deltas=5))
    assert [delta["applied"] for delta in payload["recent_deltas"]] == [True, False]


def test_every_ordinary_delta_is_marked_applied(board: Blackboard) -> None:
    Gatekeeper().commit(board, _proposal("fact", 1, expected_seq=0))
    assert board.history[0].applied is True
