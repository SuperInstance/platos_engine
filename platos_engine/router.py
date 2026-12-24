"""Model-assisted assessment with deterministic, threshold-based routing."""

from __future__ import annotations

import re
from enum import StrEnum
from typing import TYPE_CHECKING, Protocol

from pydantic import BaseModel, ConfigDict, Field

from platos_engine.inference import OpenAICompatibleClient
from platos_engine.prompts import PromptFactory
from platos_engine.state import Blackboard

if TYPE_CHECKING:
    from platos_engine.routes import RouteRegistry


class RouteAction(StrEnum):
    LOCAL = "local"
    PHONE_A_FRIEND = "phone-a-friend"
    FAN_OUT = "fan-out"
    SIMULATE = "simulate"


class RouterAssessment(BaseModel):
    """Uncalibrated model estimates; deterministic code owns the final action."""

    model_config = ConfigDict(extra="forbid")

    confidence: float = Field(ge=0.0, le=1.0)
    ambiguity: float = Field(ge=0.0, le=1.0)
    quantitative: bool
    rationale: str = Field(min_length=1, max_length=240)
    simulation_script: str | None = Field(default=None, max_length=16000)


class RoutingDecision(BaseModel):
    """The route that was selected and why.

    The action is a plain string so that a deployment may register a route
    the core does not know about. The four built-in routes keep their
    names, and a built-in decision still compares equal to its RouteAction.
    The assessment is absent when a route was selected without asking a
    model, which is what lets a rule match on the turn text alone.

    The prefix is the text the matching rule matched on, and it is set only
    for a rule that matched on the turn text. A route uses it to strip its
    own command prefix, so the rule stays the single source of truth about
    which part of the turn is the command.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    action: str = Field(min_length=1, max_length=64)
    assessment: RouterAssessment | None = None
    base_seq: int = Field(ge=0)
    rule: str
    prefix: str | None = Field(default=None, max_length=64)


class Router(Protocol):
    async def route(self, turn: str, board: Blackboard) -> RoutingDecision: ...


def decide_route(
    assessment: RouterAssessment,
    *,
    base_seq: int,
    confidence_threshold: float,
    ambiguity_threshold: float,
    require_sim_for_quantitative: bool,
) -> RoutingDecision:
    """Apply documented precedence: simulation, fan-out, cloud, then local."""
    if not 0 <= confidence_threshold <= 1 or not 0 <= ambiguity_threshold <= 1:
        raise ValueError("router thresholds must be between zero and one")
    if assessment.quantitative and require_sim_for_quantitative:
        action, rule = RouteAction.SIMULATE, "quantitative_requires_simulation"
    elif assessment.ambiguity >= ambiguity_threshold:
        action, rule = RouteAction.FAN_OUT, "ambiguity_threshold"
    elif assessment.confidence < confidence_threshold:
        action, rule = RouteAction.PHONE_A_FRIEND, "confidence_threshold"
    else:
        action, rule = RouteAction.LOCAL, "local_thresholds_satisfied"
    return RoutingDecision(
        action=action,
        assessment=assessment,
        base_seq=base_seq,
        rule=rule,
    )


class StructuredRouter:
    """Use a structured local-model assessment without trusting its action choice."""

    def __init__(
        self,
        client: OpenAICompatibleClient,
        *,
        confidence_threshold: float = 0.72,
        ambiguity_threshold: float = 0.65,
        require_sim_for_quantitative: bool = True,
        prompts: PromptFactory | None = None,
        routes: RouteRegistry | None = None,
    ) -> None:
        self.client = client
        self.confidence_threshold = confidence_threshold
        self.ambiguity_threshold = ambiguity_threshold
        self.require_sim_for_quantitative = require_sim_for_quantitative
        self.prompts = prompts or PromptFactory()
        self.routes = routes

    async def route(self, turn: str, board: Blackboard) -> RoutingDecision:
        if self.routes is not None:
            precheck = self.routes.precheck(turn, base_seq=board.seq)
            if precheck is not None:
                return precheck
        contract = (
            "Assess the current turn. Return confidence and ambiguity as numbers from 0 to 1, "
            "whether a quantitative claim requires simulation, and a short rationale. If and only "
            "if simulation is needed, include a small Python program that prints one JSON object "
            "with string key, JSON value, and optional numeric confidence. Do not choose a route."
        )
        messages = self.prompts.messages(
            self.prompts.shared_context(board, turn, contract),
            "Assess this turn using the output schema.",
        )
        assessment = await self.client.complete_model(
            messages,
            RouterAssessment,
            max_tokens=1200,
            temperature=0.0,
        )
        if self.routes is not None:
            custom = self.routes.decide(
                assessment,
                base_seq=board.seq,
                confidence_threshold=self.confidence_threshold,
                ambiguity_threshold=self.ambiguity_threshold,
                turn=turn,
            )
            if custom is not None:
                return custom
        return decide_route(
            assessment,
            base_seq=board.seq,
            confidence_threshold=self.confidence_threshold,
            ambiguity_threshold=self.ambiguity_threshold,
            require_sim_for_quantitative=self.require_sim_for_quantitative,
        )


class RuleRouter:
    """Transparent development router, not a calibrated confidence model."""

    _QUANTITATIVE = re.compile(
        r"\b(calculate|compute|estimate|simulate|latency|memory|energy|timing|schedule|math)\b",
        re.IGNORECASE,
    )

    def __init__(
        self,
        *,
        confidence_threshold: float = 0.72,
        ambiguity_threshold: float = 0.65,
        require_sim_for_quantitative: bool = True,
        routes: RouteRegistry | None = None,
    ) -> None:
        self.confidence_threshold = confidence_threshold
        self.ambiguity_threshold = ambiguity_threshold
        self.require_sim_for_quantitative = require_sim_for_quantitative
        self.routes = routes

    async def route(self, turn: str, board: Blackboard) -> RoutingDecision:
        if self.routes is not None:
            precheck = self.routes.precheck(turn, base_seq=board.seq)
            if precheck is not None:
                return precheck
        lowered = turn.lower()
        quantitative = bool(self._QUANTITATIVE.search(turn)) and any(
            character.isdigit() for character in turn
        )
        ambiguous = any(word in lowered for word in ("compare", "tradeoff", "options", "versus"))
        uncertain = any(word in lowered for word in ("uncertain", "unsure", "perhaps", "unknown"))
        assessment = RouterAssessment(
            confidence=0.45 if uncertain else 0.9,
            ambiguity=0.85 if ambiguous else 0.1,
            quantitative=quantitative,
            rationale="Deterministic keyword assessment for development only.",
        )
        if self.routes is not None:
            custom = self.routes.decide(
                assessment,
                base_seq=board.seq,
                confidence_threshold=self.confidence_threshold,
                ambiguity_threshold=self.ambiguity_threshold,
                turn=turn,
            )
            if custom is not None:
                return custom
        return decide_route(
            assessment,
            base_seq=board.seq,
            confidence_threshold=self.confidence_threshold,
            ambiguity_threshold=self.ambiguity_threshold,
            require_sim_for_quantitative=self.require_sim_for_quantitative,
        )
