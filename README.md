# Plato's Engine

> *Most multi-agent systems are trapped in the cave, arguing over shadows of summarized transcripts. **Plato's Engine** keeps the Forms pinned in memory.*

A low-latency, shared-state multi-agent orchestrator built for **Jetson AGX Thor (Blackwell)**. Designed for real-time, two-way first-mile interactions where a resident local model stays hot for conversation and dynamically decides when to:

1. **Phone-a-Friend** — escalate asynchronously to a cloud frontier API without breaking conversational pacing.
2. **Fan Out (Frozen Context)** — fork parallel agent branches sharing a single pinned KV cache prefix to explore tradeoffs without polluting the live loop.
3. **Simulate** — spin up a sandboxed worker to test quantitative or physical claims against ground truth instead of hallucinating.

---

## Why "Plato's Engine"?

In multi-agent frameworks, agents pass prose transcripts back and forth like a game of telephone. By the third hop, constraints erode and the mission drifts—agents are reasoning over **shadows**.

Plato's Engine separates **ephemeral scratchpads** from **authoritative state**:
- **The Forms (Shared State / Blackboard):** A compact, immutable-by-default mission frame holding the active goal, hard constraints, verified facts, and simulation outputs.
- **The Shadows (Agent Views):** Each agent reads a minimal, fixed-shape projection of the state and proposes structured deltas back.
- **The Gatekeeper (Reducer):** A single deterministic reducer validates and commits deltas against the top-level goal so drift can't compound.

---

## Architecture
