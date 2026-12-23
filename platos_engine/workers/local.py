"""Local first-mile response worker."""

from __future__ import annotations

from platos_engine.inference import OpenAICompatibleClient
from platos_engine.prompts import PromptFactory
from platos_engine.state import Blackboard


class LocalResponder:
    """Generate a user-facing answer from the latest authoritative snapshot."""

    def __init__(
        self, client: OpenAICompatibleClient, prompts: PromptFactory | None = None
    ) -> None:
        self.client = client
        self.prompts = prompts or PromptFactory()

    async def respond(self, turn: str, board: Blackboard) -> str:
        contract = (
            "Answer the user directly and concisely using the pinned mission and authoritative "
            "state. Distinguish observed facts from assumptions. Do not invent worker results."
        )
        messages = self.prompts.messages(
            self.prompts.shared_context(board, turn, contract),
            "Provide the user-facing response.",
        )
        return await self.client.complete(messages)
