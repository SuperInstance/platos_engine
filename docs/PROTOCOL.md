# Protocol

The wire specification for Plato's Engine's agent boundary. A front-end in another language, another process, or another framework implements this document and interoperates with the engine without reading the Python source. The authoritative types are `platos_engine/protocol.py`; the reference implementation is `platos_engine/sdk.py`.

Line references match the working tree as written; symbol names are authoritative when line numbers drift. `platos_engine/sdk.py` was under active edit while this document was written, so prefer symbol names there.

This is a specification, not evidence. It asserts nothing about a live model request, a cloud call, a cache hit, latency, Docker execution, or hardware.

## 1. Scope and principles

The boundary exists so that a non-Python caller can start a turn, read authoritative state, propose a structured change, and collect an outcome — over any transport. There are five operations and one entry point: `submit_turn`, `read_state`, `read_diff`, `propose_delta`, `read_turn`, plus `dispatch` (`sdk.py:334`), which takes one request `Envelope` and returns one response or error `Envelope`.

The rules the boundary obeys:

1. **The Gatekeeper is the only writer.** A peer proposal commits through `Gatekeeper.commit_async` (`sdk.py:194`) — the same validation, freshness check, and atomic publish as a worker proposal (`gatekeeper.py:168`).
2. **Provenance is assigned by the core.** `source` and `agent_id` are set by the facade (`sdk.py:180-181`). A caller that supplies either is rejected with `invalid_request` (`sdk.py:170-178`).
3. **Freshness is declared by the caller and verified by the core.** The caller sends `expected_seq`; the write path requires it by default (`gatekeeper.py:83`) and rejects a mismatch (`gatekeeper.py:187`). The core never rebases and never auto-retries a stale proposal.
4. **Errors are data.** Every failure is a `WireError` carrying a code, a retryability flag, a message, and the board sequence to re-read (`protocol.py:46-55`).
5. **No implicit ordering between writers.** The only order is the dense sequence the Gatekeeper assigns.

## 2. The envelope

Every message on the boundary is an `Envelope` (`protocol.py:58-73`). Unknown fields are rejected: `extra="forbid"` (`protocol.py:61`).

| Field | Type | Required | Meaning |
| --- | --- | --- | --- |
| `v` | string | yes (defaults `"1"`) | Protocol version. Any value other than `"1"` is answered `unsupported_version` (`sdk.py:336`). |
| `id` | string | yes | Correlation id. The response reuses it verbatim (`sdk.py:394`). |
| `ts` | string | yes | ISO-8601 UTC timestamp, defaulted by the core (`protocol.py:65`). |
| `kind` | `"request"` | `"response"` | `"event"` | `"error"` | yes | Only `"request"` is accepted by `dispatch` (`sdk.py:345`). |
| `op` | string | null | no | Operation name; null on non-operation messages. |
| `session_id` | string | null | no | Logical session label. Echoed, not resolved — there is no registry. |
| `agent_id` | string | null | no | Caller identity. Becomes delta provenance for `propose_delta`. |
| `causation_id` | string | null | no | Id of the causing message. On responses and errors it equals the request `id` (`sdk.py:399`, `sdk.py:430`). |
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

A response envelope carries `kind: "response"`, `payload` = the operation's response model dumped as JSON, and `error: null` (`sdk.py:392-401`). An error envelope carries `kind: "error"`, `payload: {}`, and the `error` object (`sdk.py:421-432`). Note that `id` and `causation_id` are both the request id on the way back, so `id` is a correlation id rather than a globally unique message id.

## 3. Operations

### `submit_turn`

Request payload: `{"text": string}` (`sdk.py:359`). `idempotency_key` may also be carried in the payload (`sdk.py:361`). Response (`protocol.py:76-86`): `turn_id`, `status` (always `"running"` at submission), `action` (`local` | `phone-a-friend` | `fan-out` | `simulate`), `rule` (the threshold rule that fired), `base_seq`, `filler_phrase` (nullable string; present on cloud routes once routing has happened, `engine.py:77-82`).

The turn runs in the background. Errors: `invalid_request` for an unknown operation or a non-request envelope; `internal` for a turn that violates the engine's input limits, because `ValueError` is classified as internal (`errors.py:106-111`). Idempotent **only** with an `idempotency_key`: the facade caches the response in memory and returns the same `turn_id` (`sdk.py:99-114`). The cache is per-process and unbounded.

### `read_state`

Request payload: `{}`. Response (`protocol.py:89-102`): `session_id`, `seq`, `mission`, `facts`, `sim_results`, `open_questions`, `notes`, `history` (array of committed delta objects), `complete` (always `true`, `sdk.py:129`). Read-only; idempotent. Errors: none specific.

### `read_diff`

Request payload: optional `max_items_per_section` (default 20), `max_recent_deltas` (default 5), `max_chars` (default 12000) (`sdk.py:367-369`). Response (`protocol.py:105-114`): `seq`, `projected` (object with the keys `facts`, `sim_results`, `open_questions`, `notes`, `sdk.py:151`), `recent_deltas` (array of `{seq, source, op, key, applied}`), `omitted` (object of counts), `complete` (true only when every omission count is zero, `sdk.py:154`). Read-only; idempotent. A malformed limit raises inside `dispatch` and surfaces as `internal` (`state.py:133`).

### `propose_delta`

Request payload: the proposal body, either nested under `proposal` or carried flat — both spellings are accepted (`sdk.py:404-418`). Response (`protocol.py:117-126`): `status` (`"committed"` | `"rejected"`), `seq`, `applied`, `delta`, `error`.

A rejected delta is a **response**, not an error envelope: `status: "rejected"` with `error` populated inside the payload (`sdk.py:169-205`). Clients must branch on `payload.status`, not only on `kind`. Error codes: `invalid_request` (forged provenance or a body that fails `DeltaProposal` validation), `stale_seq`, `validation_rejected`, `conflict`. Not idempotent: the same body submitted twice commits twice, subject to the freshness check.

### `read_turn`

Request payload: `{"turn_id": string}`. Response (`protocol.py:129-139`): `turn_id`, `status` (`"completed"` | `"failed"` | `"unknown"`), `answer` (nullable), `committed` (array of delta objects), `errors` (array of `WireError`), `final_seq`. An unknown turn id returns `status: "unknown"` with a `not_found` error inside `errors` (`sdk.py:209-223`) — again a response, not an error envelope. Idempotent: it awaits the same turn and returns the same settled result.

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

`WireError` fields: `code`, `retryable`, `message`, `details` (object, default empty), `current_seq` (integer or null) (`protocol.py:51-55`). `current_seq` is the board sequence at failure time and is the number a client re-reads.

| Core `ErrorKind` (`errors.py:20-30`) | Wire code | Retryability | Produced by | Client action |
| --- | --- | --- | --- | --- |
| `stale_seq` | `stale_seq` | retryable | `errors.py:73-78` | Re-read the board, then resubmit the same body with `expected_seq` = the new `seq`. |
| `validation_rejected` | `validation_rejected` | terminal | `errors.py:86-91` | The payload was refused. Fix the body; do not resend the same bytes. |
| `conflict` | `conflict` | terminal | `errors.py:80-85` | Same-key conflict inside one batch. Change the key or the policy. |
| `route_unavailable` | `route_unavailable` | terminal | `errors.py:100-105` | The selected route is not configured (no cloud, fan-out, or sandbox). |
| `inference_failed` | `inference_failed` | retryable | `errors.py:93-98` | Transport or model failure inside the turn. Re-submit with a **new** `idempotency_key`; reusing the old key returns the cached failed turn. |
| `worker_failed` | `inference_failed` | retryable | `errors.py:51-58` | A fan-out branch failed. Other branches may still commit. |
| `internal` | `internal` | terminal | `errors.py:106-111` | Unclassified failure. Do not retry blindly. |
| `transport_failed` | `transport_failed` | — | declared, but `classify_error` never emits this kind | Not produced by the current core. |

Wire-only codes, not derived from an `ErrorKind`: `invalid_request` (`sdk.py:175`, `sdk.py:349`, unknown operation `sdk.py:384`), `not_found` (unknown turn id, `sdk.py:215`), `unsupported_version` (`sdk.py:340`), `session_not_found` (declared at `protocol.py:27`; never emitted — there is no session registry).

The distinction that matters most: **a stale write is retryable** — the caller's intent was valid, the board moved, and the remedy is to re-read and resubmit with the new sequence; **a rejected delta is terminal** — the payload itself was refused, and resubmitting it unchanged will fail identically.

## 5. The proposal body

A caller may send exactly these fields (`state.py:56-63`):

| Field | Type | Constraint |
| --- | --- | --- |
| `op` | string | `set_fact` | `add_constraint_note` | `record_sim_result` | `set_open_question` |
| `key` | string | `^[a-z][a-z0-9_.-]{0,63}$`, matching the section the op writes to (`gatekeeper.py:24-29`) |
| `value` | any JSON | Bounded: depth ≤ 12, ≤ 256 nodes, strict JSON, no non-finite floats, ≤ 4096 canonical bytes, no prose-like strings (`gatekeeper.py:82-115`) |
| `confidence` | number | 0.0–1.0, default 1.0 |
| `evidence_ref` | string | null | ≤ 256 characters |
| `expected_seq` | integer ≥ 0 | Required by the write path by default (`gatekeeper.py:83`) |

Forbidden: `source` and `agent_id`. Supplying either is rejected with `invalid_request` before the body is parsed (`sdk.py:170-178`). Any other unknown field is rejected by `DeltaProposal`'s `extra="forbid"` as `invalid_request` (`sdk.py:183-192`).

The core fills in: `source` = `"agent"` (`sdk.py:180`), `agent_id` = the envelope's `agent_id`, or `"agent"` when absent (`sdk.py:374`), and on commit `seq`, `applied`, and `committed_at` (`state.py:87-89`).

`record_sim_result` is available to peer callers. It is narrower for models: the model-facing `ModelDelta` omits it (`workers/common.py:15-18`).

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

Five messages, one turn, one successful peer write, one stale write. Every payload is real JSON.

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

**R5 — response, `propose_delta` (rejected — stale write).** This is a **response** envelope; the failure is inside the payload.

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

No `event` envelope appears in this sequence. The protocol declares `kind: "event"` (`protocol.py:66`), but no code path emits one; turn completion is observed by polling `read_turn`.

## 7. Portability rules — what MUST NOT appear in the protocol

- **No Python exception objects.** Failures cross the boundary as `WireError` data (`protocol.py:46-55`). A Go or Rust client cannot catch a Python exception type, so it must branch on `code`.
- **No asyncio tasks or coroutines.** `submit_turn` returns a `turn_id` and a status of `"running"`; the background task (`engine.py:84`) stays in the core. A client never awaits a coroutine handle.
- **No thread locks or lock semantics.** The `RLock` in the Gatekeeper is in-process (`gatekeeper.py:66`). Two processes each holding their own Gatekeeper over the same board are unordered and unguaranteed — the ordering guarantee is per instance only.
- **No live model instances.** The boundary returns plain data: no model handle, no provider object, no client object ever crosses it.
- **No enum class identity.** Use the string values: `"agent"`, `"local"`, `"stale_seq"`, `"retryable"`. The Python enums are `StrEnum` subclasses (`protocol.py:23`, `state.py:13`); their class identity does not exist outside Python.
- **No datetime objects.** Timestamps are ISO-8601 strings: `ts` (`protocol.py:65`) and `committed_at` (`state.py:89`).
- **No filesystem paths.** Snapshot storage is core configuration and is not exposed on the wire; no field carries a path.
- **No floating-point non-finite values.** JSON has no `NaN` or `Infinity`; the write path rejects them (`gatekeeper.py:105`). A client must never emit them.
- **No implicit ordering between concurrent writers.** Within one batch the order is proposal order (`gatekeeper.py:168`); across independent callers, the only order is the sequence number the Gatekeeper assigns. A client must not assume that its proposal is applied in the order it was sent.

## 8. The tool surface

`PlatoSDK.tool_specs()` (`sdk.py:233-332`) returns the tool definitions for an MCP or function-calling front-end. The list is **generated from the SDK**; a front-end must serve these definitions verbatim and must not re-derive them.

| Tool | Purpose | Input schema |
| --- | --- | --- |
| `submit_turn` | Start a turn; returns a turn id and the routing decision. | `{text: string, idempotency_key?: string|null}`, required: `text` |
| `read_state` | Read the whole authoritative board. | `{}`, no properties |
| `read_diff` | Read the bounded projection with omission counts and a completeness flag. | `{max_items_per_section?: integer ≥ 0, max_recent_deltas?: integer ≥ 0, max_chars?: integer ≥ 128}` |
| `propose_delta` | Propose one structured change to the shared blackboard. | `{op: enum, key: string, value: any, confidence?: number 0–1, evidence_ref?: string|null, expected_seq?: integer ≥ 0}`, required: `op`, `key`, `value` |
| `read_turn` | Collect the settled outcome of a turn. | `{turn_id: string}`, required: `turn_id` |

Every schema sets `additionalProperties: false`. Two consequences: the tool surface exposes no `source` or `agent_id` field, so provenance cannot be forged through a tool call; and the tool schema is flat, so a front-end maps the tool arguments into the envelope payload — either nested under `proposal` or flat, both accepted (`sdk.py:404-418`).

One caveat: the tool schema does not mark `expected_seq` required, but the write path does (`gatekeeper.py:83`). A tool call that omits it is rejected with `validation_rejected`.

## 9. Completeness and freshness guarantees

**`read_state`** returns the whole authoritative board: mission, all four sections, and the committed delta history. Its `complete` flag is always `true` (`sdk.py:129`), which means the board sections are the authoritative whole, not a projection. It does **not** mean the history is unbounded: history is trimmed to `max_history_deltas` (default 25) at commit time (`gatekeeper.py:209`), so a long mission's earliest deltas are gone from `history`.

**`read_diff`** returns the bounded projection used to build model prompts. `complete` is true only when every omission count is zero (`sdk.py:154`). `omitted` carries one count per section plus `recent_deltas` (`state.py:165-167`), computed from the slice actually returned (`state.py:148-149`).

What `omitted` does **not** mean: the counts do not identify *which* entries were dropped, only how many. A client cannot reconstruct the dropped entries from `read_diff`; it must call `read_state`. Two further limits: sections are kept in update-recency order, so the survivors are the most recently *written* keys, not the most recently created (`gatekeeper.py:152-153`); and the item limit is reduced further if the rendered JSON would exceed `max_chars` (`state.py:178-183`), so the returned counts can exceed a naive limit calculation. `max_chars` is a transport safeguard, not a token count.

**Freshness.** `expected_seq` is the board sequence the caller read. The core verifies it against the live board and rejects a mismatch (`gatekeeper.py:187-190`); a proposal with no `expected_seq` is rejected by default (`gatekeeper.py:83`). A stale write commits nothing — the core does not rebase it, does not retry it, and does not partially apply it (`gatekeeper.py:168-213`). `current_seq` in the error tells the caller which sequence to re-read.

## 10. Explicitly not in this version

Checked against the code as written:

- **No subscription or event stream.** `kind: "event"` is declared (`protocol.py:66`) but no code path emits an event envelope. Completion is polled via `read_turn`.
- **No session registry or multi-mission addressing.** `session_id` is a label echoed on envelopes; one `PlatoSDK` instance holds one board (`sdk.py:76-88`). `session_not_found` is declared (`protocol.py:27`) and never emitted.
- **No cancellation.** There is no cancel operation; the engine cancels outstanding turns only at shutdown (`engine.py:167`).
- **No idempotency for `propose_delta`.** `idempotency_key` is honored by `submit_turn` alone (`sdk.py:361`).
- **No heartbeat or liveness operation.** No ping, no health, no deadline field.
- **No batch proposal.** `propose_delta` commits exactly one delta; `commit_many` (`gatekeeper.py:168`) is not exposed on the boundary, so a peer cannot express a multi-delta atomic batch.
- **No transport mapping.** The protocol defines one error shape for every failure; HTTP status codes, auth, and transport framing belong to the sibling repositories, not to this document.
- **No authentication in the protocol.** `agent_id` is asserted by the front-end and trusted by the facade (`sdk.py:374`); the protocol itself does not verify it.
- **No durable turn registry.** `read_turn` resolves turns from an in-memory dict on the SDK instance (`sdk.py:207-209`), so a turn started by one process is unknown to another.
