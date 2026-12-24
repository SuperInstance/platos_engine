# Persistence and observability — design record

**Status: implemented.** This tranche landed; the document records what was
built, and where the implementation departed from the design it was written
from. The design was produced by a design round
(`provider-0c280f/deepseek-ai/DeepSeek-V4-Pro`) and edited by the owner
against the standing constraints.

This is the write-up for tranche T4 in
[EXPANSION-2026-12-23.md](EXPANSION-2026-12-23.md). Two of the four lenses in
that round recommended it as the next structural step: it is the only candidate
that changes what a *deployment* can be, rather than what a front-end can
display.

## 1. What was persisted before, and what a crash lost

**Verified before the work started.** One mechanism existed, and it was a
snapshot.

- The snapshot was a full JSON dump of the `Blackboard` model, written by
  `Gatekeeper.persist_snapshot()` to `storage_dir/blackboard.latest.json`.
- It was written on every successful commit, **after** the candidate board was
  built and **before** the live board was published — the persist-then-publish
  order invariant I3 states.
- The write was a same-directory temporary file, `fsync`, and atomic
  `replace()`, so a reader saw the whole old file or the whole new one.
- **Nothing read it back.** No module loaded the snapshot, and
  `build_runtime()` created a fresh board from the goal string. The shipped
  configuration enabled persistence, so a deployment paid the `fsync` on every
  commit and got no restore.

The crash matrix that followed from that: a crash before any commit lost
everything; a crash between the persist and the publish left the disk ahead of
memory; and a crash after the publish also lost everything, because nothing
read the snapshot.

## 2. The files

Three kinds of file live in the storage directory, and each has one job.

| File | Job | Truncated? |
| --- | --- | --- |
| `wal.jsonl` | The write-ahead log: one line per committed batch, carrying the values. This is what a restore rebuilds from. | Yes, by compaction |
| `events.jsonl` | The event log: one line per thing that happened, carrying metadata and **no values**. This is the audit trail. | Never |
| `blackboard.snapshot.<seq>.json` | A compaction point: the whole board at a sequence. | Old ones are pruned, the newest two kept |
| `blackboard.latest.json` | The convenience copy of the newest snapshot, under the name the runtime already used. | Rewritten |

The split between the log and the event log is deliberate. The log has to carry
the values, or a crash between snapshots would lose committed state. The event
log carries none, so an audit trail does not disclose what a mission holds —
and because it is never truncated, the audit outlives the compaction that
discards the log's committed records.

## 3. The write order

The order inside one commit is what makes a crash safe:

1. the mission frame is written to a snapshot, once, before the first commit;
2. the batch is appended to the log and made durable — **this is the commit
   point**;
3. the commit is recorded in the event log;
4. when a snapshot is due, the snapshot is written, the log is marked, and the
   log is truncated;
5. the live board is published.

A crash before step 2 leaves no trace: the commit did not happen. A crash
after step 2 leaves a durable record, and a restore rebuilds the board from
it, so the commit survives even though the live board never saw it. The log is
written before the snapshot, so the log is never behind the snapshot.

A crash *during* step 2 can leave a partial line. Because a batch is one line,
it can never leave half a batch. A restore discards the partial line and
reports it.

## 4. What the implementation changed, and why

The design could not be implemented as written. Four points changed, and the
reasons are recorded here rather than left in the diff.

**The log carries the values.** The design said a committed record holds no
value, because the value lives in the snapshot. That cannot rebuild a board:
between two snapshots the committed values would be lost, and the exit
criterion — a restore that rebuilds an identical board — could not hold. So
the log carries the value, and the event log was added as the metadata-only
record the design wanted. The property the design cared about (an audit that
discloses nothing) is kept, and it is kept more strongly, because the event
log is never truncated.

**The log's record is one line per batch.** The design had one record per
proposal, with a `proposed` record written before the commit and a `committed`
record written after it, so that a crash between the two was
distinguishable. A batch is atomic in the write path, so the log has to be
atomic per batch as well: one line per batch means a crash during the write
leaves a partial line and never half a batch. The distinction the design was
after is preserved, because a batch that never reached the log never
happened.

**The snapshot is periodic.** The design said a snapshot on every commit, as
today, plus a compaction pass that truncates the log. With a snapshot on every
commit the log would never be needed, so it would carry nothing and the
truncation would have nothing to truncate. The implementation writes a
snapshot every `snapshot_every_commits` commits (default 10), and the log
carries the commits in between.

**The mission frame is persisted before the first commit.** The design did not
cover the frame's durability. The log holds the changes and the snapshot
holds the frame, so the frame has to reach a snapshot before any commit:
otherwise a restore could not rebuild the board it was given. A restore that
finds a log but no readable snapshot refuses, rather than starting a mission
with a guessed frame.

## 5. The restore

Restore is a load and never a write path. It loads the newest readable
snapshot, then replays the log's batches above that sequence, applying only
the deltas whose `applied` flag is true — the same rule that makes a replay of
the history reproduce the board (I12).

The disagreements are resolved in a fixed order, and each one is reported
rather than silently repaired:

| Disagreement | Resolution |
| --- | --- |
| The snapshot is ahead of the log | The log wins. The snapshot's extra state was persisted but never published in the crashed session. |
| The log's last line has no newline | It is a partial write. Discard it and report what was discarded. |
| A line in the middle does not parse | Refuse the restore. The chain cannot be trusted. |
| The committed sequences are not dense | A commit was lost. Replay the contiguous prefix, stop at the gap, and report the gap. |
| The snapshot is corrupt | Discard it and try the older numbered snapshot. |
| There is a log but no readable snapshot | Refuse. The mission frame cannot be recovered. |
| The persisted goal differs from the configured one | Keep the persisted mission — a mission frame is fixed for the life of a mission — and report the difference. |

A restored board keeps update recency in its sections exactly as the live
write path does, so a key rewritten before the crash comes back at the end of
its section.

## 6. The events and the counters

The event log's vocabulary is `committed`, `rejected`, and `snapshot`.

- A `committed` event carries the sequence, the operation, the key, the
  provenance, the applied flag, and the timestamp. No value.
- A `rejected` event carries the reason, the operation, the key, the message,
  the sequence the writer read, and the sequence the board is at. No value.
- A `snapshot` event carries the sequence and the file.

Every refusal now carries a machine-readable reason — `stale_seq`,
`immutable`, `prose_transcript`, `oversized`, `deeply_nested`,
`too_many_nodes`, `non_finite`, `non_json`, `freshness_required`,
`conflict_reject` — so the counters are a count of reasons rather than a
count of prose. The durable counters are the event log's; the
Gatekeeper's `rejection_counts` are the ones since the process started.

## 7. The exit criterion, and how it is met

- A deterministic test commits a batch that includes a supersession under
  `first_write_wins` and a rejected proposal, destroys the objects, and
  asserts the restored board equals the original field by field: the mission
  frame, all four sections including key order, the sequence, and the
  history — `tests/test_persistence.py`.
- A test that truncates the log's tail asserts the partial line is discarded
  and reported; a test that writes a corrupt line asserts the restore is
  refused; a test that writes a gap asserts the gap is reported and the
  replay stops.
- A test asserts a restored board rejects a proposal whose `expected_seq`
  predates the restore.
- A test asserts every rejection emits exactly one event carrying the reason,
  the operation, the key, the expected sequence, and the current sequence, and
  no value, and that the event count equals the rejection count.
- Three tests **kill a process** — `tests/crash_writer.py` runs in a
  subprocess and exits at a chosen point in the write path — and assert what
  survived: a crash before the log loses the commit, a crash after the log
  keeps it, and a crash after the snapshot keeps it.
- The core's dependencies are unchanged (`pydantic`, `httpx`, `pyyaml`), the
  CI matrix is unchanged, the suite is green offline on 3.11 and 3.12, and a
  gatekeeper without a storage directory writes nothing at all.

## 8. What this does not cover

- **Multi-process safety.** The sequence counter and the lock are per
  `Gatekeeper` instance. A log does not make two processes safe against each
  other, and this does not claim it does.
- **Replication and backup.** The log is local. It is a durability mechanism,
  not a distributed system.
- **A durable turn registry.** The turn registry is an in-memory dict on the
  SDK instance, so a turn started by one process is unknown to another. The
  log records proposals and commits, not turns.
- **Cost accounting.** Not part of this tranche.
- **A value that Python distinguishes and JSON does not.** A tuple comes back
  from a restore in its JSON form, because the log is JSON.
