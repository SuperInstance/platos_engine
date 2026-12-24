# Persistence and observability — design record

**Status: a design, not an implementation.** Nothing in this document has been
built. The facts about the current behaviour were verified by reading the code
and running it; the design was produced by a design round
(`provider-0c280f/deepseek-ai/DeepSeek-V4-Pro`) and edited by the owner
against the standing constraints.

This is the write-up for tranche T4 in
[EXPANSION-2026-12-23.md](EXPANSION-2026-12-23.md). Two of the four lenses in
that round recommended it as the next structural step: it is the only candidate
that changes what a *deployment* can be, rather than what a front-end can
display.

## 1. What is persisted today

**Verified.** One mechanism exists, and it is a snapshot.

- The snapshot is a full JSON dump of the `Blackboard` model, written by
  `Gatekeeper.persist_snapshot()` (`gatekeeper.py:230`–`255`) to
  `storage_dir/blackboard.latest.json`. It carries the mission frame, the
  four sections, the trimmed history, and the sequence counter.
- It is written on every successful commit, **after** the candidate board is
  built and **before** the live board is published (`gatekeeper.py:210`–`:212`).
  That is the persist-then-publish order invariant I3 states.
- The write is a same-directory temporary file, `fsync`, and atomic
  `replace()` (`gatekeeper.py:239`–`251`), so a reader sees the whole old
  file or the whole new one, never a partial write.
- **Nothing reads it back.** No module in `platos_engine/` loads the
  snapshot; `build_runtime()` creates a fresh board from the goal string
  (`cli.py:65`). The shipped configuration sets `persist_snapshots: true`
  and `storage_dir: "./state"` (`configs/thor_128gb.yaml:27`–`28`), so a
  deployment pays the `fsync` on every commit and gets no restore.

## 2. What a crash loses

| Crash point | Disk | Memory | On restart |
| --- | --- | --- | --- |
| Before any commit | nothing persisted | empty board | total loss |
| After persist, before publish | snapshot at seq N | board at seq N−1 | disk ahead of memory; the state was never published |
| After publish | snapshot at seq N | board at seq N | total loss — nothing reads the snapshot |
| Mid-write, before `fsync` | temp file may remain | unchanged | no committed snapshot; the board starts fresh |

The second row is the crash window invariant I3 already names as a residual
(`docs/INVARIANTS.md:21`). The design below closes it with a recovery rule
instead of a caveat.

## 3. The log

One append-only file, `wal.jsonl`, one JSON object per line. Four record
types, distinguished by `type`:

```json
{"type":"proposed","seq":3,"op":"set_fact","key":"k","source":"cloud","agent_id":"cloud-1","confidence":0.9,"evidence_ref":null,"expected_seq":2,"byte_size":87,"ts":"2026-12-24T03:00:00.000000Z"}
{"type":"committed","seq":3,"op":"set_fact","key":"k","source":"cloud","agent_id":"cloud-1","applied":true,"ts":"2026-12-24T03:00:00.001000Z"}
{"type":"rejected","seq":3,"op":"set_fact","key":"goal","reason":"immutable","message":"...","expected_seq":2,"ts":"2026-12-24T03:00:00.000000Z"}
{"type":"snapshot","seq":42,"file":"blackboard.snapshot.000042.json","ts":"2026-12-24T03:05:00.000000Z"}
```

The fields that carry weight:

- **`seq`** is the sequence the Gatekeeper assigned, so the committed records
  are dense (invariant I1) and a gap is visible.
- **`applied`** on a committed record distinguishes a value that reached the
  board from a proposal superseded inside a batch under `first_write_wins`
  (invariant I12). A replay must skip the ones that are not applied, or the
  replayed board will not match the original.
- **`expected_seq`** on every record ties it to the board sequence the writer
  read, so a stale proposal is visible in the log even though it never
  committed.
- **`reason`** on a rejected record is a machine-readable category —
  `stale_seq`, `immutable`, `prose_transcript`, `oversized`,
  `deeply_nested`, `non_finite`, `non_json`, `conflict_reject` — which is
  what the rejection counters count.

The committed record does **not** carry the value. The log is for durability
and observation; the value lives in the snapshot. That keeps the log compact
and keeps a large value out of a file a tail can read.

A crash in the middle of a commit is distinguished by the ordering of the
writes: a `proposed` record with no matching `committed` record is a
proposal that was received and never completed, and is discarded on restore.

## 4. Compaction

Two triggers: the snapshot on every commit (as today), and a compaction pass
that truncates the log. The compaction pass writes in this order:

1. the new snapshot file, as a temporary;
2. `fsync` of that file;
3. atomic rename into place;
4. a `snapshot` record appended to the log;
5. `fsync` of the log;
6. truncation of the log, dropping every record at or below the snapshot's
   sequence;
7. an update of the convenience copy at `blackboard.latest.json`.

A crash at any point is recoverable: before step 3 there is no snapshot and
the whole log is replayed; between 3 and 6 the snapshot and the log agree on
everything above the snapshot's sequence; after step 6 the `snapshot` record
still marks the boundary, so a reader knows where the log starts.

The `snapshot` record is kept after truncation, precisely so that the
boundary is not lost.

## 5. Restore on startup

Restore is a load, never a write path. It runs only when persistence is
configured, so a deployment that declares no persistence behaves exactly as it
does today.

1. If a snapshot exists, load it and validate it.
2. Read the log, find the last `snapshot` record, and replay the committed
   records above that sequence, applying only those whose `applied` flag is
   true.
3. Verify that the replayed board's sequence matches the last committed
   record.

The disagreements are resolved in a fixed order, and each one is reported
rather than silently repaired:

| Disagreement | Resolution |
| --- | --- |
| The snapshot is ahead of the log | The log wins. The snapshot's extra state was persisted but never published in the crashed session. |
| The log's last line has no newline | It is a partial write. Discard it and report what was discarded. |
| The committed sequences are not dense | A commit was lost. Replay what is there, report the gap, and leave the board at the last sequence available. |
| The snapshot is corrupt | Discard it and rebuild from the log alone. |
| The log disagrees with the snapshot on state | The log wins; it is the append-only record, and the snapshot is derived. |

## 6. The event log

The event log is the log, read as events rather than as durability. The
vocabulary is `proposed`, `committed`, `rejected`, and `snapshot`, with
the fields above.

It carries **metadata only**: the code, the operation, the key, the
sequences, the provenance, the reason. It does not carry delta values, so
reading the log does not disclose the state a mission holds. A test asserts
that no value reaches it.

A consumer — for example the HTTP sibling's event stream, which polls the
board sequence today — reads the log as a tail. This is a **pull** mechanism,
like the `subscribe` operation (PR #9): the core does not push, and the log
does not change that.

## 7. The exit criterion

Measurable, in the style of the tranche table:

- A deterministic test commits N deltas, including one supersession under
  `first_write_wins` and at least one rejected proposal; destroys the
  objects; builds a new `Gatekeeper` and `Blackboard` over the same
  directory; and asserts the restored board equals the original field by
  field: the mission frame, all four sections **including key order**, the
  sequence, and the history.
- A test that corrupts or truncates the log's tail asserts that restore
  raises or reports, rather than silently dropping deltas.
- A test asserts that restore issues no inference call and appends no
  history entry, and that a restored board rejects a proposal whose
  `expected_seq` predates the restore.
- Every rejection emits exactly one event carrying the code, the operation,
  the key, the expected sequence, and the current sequence — and no value. A
  test asserts the event count equals the rejection count.
- The core's dependencies are unchanged (`pydantic`, `httpx`, `pyyaml`),
  the CI matrix is unchanged, the suite is green offline on 3.11 and 3.12,
  and a deployment with persistence off behaves exactly as today.

## 8. What this does not cover

- **Multi-process safety.** The sequence counter and the lock are per
  `Gatekeeper` instance. A log does not make two processes safe against each
  other, and this design does not claim it does.
- **Replication and backup.** The log is local. It is a durability mechanism,
  not a distributed system.
- **A durable turn registry.** The turn registry is an in-memory dict on the
  SDK instance, so a turn started by one process is unknown to another. A
  log of proposals and commits does not fix that; it would need its own
  record of turns.
- **Cost accounting.** Not part of this tranche.
