# Validation and evidence boundary

## Reproduced baseline failures

At public baseline commit `147516f63d1178f7fb415796a5945f5d3eb6dd1d`:

- `make test` failed collection with `ModuleNotFoundError: No module named 'platos_engine'` because package modules were at repository root.
- `make loop` failed with `No module named platos_engine` for the same layout reason.
- `make lint` could not find Ruff in the original environment.
- The handoff's missing-license claim was stale: `LICENSE` already existed.

The package is now under `platos_engine/`, tests under `tests/`, and Makefile commands consistently use the selected Python interpreter through `python3 -m ...`.

## Deterministic verification

The suite covers:

- mission immutability and deterministic prefix rendering;
- strict UTF-8 JSON sizing and non-finite rejection;
- bounded state projections and omission counts;
- reserved keys, prose transcripts, invalid nested keys, depth, node, and byte limits;
- stale writes and all-or-nothing batch behavior;
- persistence failure without live-state mutation;
- concurrent writer serialization and bounded history;
- every routing precedence rule and threshold boundary;
- structured request payloads, malformed envelopes, truncation, schema failure, HTTP status, and transport failure;
- exact fan-out shared context and actual concurrent branch startup;
- partial fan-out failure and all-branch failure;
- cloud filler before worker release and no commit on worker failure;
- stale concurrent cloud turns;
- simulation argv, provenance, output caps, malformed JSON, nonzero status, timeout, unavailable Docker, and no host fallback;
- static Compose security settings and pinned CI actions;
- a real router → cloud worker → Gatekeeper → responder → `render_state_diff()` turn over mocked HTTP;
- the same vertical slice through `python3 -m platos_engine.demo`;
- recency ordering of the bounded projection, so a just-written key is retained;
- non-assignability of the mission frame;
- verbatim storage of structured section values;
- fail-closed freshness, including the explicit opt-out for unconditional writes;
- same-key conflict policies: last-write-wins, first-write-wins, and reject;
- history fidelity: a superseded proposal is recorded with `applied=False`, and replaying the applied history reproduces the board;
- preparation of provider schemas for the strict JSON Schema subset, and the strict/loose decision for each model schema.

The process tests use controlled fake subprocess handles. They do not execute generated scripts on the host. HTTP tests use `httpx.MockTransport`; `.invalid` demo endpoints are never contacted.

Run locally:

```bash
make check
make demo
```

CI runs the same deterministic checks on Python 3.11 and 3.12 without model credentials or Docker.

## Verified behaviour beyond the unit suite

Some behaviour is worth stating separately, because it was established by
running the real thing rather than by asserting it in a test. Each of these
was reproduced with the stated result, and each is reproducible.

**The route seam, with no model running.** The `inspect` and `recall` routes
were driven through the real runtime built from `configs/thor_128gb.yaml`,
with a prefix rule and no local model in reach. The turn routed to the
handler, carried no assessment — a rule decided on the turn text alone needs
none — and returned an answer. That the route completed with no model in
reach is the proof that it contacts none. The `recall` route returned a JSON
answer with its sequence, its matches, its omission counts, and a truncation
flag, and the board sequence was unchanged afterwards.

**The routes, with no model running.** The `inspect`, `recall`, `verify`,
and `memory` routes were driven through the real runtime built from
`configs/thor_128gb.yaml`, with prefix rules and no local model in reach.
Each turn routed to its handler, carried no assessment — a rule decided on
the turn text alone needs none — and returned an answer, which is the proof
that the route contacted no model. The `verify` route answered with a
verdict, the value it observed, and the sections it did not search. The
`memory` route's write went through the Gatekeeper: the note landed in the
notes section, the turn's answer reported the sequence it committed, and the
board sequence advanced by one.

**A route-written note, through a real crash.** The crash harness runs a
real turn through the memory route and dies at a chosen seam with
`os._exit`, so what is on disk is whatever the filesystem was given. A crash
before the log's `fsync` leaves the note undone; a crash after it leaves a
durable record and the restore rebuilds the board with the note, even though
no caller ever saw an answer. A crash between the log and the event log
leaves the note durable and a hole in the audit trail, and the restore
reports the hole.

Two mutations were run to prove the crash tests discriminate rather than
merely pass. Removing the write-ahead log's append made five of the crash
tests fail, and removing the audit-gap report made three of them fail. Both
mutations were reverted.

**The HTTP sibling, over a real socket, against the real core.** The server
was started against the core's own configuration and driven with ordinary
HTTP requests: a fresh proposal committed with the core-assigned provenance
(`source` = `agent`, `agent_id` = the server's identity), a proposal
declaring a stale sequence was refused with `409` and the error code
`stale_seq`, the retryability flag, and the current sequence, a forged
`source` was refused with `400` and `invalid_request`, and the envelope
endpoint returned a response envelope. No model, cloud, or container was
contacted; the router and the responder in that run were deterministic
stand-ins.

**Six defects, before and after.** Each of the six defects listed in the
design record was reproduced by running the code before the fix and again
after it. The reproduction matters more than the fix: it is what shows the
defect was real rather than suspected.

**The subscribe cursor.** A wait returns when the board advances, times out
with a bounded timeout, and reports `source` = `"polling"` in every answer,
so a client cannot mistake a poll for a push.

**A crash that really kills a process.** Three tests run a subprocess that
commits a batch and then dies at a chosen point in the write path: before the
batch reaches the log, after the batch is durable, and after the snapshot is
written. The first loses the commit, because the commit never became durable.
The second and the third keep it, because the log was made durable before the
live board was published, and a restore rebuilds the board with the committed
value even though the process that committed it died before anyone saw it.
The tests were checked against a deliberately broken write order — with the
log written after the publish — and the two crash-safety tests failed, so
they are testing the property rather than the code's shape.

None of this is evidence of a live model request, a cloud call, a cache hit,
a latency measurement, a Docker run, or hardware behavior.

## What a passing suite proves

It proves the implemented Python behavior under the tested inputs: route selection, concurrency controls, validation, commit semantics, prompt alignment, bounded process I/O, and configuration assertions. It also proves that the wheel and source distribution can be built in the validation environment.

## What it does not prove

A green suite is not evidence of:

- a live SGLang, vLLM, or cloud request;
- RadixAttention cache hits or avoided prefill;
- sub-second TTFT, flat latency, or a particular Thor memory footprint;
- Docker daemon acceptance of the Compose file on every platform;
- resistance to sandbox escape or malicious native dependencies;
- Jetson Thor, GPU, STT/TTS, or voice compatibility;
- production security, reliability, or provider schema support;
- that a live provider accepts the prepared strict-subset schema. The schema
  rules are structural and covered by tests; they have not been exercised
  against a provider endpoint.

Record those as separate, environment-scoped results with exact commits, image digests, model identifiers, configuration, and raw measurements. Preserve negative and contradictory results rather than replacing them with a later pass.
