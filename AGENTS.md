# AGENTS.md

Rules for any agent or contributor modifying **Plato's Engine**:

1. **Never pass raw prose transcripts between agents.** Inter-agent state flows through the authoritative blackboard (`The Forms`) via structured deltas. User-facing answers are not inter-agent state.
2. **Preserve prompt alignment without inventing cache evidence.** Keep the frozen mission frame at the top of every shared context and keep fan-out's first system message byte-identical. Never claim a token-0 layout, cache hit, or latency win without server-side evidence from the exact stack.
3. **Ephemeral vs. committed.** Workers receive snapshots and must never mutate top-level state directly. Only the deterministic `Gatekeeper` commits deltas. Preserve `expected_seq` freshness checks and atomic fan-out batches.
4. **No blocking worker I/O in the interactive loop.** Cloud, model, simulation, and snapshot operations use asynchronous APIs or worker threads. Cloud filler is post-route and pre-worker-completion; do not describe it as pre-router filler.
5. **Generated code never falls back to host Python.** Simulation requires the configured offline container. Do not enable networking for generated code or silently weaken container limits.
6. **Fail closed and preserve evidence.** Do not hide provider errors behind unconstrained generation. A failed worker cannot invent state or an answer. Do not overwrite contradictory test or benchmark results.
7. **Do not expose secrets or trigger unapproved cost.** Never commit `.env`, credentials, private prompts, or production traces. Cloud escalation stays disabled by default; obtain owner approval before real paid requests.
8. **Separate target from measurement.** Thor, SGLang, Docker, voice, and cloud capabilities require environment-specific validation. A mocked test is not hardware, cache, sandbox-escape, or latency evidence.
9. **Validate every change.** Run `make check`. Add adversarial and concurrency tests for runtime changes, and static configuration assertions for deployment changes. Keep CI independent of external models and Docker.
