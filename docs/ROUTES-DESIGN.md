# Routes: the verification and memory routes, and the seam they needed

**Status:** the seam changes shipped first; the two routes follow. This record
holds the contract of both routes, the reason the seam changed, and the
limits that are stated rather than implied.

## 1. What the tranche is

The route seam landed in T3 with two handlers, `inspect` and `recall`. Both
are model-free and both are read-only, so the seam had never been asked the
harder question: what happens when a route *writes*?

The two remaining routes answer that question between them:

- **`verify`** reads the authoritative board and compares one key with an
  expectation the turn supplied. It never writes.
- **`memory`** writes a durable note on the board through the Gatekeeper,
  and reads one back. It is the first route that writes.

Both live in the core. The rule in
[EXPANSION-2026-12-23.md](EXPANSION-2026-12-23.md) §5 decides it: a variant
that "shares the state model and the Gatekeeper contract and can be disabled
with no change to core semantics stays in the core as a configuration-selected
option". Both routes need only `json` and pydantic, contact no service, and
are disabled by configuration. The answer changes the moment a memory route
persists outside the board, needs a model, or needs a dependency of its own.

## 2. What the seam had to change first

### 2.1 The prefix belonged to the rule, not to the handler

`RecallHandler` stripped a prefix passed to its constructor
(`recall.py:60-63`, `_query`), while the rule that selected it carried its
own `prefix` (`routes.py:RouteRule`). The runtime installed the handler
with no arguments (`cli.py`), so the two strings could not even be set to the
same value from configuration. A deployment that renamed the rule's prefix
made the handler strip the wrong text: the rule matched, the route answered
about the command instead of about the board, and nothing said so.

The rule is now the single source of truth. `RoutingDecision` carries the
prefix the matching rule matched on, `strip_route_prefix` removes it, and the
runtime builds each handler with the prefix of the rule that selects it. A
handler's own prefix is a fallback for a route selected by a rule that does
not match on the turn text.

The match is case-sensitive, and so is the strip. The two used to disagree:
the rule matched `startswith` and the handler stripped case-insensitively.

### 2.2 The seam makes three promises of its own

The Gatekeeper checks the values a route proposes. Three further guarantees
belong to the seam, and the engine checks them before it commits:

1. **Freshness.** A route's proposal must name the sequence the route read.
   The Gatekeeper enforces this too, but the Gatekeeper's check is
   configurable (`require_expected_seq`); the seam's is not.
2. **Provenance.** A route writes only as itself: the proposal's `agent_id`
   must be the handler's name. A route cannot write as a peer, as the cloud,
   or as another route. The stamp is still the core's — the route is core code
   — but it is checked, so a handler cannot misattribute a write.
3. **Boundedness.** One route turn proposes at most eight deltas
   (`MAX_ROUTE_PROPOSALS`). The Gatekeeper bounds the size of a value; this
   bounds how much one route turn can add to the board.

### 2.3 A writing route has to be able to say what happened

A handler returns its answer before the engine commits its proposals, so a
handler that writes cannot know, when it answers, whether the write landed.
Predicting the sequence would be a guess, and the answer is what a caller
reads.

A handler may therefore implement an optional `report_outcome` method. The
engine calls it after the commit attempt, with what was committed and what
failed, and uses what it returns as the turn's answer. A handler that does
not implement it keeps its own answer, and the turn's committed deltas and
errors carry the outcome as before.

A refused route write keeps the route's answer as well. The caller sees what
was attempted *and* the reason it did not happen, instead of an empty answer
and a message.

### 2.4 A refusal names its reason

The Gatekeeper's refusals carry a machine-readable reason
(`RejectedDelta.reason`), and the event log counts them by reason, but
`classify_error` dropped it on the way to the caller. The reason, the
operation, the key, and the sequences now travel in `TurnError.details`, so
a caller branches on `details["reason"]` instead of parsing prose.

## 3. The `verify` route

### 3.1 What it checks, and what it does not

One key, at one sequence, against one expectation. It does not establish
that a recorded value is correct, it does not check any other key, and it is
not exhaustive: the history is trimmed, so the sequence of a write may be
unknown.

The name is the only thing in the answer that could be misread, so every
answer carries a note that says exactly what was and was not checked.

### 3.2 The turn

```text
verify <key>                  report what the board records
verify <key> = <expected>     compare it with an expectation
```

The prefix is the rule's. The key must match the board's key pattern
(`^[a-z][a-z0-9_.-]{0,63}$`) and must not name the mission frame; a key that
could never be written is a malformed request, not an absent one.

The expectation is JSON text. A value that is not JSON is not compared, and
not silently treated as a string: `"250"` and `250` are different values,
and the route says which one it saw.

### 3.3 The verdict

The vocabulary is closed:

| Verdict | Meaning |
| --- | --- |
| `match` | The expectation equals what the board records |
| `mismatch` | The board records a different value |
| `absent` | No section holds the key |
| `observed` | No expectation was supplied, so nothing was compared |
| `ambiguous` | More than one section holds the key, so no single value answers |
| `unknown` | No comparison was produced; a reason says why |

The reasons are closed too: `key_missing`, `invalid_key`, `reserved_key`,
`expected_missing`, `expected_not_json`, `expected_duplicate_key`,
`expected_non_finite`, `expected_too_large`, `observed_not_json`,
`observed_too_large`, `multiple_sections`.

### 3.4 The rules it keeps

- **It never writes.** The handler returns no proposals, so the single-writer
  invariant cannot be affected by it.
- **It never invents.** A value is reported exactly as the board holds it.
- **It never coerces.** Values are compared as canonical JSON, so `250` and
  `250.0` differ, and `true` and `1` differ.
- **It never claims completeness.** The answer reports the sections it
  searched, how many it did not, and whether the sequence of the write is
  known.
- **It never pays for inference.** Its answer is always present, so the turn
  never falls through to the responder.

It reads the board's sections directly, not the bounded projection: a
projection drops entries by item and character limits, so a projected read
can report a key as absent when it is recorded.

## 4. The `memory` route

### 4.1 The turn

```text
remember <key> = <text>        store the text as a string
remember <key> := <json>       store the parsed JSON value
remember <key>                 read the stored note back
```

The two separators are explicit. A value is JSON only when the turn asks for
it with `:=`, so `remember count = 250` stores the string `"250"` and
`remember count := 250` stores the number. The route never guesses which one
was meant, and it never falls back from a JSON parse failure to a string: a
value that was asked for as JSON and is not JSON is refused.

### 4.2 Where it writes

The notes section, with the board's existing note op.

A dedicated op was considered and rejected. The op vocabulary is persisted:
it appears in the write-ahead log and in the snapshots, so a new op would
make a board written by this core unreadable by an older one, and a restore
refuses rather than guesses. The same argument keeps `DeltaSource` unchanged
— the route writes as `agent`, and the audit distinguishes it by the
`agent_id` the route stamps.

Facts are not used: they are the authoritative-claim section, and they are
rendered into every prompt.

### 4.3 Its options

```yaml
routes:
  memory:
    enabled: true
    readback: true          # "remember <key>" reads the stored note
    json_values: true       # "remember <key> := <json>" stores a JSON value
```

The prefix is the rule's, as with every route. The route is disable-able, and
a disabled route is not reported as missing.

There is no size limit on the route's own account, deliberately. The
Gatekeeper bounds a value, and it audits the refusal, so a second bound in
the route would duplicate an authority and take the audit with it.

The route's answer carries the status of the note: `recorded`, `refused`, or
`read`. It is produced after the commit, because a route that writes cannot
know the outcome when it answers.

### 4.4 Its refusals

Two kinds, and they are reported differently.

A refusal the route can see by itself — a malformed key, an empty value, a
value that is asked for as JSON and is not JSON, a value with no separator —
is reported in the answer, with a reason, and nothing is proposed. It also
travels as a turn error, so a caller that only reads the errors is not
misled. Such a refusal records no event: the Gatekeeper never saw a
proposal, and only the Gatekeeper writes the audit trail.

A refusal the Gatekeeper makes — a reserved key, a value too large, a
transcript-shaped value, a stale sequence — is the Gatekeeper's refusal. It
is counted, it is recorded in the event log with its reason, and it reaches
the caller as a turn error carrying the reason.

The route never pre-validates a value the Gatekeeper would refuse. The
Gatekeeper is the authority, and a refusal it makes is one it records.

### 4.5 What it guarantees

- **It writes through the Gatekeeper.** One proposal, one delta, the same
  validation, the same freshness check, the same atomic publish.
- **It writes as itself.** The proposal is stamped `agent_id="memory"` and
  the engine refuses a route that writes as anything else.
- **It writes against the sequence it read.** A board that advanced in
  between is a stale write, and a stale write is refused rather than rebased.
- **It keeps no state of its own.** Everything it needs is on the board or in
  the configuration, so a restart loses nothing.

## 5. The crash model for a route-written memory

A route's write is an ordinary commit, so the write-ahead log's seams are its
seams: before the log, after the log, after the snapshot. A crash before the
log's `fsync` leaves the write undone; a crash after it leaves a durable
record, and the restore rebuilds the board with the note, even though no
caller ever saw an answer.

A crash window the core did not look at: the log is made durable, and the
event log is written after it. A crash between the two leaves a commit the
audit trail does not record. The restore now reads the event log and reports
the gap, because an audit trail with a hole in it should say so rather than
look complete.

The write is durable; the answer is not. There is no durable registry of
turns, so after a restart the turn is unknown, and a retry re-runs the route.
A retry writes the same key, so the board ends up with one note and the
history with two records of the same key. That is the honest shape of an
at-least-once write.

## 6. What this tranche does not build

- A memory store outside the board. There is one board, one storage
  directory, and one mission frame; a cross-session memory needs a session
  identity and a storage policy, which is a different tranche.
- A model-backed verifier, a consistency scan, an embedding store, or a
  ranking. The route is deterministic and free.
- A new op, a new section, a new `DeltaSource` member, or a wire-protocol
  operation. The persisted vocabulary and the wire are both frozen.
- Deleting a memory. The board has no delete op.
- A durable turn registry or a durable idempotency key.
- Any claim about power loss, replication, or two writers over one directory.

## 7. The evidence boundary

Everything in this record is about deterministic Python behaviour: parsing,
comparison, refusal, and the order of writes to a file. Nothing here is
evidence of a live model request, a cache hit, a latency measurement, a
Docker run, or hardware behaviour.
