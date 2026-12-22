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


Key FeaturesFlat, Predictable Latency: Because the local model only sees the pinned MissionFrame + compact render_state_diff() + current turn, context size stays flat and TTFT stays sub-second.Zero-Reprefill Fan-Out: Keeps the mission frame strictly at token 0 so SGLang RadixAttention (--enable-radix-cache) can fork parallel reasoning branches off the exact same prefilled KV cache.Async Escalation: Fires cloud API calls asynchronously while emitting an optional conversational filler phrase, seamlessly injecting the structured delta when it returns.Reality-Check Sandboxing: Routes verifiable math, timing, scheduling, and systems questions into an isolated sim-sandbox container (network_mode: none, read_only: true).Unified Memory Residency: Sized for Thor's 128GB unified memory so the first-mile model, router, and shared state stay resident without swapping.Hardware TargetComponentTargetPlatformNVIDIA Jetson AGX Thor (128GB Unified Memory)ArchitectureBlackwell (native NVFP4 / FP8 Tensor Cores)Serving StackSGLang (--enable-radix-cache), vLLM, or TensorRT-LLMSandboxDocker (python:3.11-slim, no network, read-only rootfs)Quick Start1. Clone & Configure EnvironmentBashgit clone [https://github.com/SuperInstance/platos_engine.git](https://github.com/SuperInstance/platos_engine.git)
cd platos_engine
cp .env.example .env
# Edit .env with your CLOUD_API_KEY and preferred LOCAL_MODEL
2. Install PackageBashpip install -e ".[dev]"
3. Start Local Inference & Simulation SandboxBashmake up
This launches:inference: SGLang server on 127.0.0.1:8000 with --enable-radix-cache and --mem-fraction-static 0.65.sim-sandbox: Offline, read-only Python container (2g RAM, 2.0 CPUs) for ground-truth simulations.4. Run the Engine & TestsBash# Run unit tests for Gatekeeper invariants
make test

# Lint codebase
make lint

# Start the orchestrator loop
make loop
You can also invoke the CLI directly with a custom pinned goal:Bashplatos --config configs/thor_128gb.yaml --goal "Design a low-latency first-mile router for Thor."
Configuration (configs/thor_128gb.yaml)All runtime behavior is controlled from configs/thor_128gb.yaml with ${ENV_VAR:-default} substitution from .env:SectionPurposelocal_inferenceSGLang endpoint, model, and prefix-cache pinning settingsblackboardSnapshot persistence (./state), delta history cap, write guardsgatekeeperGoal immutability, prose-transcript rejection, max_delta_bytesrouterConfidence and ambiguity thresholds for cloud vs. fan-out vs. simcloud_escalationAsync API endpoint, timeout, and filler phrasefanoutBranch count and role prompts (skeptic, builder, systems, verifier)simulationsim-sandbox container target, timeout, and stdout capArchitectural Rules (AGENTS.md)Never pass raw prose transcripts between agents. All inter-agent communication flows through the authoritative blackboard via structured deltas.Preserve prefix-cache alignment. Keep the frozen mission frame strictly at token 0 so RadixAttention hits stay warm during fan-out.Ephemeral vs. Committed. Worker scratchpads and fan-out branches must never mutate top-level goal state directly—only Gatekeeper commits deltas.No blocking I/O in the first-mile loop. Cloud escalations and simulations run asynchronously without stalling real-time turn-taking.Roadmap[x] Phase 1 — Core Blackboard & Gatekeeper: Immutable MissionFrame, DeltaProposal, deterministic drift-checking reducer, CLI config loader, and unit tests.[ ] Phase 2 — First-Mile Router: Parallel structured-output router (local / phone-a-friend / fan-out / simulate).[ ] Phase 3 — Live Async Workers: Implement workers/cloud.py, workers/fanout.py (KV prefix sharing), and workers/sandbox.py.[ ] Phase 4 — Interactive REPL & Voice Loop: Integrate streaming STT/TTS with async filler injection for cloud escalations.LicenseMIT
