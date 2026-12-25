"""A model-free verification route over the authoritative board.

The route answers one narrow question: what does the board record for this
key, and does it match the expectation the turn supplied?

It is deliberately not a truth oracle. It does not establish that a recorded
value is correct, it does not consult a model, it does not write, and it
never claims to be exhaustive. The name is the only part of the answer that
could be misread, so every answer carries a note that says exactly what was
and what was not checked.

Four rules keep it honest:

* **It never writes.** The handler returns no proposals, so the single-writer
  invariant cannot be affected by it.
* **It never invents.** A value is reported exactly as the board holds it.
* **It never coerces.** Values are compared as canonical JSON, so the string
  "250" is not the number 250, and true is not one.
* **It never claims completeness.** The answer names the sections it
  searched, how many it did not, and whether the sequence of the write is
  known.

It reads the board's sections directly rather than the bounded projection: a
projection drops entries by item and character limits, so a projected read
can report a key as absent when it is recorded.
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from typing import Any

from platos_engine.errors import ErrorKind, TurnError
from platos_engine.gatekeeper import RESERVED_MISSION_KEYS, SECTION_BY_OP
from platos_engine.router import RoutingDecision
from platos_engine.routes import RouteOutcome, strip_route_prefix
from platos_engine.state import BOARD_SECTIONS, Blackboard

#: The board's key pattern. A key that could never be written is a malformed
#: request, not an absent one.
KEY_PATTERN = re.compile(r"^[a-z][a-z0-9_.-]{0,63}$")

#: The note every answer carries, so a reader cannot mistake the verdict for
#: more than it is.
NOTE = (
    "Reads what the authoritative board records for one key as of base_seq and compares "
    "it with the expectation the turn supplied. It does not establish that the recorded "
    "value is correct, does not check any other key or section, and is not exhaustive: "
    "history is trimmed, so last_write_seq may be null."
)

#: The closed verdict vocabulary.
VERDICTS = ("match", "mismatch", "absent", "observed", "ambiguous", "unknown")

#: The closed reason vocabulary, used with the "unknown" verdict.
REASONS = (
    "key_missing",
    "invalid_key",
    "reserved_key",
    "expected_missing",
    "expected_not_json",
    "expected_duplicate_key",
    "expected_non_finite",
    "expected_too_large",
    "observed_not_json",
    "observed_too_large",
    "multiple_sections",
)


class _DuplicateKey(ValueError):
    """Raised when the expected value repeats an object key."""


def _reject_constant(name: str) -> Any:
    """Refuse the non-finite constants JSON allows by default."""
    raise ValueError(f"{name} is not a finite number")


def _parse_json(text: str) -> tuple[Any, str | None]:
    """Return the parsed value, or None and the reason it could not be read.

    A repeated object key and a non-finite number are refused rather than
    resolved silently: json.loads would keep the last of a repeated key and
    accept NaN, and both would make the comparison answer a question the
    caller did not ask.
    """

    def no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        seen: set[str] = set()
        for key, _ in pairs:
            if key in seen:
                raise _DuplicateKey(key)
            seen.add(key)
        return dict(pairs)

    try:
        value = json.loads(
            text,
            object_pairs_hook=no_duplicates,
            parse_constant=_reject_constant,
        )
    except _DuplicateKey:
        return None, "expected_duplicate_key"
    except json.JSONDecodeError:
        return None, "expected_not_json"
    except ValueError:
        return None, "expected_non_finite"
    return value, None


def _canonical(value: Any) -> str | None:
    """Return the canonical JSON text of a value, or None when it has none.

    Canonical text makes the comparison exact: object key order does not
    matter, array order does, and a value Python distinguishes but JSON does
    not comes back in its JSON form.
    """
    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
            sort_keys=True,
        )
    except (TypeError, ValueError):
        return None


def _json_type(value: Any) -> str:
    """Return the JSON type name of a value."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, dict):
        return "object"
    if isinstance(value, (list, tuple)):
        return "array"
    return "unknown"


def _split(text: str) -> tuple[str, bool, str]:
    """Return the key, whether an expectation was supplied, and its text.

    The separator is optional and is stripped only once, so a value that
    contains an equals sign keeps it.
    """
    parts = text.split(maxsplit=1)
    if not parts:
        return "", False, ""
    key = parts[0]
    tail = parts[1].strip() if len(parts) > 1 else ""
    if not tail:
        return key, False, ""
    if tail.startswith("=="):
        tail = tail[2:].strip()
    elif tail.startswith("="):
        tail = tail[1:].strip()
    return key, True, tail


class VerifyHandler:
    """A route that checks one key against an expectation, with no model call.

    The prefix is the text the selecting rule matches on, and it is stripped
    from the turn before the key is read. The rule's prefix wins; the
    handler's own prefix is only a fallback for a route selected by a rule
    that does not match on the turn text.
    """

    name = "verify"

    def __init__(
        self,
        *,
        prefix: str = "verify ",
        sections: Sequence[str] = BOARD_SECTIONS,
        max_expected_bytes: int = 4096,
        max_value_bytes: int = 4096,
    ) -> None:
        unknown = [section for section in sections if section not in BOARD_SECTIONS]
        if unknown:
            raise ValueError(f"unknown board section(s): {', '.join(sorted(unknown))}")
        if max_expected_bytes < 1 or max_value_bytes < 1:
            raise ValueError("the byte limits must be positive")
        self.prefix = prefix
        self.sections = tuple(sections)
        self.max_expected_bytes = max_expected_bytes
        self.max_value_bytes = max_value_bytes

    async def run(
        self,
        turn: str,
        snapshot: Blackboard,
        decision: RoutingDecision,
    ) -> RouteOutcome:
        """Answer with what the board records, and whether it matches."""
        text = strip_route_prefix(turn, decision, self.prefix).strip()
        key, supplied, expected_text = _split(text)
        reason = self._reason_for(key, supplied, expected_text)
        expected_value: Any = None
        if reason is None and supplied:
            expected_value, reason = _parse_json(expected_text)

        observed: list[dict[str, Any]] = []
        if reason is None:
            observed, reason = self._observed(snapshot, key)

        verdict = self._verdict(reason, supplied, observed, expected_value)
        if verdict == "ambiguous":
            reason = "multiple_sections"
        limitations: list[str] = []
        if any(entry["last_write_seq"] is None for entry in observed):
            limitations.append("history_trimmed")
        omitted_sections = len(BOARD_SECTIONS) - len(self.sections)
        payload = {
            "route": "verify",
            "key": key,
            "base_seq": snapshot.seq,
            "verdict": verdict,
            "reason": reason,
            "expected": {
                "supplied": supplied,
                "value": expected_value if reason is None else None,
                "json_type": _json_type(expected_value) if reason is None else None,
            },
            "observed": observed,
            "occurrences": len(observed),
            "comparison": "canonical_json" if verdict in ("match", "mismatch") else None,
            "limitations": limitations,
            "omitted": {"sections": omitted_sections},
            "truncated": omitted_sections > 0 or bool(limitations),
            "complete": False,
            "note": NOTE,
        }
        errors: tuple[TurnError, ...] = ()
        if verdict == "unknown":
            errors = (
                TurnError(
                    kind=ErrorKind.VALIDATION_REJECTED,
                    message=self._message(key, reason),
                    retryable=False,
                    details={"reason": reason or "", "key": key},
                ),
            )
        return RouteOutcome(
            answer=json.dumps(payload, indent=2, sort_keys=True, default=str),
            errors=errors,
        )

    def _reason_for(self, key: str, supplied: bool, expected_text: str) -> str | None:
        """Return why the request cannot be answered, or None."""
        if not key:
            return "key_missing"
        if not KEY_PATTERN.match(key):
            return "invalid_key"
        if key.lower() in RESERVED_MISSION_KEYS:
            return "reserved_key"
        if supplied and not expected_text:
            return "expected_missing"
        if supplied and len(expected_text.encode("utf-8")) > self.max_expected_bytes:
            return "expected_too_large"
        return None

    def _observed(
        self,
        snapshot: Blackboard,
        key: str,
    ) -> tuple[list[dict[str, Any]], str | None]:
        """Return where the board records the key, and why it could not."""
        found: list[dict[str, Any]] = []
        for section in self.sections:
            values = getattr(snapshot, section)
            if key not in values:
                continue
            value = values[key]
            canonical = _canonical(value)
            if canonical is None:
                return [], "observed_not_json"
            size = len(canonical.encode("utf-8"))
            if size > self.max_value_bytes:
                return [], "observed_too_large"
            found.append(self._entry(snapshot, section, key, value, size))
        return found, None

    @staticmethod
    def _entry(
        snapshot: Blackboard,
        section: str,
        key: str,
        value: Any,
        size: int,
    ) -> dict[str, Any]:
        """Return one place the board records the key."""
        writes = [
            delta
            for delta in snapshot.history
            if delta.key == key and SECTION_BY_OP.get(delta.op) == section
        ]
        last_write = writes[-1] if writes else None
        last_applied = next((delta for delta in reversed(writes) if delta.applied), None)
        return {
            "section": section,
            "value": value,
            "json_type": _json_type(value),
            "value_bytes": size,
            "last_write_seq": last_write.seq if last_write else None,
            "last_applied_seq": last_applied.seq if last_applied else None,
        }

    @staticmethod
    def _verdict(
        reason: str | None,
        supplied: bool,
        observed: list[dict[str, Any]],
        expected: Any,
    ) -> str:
        """Return the verdict, which is closed.

        The comparison is canonical JSON, so the string "250" is not the
        number 250 and true is not one.
        """
        if reason is not None:
            return "unknown"
        if not observed:
            return "absent"
        if len(observed) > 1:
            return "ambiguous"
        if not supplied:
            return "observed"
        return "match" if _canonical(observed[0]["value"]) == _canonical(expected) else "mismatch"

    @staticmethod
    def _message(key: str, reason: str | None) -> str:
        """Return the human-readable part of a refusal."""
        return {
            "key_missing": "verify needs a key: 'verify <key>' or 'verify <key> = <expected>'",
            "invalid_key": f"verify cannot look up {key!r}: a board key matches {KEY_PATTERN.pattern}",
            "reserved_key": (
                f"{key!r} names the mission frame, which is immutable and is not a data section"
            ),
            "expected_missing": "verify needs a value after the separator",
            "expected_not_json": "the expected value is not JSON",
            "expected_duplicate_key": "the expected value repeats an object key",
            "expected_non_finite": "the expected value holds a non-finite number",
            "expected_too_large": "the expected value is larger than the route's limit",
            "observed_not_json": "the recorded value is not strict JSON",
            "observed_too_large": "the recorded value is larger than the route's limit",
            "multiple_sections": f"{key!r} is recorded in more than one section",
        }.get(reason or "", "verify could not compare the key")
