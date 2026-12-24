import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from pydantic import ValidationError

from platos_engine.gatekeeper import Gatekeeper, GatekeeperError
from platos_engine.state import Blackboard, DeltaProposal, DeltaSource


def test_commit_structured_fact_and_sim_result(board: Blackboard) -> None:
    gatekeeper = Gatekeeper()
    gatekeeper.commit(
        board,
        DeltaProposal(
            source=DeltaSource.SIMULATION,
            agent_id="sim-1",
            op="record_sim_result",
            key="ttft_p95_ms",
            value={"value": 142, "batch": 1},
            expected_seq=0,
        ),
    )
    assert board.seq == 1
    assert board.sim_results["ttft_p95_ms"]["value"] == 142
    assert board.history[0].seq == 1


def test_rejects_goal_overwrite(board: Blackboard) -> None:
    with pytest.raises(GatekeeperError, match="immutable"):
        Gatekeeper().commit(
            board,
            DeltaProposal(
                source=DeltaSource.FANOUT,
                agent_id="skeptic",
                op="set_fact",
                key="goal",
                value="Do something else",
                expected_seq=0,
            ),
        )


@pytest.mark.parametrize(
    "value",
    [
        "line\n" * 10,
        {"nested": ["safe", "x" * 513]},
    ],
)
def test_rejects_raw_prose_transcript(board: Blackboard, value: object) -> None:
    proposal = DeltaProposal(
        source=DeltaSource.CLOUD,
        agent_id="cloud-1",
        op="set_fact",
        key="summary",
        value=value,
        expected_seq=0,
    )
    with pytest.raises(GatekeeperError, match="prose transcript"):
        Gatekeeper().commit(board, proposal)
    assert board.seq == 0


@pytest.mark.parametrize(
    ("value", "message"),
    [
        (float("nan"), "non-finite"),
        ({1: "non-string key"}, "keys must be strings"),
        (list(range(300)), "too many nested values"),
        ({"x": {1: 2}}, "keys must be strings"),
    ],
)
def test_rejects_invalid_nested_values(board: Blackboard, value: object, message: str) -> None:
    proposal = DeltaProposal(
        source=DeltaSource.CLOUD,
        agent_id="cloud-1",
        op="set_fact",
        key="payload",
        value=value,
        expected_seq=0,
    )
    with pytest.raises(GatekeeperError, match=message):
        Gatekeeper().commit(board, proposal)
    assert board.seq == 0


def test_rejects_excessive_nesting_depth(board: Blackboard) -> None:
    value = "leaf"
    for _ in range(14):
        value = [value]
    proposal = DeltaProposal(
        source=DeltaSource.CLOUD,
        agent_id="cloud-1",
        op="set_fact",
        key="deep",
        value=value,
        expected_seq=0,
    )
    with pytest.raises(GatekeeperError, match="depth 12"):
        Gatekeeper().commit(board, proposal)


def test_rejects_oversized_delta(board: Blackboard) -> None:
    proposal = DeltaProposal(
        source=DeltaSource.CLOUD,
        agent_id="cloud-1",
        op="set_fact",
        key="large",
        value="x" * 100,
        expected_seq=0,
    )
    with pytest.raises(GatekeeperError, match="exceeds limit"):
        Gatekeeper(max_delta_bytes=64).commit(board, proposal)


def test_stale_write_is_rejected_without_mutation(board: Blackboard, make_proposal) -> None:
    gatekeeper = Gatekeeper()
    gatekeeper.commit(board, make_proposal("first"))
    before = board.model_copy(deep=True)
    with pytest.raises(GatekeeperError, match="stale delta"):
        gatekeeper.commit(board, make_proposal("second", expected_seq=0))
    assert board == before


def test_batch_is_atomic_when_one_proposal_is_invalid(board: Blackboard, make_proposal) -> None:
    invalid = make_proposal("transcript", "line\n" * 10)
    with pytest.raises(GatekeeperError):
        Gatekeeper().commit_many(board, [make_proposal("valid"), invalid])
    assert board.seq == 0
    assert board.facts == {}
    assert board.history == []


def test_batch_commits_in_order_with_one_base_sequence(board: Blackboard, make_proposal) -> None:
    committed = Gatekeeper().commit_many(
        board,
        [
            make_proposal("one", 1, expected_seq=0),
            make_proposal("two", 2, expected_seq=0),
        ],
    )
    assert [delta.seq for delta in committed] == [1, 2]
    assert board.facts == {"one": 1, "two": 2}
    assert board.seq == 2


def test_snapshot_is_deeply_isolated(board: Blackboard) -> None:
    board.facts["nested"] = {"items": [1]}
    snapshot = Gatekeeper().snapshot(board)
    snapshot.facts["nested"]["items"].append(2)
    with pytest.raises(ValidationError):
        snapshot.mission = board.mission.model_copy(update={"goal": "other"})
    assert board.facts == {"nested": {"items": [1]}}
    assert board.mission.goal == "Build a reliable shared-state router."


def test_history_is_bounded(board: Blackboard, make_proposal) -> None:
    gatekeeper = Gatekeeper(max_history_deltas=3)
    for index in range(6):
        gatekeeper.commit(board, make_proposal(f"fact-{index}", index, expected_seq=index))
    assert board.seq == 6
    assert [delta.seq for delta in board.history] == [4, 5, 6]


def test_snapshot_persistence_uses_current_committed_state(
    board: Blackboard, make_proposal, tmp_path: Path
) -> None:
    # A snapshot is the compaction point, so this gatekeeper writes one on
    # every commit.
    gatekeeper = Gatekeeper(storage_dir=tmp_path, snapshot_every_commits=1)
    gatekeeper.commit(board, make_proposal("persisted", {"ok": True}))
    path = tmp_path / "blackboard.latest.json"
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["seq"] == 1
    assert saved["facts"] == {"persisted": {"ok": True}}
    assert list(tmp_path.glob("*.tmp")) == []


def test_persistence_failure_leaves_live_board_unchanged(
    board: Blackboard,
    make_proposal,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gatekeeper = Gatekeeper(storage_dir=tmp_path)

    def fail(_: dict[str, object]) -> None:
        raise OSError("disk full")

    # The write-ahead log is the commit point, so that is where a storage
    # failure has to leave the live board untouched.
    monkeypatch.setattr(gatekeeper._wal, "append", fail)
    with pytest.raises(OSError, match="disk full"):
        gatekeeper.commit(board, make_proposal("not-committed"))
    assert board.seq == 0
    assert board.facts == {}
    assert board.history == []


def test_concurrent_writers_are_serialized(board: Blackboard) -> None:
    # Freshness is disabled here on purpose: this test isolates the writer lock,
    # so every writer commits without declaring the sequence it read.
    gatekeeper = Gatekeeper(max_history_deltas=50, require_expected_seq=False)

    def write(index: int) -> int:
        proposal = DeltaProposal(
            source=DeltaSource.LOCAL,
            agent_id=f"local-{index}",
            op="set_fact",
            key=f"fact-{index}",
            value=index,
        )
        return gatekeeper.commit(board, proposal).seq

    with ThreadPoolExecutor(max_workers=8) as executor:
        sequences = list(executor.map(write, range(30)))
    assert sorted(sequences) == list(range(1, 31))
    assert board.seq == 30
    assert len(board.facts) == 30
    assert [delta.seq for delta in board.history] == list(range(1, 31))


def test_empty_batch_and_invalid_limits_are_rejected(board: Blackboard) -> None:
    with pytest.raises(ValueError, match="at least one"):
        Gatekeeper().commit_many(board, [])
    with pytest.raises(ValueError, match="positive"):
        Gatekeeper(max_delta_bytes=0)
    with pytest.raises(ValueError, match="positive"):
        Gatekeeper(max_history_deltas=0)
