# Invariants

Plato's Engine guarantees the twelve invariants below. Each gives the guarantee, the enforcing code, the effect of violation, and a falsifying test. Line references match the working tree as written; symbol names are authoritative when line numbers drift. Where `docs/ARCHITECTURE.md` disagrees, this file records the code.

## I1 — Linearizable commit order

**Guarantee.** Recorded deltas form a total order consistent with real time. `seq` is dense (1..N, no gaps, no duplicates) and `board.seq` equals the number recorded; `len(history)` may be smaller because history is trimmed (I8). A recorded delta is either `applied` (its value reached the board) or not, so replaying only the applied deltas reproduces the board exactly (I12). The guarantee is per Gatekeeper instance — the lock is an in-process `RLock`.
**Enforced at.** `platos_engine/gatekeeper.py:162` (`commit_many`), mutex `:66`, sequence assignment `:198-201`; counter `platos_engine/state.py:103`.
**Falsify.** Commit from 8 threads; assert returned `seq` values are exactly 1..N, no duplicates.

## I2 — Batch atomicity

**Guarantee.** `commit_many` applies every proposal and advances `seq` by exactly N, or applies none and leaves the board unchanged.
**Enforced at.** `gatekeeper.py:173-207`: proposals validated first (179-185), applied to a deep-copy candidate (197), live board touched only at publish (206). A validation or staleness failure raises `GatekeeperError`; `_publish` (154) never runs.
**Falsify.** Commit a batch whose second proposal is invalid; assert `board.seq == 0`, `board.facts == {}`, `board.history == []`.

## I3 — Failure atomicity (persist-then-publish)

**Guarantee.** The live board is published only after persistence succeeds; a persistence failure leaves memory unchanged.
**Enforced at.** `gatekeeper.py:204-206`; the snapshot write is temp file + `fsync` + atomic replace (224-249).
**Residual risk.** The reverse ordering — disk ahead of memory — is possible: a crash between a successful persist (205) and publish (206) leaves a snapshot with `seq = N+1` while memory shows `N`. That is **not** rolled back or reconciled. There is no write-ahead log and snapshots are not restored on startup; the ordering guarantees only that memory is never ahead of disk.

## I4 — Snapshot isolation

**Guarantee.** `Gatekeeper.snapshot()` returns a structurally independent deep copy; mutating it cannot affect the live board, so a worker handed a snapshot cannot mutate authoritative state through it.
**Enforced at.** `gatekeeper.py:119-121` (`board.model_copy(deep=True)`); snapshots handed out at `platos_engine/engine.py:72, 111, 122, 133` and `workers/fanout.py:62`. Direct access to the live `Blackboard` defeats it.
**Falsify.** Mutate `snapshot.facts["x"]["nested"]` and `snapshot.mission`; assert the live board is unchanged.

## I5 — Freshness (fail-closed)

**Guarantee.** By default a proposal must carry `expected_seq`; a proposal based on a stale board sequence is rejected and commits nothing.
**Enforced at.** `gatekeeper.py:83-88` (`expected_seq` required; opt out via `require_expected_seq=False`) and the staleness check at `:181-185`. Violation raises `GatekeeperError`; the batch is not applied.
**Fixed defect.** The old check `expected_seq is not None and …` let `None` bypass it, so freshness was convention, not enforcement. Fixed in this branch, with a regression test added in this branch.
**Falsify.** Commit with `expected_seq=None` and assert rejection; commit with a stale `expected_seq` and assert `board.seq` unchanged.

## I6 — Provenance integrity

**Guarantee.** `source`, `agent_id`, and `expected_seq` are assigned locally by the worker and never accepted from model output. The model-facing `ModelDelta` is strictly narrower than the internal `DeltaProposal` and cannot express `record_sim_result`.
**Enforced at.** `platos_engine/workers/common.py:12-35`: `ModelDelta` allows only `set_fact`, `add_constraint_note`, `set_open_question` (17) and forbids extra fields (15); `to_proposal` (23-35) injects provenance. Call sites: `workers/fanout.py:72-74`, `workers/cloud.py:40-42`, `workers/sandbox.py:154-157`. A model attempting `record_sim_result` or supplying `source` fails schema validation.
**Falsify.** `ModelDelta.model_validate({"op": "record_sim_result", ...})` and `{..., "source": "cloud"}` must both raise.

## I7 — Router is a total, deterministic partition

**Guarantee.** `decide_route` returns exactly one action for every valid assessment; the ordered predicate chain is exhaustive and mutually exclusive; precedence is simulate > fan-out > cloud > local; `require_sim_for_quantitative` overrides ambiguity and confidence.
**Enforced at.** `platos_engine/router.py:48-72` (ordered `if/elif/else`; final `else` → local at 65-66); thresholds validated at 57-58, invalid ones raising `ValueError`.
**Caveat.** `confidence` and `ambiguity` (`router.py:23-33`) are **uncalibrated model estimates**; thresholds are classifier boundaries, not probability statements. The model never selects the route.
**Falsify.** Enumerate boundary assessments (confidence exactly at threshold, ambiguity exactly at threshold, quantitative with both overrides); assert exactly one action each.

## I8 — Boundedness and safe truncation

**Guarantee.** Every delta is bounded (canonical UTF-8 bytes, default 4096; depth 12; node count 256; no non-finite floats; strict JSON; no reserved mission keys; no prose transcripts), values are stored **verbatim** without repr coercion, history is trimmed to `max_history_deltas` (default 25), and projections are bounded and report omission **counts**.
**Enforced at.** `gatekeeper.py:82-117` (reserved keys 89; depth 70; node count 96; prose 100; non-finite 105; strict JSON 107-112; bytes 113), history trim 203; projection `platos_engine/state.py:105-169`. Violation raises `GatekeeperError`; the board is unchanged.
**Caveats.** Counts do not identify **which** entries were omitted; character limits are not token limits.
**Fixed defect.** `set_open_question` and `add_constraint_note` previously stored `str(value)`, turning a structured value into a Python repr. Fixed in this branch, with a regression test added in this branch.
**Falsify.** Submit a value with depth 13, 257 nodes, `NaN`, a 5000-byte payload, and key `goal`; assert each is rejected and `board.seq == 0`.

## I9 — Recency-ordered projection

**Guarantee.** Each section's projection retains the most recently updated entries, and the omitted count is consistent with the retained count.
**Enforced at.** `gatekeeper.py:124-151` (`_apply` moves a rewritten key to the end of its section at 147-148); projection slice `platos_engine/state.py:130-136`.
**Precondition.** Section dicts hold update recency as insertion order — true for Gatekeeper writes, not for direct mutation of `board.facts`.
**Fixed defect.** Previously a just-updated key could be dropped from the projection: `_apply` updated in place while the projection kept the last-N by insertion order. Fixed in this branch, with a regression test added in this branch.
**Falsify.** Commit key `a`, then 20 other facts, then update `a`; assert `a` is in the projection and `retained + omitted == total`.

## I10 — Mission frame immutability

**Guarantee.** The `mission` field cannot be reassigned after construction, and the reserved-key rule blocks deltas targeting mission keys.
**Enforced at.** `platos_engine/state.py:97` (frozen `mission` field; fixed in this branch — reassignment raises a pydantic `ValidationError`); `MissionFrame` frozen at `state.py:24`; reserved-key rule `gatekeeper.py:16-19, 89`. A delta with key `goal` raises `GatekeeperError`.
**Fixed defect.** `board.mission = MissionFrame(...)` previously succeeded, contradicting the documented immutability. Fixed in this branch, with a regression test added in this branch.
**Falsify.** `board.mission = MissionFrame(goal="other")` must raise.

## I11 — Sandbox containment boundary

**Guarantee.** Generated code executes only inside the configured offline container, via `docker exec` with the script on stdin and no shell. There is no host-Python fallback.
**Enforced at.** `platos_engine/workers/sandbox.py:83-92` (argv `docker exec -i <container> python3 -I -S -`), no shell (95-100), Docker-unavailable path 101-102 (raises, never falls back), timeout 132-137, `allow_network=True` rejected 67-68. Container hardening is configuration only: `docker-compose.yml` (`network_mode: none`, `read_only`, `cap_drop: ALL`, `no-new-privileges`, `pids_limit`).
**Caveats.** Defense in depth, **not** a complete untrusted-code security boundary. A client timeout bounds the wait but does not prove every container descendant exited (137). The code does not verify the container's configuration.
**Falsify.** Make `docker` unavailable and assert `SandboxError`; assert the captured argv has no shell and that the script arrived on stdin.

## I12 — Explicit same-key conflict semantics

**Guarantee.** Within one batch, if two proposals target the same section and key, the surviving value is determined by the batch's declared conflict policy, and the ordering is proposal order — not the completion order of concurrent workers. A proposal superseded under `first_write_wins` is still recorded in history but did not change the board, and its committed delta carries `applied=False`. Applying the applied deltas of a history in sequence order reproduces the board's sections and sequence exactly.
**Enforced at.** `platos_engine/gatekeeper.py:20` (`ConflictPolicy`; default `last_write_wins` at 53, also `first_write_wins`, `reject`), conflict scope by section at 24-29, application at 141-149, batch rejection at 186-196. Fan-out branches run concurrently (`workers/fanout.py:83`) but `asyncio.gather` preserves input order, so the effective order is collection order.
**Violation.** By default the later proposal silently wins; under `reject` the batch raises and nothing is committed.
**Falsify.** Commit a batch with two proposals for one key in a known order and assert the later value survives; make two fan-out branches finish in reverse order and assert the committed order follows role order.

## I13 — Structured output is shape-constrained locally

**Guarantee.** Every structured request carries a JSON Schema. The schema is
prepared for the strict subset of JSON Schema that strict-mode response
formats accept: all properties are required, every property has a usable type,
objects declare `additionalProperties: false`, and the validation keywords
the subset omits are stripped from the request and enforced locally instead.
A schema that cannot be expressed in the subset is sent with `strict=False`
rather than as an invalid strict request. The response is validated by the
local pydantic model either way, so a malformed or out-of-bounds answer fails
the turn.
**Enforced at.** `platos_engine/schema.py` (`strict_problems`, `strict_schema`,
`prepare_schema`), applied in `platos_engine/inference.py` at request build time.
**Caveat.** These rules are structural and are covered by tests. They have
**not** been validated against a live provider endpoint, and provider support
for `json_schema` response formats varies by provider and model.
**Falsify.** Assert the router schema has no strict problems and is sent with
`strict=True`; assert the worker delta schema, whose `value` is free-form
JSON, is sent with `strict=False` and unchanged.

## What is NOT guaranteed

- **Durability across power loss.** Persistence is an atomic file replace with `fsync`, not a write-ahead log; snapshots are not restored on startup, so a crash may lose a delta or leave the snapshot ahead of memory (I3).
- **Linearizability for lock-bypassing readers.** A holder of the `Blackboard` reference can read `board.facts` without the lock; only `snapshot()` is consistent.
- **Sandbox-escape resistance.** I11 bounds engine behaviour; it does not prove containment of hostile code.
- **Cache hits or latency.** Prefix reuse depends on the serving stack; no hit rate or latency figure is claimed here.
- **Calibrated confidence.** Router confidence and ambiguity are uncalibrated estimates (I7).
- **Provider JSON Schema support.** Structured output is requested as `response_format: json_schema`; the outgoing schema is prepared for the strict subset (I13), but support for that response format still depends on provider and model, and mocked tests are not provider evidence.

## Invariants asserted but not yet pinned by a test

Gaps below are outside the four defects fixed in this branch (recency projection, mission reassignment, value coercion, fail-closed freshness) and outside the conflict-policy and isolation tests added beside them in `tests/test_integrity.py`.

- **I6 op narrowness** — a test pins that a model cannot supply `source`, `agent_id`, or `expected_seq`, but none asserts that `ModelDelta` rejects `op="record_sim_result"`.
- **I12 fan-out ordering** — the three conflict policies are pinned, but no test makes two fan-out branches finish in reverse order to show that the committed order follows collection order rather than completion order.
- **I1 cross-instance ordering** — only single-Gatekeeper concurrency is tested (`tests/test_gatekeeper.py:198`, `tests/test_integrity.py`); two Gatekeepers over one board are untested and unguaranteed.
- **I3 crash window** — the disk-ahead-of-memory window between persist and publish is not exercised.
- **I2 byte-identity** — failed batches are checked field by field (`board.seq`, `board.facts`, `board.history`), not by whole-board equality.
- **I7 totality** — boundary cases are tested (`tests/test_router.py:52`) but not an exhaustive partition over all assessments.
- **I11 descendant cleanup** — the mock process cannot demonstrate container-side cleanup, so that claim is untestable as written.

## Derived obligations

To preserve these invariants, an implementer must:

1. Route every state change through `Gatekeeper.commit` / `commit_many`; workers never mutate a board directly.
2. Set `expected_seq` on every proposal, from the snapshot the worker read.
3. Keep the model-facing op set strictly narrower than the internal one.
4. Reject stale proposals instead of auto-merging or retrying them against a newer board.
5. Keep the candidate copy, proposal-order application, and persist-then-publish ordering intact.
6. Keep section dict order equal to update recency, and derive omission counts from the slice that produced the projection.
7. Never execute generated code outside the configured container; never add a host fallback.
8. Preserve the reserved mission keys and the frozen mission field.
