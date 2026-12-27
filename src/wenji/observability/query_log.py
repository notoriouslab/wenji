"""Opt-in log of visitor questions, for finding what the corpus answers badly.

Off unless ``WENJI_QUERY_LOG_DB`` names a file. It is kept apart from the corpus
database so that rebuilding or sharing a corpus neither loses nor leaks it.
Only the question, matched article ids and outcome are stored: no IP address,
identity, conversation history or answer text.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
from collections.abc import Callable, Iterable
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

from wenji.core.errors import StartupError

logger = logging.getLogger(__name__)

DEFAULT_RETENTION_DAYS = 90
MAX_RETENTION_DAYS = 365
MAX_QUESTION_CHARS = 500
MAX_ARTICLE_IDS = 10
CLEANUP_INTERVAL = timedelta(hours=24)

#: Same phrase as ``NO_ANSWER`` in ``web/static/ask.js``; ASK_PROMPT asks for it.
NOT_MENTIONED = "資料中未提及"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS query_log (
    id INTEGER PRIMARY KEY,
    ts TEXT NOT NULL,
    kind TEXT NOT NULL,
    question TEXT NOT NULL,
    article_ids TEXT NOT NULL,
    outcome TEXT NOT NULL
)
"""


def search_outcome(article_ids: list[str]) -> str:
    return "results" if article_ids else "no_results"


def ask_outcome(article_ids: list[str], answer: str | None, *, failed: bool) -> str:
    """Classify an ask that ran to completion."""
    if not article_ids:
        return "no_results"
    if failed:
        return "llm_failed"
    return "not_mentioned" if NOT_MENTIONED in (answer or "") else "answered"


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class QueryLog:
    """Append-only log with automatic expiry; safe to share between threads.

    Construction creates the file and deletes expired rows, raising
    :class:`OSError` or :class:`sqlite3.Error` if the path is unusable.
    """

    def __init__(self, path: str | Path, days: int, now: Callable[[], datetime] = _utc_now) -> None:
        self.path = Path(path)
        self.days = days
        self._now = now
        self._lock = threading.Lock()
        # Created here rather than by SQLite so it is never world-readable.
        os.close(os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600))
        os.chmod(self.path, 0o600)
        with closing(self._connect()) as conn, conn:
            conn.execute(_SCHEMA)
            cleaned_at = self._delete_expired(conn)
        self._cleaned_at = cleaned_at

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=0.5)
        # Overwrite deleted rows, so expired questions really leave the file.
        conn.execute("PRAGMA secure_delete = ON")
        return conn

    def _delete_expired(self, conn: sqlite3.Connection) -> datetime:
        now = self._now()
        cutoff = (now - timedelta(days=self.days)).isoformat(timespec="seconds")
        conn.execute("DELETE FROM query_log WHERE ts < ?", (cutoff,))
        return now

    def record(self, kind: str, question: str, article_ids: Iterable[str], outcome: str) -> None:
        """Store one query. Failures are logged, never raised to the request."""
        if not question.strip():
            return
        ids = json.dumps(list(article_ids)[:MAX_ARTICLE_IDS], ensure_ascii=False)
        try:
            with self._lock:
                self._insert(kind, question[:MAX_QUESTION_CHARS], ids, outcome)
        except (sqlite3.Error, OSError, ValueError) as exc:
            logger.warning("query log write failed (%s: %s)", type(exc).__name__, exc)

    def _insert(self, kind: str, question: str, ids: str, outcome: str) -> None:
        now = self._now()
        cleaned_at = self._cleaned_at
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "INSERT INTO query_log (ts, kind, question, article_ids, outcome) "
                "VALUES (?, ?, ?, ?, ?)",
                (now.isoformat(timespec="seconds"), kind, question, ids, outcome),
            )
            if now - cleaned_at >= CLEANUP_INTERVAL:
                cleaned_at = self._delete_expired(conn)
        # Only once committed, so a failed cleanup is retried on the next write.
        self._cleaned_at = cleaned_at


class _DropQueryString(logging.Filter):
    """Remove ``?q=...`` from uvicorn access lines, which also carry the client IP."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple) and len(record.args) == 5:
            client, method, path, version, status = record.args
            record.args = (client, method, str(path).partition("?")[0], version, status)
        return True


def hide_questions_in_access_log() -> None:
    """Keep the promise that recorded questions are not tied to a person."""
    access = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, _DropQueryString) for f in access.filters):
        access.addFilter(_DropQueryString())


def _retention_days_from_env() -> int:
    raw = os.environ.get("WENJI_QUERY_LOG_DAYS", "").strip()
    if not raw:
        return DEFAULT_RETENTION_DAYS
    try:
        days = int(raw)
    except ValueError:
        days = 0
    if 1 <= days <= MAX_RETENTION_DAYS:
        return days
    logger.warning(
        "WENJI_QUERY_LOG_DAYS must be a whole number from 1 to %d; using %d",
        MAX_RETENTION_DAYS,
        DEFAULT_RETENTION_DAYS,
    )
    return DEFAULT_RETENTION_DAYS


def load_query_log_from_env(corpus_db: str | Path | None = None) -> QueryLog | None:
    """Open the configured log, or return None when logging is off.

    Raises :class:`StartupError` if the path is unusable or is the corpus
    database itself: logging was asked for, so it must not fail silently.
    """
    path = os.environ.get("WENJI_QUERY_LOG_DB", "").strip()
    if not path:
        return None
    if corpus_db is not None and Path(path).resolve() == Path(corpus_db).resolve():
        raise StartupError("WENJI_QUERY_LOG_DB must not be the corpus database")
    try:
        log = QueryLog(path, _retention_days_from_env())
    except (OSError, sqlite3.Error) as exc:
        raise StartupError(f"WENJI_QUERY_LOG_DB is not writable ({path}): {exc}") from exc
    hide_questions_in_access_log()
    return log
