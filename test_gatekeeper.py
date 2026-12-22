import pytest

from platos_engine.gatekeeper import Gatekeeper, GatekeeperError
from platos_engine.state import Blackboard, DeltaProposal, DeltaSource, MissionFrame


def _board() -> Blackboard:
    return Blackboard(
        mission=MissionFrame(
            goal="Design a low-latency first-mile router for Thor.",
            constraints=("No blocking I/O in first-mile loop",),
        )
    )


def test_commit_structured_fact_and_sim_result():
    board = _board()
    gk = Gatekeeper()

    gk.commit(
        board,
        DeltaProposal(
            source=DeltaSource.SIMULATION,
            agent_id="sim-1",
            op="record_sim_result",
            key="ttft_p95_ms",
            value={"value": 142, "batch": 1},
        ),
    )

    assert board.seq == 1
    assert board.sim_results["ttft_p95_ms"]["value"] == 142


def test_rejects_goal_overwrite():
    board = _board()
    gk = Gatekeeper(enforce_goal_immutability=True)

    with pytest.raises(GatekeeperError, match="immutable"):
        gk.commit(
            board,
            DeltaProposal(
                source=DeltaSource.FANOUT,
                agent_id="skeptic",
                op="set_fact",
                key="goal",
                value="Do something else",
            ),
        )


def test_rejects_raw_prose_transcript():
    board = _board()
    gk = Gatekeeper(reject_prose_transcripts=True)

    with pytest.raises(GatekeeperError, match="prose transcript"):
        gk.commit(
            board,
            DeltaProposal(
                source=DeltaSource.CLOUD,
                agent_id="cloud-1",
                op="set_fact",
                key="summary",
                value="line\n" * 10,
            ),
        )


def test_prefix_render_is_deterministic():
    b1 = _board()
    b2 = _board()
    assert b1.mission.render_prefix() == b2.mission.render_prefix()
