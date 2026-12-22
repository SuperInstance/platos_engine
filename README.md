# Plato's Engine

> *Most multi-agent systems are trapped in the cave, arguing over shadows of summarized transcripts. **Plato's Engine** keeps the Forms pinned in memory.*

A low-latency, shared-state multi-agent orchestrator built for **NVIDIA Jetson AGX Thor (128GB Unified Memory / Blackwell)**. Designed for real-time, two-way first-mile interactions where a resident local model stays hot for conversation and dynamically decides when to:

1. **Phone-a-Friend** — escalate asynchronously to a cloud frontier API without breaking conversational pacing.
2. **Fan Out (Frozen Context)** — fork parallel agent branches sharing a single pinned KV cache prefix to explore tradeoffs without polluting the live loop.
3. **Simulate** — spin up a sandboxed worker to test quantitative or physical claims against ground truth instead of hallucinating.

---

## Why "Plato's Engine"?

In most multi-agent frameworks, agents pass prose transcripts back and forth like a game of telephone. By the third hop, constraints erode and the mission drifts—agents are reasoning over **shadows**.

Plato's Engine separates **ephemeral scratchpads** from **authoritative state**:

- **The Forms (`state.py` — Shared State / Blackboard):** A compact, immutable `MissionFrame` holding the active goal, hard constraints, and success criteria—plus structured `facts`, `sim_results`, `open_questions`, and bounded `history`.
- **The Shadows (Agent Views):** Each agent reads a minimal, fixed-shape projection of the state (`render_prefix()` + `render_state_diff()`) and proposes structured `DeltaProposal` updates back.
- **The Gatekeeper (`gatekeeper.py` — Deterministic Reducer):** The *only* path allowed to mutate the blackboard. It rejects attempts to overwrite reserved goal keys, oversized payloads, and raw multi-line prose transcripts so semantic drift can't compound.

---

## Architecture

```text
                         ┌─────────────────────────────────────┐
                         │      Authoritative Shared State     │
                         │ (MissionFrame + Facts + Sim + Δ)    │
                         └──────────────────▲──────────────────┘
                                            │
                       ┌────────────────────┴────────────────────┐
                       │         Gatekeeper / Reducer            │
                       │ (Enforces immutability, size, schema)   │
                       └───────▲────────────▲────────────▲───────┘
                               │            │            │
         ┌─────────────────────┴┐   ┌───────┴───────┐   ┌┴─────────────────────┐
         │   1. Phone-a-Friend  │   │  2. Fan-Out   │   │    3. Simulate       │
         │   Async Cloud API    │   │ Frozen Prefix │   │ Sandboxed Code/Phys  │
         │  (Filler + Injection)│   │  (KV Sharing) │   │   (Ground Truth)     │
         └──────────────────────┘   └───────────────┘   └──────────────────────┘
                                            ▲
                                            │
                         ┌──────────────────┴──────────────────┐
                         │   First-Mile Local Orchestrator     │
                         │  (Resident FP4/FP8 on AGX Thor)     │
                         │      Real-Time Voice / Text I/O     │
                         └─────────────────────────────────────┘
