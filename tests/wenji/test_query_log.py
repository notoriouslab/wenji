"""Opt-in query log: storage rules, what each endpoint records, visitor notice."""

from __future__ import annotations

import json
import logging
import os
import socket
import sqlite3
import stat
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient

from wenji.aggregate.llm import LLMClientError
from wenji.core.errors import ConfigError, StartupError, WenjiError
from wenji.observability.query_log import QueryLog, load_query_log_from_env
from wenji.web import app as app_module
from wenji.web.app import create_app

START = datetime(2026, 1, 1, tzinfo=timezone.utc)


class _Now:
    def __init__(self) -> None:
        self.value = START

    def __call__(self) -> datetime:
        return self.value


def _rows(path: Path) -> list[dict]:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM query_log ORDER BY id")]
    finally:
        conn.close()


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("WENJI_QUERY_LOG_DB", "WENJI_QUERY_LOG_DAYS", "WENJI_DEMO_SOURCE"):
        monkeypatch.delenv(name, raising=False)


# --- storage ---------------------------------------------------------------


def test_row_holds_exactly_the_six_documented_fields(tmp_path: Path) -> None:
    path = tmp_path / "q.db"
    QueryLog(path, 90, now=_Now()).record("ask", "婚假幾天？", ["a", "b"], "answered")
    assert _rows(path) == [
        {
            "id": 1,
            "ts": "2026-01-01T00:00:00+00:00",
            "kind": "ask",
            "question": "婚假幾天？",
            "article_ids": '["a", "b"]',
            "outcome": "answered",
        }
    ]


def test_question_and_article_ids_are_capped(tmp_path: Path) -> None:
    path = tmp_path / "q.db"
    QueryLog(path, 90).record("search", "問" * 501, [str(i) for i in range(12)], "results")
    row = _rows(path)[0]
    assert row["question"] == "問" * 500
    assert json.loads(row["article_ids"]) == [str(i) for i in range(10)]


def test_blank_question_is_not_recorded(tmp_path: Path) -> None:
    path = tmp_path / "q.db"
    QueryLog(path, 90).record("search", "  ", [], "no_results")
    assert _rows(path) == []


@pytest.mark.skipif(os.name != "posix", reason="POSIX file modes")
def test_file_is_private_even_if_it_already_existed(tmp_path: Path) -> None:
    new, old = tmp_path / "new.db", tmp_path / "old.db"
    old.touch(mode=0o644)
    for path in (new, old):
        QueryLog(path, 90)
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_expired_rows_are_deleted_at_startup(tmp_path: Path) -> None:
    path, now = tmp_path / "q.db", _Now()
    log = QueryLog(path, 30, now=now)
    log.record("ask", "舊", [], "no_results")
    now.value += timedelta(days=1)
    log.record("ask", "新", [], "no_results")
    now.value = START + timedelta(days=30, seconds=1)
    QueryLog(path, 30, now=now)
    assert [r["question"] for r in _rows(path)] == ["新"]


def test_running_cleanup_waits_24_hours(tmp_path: Path) -> None:
    path, now = tmp_path / "q.db", _Now()
    QueryLog(path, 1, now=now).record("ask", "舊", [], "no_results")
    now.value += timedelta(hours=23)
    log = QueryLog(path, 1, now=now)
    now.value += timedelta(hours=23)
    log.record("ask", "甲", [], "no_results")
    assert [r["question"] for r in _rows(path)] == ["舊", "甲"], "expired, but not due yet"
    now.value += timedelta(hours=1)
    log.record("ask", "乙", [], "no_results")
    assert [r["question"] for r in _rows(path)] == ["甲", "乙"]


def test_failed_cleanup_is_retried_on_the_next_write(tmp_path: Path) -> None:
    path, now = tmp_path / "q.db", _Now()
    log = QueryLog(path, 1, now=now)
    log.record("ask", "舊", [], "no_results")
    now.value += timedelta(days=1, hours=1)
    reader = sqlite3.connect(path)
    reader.execute("BEGIN")
    reader.execute("SELECT * FROM query_log").fetchall()
    started = time.monotonic()
    log.record("ask", "寫不進去", [], "no_results")  # the reader blocks the commit
    assert time.monotonic() - started < 3, "a locked log must not hold up the visitor"
    reader.close()
    now.value += timedelta(minutes=1)
    log.record("ask", "新", [], "no_results")
    assert [r["question"] for r in _rows(path)] == ["新"]


def test_deleted_text_does_not_linger_in_the_file(tmp_path: Path) -> None:
    path, now = tmp_path / "q.db", _Now()
    QueryLog(path, 1, now=now).record("ask", "erase-me-please", [], "no_results")
    assert b"erase-me-please" in path.read_bytes()
    now.value += timedelta(days=2)
    QueryLog(path, 1, now=now)
    assert b"erase-me-please" not in path.read_bytes()


def test_concurrent_writes_are_all_kept(tmp_path: Path) -> None:
    path = tmp_path / "q.db"
    log = QueryLog(path, 90)
    threads = [
        threading.Thread(target=log.record, args=("ask", f"q{i}", [], "no_results"))
        for i in range(50)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert {r["question"] for r in _rows(path)} == {f"q{i}" for i in range(50)}


def test_write_failure_is_a_warning_without_the_question(tmp_path: Path, caplog) -> None:
    path = tmp_path / "q.db"
    log = QueryLog(path, 90)
    path.write_bytes(b"not a database" * 100)
    with caplog.at_level(logging.WARNING):
        log.record("ask", "私人問題", [], "answered")
    assert "query log" in caplog.text
    assert "私人問題" not in caplog.text


@pytest.mark.parametrize(("raw", "days"), [(None, 90), ("1", 1), ("365", 365), (" 30 ", 30)])
def test_valid_retention(tmp_path: Path, monkeypatch, caplog, raw, days) -> None:
    monkeypatch.setenv("WENJI_QUERY_LOG_DB", str(tmp_path / "q.db"))
    if raw is not None:
        monkeypatch.setenv("WENJI_QUERY_LOG_DAYS", raw)
    assert load_query_log_from_env().days == days
    assert "WENJI_QUERY_LOG_DAYS" not in caplog.text


@pytest.mark.parametrize("raw", ["0", "-5", "366", "abc", "7.5"])
def test_invalid_retention_falls_back_to_90(tmp_path: Path, monkeypatch, caplog, raw) -> None:
    monkeypatch.setenv("WENJI_QUERY_LOG_DB", str(tmp_path / "q.db"))
    monkeypatch.setenv("WENJI_QUERY_LOG_DAYS", raw)
    with caplog.at_level(logging.WARNING):
        assert load_query_log_from_env().days == 90
    assert "WENJI_QUERY_LOG_DAYS" in caplog.text


# --- web app ---------------------------------------------------------------


class _Searcher:
    def __init__(self, ids: tuple[str, ...] = ("a1",)) -> None:
        self.ids = ids

    def search(self, query, *, axis=None, limit=10):
        return [
            {
                "article_id": i,
                "title": i,
                "content_snippet": "s",
                "bm25_score": 1.0,
                "hybrid_score": 1.0,
            }
            for i in self.ids
        ][:limit]


class _LLM:
    def __init__(self, pieces=("答案",), *, fail_at: int | None = None) -> None:
        self.pieces = pieces
        self.fail_at = fail_at

    def chat(self, messages):
        if self.fail_at is not None:
            raise LLMClientError("down")
        return "".join(self.pieces)

    def chat_stream(self, messages):
        for i, piece in enumerate(self.pieces):
            if i == self.fail_at:
                raise LLMClientError("down")
            yield piece


@pytest.fixture
def corpus(populated_db, tmp_path: Path) -> Path:
    path = tmp_path / "wenji.db"
    copy = sqlite3.connect(path)
    populated_db.backup(copy)
    copy.close()
    return path


@pytest.fixture
def log_path(tmp_path: Path, monkeypatch) -> Path:
    path = tmp_path / "queries.db"
    monkeypatch.setenv("WENJI_QUERY_LOG_DB", str(path))
    return path


def _client(corpus: Path, *, searcher=None, llm=None) -> TestClient:
    return TestClient(
        create_app(db_path=corpus, searcher=searcher or _Searcher(), llm_client=llm or _LLM())
    )


ASK_CASES = [
    ({"ids": ()}, {}, "no_results"),
    ({}, {"fail_at": 0}, "llm_failed"),
    ({}, {"pieces": ("資料中", "未提及。")}, "not_mentioned"),
    ({}, {}, "answered"),
]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(("searcher", "llm", "outcome"), ASK_CASES)
def test_ask_outcomes(corpus, log_path, searcher, llm, outcome, stream) -> None:
    client = _client(corpus, searcher=_Searcher(**searcher), llm=_LLM(**llm))
    if stream:
        response = client.get("/api/ask/stream", params={"q": "婚假幾天"})
    else:
        response = client.post("/api/ask", json={"q": "婚假幾天"})
    assert response.status_code == 200
    (row,) = _rows(log_path)
    assert (row["kind"], row["question"], row["outcome"]) == ("ask", "婚假幾天", outcome)
    assert json.loads(row["article_ids"]) == list(searcher.get("ids", ("a1",)))


def test_stream_failing_part_way_is_llm_failed(corpus, log_path) -> None:
    client = _client(corpus, llm=_LLM(("一半", "另一半"), fail_at=1))
    assert "event: done" in client.get("/api/ask/stream", params={"q": "x"}).text
    assert _rows(log_path)[0]["outcome"] == "llm_failed"


@pytest.mark.parametrize("stream", [False, True])
def test_cached_answers_are_recorded_again(corpus, log_path, stream) -> None:
    client = _client(corpus, llm=_LLM(("資料中未提及",)))
    for _ in range(2):
        if stream:
            client.get("/api/ask/stream", params={"q": "x"})
        else:
            client.post("/api/ask", json={"q": "x"})
    assert [r["outcome"] for r in _rows(log_path)] == ["not_mentioned"] * 2


def test_follow_up_records_only_the_visitors_own_words(corpus, log_path) -> None:
    history = [{"role": "user", "content": "歷史內容"}]
    _client(corpus).post(
        "/api/ask",
        json={"q": "那病假呢", "history": history},
        headers={"User-Agent": "agent-string", "Cookie": "sid=cookie-value"},
    )
    (row,) = _rows(log_path)
    assert row["question"] == "那病假呢"
    raw = log_path.read_bytes()
    for private in ("歷史內容", "答案", "agent-string", "cookie-value", "testclient"):
        assert private.encode() not in raw


def test_visitor_leaving_mid_answer_is_interrupted(corpus, log_path) -> None:
    """Real server: only a dropped socket exercises the generator's cleanup."""
    release = threading.Event()

    class _Slow(_LLM):
        def chat_stream(self, messages):
            yield "開頭"
            for _ in range(1500):
                if release.wait(0.02):
                    return
                yield "。"

    app = create_app(db_path=corpus, searcher=_Searcher(), llm_client=_Slow())
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.02)
        deadline = time.monotonic() + 20
        url = f"http://127.0.0.1:{sock.getsockname()[1]}/api/ask/stream"
        with httpx.stream("GET", url, params={"q": "x"}, timeout=5) as response:
            assert any("開頭" in line for line in response.iter_lines())
        while not _rows(log_path) and time.monotonic() < deadline:
            time.sleep(0.05)
        (row,) = _rows(log_path)
        assert (row["outcome"], json.loads(row["article_ids"])) == ("interrupted", ["a1"])
    finally:
        release.set()
        server.should_exit = True
        thread.join(10)
        sock.close()


def _access_record(path: str) -> logging.LogRecord:
    args = ("203.0.113.9:1", "GET", path, "1.1", 200)
    return logging.LogRecord(
        "uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d', args, None
    )


def test_access_log_omits_questions_while_logging(corpus, log_path) -> None:
    """The notice promises questions are not tied to a person; access lines carry an IP."""
    access = logging.getLogger("uvicorn.access")
    before = list(access.filters)
    try:
        _client(corpus)
        _client(corpus)
        assert len(access.filters) <= len(before) + 1, "installed once per process"
        record = _access_record("/api/ask/stream?q=%E7%A7%98%E5%AF%86&k=5")
        assert access.filter(record)
        assert record.getMessage() == '203.0.113.9:1 - "GET /api/ask/stream HTTP/1.1" 200'
        assert access.filter(logging.LogRecord("uvicorn.access", 20, "", 0, "plain", None, None))
    finally:
        access.filters[:] = before


@pytest.mark.parametrize("path", ["/api/search", "/"])
@pytest.mark.parametrize(("ids", "outcome"), [(("a1", "a2"), "results"), ((), "no_results")])
def test_search_is_recorded_once(corpus, log_path, path, ids, outcome) -> None:
    client = _client(corpus, searcher=_Searcher(ids))
    assert client.get(path, params={"q": "婚假"}).status_code == 200
    (row,) = _rows(log_path)
    assert (row["kind"], row["outcome"]) == ("search", outcome)
    assert json.loads(row["article_ids"]) == list(ids)


def test_filtered_search_records_what_the_visitor_saw(corpus, log_path) -> None:
    conn = sqlite3.connect(corpus)
    ids = tuple(r[0] for r in conn.execute("SELECT article_id FROM articles_meta"))
    conn.execute("UPDATE articles_meta SET source_type = 'wanted' WHERE article_id = ?", ids[1:2])
    conn.commit()
    conn.close()
    _client(corpus, searcher=_Searcher(ids)).get("/", params={"q": "x", "source_type": "wanted"})
    assert json.loads(_rows(log_path)[0]["article_ids"]) == [ids[1]]


def test_requests_that_did_not_search_are_not_recorded(corpus, log_path, monkeypatch) -> None:
    client = _client(corpus)
    client.get("/")
    client.get("/", params={"source_type": "x"})
    client.get("/ask", params={"q": "x"})
    client.post("/api/ask", json={"q": " "})
    client.get("/api/ask/stream", params={"q": "x", "k": 0})

    class _Broken:
        def search(self, *args, **kwargs):
            raise WenjiError("boom")

    broken = _client(corpus, searcher=_Broken())
    assert "event: error" in broken.get("/api/ask/stream", params={"q": "x"}).text
    assert broken.get("/", params={"q": "x"}).status_code == 200
    assert broken.get("/api/search", params={"q": "x"}).status_code == 504

    def no_model(*args, **kwargs):
        raise ConfigError("missing model")

    monkeypatch.setattr(app_module, "Searcher", no_model)
    not_ready = TestClient(create_app(db_path=corpus, llm_client=_LLM()))
    assert "啟動中" in not_ready.get("/", params={"q": "x"}).text
    assert _rows(log_path) == []


def test_requests_succeed_when_the_log_cannot_be_written(corpus, log_path) -> None:
    client = _client(corpus)
    log_path.write_bytes(b"not a database" * 100)
    assert client.post("/api/ask", json={"q": "x"}).json()["answer"] == "答案"
    assert "event: done" in client.get("/api/ask/stream", params={"q": "x"}).text
    assert client.get("/api/search", params={"q": "x"}).json()["results"]
    assert client.get("/", params={"q": "x"}).status_code == 200


@pytest.mark.parametrize("bad", ["missing-dir/q.db", "."])
def test_unusable_path_refuses_to_start(corpus, tmp_path, monkeypatch, bad) -> None:
    monkeypatch.setenv("WENJI_QUERY_LOG_DB", str(tmp_path / bad))
    with pytest.raises(StartupError, match="WENJI_QUERY_LOG_DB"):
        _client(corpus)


def test_corpus_database_is_refused_as_the_log(corpus, monkeypatch) -> None:
    monkeypatch.setenv("WENJI_QUERY_LOG_DB", str(corpus))
    before = corpus.stat().st_mode
    with pytest.raises(StartupError, match="WENJI_QUERY_LOG_DB"):
        _client(corpus)
    assert corpus.stat().st_mode == before


PAGES = [("/", {}), ("/", {"q": "x"}), ("/ask", {})]


@pytest.mark.parametrize(("path", "params"), PAGES)
def test_notice_shows_the_retention_when_enabled(
    corpus, log_path, monkeypatch, path, params
) -> None:
    monkeypatch.setenv("WENJI_QUERY_LOG_DAYS", "30")
    html = _client(corpus).get(path, params=params).text
    assert html.count("本站會記錄輸入的問題，保留 30 天，不記錄身分。請勿輸入個人資料。") == 1


def test_disabled_by_default(corpus) -> None:
    before = sorted(p.name for p in corpus.parent.iterdir())
    client = _client(corpus)
    for path, params in PAGES:
        assert "本站會記錄" not in client.get(path, params=params).text
    client.post("/api/ask", json={"q": "x"})
    after = {p.name for p in corpus.parent.iterdir()} - {"wenji.db-wal", "wenji.db-shm"}
    assert sorted(after) == before
