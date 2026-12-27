"""OpenAI-compatible LLM client (zero abstraction layer, see design D3).

A thin :mod:`httpx` wrapper around any endpoint that conforms to the OpenAI
``chat/completions`` schema (Groq, OpenRouter, Together, Gemini OpenAI-compat,
vLLM, self-hosted llama.cpp, etc.). Failures are normalised to
:class:`LLMClientError`; the Aggregator catches that error and falls back to
``narrative=None`` (design D7).
"""

from __future__ import annotations

import json
import logging
import math
import re
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

import httpx

logger = logging.getLogger(__name__)


class LLMClientError(Exception):
    """Raised when an LLM call fails (timeout, 4xx, 5xx, or response-shape mismatch).

    ``reason`` is a short category safe to show operators; ``retry_after`` is
    the provider's requested wait in seconds, when it sent a usable one.
    """

    def __init__(
        self, message: str = "", *, reason: str = "error", retry_after: float | None = None
    ) -> None:
        super().__init__(message)
        self.reason = reason
        self.retry_after = retry_after


def _retry_after_seconds(value: str | None) -> float | None:
    """Parse a ``retry-after`` header; HTTP dates and junk count as absent."""
    try:
        seconds = float(value or "")
    except ValueError:
        return None
    return seconds if math.isfinite(seconds) else None


def _normalise_error(prefix: str, exc: Exception) -> LLMClientError:
    """Turn a transport or parsing failure into a categorised LLMClientError."""
    retry_after = None
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        if status in (401, 403):
            reason = "auth"
        elif status in (404, 410):
            reason = "model_unavailable"
        elif status == 429:
            reason = "rate_limited"
            retry_after = _retry_after_seconds(exc.response.headers.get("retry-after"))
        elif status >= 500:
            reason = "server_error"
        else:
            reason = "rejected"
    elif isinstance(exc, httpx.TimeoutException):
        reason = "timeout"
    elif isinstance(exc, httpx.HTTPError):
        reason = "network"
    else:
        reason = "bad_response"
    message = re.sub(r"Bearer [A-Za-z0-9._-]+", "Bearer ***", str(exc))
    return LLMClientError(f"{prefix}: {message}", reason=reason, retry_after=retry_after)


@dataclass
class LLMClient:
    base_url: str
    model: str
    api_key: str
    timeout: float = 10.0
    #: Optional post-processor applied to every returned/yielded text piece.
    #: Kept generic (a plain callable) so the client stays domain-neutral; the
    #: web layer wires Traditional-Chinese conversion here when configured.
    output_transform: Callable[[str], str] | None = field(default=None, repr=False)
    #: Provider-specific request fields merged into every request body (e.g. a
    #: switch that turns a model's reasoning phase off). ``model``,
    #: ``messages`` and ``stream`` always come from the client.
    extra_body: dict[str, Any] = field(default_factory=dict, repr=False)
    _transport: httpx.BaseTransport | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        self.timeout = min(self.timeout, 30.0)

    def _transform(self, text: str) -> str:
        if self.output_transform is None:
            return text
        try:
            return self.output_transform(text)
        except Exception as exc:
            raise LLMClientError(
                f"LLM output conversion failed: {exc}", reason="output_conversion"
            ) from exc

    def _request_body(self, messages: list[dict], *, stream: bool) -> dict[str, Any]:
        body: dict[str, Any] = {"temperature": 0.1, **self.extra_body}
        body.pop("stream", None)
        body["model"] = self.model
        body["messages"] = messages
        if stream:
            body["stream"] = True
        return body

    def chat(self, messages: list[dict]) -> str:
        url = self.base_url.rstrip("/") + "/chat/completions"
        body = self._request_body(messages, stream=False)
        headers = {"Authorization": f"Bearer {self.api_key}"}
        try:
            with httpx.Client(transport=self._transport, timeout=self.timeout) as client:
                response = client.post(url, headers=headers, json=body)
            response.raise_for_status()
            data = response.json()
            content = data["choices"][0]["message"]["content"]
        except (httpx.HTTPError, KeyError, IndexError, ValueError, TypeError) as exc:
            raise _normalise_error("LLM call failed", exc) from exc

        if not isinstance(content, str) or not content.strip():
            raise LLMClientError("LLM returned empty response", reason="bad_response")
        return self._transform(content)

    def chat_stream(self, messages: list[dict]) -> Iterator[str]:
        """Yield answer fragments as the model produces them.

        Same request shape as :meth:`chat` plus ``stream: true``, parsing the
        OpenAI-compatible SSE frames (``data: {...}`` lines terminated by
        ``data: [DONE]``). ``timeout`` applies per read, not to the whole
        stream, so a long answer is not cut off.

        Raises :class:`LLMClientError` on transport failure or if the stream
        ends without producing any text; malformed individual frames are
        skipped rather than aborting a stream that is otherwise fine.
        """
        url = self.base_url.rstrip("/") + "/chat/completions"
        body = self._request_body(messages, stream=True)
        headers = {"Authorization": f"Bearer {self.api_key}"}
        produced = False
        try:
            with httpx.Client(transport=self._transport, timeout=self.timeout) as client:
                with client.stream("POST", url, headers=headers, json=body) as response:
                    response.raise_for_status()
                    for line in response.iter_lines():
                        line = line.strip()
                        if not line.startswith("data:"):
                            continue
                        payload = line[len("data:") :].strip()
                        if payload == "[DONE]":
                            break
                        try:
                            piece = json.loads(payload)["choices"][0]["delta"].get("content")
                        except (AttributeError, KeyError, IndexError, ValueError, TypeError):
                            continue
                        # Some models stream bare numbers as JSON numbers.
                        if isinstance(piece, (str, int, float)) and piece != "":
                            produced = True
                            yield self._transform(str(piece))
        except httpx.HTTPError as exc:
            raise _normalise_error("LLM stream failed", exc) from exc

        if not produced:
            raise LLMClientError("LLM stream produced no content", reason="bad_response")


#: Seconds a provider is tried last after failing for each reason. Reasons not
#: listed say nothing about the next request, so they start no cooldown.
_COOLDOWN_SECONDS = {
    "auth": 600.0,
    "model_unavailable": 600.0,
    "server_error": 30.0,
    "timeout": 30.0,
    "network": 30.0,
}
_RATE_LIMIT_DEFAULT_SECONDS = 60.0
_RATE_LIMIT_MIN_SECONDS = 30.0
_RATE_LIMIT_MAX_SECONDS = 3600.0


def _cooldown_seconds(exc: LLMClientError) -> float:
    if exc.reason != "rate_limited":
        return _COOLDOWN_SECONDS.get(exc.reason, 0.0)
    if exc.retry_after is None:
        return _RATE_LIMIT_DEFAULT_SECONDS
    return max(_RATE_LIMIT_MIN_SECONDS, min(exc.retry_after, _RATE_LIMIT_MAX_SECONDS))


class FallbackLLMClient:
    """Try providers in order; same ``chat`` / ``chat_stream`` as :class:`LLMClient`.

    ``providers`` are ``(role, client)`` pairs, preferred first. A provider that
    failed recently is tried after the others rather than skipped, so a cooldown
    alone never refuses a request. Each provider is tried once per call.
    """

    def __init__(
        self,
        providers: list[tuple[str, LLMClient]],
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not providers:
            raise ValueError("at least one provider is required")
        self.providers = list(providers)
        self._clock = clock
        # Guards the state below; never held while waiting on a provider.
        self._lock = threading.Lock()
        self._cooling_until: dict[str, float] = {}
        self._last_failure: dict[str, dict[str, str]] = {}
        self._active: str | None = None

    def _cooling(self, role: str) -> bool:
        return self._cooling_until.get(role, -math.inf) > self._clock()

    def _ordered(self) -> list[tuple[str, LLMClient]]:
        with self._lock:
            return sorted(self.providers, key=lambda p: self._cooling(p[0]))

    def _succeeded(self, role: str) -> None:
        with self._lock:
            self._active = role
            self._cooling_until.pop(role, None)

    def _failed(self, role: str, exc: LLMClientError) -> None:
        # The reason only: the message can carry provider URLs.
        logger.warning("LLM provider %s failed (%s)", role, exc.reason)
        with self._lock:
            self._last_failure[role] = {
                "reason": exc.reason,
                "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            }
            seconds = _cooldown_seconds(exc)
            if seconds:
                self._cooling_until[role] = self._clock() + seconds

    def chat(self, messages: list[dict]) -> str:
        error: LLMClientError | None = None
        for role, client in self._ordered():
            try:
                answer = client.chat(messages)
            except LLMClientError as exc:
                self._failed(role, exc)
                error = exc
                continue
            self._succeeded(role)
            return answer
        assert error is not None
        raise error

    def chat_stream(self, messages: list[dict]) -> Iterator[str]:
        """Stream from the first provider that produces text.

        Once text has been yielded a failure is final: continuing on another
        model would splice two different answers together.
        """
        error: LLMClientError | None = None
        for role, client in self._ordered():
            started = False
            try:
                for piece in client.chat_stream(messages):
                    started = True
                    yield piece
            except LLMClientError as exc:
                self._failed(role, exc)
                if started:
                    raise
                error = exc
                continue
            self._succeeded(role)
            return
        assert error is not None
        raise error

    def status(self) -> dict[str, Any]:
        """Provider state for health output: roles and reasons, no URLs or keys."""
        with self._lock:
            return {
                "active": self._active,
                "providers": [
                    {
                        "role": role,
                        "cooling_down": self._cooling(role),
                        "last_failure": self._last_failure.get(role),
                    }
                    for role, _ in self.providers
                ],
            }


if __name__ == "__main__":
    print("wenji.aggregate.llm — module loaded; no network call performed.")
