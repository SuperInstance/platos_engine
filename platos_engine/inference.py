"""Small, validated OpenAI-compatible chat-completions client."""

from __future__ import annotations

import json
from typing import Any, TypeVar

import httpx
from pydantic import BaseModel, ValidationError

from platos_engine.schema import prepare_schema

ModelT = TypeVar("ModelT", bound=BaseModel)


class InferenceError(RuntimeError):
    """An inference request or response failed validation."""


class OpenAICompatibleClient:
    """Call an OpenAI-compatible endpoint without hiding provider errors."""

    def __init__(
        self,
        *,
        api_base: str,
        model: str,
        api_key: str | None = None,
        timeout_sec: float = 30.0,
        max_tokens: int = 512,
        temperature: float = 0.2,
        client: httpx.AsyncClient | None = None,
        prefer_strict_schema: bool = True,
    ) -> None:
        if not api_base.startswith(("http://", "https://")):
            raise ValueError("api_base must be an HTTP(S) URL")
        if not model or timeout_sec <= 0 or max_tokens < 1:
            raise ValueError("model, positive timeout, and positive max_tokens are required")
        self.api_base = api_base.rstrip("/")
        self.model = model
        self.api_key = api_key
        self.timeout_sec = timeout_sec
        self.max_tokens = max_tokens
        self.temperature = temperature
        self.prefer_strict_schema = prefer_strict_schema
        self._client = client
        self._owns_client = client is None

    @property
    def client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self.timeout_sec)
        return self._client

    async def __aenter__(self) -> OpenAICompatibleClient:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()

    async def complete(
        self,
        messages: list[dict[str, str]],
        *,
        schema: dict[str, Any] | None = None,
        schema_name: str = "response",
        max_tokens: int | None = None,
        temperature: float | None = None,
    ) -> str:
        request_max_tokens = self.max_tokens if max_tokens is None else max_tokens
        if request_max_tokens < 1:
            raise ValueError("max_tokens must be positive")
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "max_tokens": request_max_tokens,
            "temperature": self.temperature if temperature is None else temperature,
        }
        if schema is not None:
            prepared, use_strict = prepare_schema(
                schema,
                prefer_strict=self.prefer_strict_schema,
            )
            payload["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": schema_name,
                    "strict": use_strict,
                    "schema": prepared,
                },
            }
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        try:
            response = await self.client.post(
                f"{self.api_base}/chat/completions",
                json=payload,
                headers=headers,
                timeout=self.timeout_sec,
            )
        except httpx.HTTPError as error:
            raise InferenceError(f"inference transport failed: {type(error).__name__}") from error
        if response.status_code != 200:
            raise InferenceError(f"inference endpoint returned HTTP {response.status_code}")
        try:
            document = response.json()
            choice = document["choices"][0]
            if choice.get("finish_reason") == "length":
                raise InferenceError("structured response was truncated")
            content = choice["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError) as error:
            raise InferenceError("malformed chat-completions response") from error
        if not isinstance(content, str) or not content.strip():
            raise InferenceError("empty chat-completions content")
        return content

    async def complete_model(
        self,
        messages: list[dict[str, str]],
        model_type: type[ModelT],
        **kwargs: Any,
    ) -> ModelT:
        content = await self.complete(
            messages,
            schema=model_type.model_json_schema(),
            schema_name=model_type.__name__.lower(),
            **kwargs,
        )
        try:
            return model_type.model_validate(json.loads(content))
        except (json.JSONDecodeError, ValidationError) as error:
            raise InferenceError(f"response did not satisfy {model_type.__name__}") from error
