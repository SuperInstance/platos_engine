"""A model-free retrieval route over the board.

The route answers "what is recorded about X?" from the authoritative board and
its bounded history, without contacting a model. It exists because a route
that needs no inference is the cheapest thing an application can add, and
because it completes the route seam's purpose: a new capability becomes a
handler plus a rule, with no edit to the engine's routing branches.

Three rules keep it honest, and they are the reason the route belongs in the
core rather than in a sibling:

* **It never writes.** The handler returns no proposals. It reads the
  snapshot it is given, so the single-writer invariant cannot be affected by
  it.
* **It never invents.** A match is reported verbatim, with the value exactly
  as the board holds it. Nothing is summarized, inferred, or reworded.
* **It never claims to be exhaustive.** The history is trimmed to a configured
  bound, so every answer carries its omission counts, a truncation flag, and
  the sequence it was true at. A caller that needs the whole board reads the
  board.

The route is selected by a prefix rule, because a rule decided on the turn
text alone costs no inference. A rule that needs a model assessment has
already paid for one by the time it is consulted.
"""

from __future__ import annotations

import json
from typing import Any

from platos_engine.router import RoutingDecision
from platos_engine.routes import RouteOutcome, strip_route_prefix
from platos_engine.state import Blackboard

#: The sections a recall searches.
SECTIONS = ("facts", "sim_results", "open_questions", "notes")

#: The note attached to every answer, so a reader cannot mistake it for the
#: whole board.
NOTE = (
    "A projection of the authoritative board and its bounded history as of base_seq. "
    "It is not exhaustive: the history is trimmed, and the matches are bounded."
)


class RecallHandler:
    """A route that answers a question from the board, with no model call.

    The handler searches the sections for keys and values that mention the
    query, and the bounded history for deltas that touched a matching key.

    The prefix is the text the rule matches on, and it is stripped from the
    turn before the query is read. The rule's prefix wins: the handler's own
    prefix is only a fallback for a route selected by a rule that does not
    match on the turn text.
    """

    name = "recall"

    def __init__(self, *, prefix: str = "recall ", max_matches: int = 20) -> None:
        if max_matches < 1:
            raise ValueError("the match limit must be positive")
        self.prefix = prefix
        self.max_matches = max_matches

    async def run(
        self,
        turn: str,
        snapshot: Blackboard,
        decision: RoutingDecision,
    ) -> RouteOutcome:
        """Return the matching board entries as the answer."""
        query = self._query(turn, decision)
        matches, omitted_sections = self._section_matches(query, snapshot)
        history_matches, omitted_history = self._history_matches(query, snapshot)
        payload = {
            "query": query,
            "base_seq": snapshot.seq,
            "matches": matches,
            "history_matches": history_matches,
            "omitted": {**omitted_sections, "recent_deltas": omitted_history},
            "truncated": omitted_sections.get("matches", 0) > 0 or omitted_history > 0,
            "complete": False,
            "note": NOTE,
        }
        return RouteOutcome(answer=json.dumps(payload, indent=2, sort_keys=True, default=str))

    def _query(self, turn: str, decision: RoutingDecision) -> str:
        """Return the query, with the selecting prefix removed.

        The prefix is the one the selecting rule matched on, so a rule and a
        handler cannot disagree about it and silently mis-parse the turn.
        """
        return strip_route_prefix(turn, decision, self.prefix).strip()

    def _section_matches(
        self,
        query: str,
        snapshot: Blackboard,
    ) -> tuple[list[dict[str, Any]], dict[str, int]]:
        """Return the matching entries and the count of the ones left out."""
        if not query:
            return [], {"matches": 0}
        needle = query.lower()
        found: list[dict[str, Any]] = []
        total = 0
        for section in SECTIONS:
            for key, value in getattr(snapshot, section).items():
                if (
                    needle not in key.lower()
                    and needle not in json.dumps(value, default=str).lower()
                ):
                    continue
                total += 1
                if len(found) >= self.max_matches:
                    continue
                found.append(
                    {
                        "section": section,
                        "key": key,
                        "value": value,
                        "seq": self._last_seq_for(snapshot, key),
                    }
                )
        return found, {"matches": total - len(found)}

    def _history_matches(
        self,
        query: str,
        snapshot: Blackboard,
    ) -> tuple[list[dict[str, Any]], int]:
        """Return the matching deltas and the count of the ones left out."""
        if not query:
            return [], 0
        needle = query.lower()
        found: list[dict[str, Any]] = []
        total = 0
        for delta in snapshot.history:
            if needle not in delta.key.lower():
                continue
            total += 1
            if len(found) >= self.max_matches:
                continue
            found.append(
                {
                    "seq": delta.seq,
                    "op": delta.op,
                    "key": delta.key,
                    "value": delta.value,
                    "applied": delta.applied,
                    "source": getattr(delta.source, "value", delta.source),
                    "agent_id": delta.agent_id,
                    "committed_at": delta.committed_at.isoformat(),
                }
            )
        return found, total - len(found)

    @staticmethod
    def _last_seq_for(snapshot: Blackboard, key: str) -> int | None:
        """Return the sequence of the last recorded delta for a key.

        The history is trimmed, so a key written long ago may have no
        sequence left in it. That is reported as unknown rather than guessed.
        """
        for delta in reversed(snapshot.history):
            if delta.key == key:
                return delta.seq
        return None
