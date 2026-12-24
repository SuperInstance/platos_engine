"""Tests for provider schema preparation.

The strict subset is defined structurally here. These tests assert the rules
the client applies; they are not evidence that any live provider accepts the
resulting request. See docs/VALIDATION.md.
"""

from __future__ import annotations

import json

import httpx
from pydantic import BaseModel, ConfigDict

from platos_engine.inference import OpenAICompatibleClient
from platos_engine.router import RouterAssessment
from platos_engine.schema import (
    STRICT_UNSUPPORTED_KEYWORDS,
    prepare_schema,
    strict_problems,
    strict_schema,
)
from platos_engine.workers.common import ModelDelta


def test_router_assessment_is_strict_compatible() -> None:
    schema = RouterAssessment.model_json_schema()
    assert strict_problems(schema) == []
    prepared, use_strict = prepare_schema(schema)
    assert use_strict is True
    assert set(prepared["required"]) == set(schema["properties"])


def test_free_form_value_is_not_strict_compatible() -> None:
    schema = ModelDelta.model_json_schema()
    problems = strict_problems(schema)
    assert problems
    assert any("value" in problem for problem in problems)
    prepared, use_strict = prepare_schema(schema)
    assert use_strict is False
    assert prepared == schema, "an incompatible schema must be sent unchanged"


def test_strict_schema_strips_unsupported_validation_keywords() -> None:
    schema = RouterAssessment.model_json_schema()
    prepared = strict_schema(schema)
    rendered = json.dumps(prepared)
    for keyword in STRICT_UNSUPPORTED_KEYWORDS:
        assert f'"{keyword}"' not in rendered
    assert "minimum" not in prepared["properties"]["confidence"]


def test_strict_schema_marks_every_property_required() -> None:
    schema = {
        "type": "object",
        "additionalProperties": False,
        "properties": {"a": {"type": "string"}, "b": {"type": "number"}},
        "required": ["a"],
    }
    prepared = strict_schema(schema)
    assert prepared["required"] == ["a", "b"]


def test_strict_schema_normalizes_a_nullable_union() -> None:
    schema = {
        "type": "object",
        "additionalProperties": False,
        "properties": {"a": {"anyOf": [{"type": "string"}, {"type": "null"}]}},
        "required": ["a"],
    }
    prepared = strict_schema(schema)
    assert prepared["properties"]["a"]["type"] == ["string", "null"]
    assert "anyOf" not in prepared["properties"]["a"]


def test_an_object_without_additional_properties_false_is_a_problem() -> None:
    schema = {
        "type": "object",
        "properties": {"a": {"type": "string"}},
        "required": ["a"],
    }
    problems = strict_problems(schema)
    assert any("additionalProperties" in problem for problem in problems)


def test_an_untyped_property_is_a_problem() -> None:
    schema = {
        "type": "object",
        "additionalProperties": False,
        "properties": {"a": {"title": "A"}},
        "required": ["a"],
    }
    problems = strict_problems(schema)
    assert any("no type" in problem for problem in problems)


def test_strict_can_be_declined() -> None:
    schema = RouterAssessment.model_json_schema()
    prepared, use_strict = prepare_schema(schema, prefer_strict=False)
    assert use_strict is False
    assert prepared == schema


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")

    value: int


class _Loose(BaseModel):
    model_config = ConfigDict(extra="forbid")

    value: object


async def test_the_client_sends_strict_only_for_compatible_schemas() -> None:
    requests = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": '{"value": 1}'}, "finish_reason": "stop"}]},
        )

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = OpenAICompatibleClient(
        api_base="http://model.test/v1",
        model="test-model",
        client=http_client,
    )
    try:
        await client.complete_model([], _Strict)
        await client.complete_model([], _Loose)
    finally:
        await http_client.aclose()

    strict_payload = json.loads(requests[0].content)
    loose_payload = json.loads(requests[1].content)
    assert strict_payload["response_format"]["json_schema"]["strict"] is True
    assert loose_payload["response_format"]["json_schema"]["strict"] is False
    assert loose_payload["response_format"]["json_schema"]["schema"] == _Loose.model_json_schema()


def test_a_free_form_object_is_not_strict_compatible() -> None:
    """A schema-valued additionalProperties cannot be expressed in the subset.

    A free-form object carries no enumerable properties, so the scan that
    looked for them never reached it and the schema went out as a strict
    request that a provider would refuse.
    """
    schema = {
        "type": "object",
        "properties": {"bag": {"type": "object", "additionalProperties": {"type": "string"}}},
        "required": ["bag"],
        "additionalProperties": False,
    }
    problems = strict_problems(schema)
    assert any("free-form" in problem for problem in problems)
    prepared, use_strict = prepare_schema(schema)
    assert use_strict is False
