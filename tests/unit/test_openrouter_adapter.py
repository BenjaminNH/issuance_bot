from __future__ import annotations

import json

import httpx

from issuance_bot.adapters.llm.openrouter import OpenRouterChatAdapter, OpenRouterError


def test_openrouter_chat_adapter_calls_chat_completions_and_returns_text() -> None:
    observed: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        observed["url"] = str(request.url)
        observed["auth"] = request.headers.get("Authorization")
        observed["referer"] = request.headers.get("HTTP-Referer")
        observed["title"] = request.headers.get("X-Title")
        observed["payload"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-1",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": "这是模型返回的文本",
                        },
                    }
                ],
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    adapter = OpenRouterChatAdapter(
        api_key="sk-test-key",
        model="mimo-v2-pro",
        extra_headers={
            "HTTP-Referer": "https://localhost/issuance-bot",
            "X-Title": "issuance-bot",
        },
        http_client=client,
    )

    text = adapter.chat_completion(
        messages=[{"role": "user", "content": "你好"}],
        temperature=0.2,
        max_tokens=128,
    )

    assert text == "这是模型返回的文本"
    assert observed["url"] == "https://openrouter.ai/api/v1/chat/completions"
    assert observed["auth"] == "Bearer sk-test-key"
    assert observed["referer"] == "https://localhost/issuance-bot"
    assert observed["title"] == "issuance-bot"
    assert observed["payload"] == {
        "model": "mimo-v2-pro",
        "messages": [{"role": "user", "content": "你好"}],
        "temperature": 0.2,
        "max_tokens": 128,
    }


def test_openrouter_chat_adapter_handles_content_parts() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": [
                                {"type": "text", "text": "保单"},
                                {"type": "text", "text": "已处理"},
                            ],
                        }
                    }
                ]
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    adapter = OpenRouterChatAdapter(
        api_key="sk-test-key",
        model="mimo-v2-pro",
        base_url="https://openrouter.ai/api/v1/",
        http_client=client,
    )

    text = adapter.chat_completion(messages=[{"role": "user", "content": "状态"}])
    assert text == "保单已处理"


def test_openrouter_chat_adapter_raises_on_http_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": {"message": "Invalid API key"}})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    adapter = OpenRouterChatAdapter(
        api_key="sk-bad",
        model="mimo-v2-pro",
        http_client=client,
    )

    try:
        adapter.chat_completion(messages=[{"role": "user", "content": "hello"}])
    except OpenRouterError as exc:
        assert "401" in str(exc)
    else:
        raise AssertionError("Expected OpenRouterError for unauthorized response")
