"""Parallel structured branches sharing an exact context prefix."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

from pydantic import BaseModel, ConfigDict, Field

from platos_engine.inference import OpenAICompatibleClient
from platos_engine.prompts import PromptFactory
from platos_engine.state import Blackboard, DeltaProposal, DeltaSource
from platos_engine.workers.common import ModelDelta


class FanoutRole(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(pattern=r"^[a-z][a-z0-9_.-]{0,63}$")
    prompt: str = Field(min_length=1, max_length=2000)


@dataclass(frozen=True)
class BranchFailure:
    role: str
    error: str


@dataclass(frozen=True)
class FanoutOutcome:
    proposals: tuple[DeltaProposal, ...]
    failures: tuple[BranchFailure, ...]
    shared_prefix_sha256: str


class FanoutWorker:
    """Run role branches concurrently; cache hits require separate server evidence."""

    def __init__(
        self,
        client: OpenAICompatibleClient,
        roles: list[FanoutRole],
        *,
        max_branches: int = 4,
        branch_max_tokens: int = 384,
        temperature: float = 0.7,
        prompts: PromptFactory | None = None,
    ) -> None:
        if not roles or max_branches < 1:
            raise ValueError("fanout requires roles and a positive branch limit")
        self.client = client
        self.roles = roles[:max_branches]
        self.branch_max_tokens = branch_max_tokens
        self.temperature = temperature
        self.prompts = prompts or PromptFactory()

    async def propose(self, turn: str, board: Blackboard) -> FanoutOutcome:
        contract = (
            "Each role independently returns one compact structured blackboard delta. "
            "Do not return a transcript or a user-facing answer."
        )
        shared = self.prompts.shared_context(board, turn, contract)

        async def run(role: FanoutRole) -> DeltaProposal:
            result = await self.client.complete_model(
                self.prompts.messages(shared, role.prompt),
                ModelDelta,
                max_tokens=self.branch_max_tokens,
                temperature=self.temperature,
            )
            return result.to_proposal(
                source=DeltaSource.FANOUT,
                agent_id=role.name,
                expected_seq=board.seq,
            )

        async def capture(role: FanoutRole) -> DeltaProposal | BranchFailure:
            try:
                return await run(role)
            except Exception as error:
                return BranchFailure(role.name, f"{type(error).__name__}: {str(error)[:240]}")

        results = await asyncio.gather(*(capture(role) for role in self.roles))
        return FanoutOutcome(
            proposals=tuple(item for item in results if isinstance(item, DeltaProposal)),
            failures=tuple(item for item in results if isinstance(item, BranchFailure)),
            shared_prefix_sha256=self.prompts.context_sha256(shared),
        )
