"""Search must stay responsive while another request waits on an LLM.

Runs a real uvicorn server: ``TestClient`` gives each request its own event
loop, so it cannot show one request starving the others.
"""

from __future__ import annotations

import socket
import sqlite3
import threading
import time
from pathlib import Path

import httpx
import pytest
import uvicorn

from wenji.web.app import create_app


class _BlockingLLM:
    def __init__(self) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()

    def chat(self, messages: list[dict]) -> str:
        self.entered.set()
        assert self.release.wait(20)
        return "答案"


class _FakeSearcher:
    def search(self, query, *, axis=None, limit=10):
        return [{"article_id": "a1", "title": "t", "content_snippet": "s", "bm25_score": 1.0}]


@pytest.fixture
def server(populated_db, tmp_path: Path):
    db_path = tmp_path / "wenji.db"
    copy = sqlite3.connect(str(db_path))
    populated_db.backup(copy)
    copy.close()

    llm = _BlockingLLM()
    app = create_app(db_path=db_path, searcher=_FakeSearcher(), llm_client=llm)
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    uv = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
    thread = threading.Thread(target=uv.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not uv.started and time.monotonic() < deadline:
        time.sleep(0.02)
    assert uv.started
    try:
        yield f"http://127.0.0.1:{sock.getsockname()[1]}", llm
    finally:
        llm.release.set()
        uv.should_exit = True
        thread.join(10)
        sock.close()


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/api/ask", {"q": "因信稱義"}),
        ("/api/aggregate/concept", {"concept": "因信稱義"}),
        ("/api/aggregate/topic", {"tag": "因信稱義"}),
    ],
)
def test_search_is_served_while_llm_is_slow(server, path: str, body: dict) -> None:
    base, llm = server
    result: dict[str, httpx.Response] = {}

    def _slow() -> None:
        result["slow"] = httpx.post(base + path, json=body, timeout=30)

    worker = threading.Thread(target=_slow, daemon=True)
    worker.start()
    assert llm.entered.wait(10), "the request never reached the LLM"
    try:
        search = httpx.get(base + "/api/search", params={"q": "因信稱義"}, timeout=10)
        assert search.status_code == 200
        assert search.json()["results"]
    finally:
        llm.release.set()
        worker.join(10)
    assert result["slow"].status_code == 200
