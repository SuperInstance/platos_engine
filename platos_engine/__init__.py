"""Plato's Engine: shared-state asynchronous multi-agent orchestration."""

from platos_engine.engine import Engine, TurnHandle, TurnResult
from platos_engine.errors import (
    CommitIndeterminate,
    CommitNotPersisted,
    CommitOutcome,
    CommitUnpublished,
    EngineError,
    ErrorKind,
    PersistenceFailure,
    PersistencePoisoned,
    TurnError,
)
from platos_engine.gatekeeper import (
    CommitReport,
    ConflictPolicy,
    Gatekeeper,
    GatekeeperError,
)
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
    "CommitIndeterminate",
    "CommitNotPersisted",
    "CommitOutcome",
    "CommitReport",
    "CommitUnpublished",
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
    "PersistenceFailure",
    "PersistencePoisoned",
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
