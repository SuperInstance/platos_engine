"""Asynchronous cloud escalation producing one validated delta."""

from __future__ import annotations

from platos_engine.inference import InferenceError, OpenAICompatibleClient
from platos_engine.prompts import PromptFactory
from platos_engine.state import Blackboard, DeltaProposal, DeltaSource
from platos_engine.workers.common import ModelDelta


class CloudWorker:
    """Phone-a-friend worker. The engine exposes its filler before awaiting this worker."""

    def __init__(
        self,
        client: OpenAICompatibleClient,
        *,
        filler_phrase: str = "Checking that against the larger model—one second.",
        prompts: PromptFactory | None = None,
        require_api_key: bool = True,
    ) -> None:
        self.client = client
        self.filler_phrase = filler_phrase
        self.prompts = prompts or PromptFactory()
        self.require_api_key = require_api_key

    async def propose(self, turn: str, board: Blackboard) -> DeltaProposal:
        if self.require_api_key and not self.client.api_key:
            raise InferenceError("cloud escalation requires CLOUD_API_KEY")
        contract = (
            "Return exactly one compact structured delta for the authoritative blackboard. "
            "Do not return a transcript, a user-facing answer, or more than one delta."
        )
        messages = self.prompts.messages(
            self.prompts.shared_context(board, turn, contract),
            "Propose the most useful evidence-backed delta.",
        )
        result = await self.client.complete_model(messages, ModelDelta, temperature=0.1)
        return result.to_proposal(
            source=DeltaSource.CLOUD,
            agent_id="cloud-1",
            expected_seq=board.seq,
        )
