# Protocol

The wire specification for Plato's Engine's agent boundary. A front-end in another language, process, or framework implements this document and interoperates with the engine without reading the Python source. Authoritative types: `platos_engine/protocol.py`; reference implementation: `platos_engine/sdk.py`.

Line references match the working tree as written; symbol names are authoritative when line numbers drift. `platos_engine/sdk.py` was under active edit while this was written, so prefer symbol names there.

This is a specification, not evidence. It asserts nothing about a live model request, a cloud call, a cache hit, latency, Docker execution, or hardware.

## 1. Scope and principles

The boundary lets a non-Python caller start a turn, read authoritative state, propose a structured change, and collect an outcome over any transport. Five operations and one entry point: `submit_turn`, `read_state`, `read_diff`, `propose_delta`, `read_turn`, plus `dispatch` (`sdk.py:334`), which takes one request `Envelope` and returns one response or error `Envelope`.

1. **The Gatekeeper is the only writer.** A peer proposal commits through `Gatekeeper.commit_async` (`sdk.py:194`) — the same validation, freshness check, and atomic publish as a worker proposal (`gatekeeper.py:168`).
2. **Provenance is assigned by the core.** `source` and `agent_id` are set by the facade (`sdk.py:180-181`). A caller that supplies either is rejected with `invalid_request` (`sdk.py:170-178`).
3. **Freshness is declared by the caller and verified by the core.** The caller sends `expected_seq`; the write path requires it by default (`gatekeeper.py:83`) and rejects a mismatch (`gatekeeper.py:187`). A stale proposal is never rebased and never auto-retried.
4. **Errors are data.** Every failure is a `WireError` with a code, a retryability flag, a message, and the board sequence to re-read (`protocol.py:46-55`).
5. **No implicit ordering between writers.** The only order is the dense sequence the Gatekeeper assigns.

## 2. The envelope

Every message is an `Envelope` (`protocol.py:58-73`). Unknown fields are rejected (`extra="forbid"`, `protocol.py:61`).

| Field | Type | Required | Meaning |
| --- | --- | --- | --- |
| `v` | string | yes (defaults `"1"`) | Version; anything but `"1"` is answered `unsupported_version` (`sdk.py:336`). |
| `id` | string | yes | Correlation id, reused verbatim on the reply (`sdk.py:394`). |
| `ts` | string | yes | ISO-8601 UTC timestamp, defaulted by the core (`protocol.py:65`). |
| `kind` | `"request"` | `"response"` | `"event"` | `"error"` | yes | Only `"request"` is accepted by `dispatch` (`sdk.py:345`). |
| `op` | string | null | no | Operation name. |
| `session_id` | string | null | no | Session label. Echoed, not resolved — there is no registry. |
| `agent_id` | string | null | no | Caller identity; becomes delta provenance for `propose_delta`. |
| `causation_id` | string | null | no | Id of the causing message; on replies it equals the request `id` (`sdk.py:399`, `sdk.py:430`). |
| `idempotency_key` | string | null | no | Honored by `submit_turn` only (`sdk.py:361`). |
| `payload` | object | no | Operation body; defaults to `{}`. |
| `error` | WireError | null | no | Present on error envelopes. |

```json
{
  "v": "1",
  "id": "req-0001",
  "ts": "2026-12-23T17:24:03.118402+00:00",
  "kind": "request",
  "op": "read_state",
  "session_id": "session-alpha",
  "agent_id": "peer-1",
  "causation_id": null,
  "idempotency_key": null,
  "payload": {},
  "error": null
}
```

A response envelope carries `kind: "response"`, `payload` = the operation's response model dumped as JSON, and `error: null` (`sdk.py:392-401`). An error envelope carries `kind: "error"`, `payload: {}`, and the `error` object (`sdk.py:421-432`). On the way back, `id` and `causation_id` are both the request id, so `id` is a correlation id, not a globally unique message id.

## 3. Operations

### `submit_turn`

A registered route answers with a JSON document inside `answer`: the
`verify` route answers with a verdict, the reason when it has one, the
value it observed, and what it did not check. The `memory` route answers
with the status of the note — `recorded`, `refused`, or `read` — the
sequence it committed, and the reason when it was refused. A refusal
travels in the turn's `errors` with its reason in `details`, and the
committed deltas travel in the turn's `committed`.

Request payload `{"text": string}` (`sdk.py:359`); `idempotency_key` may also sit in the payload (`sdk.py:361`). Response (`protocol.py:76-86`): `turn_id`, `status` (always `"running"` at submission), `action` (`local` | `phone-a-friend` | `fan-out` | `simulate`, or the name of a route the deployment registered), `rule` (the threshold rule that fired), `base_seq`, `filler_phrase` (nullable; present on cloud routes once routing has happened, `engine.py:77-82`).

The turn runs in the background. Errors: `invalid_request` for an unknown operation or a non-request envelope; `internal` when the turn violates the engine's input limits, because `ValueError` classifies as internal (`errors.py:106-111`). Idempotent **only** with an `idempotency_key`: the facade caches the response in memory and returns the same `turn_id` (`sdk.py:99-114`). That cache is per-process and bounded: it keeps the most recent 64 keys, and an evicted key's turn can be started again.

### `read_state`

Request payload `{}`. Response (`protocol.py:89-102`): `session_id`, `seq`, `mission`, `facts`, `sim_results`, `open_questions`, `notes`, `history` (committed delta objects), `complete` (always `true`, `sdk.py:129`). Read-only, idempotent, no operation-specific errors.

### `read_diff`

Request payload: optional `max_items_per_section` (default 20), `max_recent_deltas` (default 5), `max_chars` (default 12000) (`sdk.py:367-369`). Response (`protocol.py:105-114`): `seq`, `projected` (keys `facts`, `sim_results`, `open_questions`, `notes`, `sdk.py:151`), `recent_deltas` (objects of `{seq, source, op, key, applied}`), `omitted` (counts), `complete` (true only when every count is zero, `sdk.py:154`). Read-only, idempotent. A malformed limit raises inside `dispatch` and surfaces as `internal` (`state.py:133`).

### `propose_delta`

Request payload: the proposal body, nested under `proposal` or carried flat — both spellings are accepted (`sdk.py:404-418`). Response (`protocol.py:117-126`): `status` (`"committed"` | `"rejected"`), `seq`, `applied`, `delta`, `error`.

A rejected delta is a **response**, not an error envelope: `status: "rejected"` with `error` inside the payload (`sdk.py:169-205`). Branch on `payload.status`, not only on `kind`. Codes: `invalid_request` (forged provenance, or a body failing `DeltaProposal` validation), `stale_seq`, `validation_rejected`, `conflict`. Not idempotent: the same body submitted twice commits twice, subject to the freshness check.

### `subscribe`

Waits for the board to advance past a sequence. Request payload `{"after_seq": integer ≥ 0, "wait": boolean, "timeout_ms": integer ≥ 0, "poll_interval_ms": integer ≥ 1}`. Response: `seq`, `from_seq`, `advanced`, `timed_out`, `polls`, `source`, `complete`.

The core has no push. Nothing calls back when the board changes, and a front-end in another process cannot hold a subscription here, so this operation reads the board sequence on an interval. The answer says so: `source` is always `"polling"`. A client must not read it as evidence that the core pushed anything.

A wait is always bounded. `wait: true` requires `timeout_ms` of at least one millisecond, so no call can block forever; a wait that expires returns `timed_out: true` and `advanced: false`, which is a normal answer and not an error. `wait: false` returns the current sequence immediately.

Errors: `invalid_request` for a negative sequence, a negative timeout or interval, a wait without a timeout, or a non-boolean `wait`.

This operation is a wire operation and not a tool. A tool that blocks is not something to hand a model, so it is absent from the tool surface in §8; a front-end that wants it asks for it by operation.

Request payload `{"turn_id": string}`. Response (`protocol.py:129-139`): `turn_id`, `status` (`"completed"` | `"failed"` | `"unknown"`), `answer` (nullable), `committed`, `errors` (array of `WireError`), `final_seq`. An unknown turn id returns `status: "unknown"` with a `not_found` error inside `errors` (`sdk.py:209-223`) — again a response, not an error envelope. Idempotent: it awaits the same turn and returns the same settled result.

## 4. Error model

`ErrorCode` (`protocol.py:23-36`): `invalid_request`, `session_not_found`, `stale_seq`, `conflict`, `validation_rejected`, `route_unavailable`, `inference_failed`, `transport_failed`, `not_found`, `unsupported_version`, `internal`.

`Retryability` (`protocol.py:39-42`): `retryable`, `terminal`.

```json
{
  "code": "stale_seq",
  "retryable": "retryable",
  "message": "Rejected stale delta 'latency_budget': expected board seq 1, current seq 2.",
  "details": {},
  "current_seq": 2
}
```

`WireError` fields: `code`, `retryable`, `message`, `details` (object, default empty), `current_seq` (integer or null) (`protocol.py:51-55`). `current_seq` is the board sequence at failure time — the number a client re-reads.

| Core `ErrorKind` (`errors.py:20-30`) | Wire code | Retryability | Produced by | Client action |
| --- | --- | --- | --- | --- |
| `stale_seq` | `stale_seq` | retryable | `errors.py:73-78` | Re-read, then resubmit the body with the new `expected_seq`. |
| `validation_rejected` | `validation_rejected` | terminal | `errors.py:86-91` | Payload refused. Fix the body; do not resend it unchanged. |
| `conflict` | `conflict` | terminal | `errors.py:80-85` | Same-key conflict in one batch. Change the key or the policy. |
| `route_unavailable` | `route_unavailable` | terminal | `errors.py:100-105` | The selected route is not configured. |
| `inference_failed` | `inference_failed` | retryable | `errors.py:93-98` | Model or transport failure. Re-submit with a **new** `idempotency_key`. |
| `worker_failed` | `inference_failed` | retryable | `errors.py:51-58` | One fan-out branch failed; others may still commit. |
| `internal` | `internal` | terminal | `errors.py:106-111` | Unclassified. Do not retry blindly. |
| `transport_failed` | `transport_failed` | — | declared; `classify_error` never emits it | Not produced by the current core. |

Wire-only codes, not derived from an `ErrorKind`: `invalid_request` (`sdk.py:175`, `sdk.py:349`, unknown operation `sdk.py:384`), `not_found` (unknown turn id, `sdk.py:215`), `unsupported_version` (`sdk.py:340`), `session_not_found` (declared at `protocol.py:27`; never emitted — there is no session registry).

The distinction that matters most: **a stale write is retryable** — the intent was valid, the board moved, and the remedy is to re-read and resubmit with the new sequence; **a rejected delta is terminal** — the payload itself was refused, and resubmitting it unchanged fails identically.

## 5. The proposal body

A caller may send exactly these fields (`state.py:56-63`):

| Field | Type | Constraint |
| --- | --- | --- |
| `op` | string | `set_fact` | `add_constraint_note` | `record_sim_result` | `set_open_question` |
| `key` | string | `^[a-z][a-z0-9_.-]{0,63}$`, in the section the op writes to (`gatekeeper.py:24-29`) |
| `value` | any JSON | Bounded: depth ≤ 12, ≤ 256 nodes, strict JSON, no non-finite floats, ≤ 4096 canonical bytes, no prose-like strings (`gatekeeper.py:82-115`) |
| `confidence` | number | 0.0–1.0, default 1.0 |
| `evidence_ref` | string | null | ≤ 256 characters |
| `expected_seq` | integer ≥ 0 | Required by the write path by default (`gatekeeper.py:83`) |

Forbidden: `source` and `agent_id`. Supplying either is rejected with `invalid_request` before the body is parsed (`sdk.py:170-178`), in both the flat and the nested spelling; any other unknown field is rejected by `DeltaProposal`'s `extra="forbid"` (`sdk.py:183-192`).

The core fills in `source` = `"agent"` (`sdk.py:180`), `agent_id` = the envelope's `agent_id` or `"agent"` when absent (`sdk.py:374`), and on commit `seq`, `applied`, and `committed_at` (`state.py:87-89`).

`record_sim_result` is available to peer callers; it is narrower for models — the model-facing `ModelDelta` omits it (`workers/common.py:15-18`).

```json
{
  "op": "set_fact",
  "key": "latency_budget",
  "value": {"target_ms": 250, "p99_ms": 400},
  "confidence": 0.8,
  "evidence_ref": "run-042",
  "expected_seq": 1
}
```

## 6. A worked exchange

Five messages: one turn, one successful peer write, one stale write. Every payload is real JSON.

**M1 — request, `submit_turn`.** The turn starts against board sequence 0.

```json
{
  "v": "1",
  "id": "req-0001",
  "ts": "2026-12-23T17:24:03.118402+00:00",
  "kind": "request",
  "op": "submit_turn",
  "session_id": "session-alpha",
  "agent_id": "peer-1",
  "causation_id": null,
  "idempotency_key": "idem-0001",
  "payload": {"text": "Compare two edge deployment options."},
  "error": null
}
```

**R1 — response, `submit_turn`.** The turn is running; `action`/`rule` are the router's deterministic choice.

```json
{
  "v": "1",
  "id": "req-0001",
  "ts": "2026-12-23T17:24:03.190244+00:00",
  "kind": "response",
  "op": "submit_turn",
  "session_id": "session-alpha",
  "agent_id": "peer-1",
  "causation_id": "req-0001",
  "idempotency_key": null,
  "payload": {
    "turn_id": "9f2c1d7b4a6e5081c3b7d9e4f6a10b28",
    "status": "running",
    "action": "fan-out",
    "rule": "ambiguity_threshold",
    "base_seq": 0,
    "filler_phrase": null
  },
  "error": null
}
```

**M2 — request, `read_turn`.** Poll for the settled outcome. `payload`: `{"turn_id": "9f2c1d7b4a6e5081c3b7d9e4f6a10b28"}`.

**R2 — response, `read_turn`.** The fan-out turn committed one delta and produced an answer.

```json
{
  "v": "1",
  "id": "req-0002",
  "ts": "2026-12-23T17:24:06.402118+00:00",
  "kind": "response",
  "op": "read_turn",
  "session_id": "session-alpha",
  "agent_id": "peer-1",
  "causation_id": "req-0002",
  "idempotency_key": null,
  "payload": {
    "turn_id": "9f2c1d7b4a6e5081c3b7d9e4f6a10b28",
    "status": "completed",
    "answer": "Option A keeps the hot path local and adds a cloud fallback.",
    "committed": [
      {
        "source": "fanout",
        "agent_id": "architect",
        "op": "set_fact",
        "key": "option_a",
        "value": "local hot path",
        "confidence": 0.7,
        "evidence_ref": null,
        "expected_seq": 0,
        "seq": 1,
        "applied": true,
        "committed_at": "2026-12-23T17:24:05.881203+00:00"
      }
    ],
    "errors": [],
    "final_seq": 1
  },
  "error": null
}
```

**M3 — request, `read_state`.** The peer reads the board and learns the current sequence is 1.

**R3 — response, `read_state`.** `payload`:

```json
{
  "session_id": "session-alpha",
  "seq": 1,
  "mission": {
    "goal": "Choose an edge deployment for the pilot.",
    "constraints": ["No host code execution."],
    "success_criteria": ["One committed recommendation."]
  },
  "facts": {"option_a": "local hot path"},
  "sim_results": {},
  "open_questions": {},
  "notes": {},
  "history": [
    {
      "source": "fanout",
      "agent_id": "architect",
      "op": "set_fact",
      "key": "option_a",
      "value": "local hot path",
      "confidence": 0.7,
      "evidence_ref": null,
      "expected_seq": 0,
      "seq": 1,
      "applied": true,
      "committed_at": "2026-12-23T17:24:05.881203+00:00"
    }
  ],
  "complete": true
}
```

**M4 — request, `propose_delta`** (nested spelling), with `expected_seq` 1.

```json
{
  "v": "1",
  "id": "req-0004",
  "ts": "2026-12-23T17:24:07.115902+00:00",
  "kind": "request",
  "op": "propose_delta",
  "session_id": "session-alpha",
  "agent_id": "peer-1",
  "causation_id": null,
  "idempotency_key": null,
  "payload": {
    "proposal": {
      "op": "set_fact",
      "key": "latency_budget",
      "value": {"target_ms": 250, "p99_ms": 400},
      "confidence": 0.8,
      "evidence_ref": "run-042",
      "expected_seq": 1
    }
  },
  "error": null
}
```

**R4 — response, `propose_delta` (committed).**

```json
{
  "v": "1",
  "id": "req-0004",
  "ts": "2026-12-23T17:24:07.221744+00:00",
  "kind": "response",
  "op": "propose_delta",
  "session_id": "session-alpha",
  "agent_id": "peer-1",
  "causation_id": "req-0004",
  "idempotency_key": null,
  "payload": {
    "status": "committed",
    "seq": 2,
    "applied": true,
    "delta": {
      "source": "agent",
      "agent_id": "peer-1",
      "op": "set_fact",
      "key": "latency_budget",
      "value": {"target_ms": 250, "p99_ms": 400},
      "confidence": 0.8,
      "evidence_ref": "run-042",
      "expected_seq": 1,
      "seq": 2,
      "applied": true,
      "committed_at": "2026-12-23T17:24:07.220901+00:00"
    },
    "error": null
  },
  "error": null
}
```

**M5 — request, `propose_delta`** with the now-stale `expected_seq` 1. The board is at 2.

**R5 — response, `propose_delta` (rejected — stale write).** A **response** envelope; the failure is inside the payload.

```json
{
  "v": "1",
  "id": "req-0005",
  "ts": "2026-12-23T17:24:08.004417+00:00",
  "kind": "response",
  "op": "propose_delta",
  "session_id": "session-alpha",
  "agent_id": "peer-1",
  "causation_id": "req-0005",
  "idempotency_key": null,
  "payload": {
    "status": "rejected",
    "seq": null,
    "applied": null,
    "delta": null,
    "error": {
      "code": "stale_seq",
      "retryable": "retryable",
      "message": "Rejected stale delta 'latency_budget': expected board seq 1, current seq 2.",
      "details": {},
      "current_seq": 2
    }
  },
  "error": null
}
```

The client's next move: re-read (`read_state` or `read_diff`) and resubmit the identical body with `expected_seq: 2`.

No `event` envelope appears here. The protocol declares `kind: "event"` (`protocol.py:66`), but no code path emits one; turn completion is observed by polling `read_turn`.

## 7. Portability rules — what MUST NOT appear in the protocol

- **No Python exception objects.** Failures cross as `WireError` data (`protocol.py:46-55`). A Go or Rust client cannot catch a Python exception type, so it must branch on `code`.
- **No asyncio tasks or coroutines.** `submit_turn` returns a `turn_id` and `"running"`; the background task (`engine.py:84`) stays in the core. A client never awaits a coroutine handle.
- **No thread locks or lock semantics.** The Gatekeeper's `RLock` is in-process (`gatekeeper.py:66`). Two processes with their own Gatekeeper over one board are unordered and unguaranteed.
- **No live model instances.** No model handle, provider object, or client object crosses the boundary.
- **No enum class identity.** Use the string values: `"agent"`, `"local"`, `"stale_seq"`, `"retryable"`. The enums are `StrEnum` subclasses (`protocol.py:23`, `state.py:13`); class identity does not exist outside Python.
- **No datetime objects.** Timestamps are ISO-8601 strings: `ts` (`protocol.py:65`), `committed_at` (`state.py:89`).
- **No filesystem paths.** Snapshot storage is core configuration; no field carries a path.
- **No floating-point non-finite values.** JSON has no `NaN` or `Infinity`; the write path rejects them (`gatekeeper.py:105`). A client must never emit them.
- **No implicit ordering between concurrent writers.** Within one batch the order is proposal order (`gatekeeper.py:168`); across callers, only the Gatekeeper's sequence number orders them. A client must not assume its proposal applies in the order it was sent.

## 8. The tool surface

`PlatoSDK.tool_specs()` (`sdk.py:152-258`) returns the tool definitions for an MCP or function-calling front-end. The list is **generated from the SDK**; a front-end serves these definitions verbatim and must not re-derive them.

The definitions are also readable without an engine, as `platos_engine.sdk.core_tool_specs()` (`sdk.py:152`). They are a property of the core, not of a running board, so a stand-in for the core - a test double, a demo - can publish the contract the core publishes instead of a hand-written copy of it that can drift from the core without anyone noticing.

| Tool | Purpose | Input schema |
| --- | --- | --- |
| `submit_turn` | Start a turn; returns a turn id and the routing decision. | `{text: string, idempotency_key?: string|null}`, required: `text` |
| `read_state` | Read the whole authoritative board. | `{}` |
| `read_diff` | Read the bounded projection with omission counts and a completeness flag. | `{max_items_per_section?: integer ≥ 0, max_recent_deltas?: integer ≥ 0, max_chars?: integer ≥ 128}` |
| `propose_delta` | Propose one structured change to the shared blackboard. | `{op: enum, key: string, value: any, confidence?: number 0–1, evidence_ref?: string|null, expected_seq: integer ≥ 0}`, required: `op`, `key`, `value`, `expected_seq` |
| `read_turn` | Collect the settled outcome of a turn. | `{turn_id: string}`, required: `turn_id` |

Every schema sets `additionalProperties: false`. Two consequences: no `source` or `agent_id` field exists, so provenance cannot be forged through a tool call; and the tool schema is flat, so a front-end maps tool arguments into the envelope payload — nested under `proposal` or flat, both accepted (`sdk.py:404-418`).

The freshness declaration is required in the schema and required by the write path (`gatekeeper.py:83`); a proposal that omits `expected_seq` is rejected with `validation_rejected`. The two now agree. They did not once: the schema advertised it as optional while the write path failed closed without it, and the MCP sibling, built against that schema, refused to forward the field on the theory that the core assigns it. Every proposal it sent would have been rejected. The schema is the contract, and the sibling is the proof that the contract has to be checked against a real core, not only against its own tests.

## 9. Completeness and freshness guarantees

**`read_state`** returns the whole authoritative board: mission, all four sections, and the committed delta history. Its `complete` flag is always `true` (`sdk.py:129`), meaning the board sections are the authoritative whole, not a projection. It does **not** mean the history is unbounded: history is trimmed to `max_history_deltas` (default 25) at commit time (`gatekeeper.py:209`), so a long mission's earliest deltas are gone.

**`read_diff`** returns the bounded projection used to build model prompts. `complete` is true only when every omission count is zero (`sdk.py:154`). `omitted` carries one count per section plus `recent_deltas` (`state.py:165-167`), computed from the slice actually returned (`state.py:148-149`).

What `omitted` does **not** mean: the counts do not identify *which* entries were dropped, only how many. A client cannot reconstruct the dropped entries from `read_diff`; it must call `read_state`. Two further limits: sections are kept in update-recency order, so survivors are the most recently *written* keys, not the most recently created (`gatekeeper.py:152-153`); and the item limit is reduced further if the rendered JSON would exceed `max_chars` (`state.py:178-183`), so returned counts can exceed a naive limit calculation. `max_chars` is a transport safeguard, not a token count.

**Freshness.** `expected_seq` is the board sequence the caller read. The core verifies it against the live board and rejects a mismatch (`gatekeeper.py:187-190`); a proposal with no `expected_seq` is rejected by default (`gatekeeper.py:83`). A stale write commits nothing — no rebase, no retry, no partial apply (`gatekeeper.py:168-213`). `current_seq` in the error tells the caller which sequence to re-read.

## 10. Explicitly not in this version

Checked against the code as written:

- **No push, and no event stream.** `kind: "event"` is declared (`protocol.py:66`) but never emitted. Completion is polled via `read_turn`, and the board sequence is polled via `subscribe`, which says in its own answer that it polls. Nothing in the core calls a front-end back when the board changes.
- **No session registry or multi-mission addressing.** `session_id` is a label echoed on envelopes; one `PlatoSDK` instance holds one board (`sdk.py:76-88`). `session_not_found` is declared (`protocol.py:27`) and never emitted.
- **No cancellation.** No cancel operation; the engine cancels outstanding turns only at shutdown (`engine.py:167`).
- **No idempotency for `propose_delta`.** `idempotency_key` is honored by `submit_turn` alone (`sdk.py:361`).
- **No heartbeat or liveness operation.** No ping, no health, no deadline field.
- **No batch proposal.** `propose_delta` commits exactly one delta; `commit_many` (`gatekeeper.py:168`) is not exposed, so a peer cannot express a multi-delta atomic batch.
- **No transport mapping.** One error shape for every failure; HTTP status codes, auth, and framing belong to the sibling repositories.
- **No authentication in the protocol.** `agent_id` is asserted by the front-end and trusted by the facade (`sdk.py:374`).
- **No durable turn registry.** `read_turn` resolves turns from an in-memory dict on the SDK instance (`sdk.py:207-209`), so a turn started by one process is unknown to another.

## See also

- [Architecture](ARCHITECTURE.md) — the boundary in context.
- [Invariants](INVARIANTS.md) — the guarantees the boundary must not break.
