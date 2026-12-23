import pytest

from platos_engine.router import (
    RouteAction,
    RouterAssessment,
    RuleRouter,
    StructuredRouter,
    decide_route,
)
from platos_engine.state import Blackboard


def assessment(**changes: object) -> RouterAssessment:
    values = {
        "confidence": 0.9,
        "ambiguity": 0.1,
        "quantitative": False,
        "rationale": "test assessment",
    }
    values.update(changes)
    return RouterAssessment.model_validate(values)


def route(value: RouterAssessment, **changes: object) -> RouteAction:
    arguments = {
        "base_seq": 3,
        "confidence_threshold": 0.7,
        "ambiguity_threshold": 0.65,
        "require_sim_for_quantitative": True,
    }
    arguments.update(changes)
    return decide_route(value, **arguments).action


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (assessment(), RouteAction.LOCAL),
        (assessment(confidence=0.7), RouteAction.LOCAL),
        (assessment(confidence=0.699), RouteAction.PHONE_A_FRIEND),
        (assessment(ambiguity=0.65), RouteAction.FAN_OUT),
        (
            assessment(quantitative=True, ambiguity=1.0, confidence=0.0),
            RouteAction.SIMULATE,
        ),
        (
            assessment(ambiguity=0.8, confidence=0.1),
            RouteAction.FAN_OUT,
        ),
    ],
)
def test_deterministic_precedence_and_boundaries(
    value: RouterAssessment, expected: RouteAction
) -> None:
    assert route(value) == expected


def test_quantitative_can_be_explicitly_local() -> None:
    assert (
        route(assessment(quantitative=True), require_sim_for_quantitative=False)
        == RouteAction.LOCAL
    )


@pytest.mark.parametrize("threshold", [-0.1, 1.1])
def test_invalid_thresholds_are_rejected(threshold: float) -> None:
    with pytest.raises(ValueError, match="thresholds"):
        route(assessment(), confidence_threshold=threshold)


class FakeClient:
    def __init__(self, result: RouterAssessment) -> None:
        self.result = result
        self.calls = []

    async def complete_model(self, messages, model_type, **kwargs):
        self.calls.append((messages, model_type, kwargs))
        return self.result


async def test_structured_router_uses_assessment_not_model_selected_action(
    board: Blackboard,
) -> None:
    client = FakeClient(assessment(ambiguity=0.7))
    decision = await StructuredRouter(client).route("compare options", board)
    assert decision.action == RouteAction.FAN_OUT
    assert decision.base_seq == board.seq
    messages, model_type, kwargs = client.calls[0]
    assert model_type is RouterAssessment
    assert kwargs["temperature"] == 0.0
    assert messages[0]["content"].startswith(board.mission.render_prefix())
    assert "Do not choose a route" in messages[0]["content"]


@pytest.mark.parametrize(
    ("turn", "expected"),
    [
        ("A straightforward statement", RouteAction.LOCAL),
        ("I am unsure about this unknown value", RouteAction.PHONE_A_FRIEND),
        ("Compare two options", RouteAction.FAN_OUT),
        ("Calculate 2 + 2", RouteAction.SIMULATE),
    ],
)
async def test_rule_router_is_deterministic(
    board: Blackboard, turn: str, expected: RouteAction
) -> None:
    first = await RuleRouter().route(turn, board)
    second = await RuleRouter().route(turn, board)
    assert first.action == expected
    assert first == second
