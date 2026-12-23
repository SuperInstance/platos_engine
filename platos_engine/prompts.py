"""Prompt construction with one byte-identical shared context per turn."""

from __future__ import annotations

import hashlib

from platos_engine.state import Blackboard


class PromptFactory:
    """Build prompts whose first system message is identical across fan-out branches."""

    def __init__(self, *, max_state_chars: int = 12000) -> None:
        if max_state_chars < 128:
            raise ValueError("max_state_chars must be at least 128")
        self.max_state_chars = max_state_chars

    def shared_context(self, board: Blackboard, turn: str, output_contract: str) -> str:
        return "\n\n".join(
            (
                board.mission.render_prefix(),
                "=== AUTHORITATIVE STATE PROJECTION ===\n"
                + board.render_state_diff(max_chars=self.max_state_chars),
                "=== CURRENT USER TURN ===\n" + turn,
                "=== OUTPUT CONTRACT ===\n" + output_contract,
            )
        )

    @staticmethod
    def messages(shared_context: str, task: str) -> list[dict[str, str]]:
        """Place role-specific instructions after the reusable context."""
        return [
            {"role": "system", "content": shared_context},
            {"role": "user", "content": task},
        ]

    @staticmethod
    def context_sha256(shared_context: str) -> str:
        return hashlib.sha256(shared_context.encode("utf-8")).hexdigest()
