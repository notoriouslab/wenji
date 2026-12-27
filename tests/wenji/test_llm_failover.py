"""Provider failover: failure classification, cooldowns, streaming, env wiring."""

from __future__ import annotations

import json
import logging

import httpx
import pytest

from wenji.aggregate.llm import FallbackLLMClient, LLMClient, LLMClientError
from wenji.aggregate.provider import llm_from_env

MESSAGES = [{"role": "user", "content": "hi"}]


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class _Provider:
    """Scripted stand-in: ``error`` raises, otherwise ``pieces`` are the answer."""

    def __init__(self, name: str, log: list[str], pieces: tuple[str, ...] = ("甲", "乙")) -> None:
        self.name = name
        self.log = log
        self.pieces = pieces
        self.error: LLMClientError | None = None
        self.fail_after = 0

    def chat(self, messages: list[dict]) -> str:
        self.log.append(self.name)
        if self.error:
            raise self.error
        return self.name

    def chat_stream(self, messages: list[dict]):
        self.log.append(self.name)
        for i, piece in enumerate(self.pieces):
            if self.error and i == self.fail_after:
                raise self.error
            yield self.name + piece


@pytest.fixture
def pair():
    log: list[str] = []
    clock = _Clock()
    primary, backup = _Provider("primary", log), _Provider("backup", log)
    client = FallbackLLMClient([("primary", primary), ("backup", backup)], clock=clock)
    return client, primary, backup, log, clock


def _http_client(handler) -> LLMClient:
    return LLMClient(
        base_url="https://api.example.test/v1",
        model="m",
        api_key="secret-key",
        _transport=httpx.MockTransport(handler),
    )


def _raise(exc_type):
    def handler(request: httpx.Request) -> httpx.Response:
        raise exc_type("boom", request=request)

    return handler


def _failure(handler, *, stream: bool) -> LLMClientError:
    client = _http_client(handler)
    with pytest.raises(LLMClientError) as exc:
        if stream:
            list(client.chat_stream(MESSAGES))
        else:
            client.chat(MESSAGES)
    return exc.value


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    ("status", "reason"),
    [
        (401, "auth"),
        (403, "auth"),
        (404, "model_unavailable"),
        (410, "model_unavailable"),
        (429, "rate_limited"),
        (400, "rejected"),
        (413, "rejected"),
        (500, "server_error"),
        (503, "server_error"),
    ],
)
def test_http_status_maps_to_reason(status: int, reason: str, stream: bool) -> None:
    exc = _failure(lambda r: httpx.Response(status, json={}), stream=stream)
    assert exc.reason == reason
    assert exc.retry_after is None


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    ("exc_type", "reason"),
    [
        (httpx.ConnectTimeout, "timeout"),
        (httpx.ReadTimeout, "timeout"),
        (httpx.ConnectError, "network"),
    ],
)
def test_transport_errors_map_to_reason(exc_type, reason: str, stream: bool) -> None:
    assert _failure(_raise(exc_type), stream=stream).reason == reason


@pytest.mark.parametrize(
    "payload", [{}, {"choices": []}, {"choices": [{"message": {"content": " "}}]}]
)
def test_unusable_response_is_bad_response(payload: dict) -> None:
    assert _failure(lambda r: httpx.Response(200, json=payload), stream=False).reason == (
        "bad_response"
    )


def test_stream_without_text_is_bad_response() -> None:
    handler = lambda r: httpx.Response(200, text="data: [DONE]\n\n")  # noqa: E731
    assert _failure(handler, stream=True).reason == "bad_response"


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ("31", 31.0),
        ("2.5", 2.5),
        ("Wed, 21 Oct 2026 07:28:00 GMT", None),
        ("nan", None),
        ("inf", None),
        ("", None),
    ],
)
def test_retry_after_header(header: str, expected: float | None, stream: bool) -> None:
    exc = _failure(
        lambda r: httpx.Response(429, headers={"retry-after": header}, json={}), stream=stream
    )
    assert exc.retry_after == expected


def _sse(*deltas) -> str:
    frames = [json.dumps({"choices": [{"delta": d}]}) for d in deltas]
    return "".join(f"data: {f}\n\n" for f in [*frames, "[DONE]"])


def test_odd_stream_frames_do_not_abort_the_answer() -> None:
    body = _sse(None, "x", {"content": None}, {"content": ["?"]}, {"content": "共"}, {"content": 0})
    client = _http_client(lambda r: httpx.Response(200, text=body))
    assert list(client.chat_stream(MESSAGES)) == ["共", "0"], "numeric pieces keep their digits"


def test_stream_of_malformed_frames_reaches_the_backup() -> None:
    broken = _http_client(lambda r: httpx.Response(200, text=_sse(None)))
    client = FallbackLLMClient([("primary", broken), ("backup", _Provider("backup", []))])
    assert list(client.chat_stream(MESSAGES)) == ["backup甲", "backup乙"]


@pytest.mark.parametrize("stream", [False, True])
def test_error_text_masks_bearer_tokens(stream: bool) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("bad header Bearer secret-key", request=request)

    message = str(_failure(handler, stream=stream))
    assert "Bearer ***" in message
    assert "secret-key" not in message


@pytest.mark.parametrize("stream", [False, True])
def test_broken_output_conversion_is_a_provider_failure(stream: bool) -> None:
    """A missing conversion package must cost the answer, not the whole request."""

    def handler(request: httpx.Request) -> httpx.Response:
        if stream:
            return httpx.Response(200, text=_sse({"content": "好"}))
        return httpx.Response(200, json={"choices": [{"message": {"content": "好"}}]})

    def broken(text: str) -> str:
        raise RuntimeError("opencc is not installed")

    client = _http_client(handler)
    client.output_transform = broken
    with pytest.raises(LLMClientError, match="opencc is not installed") as exc:
        list(client.chat_stream(MESSAGES)) if stream else client.chat(MESSAGES)
    assert exc.value.reason == "output_conversion"


def test_plain_llm_client_error_has_defaults() -> None:
    exc = LLMClientError("boom")
    assert (exc.reason, exc.retry_after) == ("error", None)


@pytest.mark.parametrize(
    ("reason", "retry_after", "seconds"),
    [
        ("auth", None, 600),
        ("model_unavailable", None, 600),
        ("rate_limited", None, 60),
        ("rate_limited", 1.0, 30),
        ("rate_limited", 30.0, 30),
        ("rate_limited", 90.0, 90),
        ("rate_limited", 3600.0, 3600),
        ("rate_limited", 86400.0, 3600),
        ("server_error", None, 30),
        ("timeout", None, 30),
        ("network", None, 30),
    ],
)
def test_cooldown_moves_provider_to_the_back(pair, reason, retry_after, seconds) -> None:
    client, primary, _, log, clock = pair
    primary.error = LLMClientError("x", reason=reason, retry_after=retry_after)
    assert client.chat(MESSAGES) == "backup"
    assert log == ["primary", "backup"]

    log.clear()
    clock.now += seconds - 0.1
    client.chat(MESSAGES)
    assert log == ["backup"], "still cooling"

    log.clear()
    clock.now += 0.2
    client.chat(MESSAGES)
    assert log == ["primary", "backup"], "cooldown over"


@pytest.mark.parametrize("reason", ["rejected", "bad_response", "error"])
def test_other_failures_switch_without_cooldown(pair, reason) -> None:
    client, primary, _, log, _ = pair
    primary.error = LLMClientError("x", reason=reason)
    client.chat(MESSAGES)
    client.chat(MESSAGES)
    assert log == ["primary", "backup"] * 2


def test_both_failing_raises_the_last_error_and_tries_each_once(pair) -> None:
    client, primary, backup, log, _ = pair
    primary.error = LLMClientError("first", reason="auth")
    backup.error = LLMClientError("second", reason="rate_limited", retry_after=31.0)
    with pytest.raises(LLMClientError, match="second"):
        client.chat(MESSAGES)
    assert log == ["primary", "backup"]

    log.clear()
    with pytest.raises(LLMClientError, match="second"):
        client.chat(MESSAGES)
    assert log == ["primary", "backup"], "cooling providers are still tried, primary first"


def test_cooling_backup_is_still_tried_when_primary_fails(pair) -> None:
    client, primary, backup, log, clock = pair
    primary.error = LLMClientError("x", reason="server_error")
    backup.error = LLMClientError("x", reason="rate_limited", retry_after=600.0)
    with pytest.raises(LLMClientError):
        client.chat(MESSAGES)
    clock.now += 60
    backup.error = None
    log.clear()
    assert client.chat(MESSAGES) == "backup"
    assert log == ["primary", "backup"]


def test_success_clears_the_cooldown(pair) -> None:
    client, primary, backup, log, _ = pair
    primary.error = backup.error = LLMClientError("x", reason="auth")
    with pytest.raises(LLMClientError):
        client.chat(MESSAGES)
    primary.error = None
    assert client.chat(MESSAGES) == "primary"
    assert client.status()["providers"][0]["cooling_down"] is False


def test_stream_switches_before_first_text(pair) -> None:
    client, primary, _, log, _ = pair
    primary.error = LLMClientError("x", reason="timeout")
    assert list(client.chat_stream(MESSAGES)) == ["backup甲", "backup乙"]
    assert log == ["primary", "backup"]
    assert client.status()["active"] == "backup"


def test_stream_never_switches_after_first_text(pair) -> None:
    client, primary, _, log, _ = pair
    primary.error = LLMClientError("cut", reason="network")
    primary.fail_after = 1
    got: list[str] = []
    with pytest.raises(LLMClientError, match="cut"):
        for piece in client.chat_stream(MESSAGES):
            got.append(piece)
    assert got == ["primary甲"]
    assert log == ["primary"]
    log.clear()
    assert client.chat(MESSAGES) == "backup", "the broken stream still starts a cooldown"
    assert log == ["backup"]


def test_stream_raises_last_error_when_all_fail(pair) -> None:
    client, primary, backup, _, _ = pair
    primary.error = LLMClientError("first")
    backup.error = LLMClientError("second")
    with pytest.raises(LLMClientError, match="second"):
        list(client.chat_stream(MESSAGES))


def test_status_reports_roles_and_reasons_only(pair) -> None:
    client, primary, _, _, _ = pair
    assert client.status() == {
        "active": None,
        "providers": [
            {"role": "primary", "cooling_down": False, "last_failure": None},
            {"role": "backup", "cooling_down": False, "last_failure": None},
        ],
    }
    primary.error = LLMClientError("https://secret.test Bearer abc", reason="model_unavailable")
    client.chat(MESSAGES)
    status = client.status()
    assert status["active"] == "backup"
    first = status["providers"][0]
    assert first["cooling_down"] is True
    assert first["last_failure"]["reason"] == "model_unavailable"
    assert first["last_failure"]["at"].endswith("+00:00")
    assert "secret" not in json.dumps(status)


PRIMARY = {
    "WENJI_LLM_BASE_URL": "https://primary.example.test/v1",
    "WENJI_LLM_API_KEY": "primary-key",
    "WENJI_LLM_MODEL": "primary-model",
}
BACKUP = {
    "WENJI_LLM_FALLBACK_BASE_URL": "https://backup.example.test/v1",
    "WENJI_LLM_FALLBACK_API_KEY": "backup-key",
    "WENJI_LLM_FALLBACK_MODEL": "backup-model",
}


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch):
    for name in [
        *PRIMARY,
        *BACKUP,
        "WENJI_LLM_EXTRA_BODY",
        "WENJI_LLM_FALLBACK_EXTRA_BODY",
        "WENJI_LLM_TIMEOUT",
        "WENJI_LLM_OUTPUT_S2TWP",
    ]:
        monkeypatch.delenv(name, raising=False)

    def _set(*groups: dict[str, str]) -> None:
        for group in groups:
            for name, value in group.items():
                monkeypatch.setenv(name, value)

    return _set


def _roles(client: FallbackLLMClient) -> list[str]:
    return [p["role"] for p in client.status()["providers"]]


def test_env_primary_only_has_one_provider(env) -> None:
    env(PRIMARY)
    assert _roles(llm_from_env()) == ["primary"]


def test_env_unset_or_backup_only_is_unconfigured(env) -> None:
    assert llm_from_env() is None
    env(BACKUP)
    assert llm_from_env() is None


def test_env_partial_backup_warns_without_values(env, caplog) -> None:
    env(PRIMARY, BACKUP, {"WENJI_LLM_FALLBACK_MODEL": " "})
    with caplog.at_level(logging.WARNING):
        client = llm_from_env()
    assert _roles(client) == ["primary"]
    assert "WENJI_LLM_FALLBACK_MODEL" in caplog.text
    assert "WENJI_LLM_FALLBACK_API_KEY" not in caplog.text
    assert "backup-key" not in caplog.text
    assert "backup.example.test" not in caplog.text


def test_env_disallowed_backup_url_is_ignored(env, caplog) -> None:
    env(
        PRIMARY,
        BACKUP,
        {"WENJI_LLM_FALLBACK_BASE_URL": "http://admin:hunter2@evil.example.test/v1"},
    )
    with caplog.at_level(logging.WARNING):
        client = llm_from_env()
    assert _roles(client) == ["primary"]
    assert "WENJI_LLM_FALLBACK_BASE_URL" in caplog.text
    assert "hunter2" not in caplog.text


def test_env_backup_gets_its_own_settings_and_shares_the_common_ones(env) -> None:
    env(
        PRIMARY,
        BACKUP,
        {
            "WENJI_LLM_EXTRA_BODY": '{"p": 1}',
            "WENJI_LLM_FALLBACK_EXTRA_BODY": '{"reasoning_effort": "none"}',
            "WENJI_LLM_TIMEOUT": "7",
        },
    )
    seen: dict[str, dict] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen[request.url.host] = {
            "auth": request.headers["authorization"],
            "body": json.loads(request.content),
        }
        if request.url.host.startswith("primary"):
            return httpx.Response(404, json={})
        return httpx.Response(200, json={"choices": [{"message": {"content": "備援答案"}}]})

    client = llm_from_env()
    for _, provider in client.providers:
        provider._transport = httpx.MockTransport(handler)
        assert provider.timeout == 7.0
    assert client.chat(MESSAGES) == "備援答案"
    primary, backup = seen["primary.example.test"], seen["backup.example.test"]
    assert primary["auth"] == "Bearer primary-key"
    assert backup["auth"] == "Bearer backup-key"
    assert primary["body"]["p"] == 1 and "reasoning_effort" not in primary["body"]
    assert backup["body"]["reasoning_effort"] == "none" and "p" not in backup["body"]
    assert backup["body"]["model"] == "backup-model"
