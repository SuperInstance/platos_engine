"""Prepare JSON Schema documents for provider structured-output endpoints.

OpenAI-compatible json_schema response formats in strict mode accept only a
restricted subset of JSON Schema. Two things follow for this client:

* A schema that cannot be expressed in that subset must not be sent with
  strict=True, because the provider rejects the request outright.
* The validation keywords the subset omits are still enforced locally, by the
  pydantic model that validates the response. The provider schema constrains
  the shape of the answer; the local schema constrains its values.

The rules implemented here are structural and are covered by tests. They have
**not** been validated against a live provider endpoint. See
docs/VALIDATION.md for the evidence boundary of this project.
"""

from __future__ import annotations

from typing import Any

#: Validation keywords that strict-mode endpoints reject. They are stripped
#: from the outgoing schema; the local model still enforces them.
STRICT_UNSUPPORTED_KEYWORDS = frozenset(
    {
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "minLength",
        "maxLength",
        "pattern",
        "format",
        "minItems",
        "maxItems",
        "uniqueItems",
        "multipleOf",
        "default",
        "examples",
    }
)

#: Keywords that give a schema node a type the provider can rely on.
_TYPED_KEYWORDS = ("type", "enum", "const", "anyOf", "oneOf", "$ref")


def strict_problems(schema: dict[str, Any]) -> list[str]:
    """Return the reasons this schema cannot be sent with strict=True.

    An empty list means the schema can be expressed in the strict subset.
    """
    problems: list[str] = []
    _scan(schema, problems, "#")
    return problems


def strict_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of schema reduced to the strict-mode subset."""
    return _rewrite(schema)


def prepare_schema(
    schema: dict[str, Any],
    *,
    prefer_strict: bool = True,
) -> tuple[dict[str, Any], bool]:
    """Return (schema_to_send, use_strict) for one structured request.

    When a strict schema is preferred but the schema cannot be expressed in
    the strict subset, the original schema is sent with strict=False rather
    than an invalid strict request.
    """
    if not prefer_strict:
        return schema, False
    if strict_problems(schema):
        return schema, False
    return strict_schema(schema), True


def _scan(node: Any, problems: list[str], path: str) -> None:
    if not isinstance(node, dict):
        return
    # A free-form object (a schema-valued additionalProperties) has no
    # enumerable properties, so it cannot be expressed in the strict subset.
    # It is detected here rather than in the properties branch, because such
    # a node has no properties to branch on.
    if isinstance(node.get("additionalProperties"), dict):
        problems.append(
            f"{path}: free-form object properties cannot be expressed in the strict subset"
        )
    properties = node.get("properties")
    if isinstance(properties, dict):
        if node.get("additionalProperties", True) is not False:
            problems.append(f"{path}: object does not declare additionalProperties=false")
        for name, child in properties.items():
            child_path = f"{path}/properties/{name}"
            if not isinstance(child, dict) or not any(
                keyword in child for keyword in _TYPED_KEYWORDS
            ):
                problems.append(f"{child_path}: property has no type the provider can use")
                continue
            _scan(child, problems, child_path)
    for keyword in ("items", "additionalItems"):
        child = node.get(keyword)
        if isinstance(child, dict):
            _scan(child, problems, f"{path}/{keyword}")
    for keyword in ("anyOf", "oneOf", "allOf"):
        children = node.get(keyword)
        if isinstance(children, list):
            for index, child in enumerate(children):
                _scan(child, problems, f"{path}/{keyword}/{index}")
    definitions = node.get("$defs")
    if isinstance(definitions, dict):
        for name, child in definitions.items():
            _scan(child, problems, f"{path}/$defs/{name}")


def _rewrite(node: Any) -> Any:
    if not isinstance(node, dict):
        return node
    result: dict[str, Any] = {}
    for key, value in node.items():
        if key in STRICT_UNSUPPORTED_KEYWORDS:
            continue
        if key == "properties" and isinstance(value, dict):
            result[key] = {name: _rewrite(child) for name, child in value.items()}
        elif key in ("anyOf", "oneOf", "allOf") and isinstance(value, list):
            result[key] = [_rewrite(child) for child in value]
        elif key == "$defs" and isinstance(value, dict):
            result[key] = {name: _rewrite(child) for name, child in value.items()}
        elif key in ("items", "additionalItems") and isinstance(value, dict):
            result[key] = _rewrite(value)
        else:
            result[key] = value
    properties = result.get("properties")
    if isinstance(properties, dict):
        result["required"] = list(properties.keys())
    nullable = _nullable_union(result.get("anyOf"))
    if nullable is not None:
        result.pop("anyOf")
        result["type"] = nullable
    return result


def _nullable_union(branches: Any) -> list[str] | None:
    """Return [T, "null"] when the branches are a nullable single type."""
    if not isinstance(branches, list) or len(branches) != 2:
        return None
    types: list[str] = []
    for branch in branches:
        if not isinstance(branch, dict) or set(branch) - {"type"}:
            return None
        branch_type = branch.get("type")
        if isinstance(branch_type, str):
            types.append(branch_type)
        elif isinstance(branch_type, list) and all(isinstance(item, str) for item in branch_type):
            types.extend(branch_type)
        else:
            return None
    if "null" not in types:
        return None
    remaining = [item for item in types if item != "null"]
    if len(remaining) != 1:
        return None
    return [remaining[0], "null"]
