"""A shared conformance corpus for the core and the transports in front of it.

The core decides what the agent boundary means. The MCP server and the HTTP
server are transports in front of it: they carry a request to the core and
carry the core's answer back. A disagreement between the two is invisible to
either repository's own tests, because each of them talks to the core and
never to the other. The freshness declaration is the case in point: the MCP
server refused to forward it, and every proposal it sent was rejected, and
neither repository could see it.

This module holds the corpus: a set of requests with the answer each one
must get, written once, in the core, where the decisions live. A sibling
transport runs the corpus through its own path and checks the answer against
the same expectations. What differs between transports -- how a rejection is
delivered, which HTTP status it becomes -- is stated per transport. What must
not differ -- the outcome, the error code, the retryability, the payload --
is stated once.

Nothing here contacts a model, a cloud provider or a network. Every case is
deterministic and runs against an in-process board.

The corpus says nothing about a deployment, a provider or a latency. It
covers the answer, and only the answer.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import asdict, is_dataclass
from importlib import resources
from typing import Any

from platos_engine.protocol import PROTOCOL_VERSION, Envelope

#: The version of the corpus format. A transport that reads a corpus it does
#: not understand should refuse it rather than guess.
CORPUS_VERSION = "1"


class CorpusVersionError(RuntimeError):
    """Raised when a corpus is written in a format this reader does not know.

    The corpus names the answer each request must get. A reader that guesses
    at an unfamiliar format would check the answers against rules it does not
    have, and report a pass it did not earn.
    """


#: The outcome names a reply can have.
OUTCOMES = ("committed", "rejected", "ok")

#: How a reply reached the caller.
DELIVERIES = ("body", "exception")

#: The expectations a case may state, in its base block or in a transport's.
EXPECTATION_KEYS = frozenset(
    {
        "outcome",
        "delivery",
        "error_code",
        "retryable",
        "error_details_has",
        "payload_has",
        "payload_has_keys",
        "payload_lacks",
        "http_status",
        "repeat",
    }
)

_MISSING = object()


def parse_corpus(text: str) -> dict[str, Any]:
    """Return the corpus held in `text`, refusing a format this reader does not know.

    The version is checked before the cases are read. An unknown version is
    refused rather than guessed at.
    """
    corpus = json.loads(text)
    version = str(corpus.get("version", ""))
    if version != CORPUS_VERSION:
        raise CorpusVersionError(
            f"the corpus is version {version!r}; this reader understands version {CORPUS_VERSION!r}"
        )
    return corpus


def load_corpus() -> dict[str, Any]:
    """Return the corpus exactly as it is stored."""
    text = resources.files(__package__).joinpath("corpus.json").read_text(encoding="utf-8")
    return parse_corpus(text)


def gatekeeper_options(entry: dict[str, Any]) -> dict[str, Any]:
    """Return the gatekeeper configuration a case's answer assumes.

    A case that depends on a configuration states it, so a reader does not
    inherit a default by accident. An empty mapping means the core's own
    defaults.
    """
    options = entry.get("gatekeeper")
    if not isinstance(options, dict):
        return {}
    return dict(options)


def cases() -> list[dict[str, Any]]:
    """Return every case in the corpus, in the order they are written."""
    return list(load_corpus()["cases"])


def case(name: str) -> dict[str, Any]:
    """Return one case by name."""
    for entry in cases():
        if entry["name"] == name:
            return entry
    raise KeyError(name)


def expectations(entry: dict[str, Any], transport: str) -> dict[str, Any]:
    """Return the expectations of one case on one transport.

    The case states what must be the same everywhere. A transport states the
    part that is its own: how it delivers a rejection, which HTTP status a
    code becomes.

    A transport may also say that an expectation does not apply to it. A
    `null` in the transport's block removes the expectation it names, and a
    `null` for one path inside a path-keyed expectation removes that path.
    So a case whose shape genuinely differs per transport states the shape
    once, in the base, and each transport states what is different about it,
    including "not this one". Without that, the only way to write such a case
    was to leave the base empty and repeat the whole expectation per
    transport.
    """
    merged = dict(entry.get("expect", {}))
    override = entry.get("expect_by_transport", {}).get(transport, {}) or {}
    for key, value in override.items():
        if value is None:
            merged.pop(key, None)
        elif isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _merge_paths(merged[key], value)
        else:
            merged[key] = value
    return merged


def _merge_paths(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Return the base's paths with the override's paths applied.

    A path the override names with `null` is removed; a path it names with a
    value replaces the base's. The base is not modified.
    """
    merged = dict(base)
    for path, value in override.items():
        if value is None:
            merged.pop(path, None)
        else:
            merged[path] = value
    return merged


def _wire_to_dict(error: Any) -> dict[str, Any] | None:
    """Return a wire error as a plain dictionary, whatever shape it has."""
    if error is None:
        return None
    if isinstance(error, dict):
        return dict(error)
    dump = getattr(error, "model_dump", None)
    if callable(dump):
        return dict(dump(mode="json"))
    if is_dataclass(error) and not isinstance(error, type):
        return asdict(error)
    fields: dict[str, Any] = {}
    for name in ("code", "retryable", "message", "details", "current_seq"):
        if hasattr(error, name):
            fields[name] = getattr(error, name)
    return fields or None


def _reply(
    *,
    op: str | None,
    payload: dict[str, Any] | None,
    error: Any,
    delivery: str,
    http_status: int | None = None,
) -> dict[str, Any]:
    """Normalize one transport's answer into the shape the corpus checks."""
    body = dict(payload or {})
    wire = _wire_to_dict(error)
    if wire is None:
        candidate = body.get("error")
        wire = dict(candidate) if isinstance(candidate, dict) else None
    if wire is not None:
        outcome = "rejected"
    elif body.get("status") == "committed":
        outcome = "committed"
    else:
        outcome = "ok"
    return {
        "op": op,
        "outcome": outcome,
        "payload": body,
        "error": wire,
        "delivery": delivery,
        "http_status": http_status,
    }


def from_envelope(envelope: Any, *, op: str | None = None) -> dict[str, Any]:
    """Normalize an answer the core SDK returned as an envelope."""
    payload = getattr(envelope, "payload", None)
    return _reply(
        op=op or getattr(envelope, "op", None),
        payload=dict(payload) if isinstance(payload, dict) else {},
        error=getattr(envelope, "error", None),
        delivery="body",
    )


def from_tool_result(result: Any, *, op: str | None = None) -> dict[str, Any]:
    """Normalize an answer an MCP tool returned, or refused with.

    A tool that raises carries the wire error, and keeps the rejection next
    to it when the core answered with one.
    """
    if isinstance(result, BaseException):
        extra = getattr(result, "extra", None)
        kept = extra.get("result") if isinstance(extra, dict) else None
        return _reply(
            op=op,
            payload=dict(kept) if isinstance(kept, dict) else {},
            error=getattr(result, "error", None),
            delivery="exception",
        )
    body = dict(result) if isinstance(result, dict) else {}
    return _reply(op=op, payload=body, error=None, delivery="body")


def from_http_body(
    body: Any, *, http_status: int | None = None, op: str | None = None
) -> dict[str, Any]:
    """Normalize an answer the HTTP layer returned, with its status."""
    if not isinstance(body, dict):
        return _reply(op=op, payload={}, error=None, delivery="body", http_status=http_status)
    payload = body.get("payload")
    return _reply(
        op=op or body.get("op"),
        payload=dict(payload) if isinstance(payload, dict) else {},
        error=body.get("error"),
        delivery="body",
        http_status=http_status,
    )


def _lookup(container: Any, path: str) -> Any:
    """Return the value at a dotted path, or the missing marker."""
    current = container
    for part in path.split("."):
        if isinstance(current, dict):
            if part not in current:
                return _MISSING
            current = current[part]
        elif isinstance(current, list):
            try:
                index = int(part)
            except ValueError:
                return _MISSING
            if not 0 <= index < len(current):
                return _MISSING
            current = current[index]
        else:
            return _MISSING
    return current


def _check_one(reply: dict[str, Any], expected: dict[str, Any]) -> list[str]:
    """Return the failures of one reply against the expectations."""
    failures: list[str] = []
    outcome = expected.get("outcome")
    if outcome is not None and reply.get("outcome") != outcome:
        failures.append(f"the outcome is {reply.get('outcome')!r}, expected {outcome!r}")

    error = reply.get("error")
    code = expected.get("error_code")
    if code is not None:
        if not isinstance(error, dict):
            failures.append(f"no wire error was reported, expected the code {code!r}")
        elif error.get("code") != code:
            failures.append(f"the wire error code is {error.get('code')!r}, expected {code!r}")
    retryable = expected.get("retryable")
    if retryable is not None:
        if not isinstance(error, dict):
            failures.append(f"no wire error was reported, expected the retryability {retryable!r}")
        elif error.get("retryable") != retryable:
            failures.append(f"the wire error is {error.get('retryable')!r}, expected {retryable!r}")
    for key, value in (expected.get("error_details_has") or {}).items():
        if not isinstance(error, dict):
            failures.append(f"no wire error was reported, expected the details {key!r}")
            continue
        details = error.get("details") or {}
        if key not in details:
            failures.append(f"the wire error has no detail {key!r}")
        elif details[key] != value:
            failures.append(
                f"the wire error detail {key!r} is {details[key]!r}, expected {value!r}"
            )

    payload = reply.get("payload") or {}
    for path, value in (expected.get("payload_has") or {}).items():
        found = _lookup(payload, path)
        if found is _MISSING:
            failures.append(f"the payload has no {path!r}")
        elif found != value:
            failures.append(f"the payload at {path!r} is {found!r}, expected {value!r}")
    for path in expected.get("payload_has_keys") or []:
        if _lookup(payload, path) is _MISSING:
            failures.append(f"the payload has no {path!r}")
    for path in expected.get("payload_lacks") or []:
        found = _lookup(payload, path)
        # A field the core left empty is absent as far as a client is
        # concerned, so a null counts as absent here.
        if found is not _MISSING and found is not None:
            failures.append(f"the payload has {path!r}, expected it to be absent")

    status = expected.get("http_status")
    if status is not None:
        found = reply.get("http_status")
        if found is None:
            failures.append(f"no HTTP status was reported, expected {status}")
        elif found != status:
            failures.append(f"the HTTP status is {found}, expected {status}")

    delivery = expected.get("delivery")
    if delivery is not None and reply.get("delivery") != delivery:
        failures.append(
            f"the reply was delivered as {reply.get('delivery')!r}, expected {delivery!r}"
        )
    return failures


def check(replies: Any, entry: dict[str, Any], *, transport: str = "core") -> list[str]:
    """Return the failures of a case. An empty list means the case passed.

    One reply, or the list of them a case produced.
    """
    expected = expectations(entry, transport)
    reply_list = [replies] if isinstance(replies, dict) else list(replies)
    failures: list[str] = []

    repeat = expected.get("repeat")
    if isinstance(repeat, dict):
        count = int(repeat.get("count", 2))
        field = str(repeat.get("same_field", ""))
        if len(reply_list) != count:
            failures.append(f"expected {count} replies, got {len(reply_list)}")
        else:
            values = [_lookup(reply.get("payload"), field) for reply in reply_list]
            if any(value is _MISSING for value in values):
                failures.append(f"the payload has no {field!r} to compare")
            elif len({str(value) for value in values}) != 1:
                failures.append(f"the {count} replies have different {field!r} values: {values}")

    for reply in reply_list:
        failures.extend(_check_one(reply, expected))
    return failures


def request_envelope(
    op: str, arguments: dict[str, Any] | None = None, *, agent_id: str
) -> Envelope:
    """Build the request envelope for one corpus case.

    The arguments are the payload as they are written, so a transport that
    carries them in the envelope body and one that carries them in the
    envelope payload reach the core with the same request.
    """
    return Envelope(
        v=PROTOCOL_VERSION,
        id=uuid.uuid4().hex,
        kind="request",
        op=op,
        agent_id=agent_id,
        payload=dict(arguments or {}),
    )


async def run_core_case(
    sdk: Any, entry: dict[str, Any], *, agent_id: str = "conformance-agent"
) -> list[dict[str, Any]]:
    """Run one corpus case against the core SDK and return its replies.

    A prelude runs first and its answers are ignored: a case that needs a
    key to be taken already uses one. A repeated case is run as many times as
    it says, and every answer is returned.
    """
    for step in entry.get("prelude", []):
        envelope = request_envelope(str(step["op"]), step.get("arguments", {}), agent_id=agent_id)
        await sdk.dispatch(envelope)
    count = int((expectations(entry, "core").get("repeat") or {}).get("count", 1))
    replies: list[dict[str, Any]] = []
    for _ in range(count):
        envelope = request_envelope(entry["op"], entry.get("arguments", {}), agent_id=agent_id)
        response = await sdk.dispatch(envelope)
        replies.append(from_envelope(response, op=entry["op"]))
    return replies
