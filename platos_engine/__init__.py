"""Plato's Engine: shared-state asynchronous multi-agent orchestration."""

from platos_engine.engine import Engine, TurnHandle, TurnResult
from platos_engine.gatekeeper import Gatekeeper, GatekeeperError
from platos_engine.router import RouteAction, RouterAssessment, RoutingDecision
from platos_engine.state import Blackboard, Delta, DeltaProposal, DeltaSource, MissionFrame

__all__ = [
    "Blackboard",
    "Delta",
    "DeltaProposal",
    "DeltaSource",
    "Engine",
    "Gatekeeper",
    "GatekeeperError",
    "MissionFrame",
    "RouteAction",
    "RouterAssessment",
    "RoutingDecision",
    "TurnHandle",
    "TurnResult",
]

__version__ = "0.2.0"
