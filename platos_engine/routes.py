"""Route handlers and the rule table that selects them.

The built-in precedence in decide_route is the default table. This module
adds a seam in front of it: a deployment may declare rules that are
consulted first, and a rule may name a handler that an application
registered. The built-in precedence is never modified, so a deployment that
declares no rules behaves exactly as before.

The seam is narrow on purpose. A handler returns proposals and an answer.
It does not touch the board: proposals are committed by the Gatekeeper
through the same path a worker proposal takes, so the single-writer
invariant holds for a new route exactly as it does for the built-in ones.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

from platos_engine.errors import TurnError
from platos_engine.router import RouterAssessment, RoutingDecision
from platos_engine.state import Blackboard, Delta, DeltaProposal

#: The condition a rule matches on.
RuleCondition = Literal["quantitative", "ambiguity", "confidence", "always", "prefix"]


class RouteOutcome(BaseModel):
    """What a route handler produced.

    The proposals are committed by the Gatekeeper. The answer is the
    user-facing text, if the route has one. A handler that wants to record a
    failure sets the errors and the turn reports them.
    """

    model_config = ConfigDict(extra="forbid")

    proposals: tuple[DeltaProposal, ...] = ()
    answer: str | None = None
    errors: tuple[TurnError, ...] = ()


class RouteHandler(Protocol):
    """A route an application registered.

    The handler receives a snapshot, not the live board, and returns
    proposals rather than mutating state.
    """

    name: str

    async def run(
        self,
        turn: str,
        snapshot: Blackboard,
        decision: RoutingDecision,
    ) -> RouteOutcome: ...


class OutcomeReporter(Protocol):
    """A route that can describe the outcome of its own proposals.

    A handler that writes cannot know, when it returns, whether its
    proposals were committed: the engine commits them after the handler
    returns. A handler that implements this optional method is called
    after the commit attempt, with what was committed and what failed, so
    its answer can describe what happened rather than what it intended.

    The method is optional. A handler that does not implement it keeps its
    own answer, and the turn's committed deltas and errors carry the
    outcome.
    """

    async def report_outcome(
        self,
        turn: str,
        snapshot: Blackboard,
        decision: RoutingDecision,
        committed: tuple[Delta, ...],
        errors: tuple[TurnError, ...],
    ) -> str | None: ...


class RouteRule(BaseModel):
    """One entry in the ordered rule table.

    The requires field names the handlers a rule needs. A rule whose handler
    is not registered is skipped, and the next rule is tried, so a
    configuration can name a route that an application has not installed.

    An empty requires field means the rule requires its own action, so a
    rule that names a route nobody installed is skipped rather than sending
    the turn to a handler that does not exist.

    The direction of each condition: "quantitative" matches a quantitative
    assessment, "ambiguity" matches an ambiguity at or above the threshold,
    "confidence" matches a confidence below the threshold, "always" matches
    every turn, and "prefix" matches the turn text. A confidence rule
    therefore selects the turns the router is *least* sure about.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    action: str = Field(min_length=1, max_length=64)
    when: RuleCondition = "always"
    threshold: float | None = None
    prefix: str | None = Field(default=None, max_length=64)
    requires: tuple[str, ...] = ()


#: How many proposals one route turn may carry. The Gatekeeper bounds the
#: size of a value; this bounds how much a single route turn can add to the
#: board, and therefore how long the log record for it can be.
MAX_ROUTE_PROPOSALS = 8


def strip_route_prefix(turn: str, decision: RoutingDecision, default: str = "") -> str:
    """Return the turn without the prefix that selected this route.

    The prefix comes from the rule that matched, so a handler and the rule
    that selects it cannot disagree about which part of the turn is the
    command. The default is used only when the decision carries no prefix,
    which happens when a rule that does not match on the turn text selected
    the route.
    """
    prefix = decision.prefix if decision.prefix is not None else default
    if prefix and turn.startswith(prefix):
        return turn[len(prefix) :]
    return turn


class RouteRegistry:
    """An ordered rule table and the handlers it names."""

    def __init__(
        self,
        rules: Sequence[RouteRule] = (),
        handlers: Mapping[str, RouteHandler] | None = None,
    ) -> None:
        self.rules = tuple(rules)
        self.handlers = dict(handlers or {})

    def register(self, handler: RouteHandler) -> None:
        """Register a handler so a rule can name it."""
        self.handlers[handler.name] = handler

    def handler(self, name: str) -> RouteHandler | None:
        """Return the handler registered under a name."""
        return self.handlers.get(name)

    @staticmethod
    def _required(rule: RouteRule) -> tuple[str, ...]:
        """Return the handlers a rule needs.

        An empty requires field means the rule requires its own action.
        """
        return rule.requires or (rule.action,)

    def precheck(self, turn: str, *, base_seq: int) -> RoutingDecision | None:
        """Return a decision for a rule that matches on the turn text alone.

        Only a prefix rule is decidable without a model assessment, so only
        those are considered here. A rule whose handler is not registered is
        skipped.
        """
        for rule in self.rules:
            if rule.when != "prefix":
                continue
            if not rule.prefix or not turn.startswith(rule.prefix):
                continue
            if not all(name in self.handlers for name in self._required(rule)):
                continue
            return RoutingDecision(
                action=rule.action,
                assessment=None,
                base_seq=base_seq,
                rule=f"custom:{rule.when}",
                prefix=rule.prefix,
            )
        return None

    def decide(
        self,
        assessment: RouterAssessment,
        *,
        base_seq: int,
        confidence_threshold: float,
        ambiguity_threshold: float,
        turn: str = "",
    ) -> RoutingDecision | None:
        """Return a decision for the first matching rule, or None.

        None means no rule matched, and the caller falls back to the
        built-in precedence.
        """
        for rule in self.rules:
            if not self._matches(rule, assessment, confidence_threshold, ambiguity_threshold, turn):
                continue
            if not all(name in self.handlers for name in self._required(rule)):
                continue
            return RoutingDecision(
                action=rule.action,
                assessment=assessment,
                base_seq=base_seq,
                rule=f"custom:{rule.when}",
                prefix=rule.prefix if rule.when == "prefix" else None,
            )
        return None

    @staticmethod
    def _matches(
        rule: RouteRule,
        assessment: RouterAssessment,
        confidence_threshold: float,
        ambiguity_threshold: float,
        turn: str,
    ) -> bool:
        if rule.when == "always":
            return True
        if rule.when == "quantitative":
            return assessment.quantitative
        if rule.when == "prefix":
            prefix = rule.prefix
            return prefix is not None and prefix != "" and turn.startswith(prefix)
        if rule.when == "ambiguity":
            threshold = rule.threshold if rule.threshold is not None else ambiguity_threshold
            return assessment.ambiguity >= threshold
        threshold = rule.threshold if rule.threshold is not None else confidence_threshold
        return assessment.confidence < threshold


class InspectHandler:
    """A route that reports the bounded state and costs nothing.

    It is registered by name and selected by a rule, and it demonstrates that
    a new route needs a protocol and a configuration block, with no edit to
    the engine's routing branches and no model call.
    """

    name = "inspect"

    async def run(
        self,
        turn: str,
        snapshot: Blackboard,
        decision: RoutingDecision,
    ) -> RouteOutcome:
        """Return the bounded projection of the board as the answer."""
        projection = snapshot.render_state_diff()
        return RouteOutcome(
            answer=(
                f"State at seq {snapshot.seq}. Omission counts are in the projection.\n{projection}"
            )
        )


def build_registry(
    rules: Sequence[Mapping[str, Any] | RouteRule] = (),
    handlers: Mapping[str, RouteHandler] | None = None,
) -> RouteRegistry:
    """Build a registry from plain mappings, as configuration supplies them.

    A rule that is already parsed is taken as it is, so a caller that needs
    to read the rules before it builds the registry does not parse them
    twice.
    """
    parsed = [
        rule if isinstance(rule, RouteRule) else RouteRule.model_validate(rule) for rule in rules
    ]
    return RouteRegistry(parsed, handlers)
