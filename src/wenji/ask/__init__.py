"""Query-time RAG question answering.

The :class:`Asker` sits on top of an existing wenji database and exposes a
single ``ask(query, ...)`` method that retrieves top-K results via the wenji
:class:`~wenji.search.Searcher`, composes a prompt, calls an LLM, and returns
an :class:`Answer` carrying the LLM-generated text plus chunk-level
:class:`Citation` entries.

Mirrors the :class:`~wenji.aggregate.Aggregator` design (D1 / D7 reused):
LLM call is best-effort; on failure ``answer`` becomes ``None`` while
``retrieval`` and ``citations`` remain populated. Cache rows live in the
``aggregate_cache`` table introduced by ``wenji-aggregate-v0-2`` (D6),
keyed under the function name ``"ask"``.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Iterator
from contextlib import AbstractContextManager, nullcontext
from dataclasses import asdict, dataclass, field
from typing import Any

from wenji.aggregate import Filter, SourceRef
from wenji.aggregate.cache import cache_get, cache_key, cache_put
from wenji.aggregate.llm import LLMClient, LLMClientError
from wenji.ask.prompts import ASK_PROMPT, FOLLOWUP_REWRITE_PROMPT
from wenji.core.safety import sanitize_prompt_input
from wenji.search import Searcher, strip_markdown_for_snippet
from wenji.search.bm25 import build_fts_query_or

logger = logging.getLogger(__name__)

#: Chunks fed per cited article. Measured on a policy corpus: the top-ranked
#: chunk alone held the answer 2/5 times, the top 3 covered 5/5.
MAX_CHUNKS_PER_CITATION = 3

#: Per-chunk character cap in the prompt, bounding token cost for long chunks.
MAX_CHUNK_CHARS_IN_PROMPT = 1200

#: The best-ranked articles are fed more generously: whole when they fit the
#: character budget, otherwise their matches plus neighbouring chunks. Measured
#: on 15 policy questions, the clause holding the answer reached the prompt 13
#: times instead of 10; widening the budget to 6000 gained nothing more.
EXPANDED_SOURCE_RANKS = 2
EXPANDED_SOURCE_CHARS = 4000

#: Bump whenever the prompt's shape or grounding changes. It is part of the
#: cache key, so answers produced under the old shape are not replayed.
ASK_PROMPT_REVISION = 2

#: Conversation turns considered when rewriting a follow-up. The web layer
#: rejects longer histories; the library slices defensively for direct callers.
MAX_HISTORY_TURNS = 10

__all__ = [
    "Asker",
    "Answer",
    "Citation",
    "StreamEvent",
    "Filter",
    "LLMClient",
    "LLMClientError",
    "SourceRef",
]


@dataclass
class Citation:
    """Chunk-level citation referenced by an :class:`Answer`.

    ``chunk_texts`` carries the clause text that actually grounded the answer
    (markdown-stripped; matching chunks first in rank order, then any extra
    context in document order) and ``chunk_indexes`` their positions;
    ``chunk_index`` stays as the first index for backward compatibility. The
    first ``matched_chunk_count`` entries matched the question; the rest are
    context for the LLM that a UI should not present as the cited clause. Both
    lists default to empty so answers cached before these fields existed still
    deserialise (:func:`_answer_from_dict` unpacks cache rows straight into this
    dataclass).
    """

    article_id: str
    chunk_index: int
    title: str
    snippet: str
    bm25_score: float
    chunk_texts: list[str] = field(default_factory=list)
    chunk_indexes: list[int] = field(default_factory=list)
    matched_chunk_count: int = 0


@dataclass
class Answer:
    """RAG answer payload returned by :meth:`Asker.ask`."""

    query: str
    answer: str | None
    citations: list[Citation]
    retrieval: list[SourceRef]


@dataclass
class StreamEvent:
    """One event of a streamed answer.

    ``kind`` is ``"meta"`` (citations, emitted as soon as retrieval finishes),
    ``"delta"`` (an answer fragment) or ``"done"``, whose ``failed`` says whether
    the LLM broke off, before or after producing text.
    """

    kind: str
    text: str = ""
    citations: list[Citation] = field(default_factory=list)
    retrieval: list[SourceRef] = field(default_factory=list)
    failed: bool = False


def _truncate(text: str) -> str:
    """Cap a chunk at :data:`MAX_CHUNK_CHARS_IN_PROMPT`, marking elision."""
    if len(text) <= MAX_CHUNK_CHARS_IN_PROMPT:
        return text
    return text[:MAX_CHUNK_CHARS_IN_PROMPT] + "…"


class Asker:
    """Query-time RAG question answering on top of a wenji corpus.

    Parameters
    ----------
    db
        Open SQLite connection (schema initialised + corpus ingested).
    llm_client
        Configured :class:`LLMClient`. Required — passing ``None`` raises
        :class:`TypeError` at construction.
    searcher
        Pre-built :class:`Searcher`. Optional; lazy-constructed via
        ``Searcher(db, Embedder())`` when omitted.
    """

    def __init__(
        self,
        db: sqlite3.Connection,
        llm_client: LLMClient,
        searcher: Searcher | None = None,
    ) -> None:
        if llm_client is None:
            raise TypeError("llm_client is required for Asker")
        self.db = db
        self.llm_client = llm_client
        self.searcher = searcher

    def _get_searcher(self) -> Searcher:
        if self.searcher is None:
            from wenji.config import load_config, resolve_config_path
            from wenji.ingest.embed import Embedder

            # Standalone use resolves search.* from WENJI_CONFIG like every
            # other Searcher entry point; the web app injects its own.
            cfg = load_config(resolve_config_path()).search
            self.searcher = Searcher(
                self.db,
                Embedder(),
                alpha=cfg.alpha,
                candidate_pool=cfg.candidate_pool,
            )
        return self.searcher

    @staticmethod
    def _cache_key(
        query: str,
        k: int,
        axis: str | None,
        filter: Filter | None,
        history: list[dict[str, Any]] | None = None,
    ) -> str:
        """Key an answer by its inputs.

        The same follow-up ("那病假呢？") means different things under different
        histories, so the turns participate in the key. They are keyed rather
        than the rewritten query so that a cache hit costs **zero** LLM calls —
        keying on the rewrite would force a rewrite call before every lookup.

        :data:`ASK_PROMPT_REVISION` participates too, so changing what the LLM
        is grounded on retires answers cached under the earlier shape.
        """
        canonical: dict[str, Any] = {
            "query": query,
            "k": k,
            "axis": axis,
            "filter": filter.canonical_dict() if filter is not None else None,
            "prompt_revision": ASK_PROMPT_REVISION,
        }
        if history:
            canonical["history"] = [
                {"role": t.get("role"), "content": t.get("content")}
                for t in history[-MAX_HISTORY_TURNS:]
            ]
        return cache_key("ask", canonical)

    def _rewrite_for_retrieval(self, query: str, history: list[dict[str, Any]]) -> str:
        """Condense history + follow-up into a self-contained retrieval query.

        Used for retrieval only — the answer is always composed against the
        user's own wording. On LLM failure this degrades to concatenating the
        last user turn with the follow-up rather than aborting the request.
        """
        recent = history[-MAX_HISTORY_TURNS:]
        fallback_parts = [
            t.get("content", "")
            for t in recent
            if t.get("role") == "user" and str(t.get("content") or "").strip()
        ]
        fallback = f"{fallback_parts[-1]} {query}".strip() if fallback_parts else query

        rendered = "\n".join(
            f"{t.get('role')}: {sanitize_prompt_input(str(t.get('content') or ''))}" for t in recent
        )
        prompt = FOLLOWUP_REWRITE_PROMPT.format(
            history=rendered,
            followup=sanitize_prompt_input(query),
        )
        try:
            raw = self.llm_client.chat([{"role": "user", "content": prompt}])
        except LLMClientError as exc:
            logger.warning(
                "follow-up rewrite failed (%s); retrieving on concatenated turns",
                exc,
            )
            return fallback
        first_line = next((ln.strip() for ln in raw.splitlines() if ln.strip()), "")
        return first_line or fallback

    def _retrieve(
        self,
        query: str,
        *,
        k: int,
        axis: str | None,
        filter: Filter | None,
    ) -> list[dict[str, Any]]:
        if not query.strip():
            return []

        searcher = self._get_searcher()
        # Over-fetch when a Filter is supplied so post-filter still leaves k hits.
        fetch_limit = k * 3 if filter is not None else k
        raw = searcher.search(query, axis=axis, limit=fetch_limit)
        if filter is None or not raw:
            return raw[:k]

        ids = [r["article_id"] for r in raw]
        clause, params = filter.to_sql_where(table_alias="m")
        if not clause:
            return raw[:k]

        placeholders = ",".join(["?"] * len(ids))
        sql = (
            f"SELECT m.article_id FROM articles_meta m "
            f"WHERE m.article_id IN ({placeholders}) AND {clause}"
        )
        allowed_rows = self.db.execute(sql, [*ids, *params]).fetchall()
        allowed = {row[0] for row in allowed_rows}
        return [r for r in raw if r["article_id"] in allowed][:k]

    @staticmethod
    def _to_source_refs(raw: list[dict[str, Any]]) -> list[SourceRef]:
        return [
            SourceRef(
                article_id=r["article_id"],
                title=r.get("title") or "",
                snippet=r.get("content_snippet") or r.get("snippet") or "",
                bm25_score=float(r.get("bm25_score") or 0.0),
            )
            for r in raw
        ]

    @staticmethod
    def _compose_prompt(query: str, citations: list[Citation]) -> str:
        """Compose the ask prompt, grounding the LLM on clause text.

        Feeding title + document-level snippet leaves the model unable to answer
        anything whose answer is a number inside a clause (measured 0/5 on a
        policy corpus). Each source block therefore carries the matched chunk
        text wrapped in ``<條文>``.

        ``sanitize_prompt_input`` XML-escapes its argument, so the title and
        each chunk are sanitised individually and the literal ``<條文>`` markers
        are assembled afterwards — sanitising the joined block would escape the
        markers into ``&lt;條文&gt;`` and destroy the structure.

        The top :data:`EXPANDED_SOURCE_RANKS` sources were already bounded by
        :meth:`_expand_source`; they read in document order, uncut.
        """
        blocks: list[str] = []
        for i, c in enumerate(citations):
            if i < EXPANDED_SOURCE_RANKS:
                texts = c.chunk_texts
                if len(c.chunk_indexes) == len(texts):
                    by_position = sorted(zip(c.chunk_indexes, texts, strict=True))
                    texts = [text for _, text in by_position]
            else:
                texts = [_truncate(text) for text in c.chunk_texts]
            body_parts = [sanitize_prompt_input(text) for text in texts if text.strip()]
            body = "\n".join(body_parts) if body_parts else sanitize_prompt_input(c.snippet)
            blocks.append(f"[{i + 1}] {sanitize_prompt_input(c.title)}\n<條文>{body}</條文>")
        return ASK_PROMPT.format(
            query=sanitize_prompt_input(query),
            sources="\n\n".join(blocks),
        )

    def _chunk_at(self, article_id: str, rowid: int) -> tuple[int, str] | None:
        """Return ``(chunk_index, plain text)`` if that row belongs to the article."""
        row = self.db.execute(
            "SELECT article_id, chunk_index, chunk_text_raw FROM chunks_fts WHERE rowid = ?",
            (rowid,),
        ).fetchone()
        if row is None or row[0] != article_id:
            return None
        return int(row[1]), strip_markdown_for_snippet(row[2] or "").strip()

    def _expand_source(
        self, article_id: str, matches: list[tuple[int, int, str]]
    ) -> list[tuple[int, str]]:
        """Widen a top-ranked article's context beyond its matching chunks.

        ``matches`` are ``(rowid, chunk_index, text)`` in rank order. Ingest
        writes an article's chunks as consecutive rows, so neighbours are
        reached by rowid; ``article_id`` is unindexed in the FTS table and
        filtering on it would scan every chunk (249 ms vs 0.4 ms measured on
        124k chunks).
        """
        matched = {index: text for _, index, text in matches}

        whole = dict(matched)
        for step in (1, -1):
            rowid = matches[0][0] + step
            while sum(map(len, whole.values())) <= EXPANDED_SOURCE_CHARS:
                chunk = self._chunk_at(article_id, rowid)
                if chunk is None:
                    break
                whole.setdefault(*chunk)
                rowid += step
        if sum(map(len, whole.values())) <= EXPANDED_SOURCE_CHARS:
            chosen = whole
        else:
            _, first_index, first_text = matches[0]
            if len(first_text) > EXPANDED_SOURCE_CHARS:
                return [(first_index, first_text[:EXPANDED_SOURCE_CHARS] + "…")]
            candidates = [(index, text) for _, index, text in matches]
            for rowid, _, _ in matches:
                for neighbour in (rowid + 1, rowid - 1):
                    chunk = self._chunk_at(article_id, neighbour)
                    if chunk is not None:
                        candidates.append(chunk)
            chosen, used = {}, 0
            for index, text in candidates:
                if index not in chosen and used + len(text) <= EXPANDED_SOURCE_CHARS:
                    chosen[index] = text
                    used += len(text)

        extra = sorted((i, t) for i, t in chosen.items() if i not in matched and t)
        return [(i, t) for i, t in matched.items() if i in chosen] + extra

    def _build_citations(
        self,
        query: str,
        retrieval: list[SourceRef],
    ) -> list[Citation]:
        """Locate the clauses backing each retrieved article.

        Uses :func:`build_fts_query_or`; the AND builder collapses a space-free
        Chinese question into one never-matching phrase, which silently left
        every citation anchored at chunk 0.
        """
        if not retrieval:
            return []
        fts_query = build_fts_query_or(query, column="chunk_text") if query.strip() else ""
        citations: list[Citation] = []
        for rank, sr in enumerate(retrieval):
            matches: list[tuple[int, int, str]] = []
            if fts_query:
                try:
                    rows = self.db.execute(
                        "SELECT rowid, chunk_index, chunk_text_raw FROM chunks_fts "
                        "WHERE chunks_fts MATCH ? AND article_id = ? "
                        "ORDER BY bm25(chunks_fts) ASC LIMIT ?",
                        (fts_query, sr.article_id, MAX_CHUNKS_PER_CITATION),
                    ).fetchall()
                except sqlite3.OperationalError:
                    logger.warning(
                        "chunk lookup failed for %s; citation falls back to chunk 0",
                        sr.article_id,
                        exc_info=True,
                    )
                    rows = []
                for rowid, chunk_index, chunk_text_raw in rows:
                    plain = strip_markdown_for_snippet(chunk_text_raw or "").strip()
                    if plain:
                        matches.append((rowid, int(chunk_index), plain))
            if matches and rank < EXPANDED_SOURCE_RANKS:
                chunks = self._expand_source(sr.article_id, matches)
            else:
                chunks = [(index, text) for _, index, text in matches]
            matched = {index for _, index, _ in matches}
            citations.append(
                Citation(
                    article_id=sr.article_id,
                    chunk_index=chunks[0][0] if chunks else 0,
                    title=sr.title,
                    snippet=sr.snippet,
                    bm25_score=sr.bm25_score,
                    chunk_texts=[text for _, text in chunks],
                    chunk_indexes=[index for index, _ in chunks],
                    matched_chunk_count=sum(index in matched for index, _ in chunks),
                )
            )
        return citations

    def ask(
        self,
        query: str,
        *,
        k: int = 5,
        axis: str | None = None,
        filter: Filter | None = None,
        history: list[dict[str, Any]] | None = None,
        db_lock: AbstractContextManager[Any] | None = None,
    ) -> Answer:
        """Answer a question from the corpus.

        ``db_lock`` is held only around database work, never during an LLM
        call (same contract as :meth:`ask_stream`).
        """
        lock = db_lock if db_lock is not None else nullcontext()

        # Keyed on the turns, not the rewrite, so a repeat question costs no LLM
        # call at all (rate limits are a real constraint on the deployments).
        key = self._cache_key(query, k, axis, filter, history)
        with lock:
            cached = cache_get(self.db, key)
        if cached is not None:
            return _answer_from_dict(cached)

        # A follow-up ("那病假呢？") is not searchable on its own, so retrieval
        # runs on a rewritten, self-contained query while the answer is still
        # composed against the user's own wording.
        retrieval_query = self._rewrite_for_retrieval(query, history) if history else query

        with lock:
            raw = self._retrieve(retrieval_query, k=k, axis=axis, filter=filter)
            retrieval = self._to_source_refs(raw)
            # Citations carry the clause text the prompt is grounded on, so they
            # are built first and handed to _compose_prompt (SourceRef has none).
            citations = self._build_citations(retrieval_query, retrieval)

        answer_text: str | None = None
        llm_failed = False
        if retrieval:
            prompt = self._compose_prompt(query, citations)
            try:
                answer_text = self.llm_client.chat([{"role": "user", "content": prompt}])
            except LLMClientError as exc:
                logger.warning(
                    "Asker LLM call failed (%s); falling back to answer=None",
                    exc,
                )
                answer_text = None
                llm_failed = True

        answer = Answer(
            query=query,
            answer=answer_text,
            citations=citations,
            retrieval=retrieval,
        )
        # A transient LLM failure (rate limit, timeout) must not be cached: the
        # TTL is 30 days, so one 429 would freeze "no answer" for that question
        # for a month. Retrieval-only results (no LLM call attempted) are stable
        # and still cached.
        if not llm_failed:
            with lock:
                cache_put(self.db, key, _answer_to_dict(answer))
        return answer

    def ask_stream(
        self,
        query: str,
        *,
        k: int = 5,
        axis: str | None = None,
        filter: Filter | None = None,
        history: list[dict[str, Any]] | None = None,
        db_lock: AbstractContextManager[Any] | None = None,
    ) -> Iterator[StreamEvent]:
        """Stream an answer: one ``meta`` event, then ``delta``s, then ``done``.

        ``db_lock`` is entered only around the sections that touch the shared
        SQLite connection (cache read, retrieval + citations, cache write). The
        LLM stream itself runs **outside** the lock — holding it for the whole
        generation would serialise every search request behind one answer.

        A cached answer replays as a single ``delta`` and costs no LLM call.
        Transient stream failures end the stream after whatever text arrived and
        are not cached (same rule as :meth:`ask`).
        """
        lock = db_lock if db_lock is not None else nullcontext()

        with lock:
            key = self._cache_key(query, k, axis, filter, history)
            cached = cache_get(self.db, key)
        if cached is not None:
            answer = _answer_from_dict(cached)
            yield StreamEvent(kind="meta", citations=answer.citations, retrieval=answer.retrieval)
            if answer.answer:
                yield StreamEvent(kind="delta", text=answer.answer)
            yield StreamEvent(kind="done")
            return

        retrieval_query = self._rewrite_for_retrieval(query, history) if history else query

        with lock:
            raw = self._retrieve(retrieval_query, k=k, axis=axis, filter=filter)
            retrieval = self._to_source_refs(raw)
            citations = self._build_citations(retrieval_query, retrieval)

        yield StreamEvent(kind="meta", citations=citations, retrieval=retrieval)

        if not retrieval:
            yield StreamEvent(kind="done")
            return

        prompt = self._compose_prompt(query, citations)
        pieces: list[str] = []
        stream_failed = False
        try:
            for piece in self.llm_client.chat_stream([{"role": "user", "content": prompt}]):
                pieces.append(piece)
                yield StreamEvent(kind="delta", text=piece)
        except LLMClientError as exc:
            logger.warning("Asker stream failed (%s); ending stream early", exc)
            stream_failed = True

        if pieces and not stream_failed:
            with lock:
                cache_put(
                    self.db,
                    key,
                    _answer_to_dict(
                        Answer(
                            query=query,
                            answer="".join(pieces),
                            citations=citations,
                            retrieval=retrieval,
                        )
                    ),
                )
        yield StreamEvent(kind="done", failed=stream_failed)


def _answer_to_dict(answer: Answer) -> dict[str, Any]:
    return asdict(answer)


def _answer_from_dict(payload: dict[str, Any]) -> Answer:
    return Answer(
        query=payload["query"],
        answer=payload.get("answer"),
        citations=[Citation(**c) for c in payload.get("citations") or []],
        retrieval=[SourceRef(**s) for s in payload.get("retrieval") or []],
    )
