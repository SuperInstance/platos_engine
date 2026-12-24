# Architecture

## Authority and data flow

`Blackboard` is authoritative. `MissionFrame` is frozen; all other changes are represented by `DeltaProposal` and committed by `Gatekeeper`. Workers get deep snapshots, so scratchpad mutation cannot alter live state.

A turn proceeds as follows:

1. `Engine.start_turn()` validates the input and obtains a consistent snapshot.
2. A router produces `RoutingDecision` tied to that snapshot's `base_seq`.
3. The engine starts a background task and returns a `TurnHandle`. For cloud routes, the handle already contains the optional filler phrase.
4. The selected worker returns structured output or an error.
5. Worker provenance and `expected_seq` are assigned locally, not accepted from model output.
6. `Gatekeeper` validates and commits the proposal or atomic proposal batch.
7. The local responder reads a fresh snapshot after any commit and generates the user-facing answer.

The interactive CLI can accept another turn while a previous worker runs. This makes stale-write protection necessary: two workers based on sequence N cannot both commit after the first advances the board to N+1.

## Routing is deterministic

The structured model returns `RouterAssessment`, not an action. `decide_route()` applies the same precedence and thresholds for every request:

```text
quantitative and simulation required -> simulate
else ambiguity >= threshold          -> fan-out
else confidence < threshold          -> phone-a-friend
else                                 -> local
```

This separation makes threshold boundaries testable and prevents a model from selecting an expensive or code-executing route outside policy. Confidence and ambiguity remain model estimates; they are not automatically calibrated probabilities.

`RuleRouter` exists for transparent development routing. Its keywords are not a classifier quality claim, and it does not generate simulation scripts.

## Fan-out context

`PromptFactory.shared_context()` concatenates, in order:

1. `MissionFrame.render_prefix()`;
2. bounded authoritative state JSON;
3. current user turn;
4. output contract.

Every fan-out branch receives that exact string as its first system message. A separate user message contains the role instruction. The context SHA-256 is useful for alignment tests and diagnostics only.

SGLang RadixAttention can reuse matching prefixes when the serving stack and workload permit it. Actual tokenization, chat-template insertion, cache eviction, scheduling, and request interleaving matter. Measure hits on the server; never infer them from equal Python strings.

## Commit protocol

`Gatekeeper.commit_many()` holds a reentrant lock around the complete operation:

1. Materialize the small local proposal batch.
2. Validate every proposal and every expected sequence against the live board.
3. Deep-copy the board into a candidate.
4. Apply proposals in order with consecutive sequence numbers.
5. Trim history to the configured bound.
6. Make the batch durable, if persistence is configured: append it to the
   write-ahead log and `fsync` it, record it in the event log, and, when a
   snapshot is due, write the snapshot, mark the log, and truncate the log.
7. Publish candidate fields to the live board.

Validation, storage, or stale-sequence failure therefore leaves the live board unchanged. The write-ahead log is written before the publish, so `fsync`ing it is the commit point: a process that dies before it leaves the commit undone, and a process that dies after it leaves a record a restore rebuilds from. A snapshot is written through a temporary file that is `fsync`ed before an atomic replacement. This is durability against a process crash, not a claim about every possible power-loss scenario, and not a claim that two writers over one directory are safe.

Async commit methods run the synchronous critical section in a worker thread so filesystem operations do not block the event loop. The lock also protects snapshots and concurrent synchronous callers.

### Freshness fails closed

A proposal must declare the board sequence it was based on. By default the
Gatekeeper **rejects** a proposal whose `expected_seq` is missing, so
freshness is enforced by the write path rather than by worker convention.
Deliberately unconditional writes require `require_expected_seq: false`.

A stale proposal is rejected outright. The engine does **not** rebase it and
does **not** retry it. A turn whose commit loses a race therefore reports an
error and commits nothing, which is why the interactive loop can start a second
turn while a first worker is still running. Rebasing would re-run inference and
would silently let a worker overwrite state it never read.

### Same-key conflicts inside one batch

Two proposals in one batch that target the same section and key are resolved by
the configured `conflict_policy`:

| Policy | Surviving value | History |
| --- | --- | --- |
| `last_write_wins` (default) | the last proposal in proposal order | every proposal recorded |
| `first_write_wins` | the first proposal in proposal order | every proposal recorded |
| `reject` | none — the whole batch is refused | nothing recorded |

The order is always the **proposal order**, never the completion order of
concurrent workers. Fan-out branches run concurrently, but their results are
collected in branch order.

A proposal that was superseded under `first_write_wins` is still recorded in
history, because it was genuinely proposed, but its value did not reach the
board. Its committed delta carries `applied=False`, so replaying history
reproduces the board exactly.

## Validation boundaries

The reducer rejects:

- reserved mission keys;
- excessive canonical UTF-8 delta bytes;
- excessive nested depth or node count;
- non-string object keys and non-JSON values;
- non-finite floats;
- long or multi-line prose-like strings when transcript rejection is enabled;
- stale expected sequences.

State projections retain bounded sections and recent delta metadata, with omission counts. Projection character limits are not token counts.

## Worker behavior

### Local

The local responder generates the only user-facing prose. It is instructed to distinguish facts from assumptions and not invent worker outcomes.

### Cloud

`CloudWorker` returns one compact `ModelDelta`, converted locally to a cloud `DeltaProposal`. A key is required by default. The engine exposes filler before awaiting completion, but only after the router itself returns.

### Fan-out

Branches run concurrently with `asyncio.gather`. Each branch returns at most one structured delta. Individual failures are captured; successful proposals commit atomically against the same base sequence. If all fail, the turn fails without a commit.

### Simulation

`SandboxWorker` sends a script on stdin to `python3 -I -S -` through `docker exec`, without a shell. It drains stdout and stderr concurrently, retains bounded output, rejects truncation and nonzero exits, and requires one schema-valid JSON object. Only then does it produce a `record_sim_result` proposal.

The container must already exist with the expected name and hardening. Docker unavailability is an error, never permission to run the script on the host.

## Structured output

Structured requests carry a JSON Schema. Strict-mode response formats accept
only a restricted subset of JSON Schema, so `platos_engine/schema.py` prepares
the schema and decides whether `strict=True` is usable:

- every property must be declared required;
- every property must have a type the provider can use;
- objects must declare `additionalProperties: false`;
- validation keywords the subset omits (`minimum`, `maxLength`, `pattern`,
  and similar) are stripped from the outgoing schema and continue to be
  enforced locally by the pydantic model that validates the response.

The router assessment is expressible in the subset and is sent strictly. The
worker delta schema carries a free-form JSON `value`, which the strict subset
cannot express, so it is sent without strict mode rather than as an invalid
strict request. Either way the response is validated locally and a malformed
or schema-invalid answer fails the turn. These rules are structural and are
covered by tests; they have **not** been validated against a live provider.

## Routes and the route seam

The four built-in routes are selected by `decide_route()`, whose precedence is
the invariant. In front of that table sits a seam, so a deployment can add a
route without editing the engine's routing branches:

- A `RouteHandler` receives the turn, a snapshot, and the decision, and
  returns a `RouteOutcome`: proposals, an optional answer, and optional
  errors.
- A `RouteRule` says when a rule matches: on a quantitative request, on
  ambiguity, on confidence, always, or on a prefix of the turn text. A rule
  names the routes it requires, and a rule whose route is not registered is
  skipped.
- A rule that matches on the turn text alone is decided **before** any model
  call, so such a route costs nothing.
- The built-in precedence is never modified. A deployment that declares no
  rules behaves exactly as before.

A route does not get a second write path. Its proposals are committed by the
Gatekeeper through the same validation, freshness check, and atomic publish
as a worker proposal, so the single-writer invariant holds for a new route
exactly as it does for the built-in ones. A route that fails reports its
errors and produces no answer.

The first registered route is `inspect`: it reports the bounded state
projection and contacts no model. It is selected by configuration.

Three routes ship with the core. `recall` answers a question about the
board from the authoritative state, and `verify` compares one key with an
expectation the turn supplied. Both are model-free and both are read-only.
Their answers carry what they did not check: the sections that were not
searched, the omission counts, and the sequence the answer is true at.

A route that writes exists too — `memory` — and it gets no second write
path. Its proposals are committed by the Gatekeeper, and the seam adds three
guarantees of its own: the proposal names the sequence the route read, it is
stamped with the route's own name, and one route turn is bounded. A route
may report the outcome of its own write after the commit, because it cannot
know the outcome when it answers.

The memory route writes to the notes section, with the board's existing note
op. A dedicated op was considered and rejected: the op vocabulary is
persisted in the write-ahead log and in the snapshots, so a new op would
make a board written by this core unreadable by an older one.

A note is part of the shared projection, so it is part of the prompt the
next turn sends. That changes the prompt prefix, and prefix reuse depends on
the serving stack: nothing here measures a cache hit, and the effect is
disclosed rather than quantified.

## The agent boundary

The engine is written for an in-process Python caller. `platos_engine/sdk.py`
adds a facade for callers that are not: another process, another language, or
another framework.

`PlatoSDK` offers five operations and one entry point:

| Operation | Purpose |
| --- | --- |
| `submit_turn` | Start a turn; returns a turn id and the routing decision immediately |
| `read_state` | The whole authoritative board, not the bounded projection |
| `read_diff` | The bounded projection, with omission counts and a completeness flag |
| `propose_delta` | Commit a delta proposed by an agent peer |
| `read_turn` | Collect the settled outcome of a turn |
| `dispatch` | One transport-agnostic request envelope in, one response or error envelope out |

Three properties hold at the boundary:

- **The Gatekeeper is still the only writer.** A peer proposal goes through
  the same validation, freshness check, and atomic commit as a worker
  proposal.
- **Provenance is assigned by the core.** A caller may not supply `source` or
  `agent_id`; the facade assigns them from the identity the front-end
  authenticated. A caller supplies only the proposal body and the sequence it
  read.
- **Failures are structured.** `TurnError` carries a kind, a message, whether
  retrying could help, and the board sequence the caller should re-read. A
  stale write is retryable; a rejected delta is not.

`platos_engine/protocol.py` holds the wire types: the envelope, the error
codes, and the response shapes. `docs/PROTOCOL.md` is the specification a
front-end in another language implements against.

The boundary is a specification, not evidence. It says nothing about any live
model request, cloud call, cache hit, latency, or deployment.

## Deliberate limitations

- No automatic conflict merge exists for stale worker proposals. A losing turn
  reports an error and commits nothing.
- Successful fan-out deltas can target the same key; the configured conflict
  policy and the proposal order determine the final value.
- A board is restored on startup when persistence is configured, but the restore is local: it is not replicated, it does not make two writers over one directory safe, and it refuses rather than guess when the persisted state cannot be trusted.
- Provider JSON Schema capabilities must be validated per provider and model.
- The prefix a provider can reuse is the mission frame plus any part of the
  state projection that has not changed. Because the projection reports the
  current sequence and recent deltas, a board that changed since the last turn
  breaks the shared prefix. Equal prompt text makes reuse possible; it does
  not prove a cache hit.
- The CLI is text-only. Voice streaming, barge-in, and audio timing remain future work.
- The agent boundary has no subscription or event stream, no session registry
  or multi-mission addressing, no cancellation, and no idempotency for
  `propose_delta`. Those are the next additions, not present features.
