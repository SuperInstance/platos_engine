import json

import httpx
import pytest
from pydantic import BaseModel, ConfigDict

from platos_engine.inference import InferenceError, OpenAICompatibleClient


class Result(BaseModel):
    model_config = ConfigDict(extra="forbid")

    value: int


def completion(content: object, finish_reason: str = "stop") -> dict:
    return {
        "choices": [
            {
                "message": {"content": content},
                "finish_reason": finish_reason,
            }
        ]
    }


def make_client(handler) -> tuple[OpenAICompatibleClient, httpx.AsyncClient]:
    transport = httpx.MockTransport(handler)
    http_client = httpx.AsyncClient(transport=transport)
    return (
        OpenAICompatibleClient(
            api_base="http://model.test/v1/",
            model="test-model",
            api_key="secret-key",
            client=http_client,
        ),
        http_client,
    )


async def test_structured_request_and_validated_response() -> None:
    requests = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=completion('{"value": 7}'))

    client, http_client = make_client(handler)
    try:
        result = await client.complete_model(
            [{"role": "user", "content": "test"}],
            Result,
            max_tokens=42,
            temperature=0,
        )
    finally:
        await http_client.aclose()
    assert result == Result(value=7)
    payload = json.loads(requests[0].content)
    assert requests[0].url == "http://model.test/v1/chat/completions"
    assert requests[0].headers["authorization"] == "Bearer secret-key"
    assert payload["max_tokens"] == 42
    assert payload["temperature"] == 0
    assert payload["response_format"]["json_schema"]["strict"] is True
    assert payload["response_format"]["json_schema"]["name"] == "result"


@pytest.mark.parametrize(
    "document",
    [
        {},
        {"choices": []},
        {"choices": [{"message": {}}]},
        completion(""),
        completion(None),
        completion("not-json"),
        completion('{"value": "wrong"}'),
        completion('{"value": 1, "extra": true}'),
    ],
)
async def test_malformed_or_schema_invalid_responses_are_rejected(document: dict) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=document)

    client, http_client = make_client(handler)
    try:
        with pytest.raises(InferenceError):
            await client.complete_model([], Result)
    finally:
        await http_client.aclose()


async def test_truncated_response_is_rejected() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=completion('{"value": 1', "length"))

    client, http_client = make_client(handler)
    try:
        with pytest.raises(InferenceError, match="truncated"):
            await client.complete_model([], Result)
    finally:
        await http_client.aclose()


async def test_http_error_does_not_leak_response_body() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="secret-provider-diagnostic")

    client, http_client = make_client(handler)
    try:
        with pytest.raises(InferenceError) as caught:
            await client.complete([])
    finally:
        await http_client.aclose()
    assert str(caught.value) == "inference endpoint returned HTTP 503"
    assert "secret-provider-diagnostic" not in str(caught.value)


async def test_nonpositive_per_request_token_limit_is_rejected() -> None:
    client, http_client = make_client(lambda request: httpx.Response(200))
    try:
        with pytest.raises(ValueError, match="max_tokens"):
            await client.complete([], max_tokens=0)
    finally:
        await http_client.aclose()


async def test_transport_error_is_bounded() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("secret network detail", request=request)

    client, http_client = make_client(handler)
    try:
        with pytest.raises(InferenceError) as caught:
            await client.complete([])
    finally:
        await http_client.aclose()
    assert str(caught.value) == "inference transport failed: ConnectError"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"api_base": "file:///tmp/model", "model": "m"},
        {"api_base": "http://localhost", "model": ""},
        {"api_base": "http://localhost", "model": "m", "timeout_sec": 0},
        {"api_base": "http://localhost", "model": "m", "max_tokens": 0},
    ],
)
def test_invalid_client_configuration(kwargs: dict) -> None:
    with pytest.raises(ValueError):
        OpenAICompatibleClient(**kwargs)
