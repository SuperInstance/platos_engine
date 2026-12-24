"""Plato's Engine: shared-state asynchronous multi-agent orchestration."""

from platos_engine.engine import Engine, TurnHandle, TurnResult
from platos_engine.errors import EngineError, ErrorKind, TurnError
from platos_engine.gatekeeper import ConflictPolicy, Gatekeeper, GatekeeperError
from platos_engine.memory import MemoryHandler
from platos_engine.protocol import (
    PROTOCOL_VERSION,
    Envelope,
    ErrorCode,
    Retryability,
    SubscribeResponse,
    WireError,
)
from platos_engine.recall import RecallHandler
from platos_engine.router import (
    RouteAction,
    Router,
    RouterAssessment,
    RoutingDecision,
)
from platos_engine.sdk import PlatoSDK
from platos_engine.state import Blackboard, Delta, DeltaProposal, DeltaSource, MissionFrame
from platos_engine.verify import VerifyHandler

__all__ = [
    "PROTOCOL_VERSION",
    "Blackboard",
    "ConflictPolicy",
    "Delta",
    "DeltaProposal",
    "DeltaSource",
    "Engine",
    "EngineError",
    "Envelope",
    "ErrorCode",
    "ErrorKind",
    "Gatekeeper",
    "GatekeeperError",
    "MemoryHandler",
    "MissionFrame",
    "PlatoSDK",
    "RecallHandler",
    "Retryability",
    "RouteAction",
    "Router",
    "RouterAssessment",
    "RoutingDecision",
    "SubscribeResponse",
    "TurnError",
    "TurnHandle",
    "TurnResult",
    "VerifyHandler",
    "WireError",
]

__version__ = "0.2.0"
