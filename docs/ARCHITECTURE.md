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
6. Persist the candidate, if configured.
7. Publish candidate fields to the live board.

Validation, storage, or stale-sequence failure therefore leaves the live board unchanged. Snapshot persistence writes and `fsync`s a temporary file in the destination directory before replacement. This is atomic replacement, not a claim about every possible power-loss durability scenario.

Async commit methods run the synchronous critical section in a worker thread so filesystem operations do not block the event loop. The lock also protects snapshots and concurrent synchronous callers.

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

## Deliberate limitations

- No automatic conflict merge exists for stale worker proposals.
- Successful fan-out deltas can target the same key; ordered batch semantics determine the final value.
- Snapshots are not restored on startup.
- Provider JSON Schema capabilities must be validated per provider and model.
- The CLI is text-only. Voice streaming, barge-in, and audio timing remain future work.
