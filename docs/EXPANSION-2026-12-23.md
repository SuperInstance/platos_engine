# Expansion design record — 2026-12-23

**Branch:** `feat/t1-integrity` · **Tree reviewed:** `c2d1dfb748e785602ab358c8cabfd8500eda3627`
**Status record updated:** 2026-12-24, after T1–T4, both siblings, and the two routes T3 still owed. See §10.

Durable record of a multi-model design effort and the entry point for agents arriving later.
Self-contained; no conversation history needed. All `file:line` citations refer to the
reviewed tree (before the T1 fixes landed). Read with
[ARCHITECTURE.md](ARCHITECTURE.md), [SECURITY.md](SECURITY.md),
[VALIDATION.md](VALIDATION.md), [../AGENTS.md](../AGENTS.md).

## 1. Method

Four subagents ran against the same tree, each from a different model family with a
deliberately divergent lens:

| Model | Lens |
| --- | --- |
| `minimax/MiniMax-M4` (reasoning effort: max) | Architecture, extension points, latent risks |
| `provider-0c280f/ByteDance/Seed-2.0-pro` | Product surface, application scenarios, adoption blockers |
| `provider-0c280f/deepseek-ai/DeepSeek-V4-Pro` | Formal semantics, invariants, verification gaps |
| `provider-0c280f/zai-org/GLM-4.7` | Wild card: unconventional paths, roadmap, unknown-unknowns |

A fifth requested model, `minimax/DeepSeek-Flash`, could not be launched because it
requires an explicit reasoning-effort setting that was not authorized; rather than guess an
effort, the wild-card lens was reassigned to a different model family, preserving the
four-lens split.

A second round then ran two further models against the same tree, each with a lens the
first round did not cover: `provider-0c280f/zai-org/GLM-5.3` for an adversarial attack on
the round-one conclusions and the resulting plan, and `provider-0c280f/tencent/Hy4` for the
agent-facing contract design. At the owner's direction, `GLM-4.7` was retired as obsolete
after its report was delivered and replaced by `GLM-5.3` and `Hy4` for all subsequent
rounds.

Two reliability facts govern the rest of the record. Every load-bearing claim was
re-verified by the parent agent against the real code, and claims not groundable in
`platos_engine/` were
discarded. One model's report contained factual errors — it described APIs, files, and
configuration keys that do not exist. Those errors were filtered out rather than
corrected, which is why every code claim below cites `file:line`.

## 2. Confirmed defects

Confirmed **by execution**, not by reading code. All three are fixed on this branch and
regression tests were added in the same branch; each entry states the defect in the past
tense and the guarantee that now holds.

### 2.1 Projection recency — highest impact

*Symptom.* `render_state_diff` picked the last-N entries per section by dict insertion
order (`state.py:121`–`state.py:123`) while `Gatekeeper._apply` updated keys in place
(`gatekeeper.py:102`–`gatekeeper.py:115`); Python keeps a key's first-insertion position
on reassignment, so a just-written key could be *dropped* while a stale key survived.
*Demonstrated:* after re-writing `aaa`, a 2-item projection kept `bbb`/`ccc` and dropped
`aaa`.

*Why it matters.* That projection builds every model prompt
(`prompts.py:18`–`prompts.py:28`), contradicting the docstring at `state.py:104` and
withholding fresh state from models.

*Fix.* The projection now retains the most recently **written** entries; omission counts
stay truthful.

### 2.2 Mission frame mutability

*Symptom.* `Blackboard.mission` was a mutable field on a non-frozen model with
`validate_assignment=True` (`state.py:86`, `state.py:88`), so
`board.mission = MissionFrame(goal="HIJACKED")` succeeded. *Root cause:* the reserved-key
rule (`gatekeeper.py:16`, `gatekeeper.py:66`) guarded mission keys *inside deltas*, not the
field on the board; `MissionFrame` was frozen (`state.py:21`–`state.py:24`), the container
was not. This contradicted the immutability and single-writer claims in
`docs/ARCHITECTURE.md` and `README.md`.

*Fix.* The frame can no longer be replaced by ordinary board assignment.

### 2.3 Silent value coercion

*Symptom.* `_apply` stored `str(proposal.value)` for `set_open_question` and
`add_constraint_note` (`gatekeeper.py:109`, `gatekeeper.py:111`), turning a structured
value into a Python repr such as `"{'a': 1}"` with **no error raised**. The sections were
typed `dict[str, str]` (`state.py:92`–`state.py:93`), so it type-checked and looked
intentional.

*Fix.* Values now survive the commit path unstringified; unrepresentable values fail
loudly.

### 2.4 Structured output was incompatible with the advertised default provider

*Found in round 2, by the adversarial reviewer.*

*Symptom.* The client sends `response_format: {"type": "json_schema", "json_schema": {"strict": true, ...}}`
with a raw pydantic schema. That schema is not a valid strict-mode schema: the
router assessment omits `simulation_script` from `required` even though it
is a property, the worker delta's `value` is untyped because it is declared
`Any`, and the schemas carry validation keywords (`minimum`, `maxLength`,
`pattern`) that the strict subset does not accept. The default configuration
points at `api.openai.com/v1` with `gpt-4o`.

*Why it matters.* Every offline test uses `httpx.MockTransport`, which accepts
any request body, so the incompatibility is invisible to the suite while the
real cloud route fails at the provider.

*Fix.* The schema is now prepared for the strict subset: all properties are
required, nullable unions are normalized, unsupported validation keywords are
stripped and enforced locally instead, and a schema that cannot be expressed
in the subset is sent with `strict=False` rather than as an invalid strict
request. The router assessment is strict-compatible; the worker delta is not,
because a free-form JSON value cannot be expressed in the strict subset at all.

*Evidence boundary.* The rules are structural and covered by tests. They have
**not** been validated against a live provider endpoint.

### 2.5 Fail-open freshness hole

`commit_many` skipped the stale-write check whenever `expected_seq` was `None`
(`gatekeeper.py:137`), so freshness was enforced by worker convention rather than the write
path, and a proposal could omit the field. Freshness is now enforced by the write path
itself.

## 3. Where the models disagreed

| Question | A | B | C | Resolution |
| --- | --- | --- | --- | --- |
| Plugin loading / discovery | Entry-point discovery | Explicit registry | Import scanned files | **B** — no import-time side effects; A returns in T2 as opt-in, C rejected. |
| Auto merge/rebase of stale proposals | Rebase onto current board | Reject stale writes (today) | Field-wise merge, last writer wins | **B** — fail-closed and documented (`docs/ARCHITECTURE.md:99`); C only inside one atomic batch, where order defines the winner. |
| Snapshot restore without a WAL | Restore latest snapshot | Append-only WAL + compaction | Snapshot-only | **B** — a lone snapshot cannot reconstruct rejected proposals: it restores state, not authority. |
| HTTP framework in core | Add FastAPI/Starlette | Stdlib `http.server` | Sibling repo only | **C** — core keeps `pydantic`/`httpx`/`pyyaml`; HTTP gets its own release cadence and security surface. |
| Cost-aware routing with a price catalog | In-repo USD catalog | Configured thresholds only | Per-call provider estimate | **B** — a catalog asserts prices that decay; cost becomes an optional observer in T6. |
| CRDT / lattice merge | CRDT for `facts` | Last-writer-wins per key, ordered batches (today) | Append-only log, derived view | **B** — CRDT merge over untyped values has no defined conflict rule; the log is the T4 *persistence* shape. |

## 4. Tranche plan

| Tranche | Goal | Deliverables | Exit criterion (measurable) | Status |
| --- | --- | --- | --- | --- |
| **T1** integrity | Fail closed on write | Recency-correct projection; non-assignable mission frame; structure-preserving values; freshness enforced regardless of `expected_seq`; regression tests | Tests assert: `aaa` survives a 2-item projection; mission reassignment raises; dict values survive as JSON; freshness-less proposals are rejected | Complete — merged to `main` as `8c9038c` (PR #1) |
| **T2** SDK core | Make the engine embeddable | Public `platos_engine.sdk` entry points (build, submit turn, subscribe); documented `Protocol` extension points; explicit plugin registry; `py.typed` | An out-of-tree package supplies a custom worker and completes a turn via only documented public imports, core dependencies unchanged | Complete with one gap — merged as `0888c74` (PR #3). `submit_turn`, `read_state`, `read_diff`, `propose_delta`, `read_turn`, and `dispatch` shipped; **`subscribe` shipped later, as PR #9**, and **`build` did not**. A turn is collected by `read_turn(turn_id)`, and no plugin registry was needed yet, because the route registry (T3) covers the only extension point the frontier has |
| **T3** route seam | Add routes without editing core | Config-driven route registry; per-route capability protocols; new routes (retrieval, verification, memory) under the existing precedence (`router.py:48`) | A new route needs one protocol plus one *code* registration, one configuration block to select it, and no edit to the engine's routing branches | Complete — merged as `f78656d` (PR #4); six defects found by a third model round fixed in PR #7; `recall` shipped in PR #8; the seam's own guarantees shipped in PR #13; `verify` in PR #14; `memory` in PR #15. `inspect`, `recall`, `verify`, and `memory` are written. **The exit criterion was corrected below**, and one honest amendment goes with it: the *seam's dispatch block* changed once, when the writing route needed a way to report the outcome of its own commit. The built-in precedence and the routing branches were not touched, and a new route still needs no edit to them |
| **T4** persistence & observability | Make runs reconstructible | Append-only WAL with snapshot compaction; restore on startup; JSONL event log of proposals, commits, rejections; rejection counters | A deterministic test kills a process and rebuilds an identical board from WAL plus snapshot; each rejection is a structured event | Complete — merged to `main` as `6277d81` (PR #11). A write-ahead log carries the committed values, a separate never-truncated event log carries metadata only, snapshots are periodic (`snapshot_every_commits`, default 10), and `restore_board` rebuilds the board at startup. The commit point is the log's `fsync`, before the publish. The exit criterion is met by a subprocess that `os._exit`s at three seams; **the design could not be implemented as written, and the four deviations are recorded in [PERSISTENCE-DESIGN.md](PERSISTENCE-DESIGN.md) §4** |
| **T5** sibling repositories | Broaden the surface, not the core | `platos-engine-mcp` and `platos-engine-http`, each depending on the core and registering into it | Both install and run against the released core, add no required dependency to it, and leave the core CI matrix unchanged | Both complete — `platos-engine-mcp` (public, CI green on 3.11 and 3.12, 33 tests with no skips, including cross-repo integration against the released core) and `platos-engine-http` (public, 44 tests, an envelope endpoint, five REST routes, a static console, and a polling event stream). Both were re-verified against the merged T4 core (`6277d81`) with no failures |
| **T6** long horizon | Extend the runtime envelope | Rust port of the state/Gatekeeper core; declarative policy engine; multi-session scheduler with budgets; cost accounting as observations | A Rust implementation reproduces the Python Gatekeeper's accept/reject decisions on a shared conformance corpus, agreeing on every case | Not started |

## 5. Repository split rule

Approved rule, governing every future addition:

- The **core package stays dependency-light and offline-CI-friendly**: importable and
  testable with no external services.
- A variant that **adds a runtime dependency, its own security surface, or a different
  release cadence** becomes a **sibling repository** that depends on the core and registers
  into it; the core never carries someone else's dependency graph.
- A variant that **shares the state model and the Gatekeeper contract** and can be
  **disabled with no change to core semantics** stays **in the core as a
  configuration-selected option**.

Intended siblings: **`platos-engine-mcp`** and **`platos-engine-http`**, both created
**public**, matching the account's convention. The account already contains an unrelated
project named `plato-portal`, so the `platos-engine-*` prefix avoids that collision.

## 6. Rejected ideas

- **CRDT/lattice merge for untyped values** — no defined conflict rule; convergence would
  be accidental rather than specified.
- **Calibrated-probability semantics for confidence** — the router's confidence is an
  uncalibrated model estimate (`router.py:23`–`router.py:30`).
- **Automatic retry of stale proposals** — a retry re-runs inference, costing money and
  possibly duplicating side effects.
- **Token counting for projections** — tokenizers are provider-specific;
  character limits (`state.py:105`) are a transport safeguard, not a token budget.
- **A web framework as a core dependency** — it drags a dependency tree and release
  cadence into a package whose value is deterministic and embeddable.
- **Filesystem-scanning plugin discovery** — importing found files executes arbitrary code
  at import time.
- **A full GraphQL schema before any HTTP user exists** — a schema written ahead of its
  first consumer is a guess that pre-empts T5 decisions.
- **A cost catalog asserting USD prices** — prices change and are provider-specific, so
  the catalog would assert quietly false facts.

## 7. Open questions that would change the design

1. **How long does a mission board live, and is bounded history enough?** History is
   trimmed to a configured bound (`gatekeeper.py:36`, default 25); long missions change
   trim policy and projection bounds.
2. **Will the engine be nested inside other agents?** Inside a host agent with its own
   state, keys, sections, and snapshot paths all need namespacing; today's global key
   space (`state.py:89`–`state.py:93`) would be wrong.
3. **Do delta sources need different authority levels?** `DeltaSource` covers `local`,
   `cloud`, `fanout`, `simulation`, `human` (`state.py:13`–`state.py:19`), all equal today;
   ranking or per-key authority changes validation.
4. **Should the mission frame ever evolve?** It is frozen (`state.py:21`–`state.py:24`);
   amendable goals need an explicit Gatekeeper operation, not field assignment.
5. **What local-route latency is acceptable?** It decides whether projection bounds and
   prompt prefix are the right lever, and what a memory route must beat.
6. **What sandbox concurrency is required?** `SandboxWorker` targets one preconfigured
   container; parallel simulations need isolation and limit decisions first.
7. **How much durability across process or node failure?** Snapshot replacement is atomic
   per file (`gatekeeper.py:168`) but snapshots are not restored on startup
   (`docs/ARCHITECTURE.md:101`); the tolerance decides WAL vs replicated log vs neither.

## 8. Round 2 — adversarial review and the agent contract

Two further models ran against the same tree after T1 landed, each with a lens
the first round did not cover.

**`provider-0c280f/zai-org/GLM-5.3` — adversarial review.** It attacked the
plan and the T1 implementation itself, and three of its findings were acted on:

1. *The `first_write_wins` policy made the history lie.* A superseded proposal
   was still appended to history with its own sequence number even though its
   value never reached the board, so replaying history did not reproduce the
   board. The committed delta now carries an `applied` flag, and a regression
   test replays the history to prove the board is reproduced.
2. *The mission-immutability docstring overclaimed.* Freezing the field blocks
   attribute assignment, but it is not a capability system: the section
   dictionaries remain mutable in place and pydantic's `model_copy(update=...)`
   bypasses field validation. The docstring now says what is actually true.
3. *The structured-output schema was incompatible with the default provider.*
   This became defect 2.4 above.

It also disputed two things the first round accepted: that a rules-as-data
route registry is worth a tranche (precedence-as-code *is* the invariant), and
that the whole of T6 is worth planning now. Its strongest remaining point is
that the interactive loop advertises overlapping turns while a racing commit
loses the turn outright — which is pre-existing fail-closed behaviour, now
documented explicitly rather than left implicit.

**`provider-0c280f/tencent/Hy4` — the agent-facing contract.** It designed
the minimal contract an out-of-process agent needs, and identified what the
current API cannot give one: there is no synchronous facade, `TurnHandle` is a
Python object that cannot cross a process boundary, the routing decision does
not carry the thresholds that fired, there is no session identity, there is no
subscribe operation, `TurnResult.errors` is a tuple of free-form strings, and
a peer agent has no legitimate write path at all because `DeltaSource` has no
`agent` member. Its proposed shape is a transport-agnostic envelope, a single
`dispatch` entry point in the core, and typed errors carrying a code, a
retryability flag, and the current sequence. That shape is the T2 work.

## 9. Evidence discipline

Standing rule carried forward from `AGENTS.md` and `docs/VALIDATION.md`. A green suite
proves deterministic Python behavior and packaging **under the tested inputs only**. It is
**not** evidence of a live SGLang/vLLM/cloud request, a RadixAttention cache hit,
sub-second latency, a Jetson Thor memory footprint, Docker execution, sandbox-escape
resistance, voice support, or production deployment.

The §2 defects were established by executing
deterministic code paths. Both sibling repositories exist and run against the
released core. No live model request, cloud call, cache hit, latency measurement,
Docker run, or hardware validation was performed for this document or for any
tranche recorded here. No future document or commit message may upgrade a mocked
path into a validated one.
## 10. What landed

A record of the tranches as executed, so a later reader can see the difference
between the plan above and the result.

| Tranche | Result | Where |
| --- | --- | --- |
| T1 | Integrity defects fixed, with regression tests | `8c9038c` (PR #1) |
| T1.5 | The `applied` flag, an accurate docstring, the provider schema contract | `2af2c4d` (PR #2) |
| T2 | Typed errors, the wire protocol, the SDK facade, a bounded idempotency cache | `0888c74` (PR #3) |
| T3 | The route registry, route handlers, and the `inspect` route | `f78656d` (PR #4), then PR #7 |
| T3 | The `recall` route: a model-free retrieval over the board | PR #8 |
| T2 | The `subscribe` operation, as a bounded polling cursor | PR #9 |
| T4 | A write-ahead log, a metadata-only event log, periodic snapshots, and a restore that refuses rather than guesses | `6277d81` (PR #11) |
| T4 | A write-ahead log, a metadata-only event log, periodic snapshots, and a restore that refuses rather than guesses | `6277d81` (PR #11) |
| T3 | The seam's own guarantees: the rule's prefix, freshness, provenance, a bounded batch, and an outcome a writing route can report | PR #13 |
| T3 | The `verify` route: one key, one expectation, no model | PR #14 |
| T3 | The `memory` route: the first route that writes, and the crash safety of a route-written note | PR #15 |
| T5 | Two sibling repositories: an MCP server and an HTTP API with a console | `SuperInstance/platos-engine-mcp`, `SuperInstance/platos-engine-http`, both public |

### The defect only a cross-repository run could find

The MCP server was built against the core's tool schema while T2 was still open,
and the two disagreed about `expected_seq`. The server treated it as provenance
that the core assigns, and refused to forward it. The core, meanwhile, fails
closed without it. Every proposal the server sent would have been rejected.

Neither repository was wrong on its own, and neither test suite could see it: the
core's suite has no server, and the server's suite ran against a stub. Running
the real server against the real SDK exposed it on the first turn. The server now
forwards the freshness declaration and refuses only the fields the core assigns;
the core's tool schema marks `expected_seq` as required.

The lesson recorded here: a boundary between two repositories is a seam that needs
its own end-to-end test, or the two sides drift apart in a way neither side can
detect.
## 11. Round 3 — the seam under adversarial review

Four models ran against the tree as it stood after T3 and T5, each with a lens the
earlier rounds did not cover:

| Model | Lens |
| --- | --- |
| `minimax/MiniMax-M4` (reasoning effort: max) | Architecture, seams, and the next structural step |
| `provider-0c280f/deepseek-ai/DeepSeek-V4-Pro` | Formal semantics of persistence; the T4 specification |
| `provider-0c280f/zai-org/GLM-5.3` | Adversarial review of the route seam, the boundary, and the project's claims |
| `provider-0c280f/tencent/Hy4` | The agent-facing contract, and what is still missing from it |

### Six defects, each reproduced before it was fixed

| # | Defect | Where | What holds now |
| --- | --- | --- | --- |
| 1 | A rule naming a route that no handler was installed for was not skipped, so the turn died with `route_unavailable` | `routes.py` | An empty `requires` means the rule requires its own action, so the rule is skipped and the built-in precedence decides the turn |
| 2 | The README's own route example produced failing turns: the configuration could not install a handler at all | `cli.py`, `README.md` | A handler is installed in code and passed to `build_runtime`; the configuration selects among installed handlers and warns when it names one that is not installed |
| 3 | The development router consulted only prefix rules, so every other rule was silently ignored under `--rule-router` | `router.py` | The rule router consults the registry, as the structured one does |
| 4 | A flat proposal carrying `source` or `agent_id` had those fields dropped rather than refused, so the specification's claim was false for one of the two spellings | `sdk.py` | The reserved fields are carried through to the core's own check, so both spellings are refused with `invalid_request` and nothing commits |
| 5 | A schema with a free-form object could still be sent as a strict request, which a provider would refuse | `schema.py` | A free-form object is detected, and the schema is sent with `strict=false` |
| 6 | The branch reporting an unsupported route was excluded from coverage as an exhaustive enum guard, after the action stopped being an enum | `engine.py` | The pragma is gone, and the branch is covered |

Each was reproduced by running the code before the fix and again after it. Two
models found them independently. Neither the core's suite nor the siblings' suites
could have found them: the route seam had no test that named an uninstalled route,
and the MCP sibling's own stub listed `source` and `agent_id` among its schema
properties, which hid the same class of defect there — the real core's schema does
not list them, so against the real core the nested proposal's forged provenance was
dropped silently. That one is fixed in the sibling as well.

### The corrected exit criterion for T3

The recorded criterion said a new route needs one protocol plus one YAML block. It
needs one protocol plus one **code registration**. Configuration selects among the
handlers a deployment installed; it cannot install one, and it imports nothing, which
is the earlier decision about plugin loading held to. The criterion now reads: a new
route needs one protocol plus one registration in code, one configuration block to
select it, and no edit to the engine's routing branches.

### What the round recommended next

Two of the four lenses recommended the same next tranche: persistence — an
append-only log with snapshot compaction, restore on startup, and a JSONL event log
of proposals, commits, and rejections. The contract lens recommended a `subscribe`
operation and specified it as a **pull cursor** rather than a push mechanism,
because the core has no push, and inventing one in the Gatekeeper's publish path
would touch the most sensitive code in the project. The retrieval-route contract was
specified at the same time: a model-free route selected by a prefix rule, returning
verbatim values from the snapshot, never writing, never treating a projection as
exhaustive.

### Round 4 — the writing route

A fourth round ran three models over the seam with one question: what does
a route that *writes* need? The seam had only ever run read-only routes, so
the question had never been asked, and asking it found three things.

The prefix belonged to the rule, not to the handler. `RecallHandler` stripped
a prefix it was given by hand while the rule that selected it carried its
own, and the runtime installed it with no arguments at all — so a
configuration that renamed the rule's prefix made the route parse the wrong
text, and nothing said so. The rule is now the single source of truth.

The seam needed guarantees of its own. The Gatekeeper checks the values a
route proposes, but three things belong to the seam: a route writes against
the sequence it read, it writes only as itself, and one route turn is
bounded. Without them, a route could write as a peer.

A writing route could not tell the truth. A handler returns its answer
before the engine commits its proposals, so a handler that writes could not
know whether its write landed, and predicting the sequence would be a guess.
A handler may now report the outcome of its own write after the commit.

Two designs were considered and rejected with reasons. The op vocabulary was
not extended: it is persisted in the log and the snapshots, so a new op
would make a board written by this core unreadable by an older one. The
`DeltaSource` vocabulary was not extended, for the same reason.

### The persistence tranche, as built

Persistence was the next tranche, and it shipped as PR #11 (`6277d81`). The design
record it was built from could not be implemented as written, in four places: the
log now carries the committed values and a metadata-only event log was added
beside it, the record is one line per batch rather than per proposal, the
snapshot is periodic rather than per commit, and the mission frame is persisted
before the first commit. The four deviations and their reasons are in
`PERSISTENCE-DESIGN.md` §4.

The exit criterion is met by a real crash, not a simulated one: a subprocess
calls `os._exit` at one of three seams — before the log write, after it, and
after the snapshot — and the parent asserts what survived. The test discriminates:
moving the log write after the publish makes the crash-safety tests fail.
