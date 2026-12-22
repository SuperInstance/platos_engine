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

```

---

## Repository Structure

```text
platos_engine/
├── configs/
│   └── thor_128gb.yaml          # Runtime config (local model, router, fan-out, sandbox)
├── platos_engine/
│   ├── __init__.py              # Public exports (Blackboard, Gatekeeper, MissionFrame)
│   ├── __main__.py              # Enables `python -m platos_engine`
│   ├── cli.py                   # CLI entrypoint & ${ENV_VAR} config loader
│   ├── state.py                 # The Forms: immutable MissionFrame & Delta schemas
│   └── gatekeeper.py            # Deterministic drift-checking reducer & snapshotter
├── tests/
│   └── test_gatekeeper.py       # Unit tests for immutability & transcript rejection
├── docker-compose.yml           # SGLang server (RadixAttention) + offline sim-sandbox
├── Makefile                     # Common dev & runtime commands
├── pyproject.toml               # Dependencies, ruff config, and `platos` CLI script
├── .env.example                 # Environment variable template
├── AGENTS.md                    # Architectural rules for contributors & coding agents
└── README.md

```

---

## Key Features

* **Flat, Predictable Latency:** Because the local model only sees the pinned `MissionFrame` + compact `render_state_diff()` + current turn, context size stays flat and TTFT stays sub-second.
* **Zero-Reprefill Fan-Out:** Keeps the mission frame strictly at token 0 so **SGLang RadixAttention** (`--enable-radix-cache`) can fork parallel reasoning branches off the exact same prefilled KV cache.
* **Async Escalation:** Fires cloud API calls asynchronously while emitting an optional conversational filler phrase, seamlessly injecting the structured delta when it returns.
* **Reality-Check Sandboxing:** Routes verifiable math, timing, scheduling, and systems questions into an isolated `sim-sandbox` container (`network_mode: none`, `read_only: true`).
* **Unified Memory Residency:** Sized for Thor's 128GB unified memory so the first-mile model, router, and shared state stay resident without swapping.

---

## Hardware Target

| Component | Target |
| --- | --- |
| **Platform** | NVIDIA Jetson AGX Thor (128GB Unified Memory) |
| **Architecture** | Blackwell (native NVFP4 / FP8 Tensor Cores) |
| **Serving Stack** | SGLang (`--enable-radix-cache`), vLLM, or TensorRT-LLM |
| **Sandbox** | Docker (`python:3.11-slim`, no network, read-only rootfs) |

---

## Quick Start

### 1. Clone & Configure Environment

```bash
git clone [https://github.com/SuperInstance/platos_engine.git](https://github.com/SuperInstance/platos_engine.git)
cd platos_engine
cp .env.example .env
# Edit .env with your CLOUD_API_KEY and preferred LOCAL_MODEL

```

### 2. Install Package

```bash
pip install -e ".[dev]"

```

### 3. Start Local Inference & Simulation Sandbox

```bash
make up

```

This launches:

* **`inference`**: SGLang server on `127.0.0.1:8000` with `--enable-radix-cache` and `--mem-fraction-static 0.65`.
* **`sim-sandbox`**: Offline, read-only Python container (`2g` RAM, `2.0` CPUs) for ground-truth simulations.

### 4. Run the Engine & Tests

```bash
# Run unit tests for Gatekeeper invariants
make test

# Lint codebase
make lint

# Start the orchestrator loop
make loop

```

You can also invoke the CLI directly with a custom pinned goal:

```bash
platos --config configs/thor_128gb.yaml --goal "Design a low-latency first-mile router for Thor."

```

---

## Configuration (`configs/thor_128gb.yaml`)

All runtime behavior is controlled from `configs/thor_128gb.yaml` with `${ENV_VAR:-default}` substitution from `.env`:

| Section | Purpose |
| --- | --- |
| `local_inference` | SGLang endpoint, model, and prefix-cache pinning settings |
| `blackboard` | Snapshot persistence (`./state`), delta history cap, write guards |
| `gatekeeper` | Goal immutability, prose-transcript rejection, `max_delta_bytes` |
| `router` | Confidence and ambiguity thresholds for cloud vs. fan-out vs. sim |
| `cloud_escalation` | Async API endpoint, timeout, and filler phrase |
| `fanout` | Branch count and role prompts (`skeptic`, `builder`, `systems`, `verifier`) |
| `simulation` | `sim-sandbox` container target, timeout, and stdout cap |

---

## Architectural Rules (`AGENTS.md`)

1. **Never pass raw prose transcripts between agents.** All inter-agent communication flows through the authoritative blackboard via structured deltas.
2. **Preserve prefix-cache alignment.** Keep the frozen mission frame strictly at token 0 so RadixAttention hits stay warm during fan-out.
3. **Ephemeral vs. Committed.** Worker scratchpads and fan-out branches must never mutate top-level goal state directly—only `Gatekeeper` commits deltas.
4. **No blocking I/O in the first-mile loop.** Cloud escalations and simulations run asynchronously without stalling real-time turn-taking.

---

## Roadmap

* [x] **Phase 1 — Core Blackboard & Gatekeeper:** Immutable `MissionFrame`, `DeltaProposal`, deterministic drift-checking reducer, CLI config loader, and unit tests.
* [ ] **Phase 2 — First-Mile Router:** Parallel structured-output router (`local` / `phone-a-friend` / `fan-out` / `simulate`).
* [ ] **Phase 3 — Live Async Workers:** Implement `workers/cloud.py`, `workers/fanout.py` (KV prefix sharing), and `workers/sandbox.py`.
* [ ] **Phase 4 — Interactive REPL & Voice Loop:** Integrate streaming STT/TTS with async filler injection for cloud escalations.

---

## License

MIT

```

```
