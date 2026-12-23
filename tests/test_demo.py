from platos_engine.demo import run_demo


async def test_offline_demo_executes_real_vertical_slice_with_mock_transport() -> None:
    result, board = await run_demo()
    assert result.answer == "The structured demo delta is now authoritative state."
    assert result.errors == ()
    assert board.seq == 1
    assert board.facts["demo_evidence"] == {
        "transport": "mocked",
        "external_requests": 0,
    }
