"""Provider-specific request fields (WENJI_LLM_EXTRA_BODY) reach the wire."""

from __future__ import annotations

import json

import httpx
import pytest

from wenji.aggregate.llm import LLMClient
from wenji.web.app import _llm_client_from_env

MESSAGES = [{"role": "user", "content": "hi"}]
THINKING_OFF = {"chat_template_kwargs": {"enable_thinking": False}}


def _send(mode: str, extra: dict | None) -> dict:
    sent: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        if mode == "stream":
            frame = json.dumps({"choices": [{"delta": {"content": "ok"}}]})
            return httpx.Response(200, text=f"data: {frame}\n\ndata: [DONE]\n\n")
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    kwargs = {} if extra is None else {"extra_body": extra}
    client = LLMClient(
        base_url="https://api.example.test/v1",
        model="m",
        api_key="k",
        _transport=httpx.MockTransport(handler),
        **kwargs,
    )
    out = client.chat(MESSAGES) if mode == "chat" else "".join(client.chat_stream(MESSAGES))
    assert out == "ok"
    return sent[0]


def _baseline(mode: str) -> dict:
    body = {"model": "m", "messages": MESSAGES, "temperature": 0.1}
    return {**body, "stream": True} if mode == "stream" else body


@pytest.mark.parametrize("mode", ["chat", "stream"])
def test_request_unchanged_when_unset(mode):
    assert _send(mode, None) == _baseline(mode)


@pytest.mark.parametrize("mode", ["chat", "stream"])
def test_extra_fields_are_merged(mode):
    assert _send(mode, {**THINKING_OFF, "temperature": 0}) == {
        **_baseline(mode),
        **THINKING_OFF,
        "temperature": 0,
    }


@pytest.mark.parametrize("mode", ["chat", "stream"])
def test_core_fields_cannot_be_overridden(mode):
    extra = {"model": "other", "messages": [], "stream": mode == "chat"}
    assert _send(mode, extra) == _baseline(mode)


def test_env_reaches_web_client(monkeypatch):
    monkeypatch.setenv("WENJI_LLM_BASE_URL", "https://api.example.test/v1")
    monkeypatch.setenv("WENJI_LLM_API_KEY", "k")
    monkeypatch.setenv("WENJI_LLM_MODEL", "m")
    monkeypatch.setenv("WENJI_LLM_EXTRA_BODY", json.dumps(THINKING_OFF))
    client = _llm_client_from_env()
    assert client is not None
    assert client.extra_body == THINKING_OFF
