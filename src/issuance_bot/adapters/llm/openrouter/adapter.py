from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

import httpx


class OpenRouterError(RuntimeError):
    """Raised when OpenRouter returns a user-actionable error response."""


def _extract_text_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        fragments: list[str] = []
        for item in content:
            if isinstance(item, str):
                fragments.append(item)
                continue
            if isinstance(item, dict) and str(item.get("type")) == "text":
                text = item.get("text")
                if isinstance(text, str):
                    fragments.append(text)
        return "".join(fragments)
    return ""


@dataclass(slots=True)
class OpenRouterChatAdapter:
    api_key: str
    model: str
    base_url: str = "https://openrouter.ai/api/v1"
    extra_headers: dict[str, str] | None = None
    http_client: httpx.Client | None = None

    provider_name = "openrouter"

    def __post_init__(self) -> None:
        if self.http_client is None:
            self.http_client = httpx.Client(timeout=30.0)
        self.base_url = self.base_url.rstrip("/")

    def chat_completion(
        self,
        *,
        messages: list[dict[str, Any]],
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> str:
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
        }
        if temperature is not None:
            payload["temperature"] = temperature
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens

        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        if self.extra_headers:
            headers.update(self.extra_headers)

        response = self.http_client.post(
            f"{self.base_url}/chat/completions",
            headers=headers,
            content=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        )
        try:
            response_payload = response.json()
        except ValueError:
            response_payload = {"raw_text": response.text}

        if not response.is_success:
            raise OpenRouterError(
                f"OpenRouter request failed with {response.status_code}: {response_payload!r}"
            )
        if isinstance(response_payload.get("error"), dict):
            raise OpenRouterError(f"OpenRouter API error: {response_payload['error']!r}")

        choices = response_payload.get("choices")
        if not isinstance(choices, list) or not choices:
            raise OpenRouterError(f"OpenRouter response does not contain choices: {response_payload!r}")
        message = choices[0].get("message") if isinstance(choices[0], dict) else None
        if not isinstance(message, dict):
            raise OpenRouterError(f"OpenRouter choice message is invalid: {response_payload!r}")

        content = _extract_text_content(message.get("content"))
        if not content:
            raise OpenRouterError(f"OpenRouter response content is empty: {response_payload!r}")
        return content
