# AGENTS.md

Rules for any agent or contributor modifying **Plato's Engine**:

1. **Never pass raw prose transcripts between agents.** All inter-agent communication flows through the authoritative blackboard (`The Forms`) via structured deltas.
2. **Preserve prefix-cache alignment.** Keep the frozen mission frame strictly at the top of every prompt so SGLang/vLLM RadixAttention hits stay warm during fan-out.
3. **Ephemeral vs. Committed.** Worker scratchpads and fan-out branches must never mutate top-level goal state directly—only the deterministic `Gatekeeper` reducer commits deltas.
4. **No blocking I/O in the first-mile loop.** Cloud escalations ("phone-a-friend") and simulations must run asynchronously without stalling real-time turn-taking.
