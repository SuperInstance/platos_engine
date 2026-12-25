# Plato's Engine

> Agents should not need to reason over an increasingly lossy transcript of what other agents said. Plato's Engine gives them a compact, authoritative state and makes every write pass through one deterministic reducer.

Plato's Engine is a Python 3.11+ shared-state orchestrator with four routes:

- **Local** — answer directly with the local OpenAI-compatible model.
- **Phone-a-Friend** — asynchronously obtain one structured delta from a cloud model.
- **Fan-Out** — run up to four role branches concurrently and atomically commit the successful proposals.
- **Simulate** — execute generated Python in a preconfigured offline Docker container and commit a structured simulation result.

The Jetson AGX Thor is a **target platform**, not a validated deployment. This repository currently proves its orchestration logic with deterministic tests and mocked transports. It does not claim measured sub-second latency, KV-cache hits, Thor compatibility, streaming voice, or production-grade isolation for hostile code.

## The idea: Forms, Shadows, and one writer

- **The Forms** are the `Blackboard`: an immutable `MissionFrame`, structured facts, simulation results, open questions, notes, and bounded delta history.
- **The Shadows** are bounded, deterministic projections shown to models. Workers receive deep snapshots rather than a mutable live board.
- **The Gatekeeper** is the only writer. It validates structured `DeltaProposal` objects, rejects stale writes, serializes concurrent writers, and publishes state only after the whole commit succeeds.

Models propose assessments and deltas. Deterministic code owns routing, provenance, freshness checks, and state mutation.

## Architecture

```text
                              ┌──────────────────────────┐
                              │ Immutable MissionFrame   │
                              │ + authoritative state    │
                              └─────────────▲────────────┘
                                            │ deep snapshot
User turn ──▶ Engine ──▶ Router assessment ─┤
                         deterministic      │
                         thresholds         ▼
                  ┌───────────┬─────────────┬──────────────┐
                  │           │             │              │
                Local       Cloud         Fan-out        Simulate
                              │             │              │
                              └─────────────┴──────┬───────┘
                                                   ▼
                                        structured DeltaProposal
                                                   │
                                                   ▼
                                      serialized Gatekeeper commit
                                                   │
                                                   ▼
                                      updated authoritative board
                                                   │
                                                   ▼
                                      local user-facing response
```

Routing precedence is deliberate:

1. A quantitative request requiring simulation selects `simulate`.
2. Ambiguity **at or above** its threshold selects `fan-out`.
3. Confidence **below** its threshold selects `phone-a-friend`.
4. Otherwise, the turn stays `local`.

The model supplies confidence, ambiguity, and whether simulation is needed; it does not choose the final route.

## What is implemented

- OpenAI-compatible async chat-completions client with JSON Schema response requests and local Pydantic validation.
- Explicit errors for HTTP, transport, malformed, schema-invalid, empty, and truncated responses. There is no silent fallback to unconstrained output.
- Exact shared fan-out context: all branches receive the same first system message; only the later role instruction differs.
- Concurrent fan-out with per-branch failure capture and atomic commit of successful proposals.
- Cloud filler exposed when the turn handle is created, **after routing and before the cloud worker finishes**.
- Offline Docker execution with bounded script input, stdout, stderr, and wall-clock client wait. No host-Python fallback.
- Optimistic concurrency through `expected_seq`; a worker based on stale state cannot commit over a newer turn.
- Serialized writers, atomic batch updates, deep-copy candidates, and same-directory atomic snapshot replacement.
- Bounded JSON state projections with explicit omission counts.
- One-shot CLI and an interactive text REPL that permits background turn completion.
- A deterministic, fully offline mocked demonstration.

## What is not yet proven

- No SGLang/vLLM server was contacted by the test suite. Equal prompt text makes prefix reuse possible; it does **not** establish a cache hit or “zero re-prefill.” Provider chat templates and server behavior determine the actual token prefix.
- No latency, TTFT, memory-residency, throughput, energy, or cache-hit benchmark has been recorded on Thor.
- No real cloud request is made by tests or the offline demo. Enabling a provider can disclose prompt context and incur cost.
- Docker hardening is defense in depth, not a complete security boundary for adversarial code. A client timeout does not prove that every descendant inside the container exited.
- A board is restored on startup when persistence is configured, but the persistence is local: it is not replicated, it does not make two writers over one directory safe, and a power loss that loses the fsynced log loses the commits after it.
- The text loop is implemented; streaming STT/TTS and voice interruption handling are not.
- `RuleRouter` is a transparent development heuristic, not a calibrated confidence estimator. Quantitative routes still require a script; use the structured router for model-generated simulations.

See [docs/VALIDATION.md](docs/VALIDATION.md) for the exact evidence boundary and [docs/JETSON_THOR.md](docs/JETSON_THOR.md) for target bring-up.

## Quick start: no services required

The published package:

```bash
python3 -m pip install platos-engine
platos --help
```

Or from source, for the development tools:

```bash
git clone https://github.com/SuperInstance/platos_engine.git
cd platos_engine
python3 -m pip install -e ".[dev]"
make demo
make check
```

`make demo` runs the real router, cloud worker, Gatekeeper, responder, and state projection over an in-process mocked HTTP transport. It makes no model, cloud, Docker, or hardware requests.

`make check` runs lint, formatting checks, the type check, tests, CLI smoke checks, and package builds. Model servers and Docker are not required.

## Run against a local model

1. Review `configs/thor_128gb.yaml` and `docker-compose.yml`.
2. Copy the environment template and set values locally:

   ```bash
   cp .env.example .env
   ```

3. Pin `SGLANG_IMAGE` and `SIM_IMAGE` to reviewed images compatible with your platform. The mutable defaults are development examples, not reproducible deployment inputs.
4. Start the services on a suitable Linux/NVIDIA host:

   ```bash
   docker compose config
   make up
   ```

5. In another shell, validate configuration and start text mode:

   ```bash
   python3 -m platos_engine --config configs/thor_128gb.yaml --check
   make loop
   ```

Process one turn without entering the REPL:

```bash
python3 -m platos_engine \
  --config configs/thor_128gb.yaml \
  --goal "Design a reliable first-mile router." \
  --once "Compare two implementation options."
```

Use `--rule-router` only for deterministic route debugging. It still needs a local model for final responses, and it does not synthesize simulation programs.

Cloud escalation is disabled by default. Enable it only after reviewing the provider, data disclosure, model schema support, and potential cost. Put the real key in `.env`, never in version control.

## Add a route

A deployment can add a route without editing the engine's routing branches.
A route is a handler and a rule.

A handler is installed **in code**. The configuration selects among the
handlers that are installed, and can disable one; it never installs one, and
it imports nothing.

```python
from platos_engine.cli import build_runtime
from platos_engine.routes import RouteOutcome


class MyRoute:
    name = "my-route"

    async def run(self, turn, snapshot, decision):
        return RouteOutcome(answer="handled")


runtime = build_runtime(config, goal="...", routes={"my-route": MyRoute()})
```

```yaml
router:
  rules:
    - action: "my-route"
      when: "prefix"
      prefix: "!go"
```

A rule that matches on the turn text alone is decided before any model call.
A rule whose route is not installed is skipped and the built-in precedence
decides the turn, so a configuration may name a route that a deployment has
not installed; naming one that is not installed is reported as a warning.

Four routes ship with the core, and each is selected by configuration:
`inspect` reports the bounded state projection, `recall` answers a question
about the board — "recall latency" — `verify` compares one key with an
expectation the turn supplied — "verify latency_budget = 250" — and
`memory` records a durable note — "remember thor.power_budget = 65W
sustained". The first three are **model-free**: they contact no model, so
they cost nothing to run.

A recall never writes, never invents, and never claims to be exhaustive: its
answer carries the sequence it was true at, the omission counts, and a
truncation flag. A verify never writes, never coerces a value, and never
claims the recorded value is correct: its answer carries a verdict
(`match`, `mismatch`, `absent`, `observed`, `ambiguous`, or `unknown`
with a reason), the value it observed, and the sections it did not search.

An expectation is JSON, so a text value is quoted:
`verify thor.power_budget = "65W sustained"`. A value that is not JSON is
refused rather than read as a string, because the route does not guess what
was meant — `"250"` and `250` are different values.

```yaml
routes:
  recall:
    enabled: true
  verify:
    enabled: true
  memory:
    enabled: true
    readback: true          # "remember <key>" reads the stored note
    json_values: true       # "remember <key> := <json>" stores JSON
```

The condition directions: `quantitative` matches a quantitative assessment,
`ambiguity` matches an ambiguity at or above the threshold, `confidence`
matches a confidence **below** the threshold, `always` matches every turn,
and `prefix` matches the turn text.

A route does not get a second write path: its proposals are committed by the
Gatekeeper, like any other proposal. The seam adds three guarantees of its
own — a route writes against the sequence it read, it writes only as itself,
and one route turn is bounded — and a route may report the outcome of its
own write after the commit, because it cannot know the outcome when it
answers.

## Use it from another agent

`platos_engine.sdk.PlatoSDK` is a transport-agnostic facade for callers that
are not in-process Python: another process, another language, another
framework. It exposes five operations and one entry point.

```python
from platos_engine import Gatekeeper, PlatoSDK
from platos_engine.engine import Engine

sdk = PlatoSDK(engine=engine, gatekeeper=engine.gatekeeper, board=engine.board)

started = await sdk.submit_turn("Compare two options.")
settled = await sdk.read_turn(started.turn_id)
state = sdk.read_state()
```

The facade does not add a second write path. A peer proposal still goes
through the Gatekeeper, with the same validation, freshness check, and atomic
commit. Provenance is assigned by the core: a caller cannot choose the source
or the agent id. Failures carry a kind, a message, whether retrying could
help, and the board sequence to re-read.

`docs/PROTOCOL.md` is the wire specification that a front-end in another
language implements against.

## Configuration

`${NAME:-default}` placeholders are expanded recursively after `.env` loading. Existing process environment values take precedence over `.env` entries.

| Section | Controls |
| --- | --- |
| `local_inference` | Endpoint, model, request limits, state projection characters, and strict schema preference |
| `blackboard` | Storage directory, persistence, snapshot interval, and retained history |
| `gatekeeper` | Reserved mission keys, transcript rejection, delta bytes, freshness requirement, and same-key conflict policy |
| `router` | Confidence/ambiguity thresholds and simulation precedence |
| `cloud_escalation` | Optional provider, timeout, strict schema preference, and post-route filler |
| `fanout` | Role prompts, branch limit, and branch generation settings |
| `simulation` | Container name, client timeout, script bytes, and output bytes |

Character limits are transport safeguards, not tokenizer-specific token limits. Structured-output schema support varies by provider and model; validate it against the exact serving stack you deploy.

## Failure semantics

- Worker or inference failure produces a `TurnResult` with errors; it does not authorize an invented answer or direct state write.
- A failed cloud or simulation proposal commits nothing.
- Successful fan-out branches may commit while failed branches are reported as warnings. If every branch fails, nothing commits.
- If final response generation fails after a successful commit, the committed deltas remain visible in the result and board.
- A stale proposal is rejected rather than merged automatically.
- Snapshot persistence failure leaves the live board unchanged.
- With persistence enabled, a commit is durable once its batch is in the write-ahead log; a process that dies before that point loses the commit, and one that dies after it keeps it.

## The ecosystem

This repository is the core. It stays dependency-light and testable with no external
services, and the front-ends that put a face on it live beside it rather than inside
it.

| Repository | What it is |
| --- | --- |
| [`SuperInstance/platos_engine`](https://github.com/SuperInstance/platos_engine) | The core: mission state, the Gatekeeper, routing, the workers, and the agent boundary |
| [`SuperInstance/platos-engine-mcp`](https://github.com/SuperInstance/platos-engine-mcp) | An MCP server. It publishes the core's tool specifications verbatim and routes every call through the SDK |
| [`SuperInstance/platos-engine-http`](https://github.com/SuperInstance/platos-engine-http) | An HTTP API and a static console. One envelope endpoint plus five REST routes, all through the core's `dispatch` |

The rule that decides where a variant goes:

- A variant that **shares the state model and the Gatekeeper contract** and can be
  **disabled without changing core semantics** stays in the core as a
  configuration-selected option.
- A variant that **adds a dependency, a security surface, or a release cadence** becomes
  a **sibling repository** that depends on the core and registers into it. The core
  never carries someone else's dependency graph.

A sibling adds no required dependency to the core, and the core's CI matrix does not
change when one appears.

## Repository map
```text
platos_engine/
├── platos_engine/
│   ├── engine.py          # Async orchestration and turn results
│   ├── router.py          # Structured assessment + deterministic decisions
│   ├── inference.py       # Validated OpenAI-compatible transport
│   ├── prompts.py         # Shared context construction and alignment hash
│   ├── state.py           # Mission, deltas, board, bounded projections
│   ├── gatekeeper.py      # Atomic serialized state commits
│   ├── workers/           # Local, cloud, fan-out, and sandbox workers
│   ├── config.py          # YAML and optional .env loading
│   ├── cli.py             # Text CLI and runtime construction
│   └── demo.py            # Fully offline mocked vertical slice
├── configs/thor_128gb.yaml
├── tests/                 # Unit, adversarial, concurrency, and integration tests
├── docs/                  # Architecture, security, validation, and bring-up
├── docker-compose.yml
└── .github/workflows/ci.yml
```

## Contributing

Read [AGENTS.md](AGENTS.md) before changing the architecture. Preserve the one-writer rule, keep generated code off the host, and separate measurements from aspirations. Run `make check` before submitting a change.

Detailed design and operational boundaries:

- [Architecture](docs/ARCHITECTURE.md)
- [Security](docs/SECURITY.md)
- [Validation](docs/VALIDATION.md)
- [Jetson Thor bring-up](docs/JETSON_THOR.md)

## License

MIT — see [LICENSE](LICENSE).
