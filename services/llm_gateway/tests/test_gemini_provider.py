"""Gemini provider and an expert's own provider. No network (respx), made-up keys only."""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
import respx
from fastapi.testclient import TestClient
from llm_gateway import api
from llm_gateway.config import load_config, resolve_model
from llm_gateway.providers import GeminiProvider, ProviderError, get_provider

FAKE_KEY = "made-up-gemini-key-0123456789"
URL = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"verdict": {"type": "string"}},
    "required": ["verdict"],
}
MESSAGES = [{"role": "system", "content": "be brief"}, {"role": "user", "content": "why?"}]


def reply(content: str) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "choices": [{"message": {"content": content}}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 20},
        },
    )


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> Iterator[pytest.MonkeyPatch]:
    """Shared provider mock, Build on Gemini, stores in memory."""
    for name in ("REDIS_URL", "DATABASE_URL", "LLM_API_KEY", "LLM_PROVIDER_TEST"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LLM_PROVIDER", "mock")
    monkeypatch.setenv("LLM_PROVIDER_BUILD", "gemini")
    monkeypatch.setenv("GEMINI_API_KEY", FAKE_KEY)
    # A model of the shared provider must not be sent to Gemini.
    monkeypatch.setenv("LLM_MODEL", "mock-1")
    api.default_gateway.cache_clear()
    yield monkeypatch
    api.default_gateway.cache_clear()


def test_request_shape() -> None:
    with respx.mock() as mock:
        route = mock.post(URL).mock(return_value=reply('{"verdict": "x"}'))
        result = GeminiProvider(FAKE_KEY).complete("gemini-3.5-flash-lite", MESSAGES, SCHEMA)
    assert (result.text, result.input_tokens, result.output_tokens) == ('{"verdict": "x"}', 100, 20)
    request = route.calls.last.request
    body = json.loads(request.content)
    assert request.headers["authorization"] == f"Bearer {FAKE_KEY}"
    assert body["reasoning_effort"] == "minimal" and "thinking" not in body
    assert body["response_format"] == {"type": "json_object"}
    assert [m["role"] for m in body["messages"]] == ["system", "user"]
    assert body["messages"][0]["content"].startswith("be brief")
    assert '"verdict"' in body["messages"][0]["content"]


@pytest.mark.parametrize("status", [400, 401, 403])
def test_bad_key_names_the_right_setting_and_hides_the_key(status: int) -> None:
    with respx.mock() as mock:
        mock.post(URL).mock(return_value=httpx.Response(status, text=f"bad {FAKE_KEY}"))
        with pytest.raises(ProviderError, match="GEMINI_API_KEY") as info:
            GeminiProvider(FAKE_KEY).complete("m", MESSAGES, SCHEMA)
    assert FAKE_KEY not in str(info.value) and FAKE_KEY not in repr(GeminiProvider(FAKE_KEY))


def test_empty_key_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", " ")
    with pytest.raises(ValueError, match="GEMINI_API_KEY is empty"):
        get_provider("gemini")


def test_model_and_price_are_configured() -> None:
    config = load_config()
    assert resolve_model(config, "gemini", shared=False) == "gemini-3.5-flash-lite"
    cost = config.cost_usd("gemini-3.5-flash-lite", 1_000_000, 1_000_000)
    assert float(cost) == pytest.approx(2.8)


def _ask(client: TestClient, expert: str) -> dict[str, Any]:
    body = {
        "expert": expert,
        "prompt_version": "v1",
        "messages": MESSAGES,
        "json_schema": SCHEMA,
    }
    response = client.post("/complete", json=body)
    assert response.status_code == 200, response.text
    out: dict[str, Any] = response.json()
    return out


def test_only_the_build_expert_uses_gemini(env: pytest.MonkeyPatch) -> None:
    client = TestClient(api.create_app())
    with respx.mock() as mock:
        route = mock.post(URL).mock(return_value=reply('{"verdict": "x"}'))
        assert _ask(client, "build")["model"] == "gemini-3.5-flash-lite"
        assert _ask(client, "test")["model"] == "mock-1"
    assert route.call_count == 1
    health = client.get("/health").json()
    assert health == {"status": "ok", "provider": "mock", "provider_build": "gemini"}


def test_without_an_own_provider_build_uses_the_shared_one(env: pytest.MonkeyPatch) -> None:
    env.delenv("LLM_PROVIDER_BUILD")
    client = TestClient(api.create_app())
    assert _ask(client, "build")["model"] == "mock-1"
    assert client.get("/health").json() == {"status": "ok", "provider": "mock"}
