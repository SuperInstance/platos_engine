# Conformance

The core decides what the agent boundary means. The MCP server and the HTTP
server are transports in front of it: they carry a request to the core and
carry the core's answer back.

A disagreement between the two is invisible to either repository's own tests,
because each of them talks to the core and never to the other. The freshness
declaration is the case in point. The MCP server refused to forward it, every
proposal it sent was rejected, and neither repository could see it, because
each one had a green suite and both were right about their own code.

This document describes the corpus that catches that class of fault: a set of
requests, and the answer each one must get, written once, here, where the
decisions live.

## What is in it

`platos_engine/conformance/corpus.json` holds the cases. Each case is a
request and the answer it must get. The corpus covers every operation the core
dispatches, including `subscribe`, which the core serves over HTTP but does
not publish as an MCP tool; a test says so, so an operation cannot be added
without a case.

```json
{
  "name": "propose_delta_rejects_a_stale_sequence",
  "op": "propose_delta",
  "arguments": {"op": "set_fact", "key": "conformance-fact", "value": 1, "expected_seq": 99},
  "expect": {
    "outcome": "rejected",
    "delivery": "body",
    "error_code": "stale_seq",
    "retryable": "retryable",
    "payload_has": {"status": "rejected"},
    "payload_lacks": ["delta"]
  },
  "expect_by_transport": {
    "mcp": {"delivery": "exception"},
    "http": {"http_status": 409}
  }
}
```

The `expect` block states what must be the same everywhere: the outcome, the
error code, the retryability, and the payload. The `expect_by_transport`
block states the part that is a transport's own: the MCP server delivers a
rejection by raising, the HTTP server turns a code into a status.

A transport may also say that an expectation does not apply to it. A `null`
in the transport's block removes the expectation it names, and a `null` for
one path inside a path-keyed expectation removes that path:

```json
{
  "name": "subscribe_reports_what_the_board_did_since_a_sequence",
  "op": "subscribe",
  "expect": {
    "outcome": "ok",
    "delivery": "body",
    "payload_has_keys": ["seq", "from_seq", "advanced", "complete"],
    "payload_has": {"source": "polling", "complete": true}
  },
  "expect_by_transport": {
    "http": {"http_status": 200},
    "mcp": {
      "outcome": "rejected",
      "delivery": "exception",
      "error_code": "invalid_request",
      "retryable": "terminal",
      "payload_has": null,
      "payload_has_keys": null
    }
  }
}
```

The MCP server has no subscription tool, so it has no payload for that case.
The shape is stated once, in the base, and the transport says what is
different about it, including "not this one". Before this, a case whose
shape differed per transport had to leave the base empty and repeat the whole
expectation for every transport.

A case that depends on a configuration states it, in a `gatekeeper` block:

```json
{"name": "propose_delta_requires_the_freshness_declaration",
 "gatekeeper": {"require_expected_seq": true}}
```

The answer to that case is true only while the freshness rule is on, and the
rule is configurable. A case that stated nothing would be checked against
whatever default the reader happened to have, which is not a fact anybody
can rely on.

Every case runs against a fresh board, so no case depends on another.

## What a transport does with it

The corpus is checked in three places: here, and in each sibling repository.

A transport runs each case through its own path, normalizes the answer, and
checks it:

```python
from platos_engine.conformance import cases, check, from_tool_result

for entry in cases():
    reply = await call_tool(sdk, entry["op"], entry.get("arguments", {}), identity=IDENTITY)
    failures = check(from_tool_result(reply, op=entry["op"]), entry, transport="mcp")
    assert not failures, f"{entry['name']}: " + "; ".join(failures)
```

The normalizers are in the core, so the three repositories agree on what a
reply means before they disagree about what it says:

- `from_envelope` for an answer the core SDK returned;
- `from_tool_result` for an answer an MCP tool returned, or refused with;
- `from_http_body` for an answer the HTTP layer returned, with its status.

## What it does not cover

The corpus covers the answer, and only the answer. No case contacts a model,
a cloud provider, a network or a container, and no case measures a latency.
A green corpus says the transports agree with the core about what a request
means. It says nothing about a deployment, a provider or a speed.

It also says nothing about a corpus in a format it does not know. The
reader refuses one: `parse_corpus` raises `CorpusVersionError` for a
version it does not understand, because a reader that guessed at an unfamiliar
format would check answers against rules it does not have and report a pass
it did not earn.
