"""FastAPI app with Jinja2 SSR + minimal JSON API.

Routes:

- ``GET /`` — search box + result list + axis filter (server-side rendered)
- ``GET /api/search?q=&axis=&limit=`` — JSON results
- ``GET /api/axes`` — JSON list of axes present in DB
- ``GET /article/{article_id}`` — full article viewer (HTML)
- ``GET /healthz`` — JSON liveness probe

Server-state init is lazy: the ``Searcher`` is created on first search request,
so ``wenji serve`` returns immediately. If embedder model files are missing,
the search routes return a friendly 504 page (UX borrowed from open-design).
"""

from __future__ import annotations

import base64
import hmac
import html
import json
import logging
import os
import re
import sqlite3
import threading
from collections.abc import Generator
from contextlib import asynccontextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Any

import anyio
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import (
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    Response,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.status import HTTP_401_UNAUTHORIZED

from wenji.aggregate import Aggregator, Filter
from wenji.aggregate.llm import LLMClient
from wenji.aggregate.provider import _llm_client_from_env as _llm_client_from_env
from wenji.aggregate.provider import llm_from_env
from wenji.ask import MAX_HISTORY_TURNS, Asker
from wenji.browse.tag import TagBrowser
from wenji.classify.axes_loader import UNCLASSIFIED, AxesConfig, load_axes_config
from wenji.core.db import connect
from wenji.core.errors import ConfigError, StartupError, WenjiError
from wenji.observability.health import _is_startup_check_disabled, check_consistency
from wenji.observability.query_log import ask_outcome, load_query_log_from_env, search_outcome
from wenji.search import Searcher
from wenji.web.branding import load_branding_from_env, load_cors_origins_from_env

logger = logging.getLogger(__name__)

WEB_DIR = Path(__file__).parent
TEMPLATES_DIR = WEB_DIR / "templates"
STATIC_DIR = WEB_DIR / "static"


_MD_RENDERER = None
_LLM_MD_RENDERER = None
_TAG_SPLIT_RE = re.compile(r"(<[^>]*>)")


def _check_trusted_path(path_str: str, db_dir: Path) -> Path | None:
    """Resolve and validate *path_str* is under *db_dir*."""
    p = Path(path_str).resolve()
    db_dir = db_dir.resolve()
    try:
        p.relative_to(db_dir)
        return p
    except ValueError:
        logger.warning("ignoring untrusted path %s (must be under %s)", p, db_dir)
        return None


def _safe_link(url: str) -> bool:
    """Allow only http/https/mailto links (a whitelist, unlike the package
    default, which merely blacklists a few dangerous protocols).

    Wire it by assigning ``md.validateLink`` — markdown-it-py reads that
    instance attribute, not a constructor-options key of the same name.
    Rejected links stay as literal text.
    """
    return url.strip().lower().startswith(("http://", "https://", "mailto:"))


def _markdown_renderer():
    """Renderer for corpus content — escapes raw HTML.

    Ingest strips HTML on the way in (:func:`wenji.core.normalize.normalize`),
    so stored corpus text holds no markup to preserve and ``html: False``
    costs nothing visually. What it buys is that any row reaching the page
    by another route — a hand-written import, a migration, a downstream
    tool — renders as inert text rather than live markup, since the article
    template emits this with ``|safe``.

    Kept separate from :func:`_llm_markdown_renderer` because this one
    carries the front-matter and footnote plugins, which are meaningless
    on model output.
    """
    global _MD_RENDERER
    if _MD_RENDERER is None:
        from markdown_it import MarkdownIt

        try:
            from mdit_py_plugins.footnote import footnote_plugin
            from mdit_py_plugins.front_matter import front_matter_plugin
        except ImportError:
            front_matter_plugin = None
            footnote_plugin = None

        _MD_RENDERER = MarkdownIt(
            "default",
            {"html": False, "breaks": True, "linkify": True},
        )
        _MD_RENDERER.validateLink = _safe_link
        if front_matter_plugin:
            _MD_RENDERER.use(front_matter_plugin)
        if footnote_plugin:
            _MD_RENDERER.use(footnote_plugin)

    return _MD_RENDERER


def _llm_markdown_renderer():
    """Renderer for model-generated text — escapes raw HTML.

    Answers and summaries are rendered into the page with ``innerHTML``,
    and a model's output is not trusted input: corpus text can steer it
    (indirect prompt injection) and the endpoint itself is remote. With
    ``html: False`` a ``<script>`` or ``onerror=`` payload comes out as
    visible text; ordinary markdown (bold, code, lists, links) is
    unaffected.
    """
    global _LLM_MD_RENDERER
    if _LLM_MD_RENDERER is None:
        from markdown_it import MarkdownIt

        _LLM_MD_RENDERER = MarkdownIt(
            "default",
            {"html": False, "breaks": True, "linkify": True},
        )
        _LLM_MD_RENDERER.validateLink = _safe_link

    return _LLM_MD_RENDERER


def _highlight_in_html(html_text: str, query: str) -> str:
    """Wrap query terms in ``<mark>`` while staying outside HTML tags."""
    if not query:
        return html_text
    query = query[:5000]
    terms = [t.strip() for t in query.split() if t.strip()][:32]
    if not terms:
        return html_text
    parts = _TAG_SPLIT_RE.split(html_text)
    out: list[str] = []
    for i, p in enumerate(parts):
        if i % 2 == 1:  # tag — leave as-is
            out.append(p)
            continue
        for term in terms:
            safe_term = html.escape(term)
            pattern = re.compile(re.escape(safe_term))
            # Replacement must be a callable: a string here is a template
            # whose backslash escapes re.sub expands, letting corpus text
            # like ``\074`` re-materialise as ``<`` after escaping (and
            # unknown escapes such as ``\x`` raise).
            replacement = f"<mark>{safe_term}</mark>"
            p = pattern.sub(lambda _m, _r=replacement: _r, p)
        out.append(p)
    return "".join(out)


def _render_chunk(text: str, query: str) -> str:
    """Render markdown ``text`` to HTML and highlight ``query`` terms inside text nodes."""
    rendered = _markdown_renderer().render(text)
    # Highlighting runs last so the <mark> elements it injects are ours,
    # never something the renderer had to vet.
    return _highlight_in_html(rendered, query)


def _plain_preview(text: str, n: int = 36) -> str:
    """Strip leading markdown markers + inline emphasis for sidebar preview."""
    s = text.lstrip()
    s = re.sub(r"^[#>*\-_`]+\s*", "", s)
    s = re.sub(r"[*_`]", "", s)
    return s[:n]


class _EventStreamResponse(StreamingResponse):
    """SSE response that closes its generator as soon as the client is gone.

    Starlette leaves an abandoned sync generator to garbage collection, which
    can delay its ``finally`` block (database close, query log) indefinitely.
    """

    media_type = "text/event-stream"

    def __init__(self, events: Generator[str, None, None], **kwargs: Any) -> None:
        super().__init__(events, **kwargs)
        self._events = events

    async def __call__(self, scope, receive, send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            # Shielded: a disconnect may have cancelled the current task.
            with anyio.CancelScope(shield=True):
                await run_in_threadpool(self._events.close)


def _axes_config_from_env() -> AxesConfig | None:
    """Load AxesConfig from WENJI_AXES_YAML, or return None on unset/error."""
    path = os.environ.get("WENJI_AXES_YAML")
    if not path:
        return None
    try:
        return load_axes_config(path)
    except (ConfigError, FileNotFoundError, OSError) as exc:
        logger.warning("WENJI_AXES_YAML present but failed to load (%s); ignoring", exc)
        return None


def create_app(
    *,
    db_path: str | Path | None = None,
    searcher: Searcher | None = None,
    llm_client: LLMClient | None = None,
    axes_config: AxesConfig | None = None,
    entity_scorer: Any | None = None,
    intent_classifier: Any | None = None,
) -> FastAPI:
    """Build a FastAPI app. ``searcher`` injection skips lazy load (test path)."""

    # Resolve db_path once from constructor arg → WENJI_DB_PATH → default.
    # The same resolved path drives the startup consistency gate AND the
    # request-time state below; keep them aligned to avoid the failure mode
    # where the gate checks one db while requests query another.
    resolved_db_path = (
        Path(db_path) if db_path else Path(os.environ.get("WENJI_DB_PATH", "data/wenji.db"))
    )

    # search.* tuning (alpha / candidate_pool / default_limit) and web.*
    # homepage strings resolve from WENJI_CONFIG at factory time; a broken
    # config file fails app startup loudly instead of silently falling back
    # to defaults.
    from wenji.config import load_config, resolve_config_path

    _cfg = load_config(resolve_config_path())
    search_cfg = _cfg.search
    web_cfg = _cfg.web

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # Startup consistency gate. Always runs unless explicitly disabled by
        # a recognised truthy env value (see _is_startup_check_disabled —
        # uses a whitelist so '0' / 'false' do NOT silently bypass).
        # Test fixtures often build partial dbs (only articles_meta +
        # doc_vectors, no chunks_fts) to exercise specific endpoints; tests
        # set WENJI_DISABLE_STARTUP_CHECK=1 via conftest autouse fixture.
        # Production deploys MUST NOT set this env.
        if not _is_startup_check_disabled():
            check_conn = connect(resolved_db_path)
            try:
                report = check_consistency(check_conn)
            finally:
                check_conn.close()
            if not report.ok:
                issue_lines = "\n".join(f"  - {issue}" for issue in report.issues)
                raise StartupError(
                    f"wenji db consistency check FAILED at {resolved_db_path}\n\n"
                    f"Issues:\n{issue_lines}\n\n"
                    f"Run `wenji doctor --db {resolved_db_path}` for full diagnostic, or\n"
                    f"`wenji ingest dir <path> --db {resolved_db_path} --rebuild` to rebuild."
                )
        yield

    app = FastAPI(title="wenji", docs_url="/docs", redoc_url=None, lifespan=lifespan)

    # CORS validator: empty list = CORSMiddleware not installed (deny all).
    # Strict validation (reject `*` / `null` / wildcard subdomain / non-https)
    # raises RuntimeError at startup. See web/branding.py for full rules.
    cors_origins = load_cors_origins_from_env()
    if cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=cors_origins,
            allow_methods=["GET", "POST"],
            allow_headers=["Content-Type", "X-API-Key"],
        )

    api_key = os.environ.get("WENJI_API_KEY", "").strip()

    class APIKeyMiddleware(BaseHTTPMiddleware):
        async def dispatch(self, request: Request, call_next):
            if api_key:
                if request.url.path in ("/healthz",):
                    return await call_next(request)
                received = request.headers.get("X-API-Key", "") or ""
                if not hmac.compare_digest(received, api_key):
                    return JSONResponse(
                        status_code=HTTP_401_UNAUTHORIZED,
                        content={"error": "missing or invalid X-API-Key"},
                    )
            return await call_next(request)

    app.add_middleware(APIKeyMiddleware)

    class SecurityHeadersMiddleware(BaseHTTPMiddleware):
        """Baseline hardening headers.

        No CSP yet: the templates carry inline ``<script>`` blocks, so a
        useful policy needs per-request nonces. These three cost nothing
        and close off MIME sniffing, framing, and referrer leakage to
        third parties.
        """

        async def dispatch(self, request: Request, call_next):
            response = await call_next(request)
            response.headers.setdefault("X-Content-Type-Options", "nosniff")
            response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
            response.headers.setdefault("Referrer-Policy", "same-origin")
            return response

    app.add_middleware(SecurityHeadersMiddleware)

    # Rate-limit is NOT YET IMPLEMENTED.  Deploy behind a reverse-proxy
    # (Cloudflare, nginx) for per-IP throttling.
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
    templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

    # Branding env vars (all optional). Validated at startup so misconfiguration
    # cannot reach a serving process. Unset = no SEO meta rendered, brand text
    # falls back to neutral "wenji". See src/wenji/web/branding.py.
    branding = load_branding_from_env()
    templates.env.globals["site_url"] = branding.site_url
    templates.env.globals["site_name"] = branding.site_name
    templates.env.globals["og_image_url"] = branding.og_image_url
    # Ask copy is needed by the side panel in base.html, i.e. on every page —
    # globals rather than per-route context so no route can forget it.
    templates.env.globals["ask_hint"] = web_cfg.ask_hint
    templates.env.globals["ask_placeholder"] = web_cfg.ask_placeholder
    templates.env.globals["ask_examples"] = web_cfg.ask_examples

    query_log = load_query_log_from_env(resolved_db_path)
    templates.env.globals["query_log_days"] = query_log.days if query_log else None

    def _log_search(q: str, results: list[dict[str, Any]]) -> None:
        if query_log:
            ids = [r["article_id"] for r in results]
            query_log.record("search", q, ids, search_outcome(ids))

    state: dict[str, Any] = {
        "db_path": resolved_db_path,
        "searcher": searcher,
        "llm_client": llm_client if llm_client is not None else llm_from_env(),
        "axes_config": axes_config if axes_config is not None else _axes_config_from_env(),
        "entity_scorer": entity_scorer,
        "intent_classifier": intent_classifier,
        "tag_browser": None,  # Lazy init
        # Demo/tenant mode: when set, all queries are pre-filtered to this source_type.
        # Set via WENJI_DEMO_SOURCE env var. Remove env var + restart to restore full corpus.
        "demo_source": os.environ.get("WENJI_DEMO_SOURCE", "").strip() or None,
    }

    # FastAPI dispatches sync routes via a thread pool, so lazy singletons and
    # the shared Searcher connection see genuine concurrency:
    # - _init_lock guards one-time construction (double-checked below)
    # - _query_lock serialises every call touching the Searcher's shared
    #   sqlite3.Connection (search reads). Python's sqlite3
    #   requires the caller to serialise concurrent calls on the SAME
    #   connection object; the file lock only arbitrates across connections.
    _init_lock = threading.Lock()
    _query_lock = threading.Lock()

    def _get_tag_browser() -> TagBrowser:
        if state["tag_browser"] is not None:
            return state["tag_browser"]
        with _init_lock:
            if state["tag_browser"] is None:
                sfilter = state["demo_source"]
                state["tag_browser"] = TagBrowser(str(state["db_path"]), source_filter=sfilter)
            return state["tag_browser"]

    def _get_conn() -> sqlite3.Connection:
        # check_same_thread=False because threadpool threads share the lazy
        # Searcher connection. Concurrent calls on that shared Connection are
        # serialised by _query_lock (SQLite's file lock does NOT cover
        # same-connection concurrency). Per-request connections opened here
        # are used and closed within a single request thread.
        return connect(state["db_path"], check_same_thread=False)

    def _get_searcher() -> Searcher | None:
        """Lazy-construct Searcher; return None if model files missing (degraded mode).

        v0.3.6: WENJI_ENTITY_SOURCES (comma-separated source list) and
        WENJI_INTENT_SOURCES, when set, instantiate EntityScorer and
        IntentClassifier and inject them. Source items follow
        ``EntityScorer.from_sources`` syntax (``example:<name>`` or path).

        v0.3.6 (OPEN-7 補): WENJI_ENTITY_ALIAS_MAP (JSON file path mapping
        ``{alias: canonical_or_list}``) is forwarded to ``EntityScorer.from_sources``
        as ``alias_map``. WENJI_INTENT_SOURCE_TYPES (JSON file path mapping
        ``{intent: [source_type]}``) is forwarded to ``IntentClassifier.from_sources``
        as ``intent_source_types``. These enable full deployment-specific
        composition (e.g. private downstream consumer setup) over env-based
        loading.
        """
        if state["searcher"] is not None:
            return state["searcher"]
        with _init_lock:
            if state["searcher"] is not None:
                return state["searcher"]
            return _build_searcher()

    def _build_searcher() -> Searcher | None:
        """One-time Searcher construction; caller holds ``_init_lock``."""
        try:
            from wenji.ingest.embed import Embedder
            from wenji.search.entity import EntityScorer
            from wenji.search.intent import IntentClassifier

            conn = _get_conn()

            entity_scorer = state.get("entity_scorer")
            if entity_scorer is None:
                entity_sources = os.environ.get("WENJI_ENTITY_SOURCES", "").strip()
                if entity_sources:
                    try:
                        alias_map_path = os.environ.get("WENJI_ENTITY_ALIAS_MAP", "").strip()
                        alias_map: dict | None = None
                        if alias_map_path:
                            trusted = _check_trusted_path(alias_map_path, state["db_path"].parent)
                            if trusted is not None:
                                alias_map = json.loads(trusted.read_text(encoding="utf-8"))
                        entity_scorer = EntityScorer.from_sources(
                            [s.strip() for s in entity_sources.split(",") if s.strip()],
                            alias_map=alias_map,
                        )
                    except (FileNotFoundError, ValueError, OSError, json.JSONDecodeError) as exc:
                        logger.warning("WENJI_ENTITY_SOURCES failed (%s); skipping", exc)

            intent_classifier = state.get("intent_classifier")
            if intent_classifier is None:
                intent_sources = os.environ.get("WENJI_INTENT_SOURCES", "").strip()
                if intent_sources:
                    try:
                        ist_path = os.environ.get("WENJI_INTENT_SOURCE_TYPES", "").strip()
                        intent_source_types: dict | None = None
                        if ist_path:
                            trusted = _check_trusted_path(ist_path, state["db_path"].parent)
                            if trusted is not None:
                                intent_source_types = json.loads(
                                    trusted.read_text(encoding="utf-8")
                                )
                        intent_classifier = IntentClassifier.from_sources(
                            [s.strip() for s in intent_sources.split(",") if s.strip()],
                            intent_source_types=intent_source_types,
                        )
                    except (FileNotFoundError, ValueError, OSError, json.JSONDecodeError) as exc:
                        logger.warning("WENJI_INTENT_SOURCES failed (%s); skipping", exc)

            state["searcher"] = Searcher(
                conn,
                Embedder(),
                alpha=search_cfg.alpha,
                candidate_pool=search_cfg.candidate_pool,
                entity_scorer=entity_scorer,
                intent_classifier=intent_classifier,
            )
            return state["searcher"]
        except (ConfigError, WenjiError):
            return None

    def _get_aggregator() -> Aggregator:
        """Construct an Aggregator with a fresh DB connection + the configured LLM client."""
        return Aggregator(_get_conn(), llm_client=state["llm_client"])

    def _get_asker() -> Asker:
        """Construct an Asker; raise 503/504 when LLM or searcher are unavailable."""
        if state["llm_client"] is None:
            raise HTTPException(status_code=503, detail="LLM not configured")
        searcher = _get_searcher()
        if searcher is None:
            raise HTTPException(status_code=504, detail="search engine not ready")
        return Asker(_get_conn(), llm_client=state["llm_client"], searcher=searcher)

    def _parse_year(value: str | None) -> int | None:
        """Parse a year query param; non-numeric input drops the filter (no 500)."""
        if value is None:
            return None
        value = value.strip()
        return int(value) if value.isdigit() else None

    def _validate_history(raw: Any) -> list[dict[str, str]] | None:
        """Validate caller-held conversation turns for a follow-up ask.

        Mirrors the 400-on-bad-body style of this module rather than raising
        422: every other field in ``/api/ask`` validates the same way.
        """
        if raw is None:
            return None
        if not isinstance(raw, list):
            raise HTTPException(status_code=400, detail="'history' must be a list")
        if len(raw) > MAX_HISTORY_TURNS:
            raise HTTPException(
                status_code=400,
                detail=f"'history' accepts at most {MAX_HISTORY_TURNS} turns",
            )
        turns: list[dict[str, str]] = []
        for turn in raw:
            if not isinstance(turn, dict):
                raise HTTPException(status_code=400, detail="'history' items must be objects")
            role = turn.get("role")
            content = turn.get("content")
            if role not in ("user", "assistant"):
                raise HTTPException(
                    status_code=400,
                    detail="'history' role must be 'user' or 'assistant'",
                )
            if not isinstance(content, str) or not content.strip():
                raise HTTPException(
                    status_code=400,
                    detail="'history' content must be a non-empty string",
                )
            turns.append({"role": role, "content": content})
        return turns or None

    def _build_filter(filter_dict: dict | None, demo_src: str | None = None) -> Filter | None:
        """Build a Filter from request body dict, merging demo_source constraint.

        ``demo_src`` (from WENJI_DEMO_SOURCE) is always enforced as the
        source_type baseline — caller-supplied filter can further narrow
        (e.g. add a tag) but cannot widen beyond the demo source.
        """
        merged = dict(filter_dict) if filter_dict else {}
        if demo_src:
            merged.setdefault("source_type", demo_src)
        if not merged:
            return None
        try:
            return Filter(**merged)
        except TypeError as exc:
            raise HTTPException(status_code=400, detail=f"invalid filter: {exc}") from exc

    def _post_filter_results(
        conn: sqlite3.Connection,
        results: list[dict[str, Any]],
        *,
        tag: str | None,
        source_type: str | None,
        year: str | None = None,
    ) -> list[dict[str, Any]]:
        if not results or (tag is None and source_type is None and year is None):
            return results
        f_kwargs = {"tag": tag, "source_type": source_type}
        year_int = _parse_year(year)
        if year_int is not None:
            f_kwargs["pub_year"] = year_int
        f = Filter(**f_kwargs)
        clause, params = f.to_sql_where(table_alias="m")
        if not clause:
            return results
        f_kwargs = {"tag": tag, "source_type": source_type}
        year_int = _parse_year(year)
        if year_int is not None:
            f_kwargs["pub_year"] = year_int
        f = Filter(**f_kwargs)
        clause, params = f.to_sql_where(table_alias="m")
        if not clause:
            return results
        ids = [r["article_id"] for r in results]
        placeholders = ",".join(["?"] * len(ids))
        rows = conn.execute(
            f"SELECT m.article_id FROM articles_meta m "
            f"WHERE m.article_id IN ({placeholders}) AND {clause}",
            [*ids, *params],
        ).fetchall()
        allowed = {row[0] for row in rows}
        return [r for r in results if r["article_id"] in allowed]

    def _render_narrative(narrative: str | None) -> str | None:
        """Render model-generated markdown. Escapes raw HTML — see
        :func:`_llm_markdown_renderer`.

        Sanitising here rather than before the cache write is deliberate:
        the cache stores the raw text, so already-cached answers are
        neutralised on replay too.
        """
        if not narrative:
            return None
        return _llm_markdown_renderer().render(narrative)

    def _llm_health() -> dict[str, Any]:
        """LLM state remembered from past calls; never calls a provider.

        ``/healthz`` skips the API key, so only roles and reasons appear.
        """
        client = state["llm_client"]
        health: dict[str, Any] = {"configured": client is not None, "active": None, "providers": []}
        if hasattr(client, "status"):
            health.update(client.status())
        return health

    @app.get("/healthz")
    def healthz() -> dict[str, Any]:
        return {
            "status": "ok",
            "searcher_ready": state["searcher"] is not None,
            "llm": _llm_health(),
        }

    @app.get("/robots.txt", response_class=PlainTextResponse)
    def robots_txt() -> PlainTextResponse:
        # When WENJI_SITE_URL is unset, default to conservative deny so private
        # corpora are not crawled by default. When set, emit a permissive policy
        # plus a sitemap line for that site.
        if not branding.site_url:
            return PlainTextResponse("User-agent: *\nDisallow: /\n")  # already covers /ask
        body = (
            "User-agent: *\n"
            "Allow: /\n"
            "Disallow: /api/\n"
            # Generated answers/reports are not indexable content, and ?q=
            # would mint unlimited crawlable URLs.
            "Disallow: /ask\n"
            "Disallow: /aggregate\n"
            "\n"
            "# AI Bots\n"
            "User-agent: GPTBot\nAllow: /\n"
            "User-agent: ChatGPT-User\nAllow: /\n"
            "User-agent: Claude-WebCheck\nAllow: /\n"
            "User-agent: ClaudeBot\nAllow: /\n"
            "User-agent: Google-Extended\nAllow: /\n"
            "User-agent: PerplexityBot\nAllow: /\n"
            "User-agent: YouBot\nAllow: /\n"
            "\n"
            f"Sitemap: {branding.site_url}/sitemap.xml\n"
        )
        return PlainTextResponse(body)

    @app.get("/llms.txt", response_class=PlainTextResponse)
    def llms_txt() -> PlainTextResponse:
        if not branding.site_url:
            raise HTTPException(status_code=404)
        name = branding.site_name or "wenji"
        body = (
            f"# {name} Knowledge Engine\n"
            "中文 markdown 知識搜尋引擎。\n"
            "\n"
            "## Core Links\n"
            f"- [Home]({branding.site_url}/)\n"
            f"- [Sitemap]({branding.site_url}/sitemap.xml)\n"
        )
        return PlainTextResponse(body)

    @app.get("/ai.txt", response_class=PlainTextResponse)
    def ai_txt() -> str:
        return "User-agent: *\nAllow: /article/*.md\nAllow: /article/*\n"

    @app.get("/sitemap.xml")
    def sitemap_xml() -> Response:
        if not branding.site_url:
            raise HTTPException(status_code=404)
        body = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
            f"  <url><loc>{branding.site_url}/</loc><priority>1.0</priority></url>\n"
            "</urlset>"
        )
        return Response(content=body, media_type="application/xml")

    def _compute_facets(
        conn: sqlite3.Connection,
        top: int = 15,
        *,
        query_ids: set[str] | None = None,
    ) -> dict[str, Any]:
        """Compute corpus-wide tag/source_type facets, optionally narrowed.

        ``query_ids`` is the article_id set that the *current* search would
        surface (typically the hybrid top-50 candidate pool). Restricting
        ``query_count`` to that exact set guarantees that
        ``facet count = clicks-yields count``: if facet shows ``(c/q)`` then
        clicking the tag returns ``min(q, 10)`` results.
        """
        if top <= 0:
            top = 15
        top = min(top, 50)
        # query-aware tag/source_type counts, limited to articles matching `query`
        tag_q_counts: dict[str, int] = {}
        source_q_counts: dict[str, int] = {}
        if query_ids:
            ids = list(query_ids)
            # SQLite has a default 999-parameter limit; chunk if needed
            for offset in range(0, len(ids), 900):
                chunk = ids[offset : offset + 900]
                placeholders = ",".join(["?"] * len(chunk))
                try:
                    rows = conn.execute(
                        "SELECT je.value AS tag, COUNT(*) AS c "
                        f"FROM articles_meta m, json_each(NULLIF(m.tags, '')) je "
                        f"WHERE m.article_id IN ({placeholders}) "
                        "GROUP BY je.value",
                        chunk,
                    ).fetchall()
                    for name, c in rows:
                        tag_q_counts[name] = tag_q_counts.get(name, 0) + c
                except sqlite3.OperationalError:
                    pass
                try:
                    rows = conn.execute(
                        "SELECT source_type, COUNT(*) AS c "
                        f"FROM articles_meta "
                        f"WHERE article_id IN ({placeholders}) "
                        "AND source_type IS NOT NULL AND source_type != '' "
                        "GROUP BY source_type",
                        chunk,
                    ).fetchall()
                    for name, c in rows:
                        source_q_counts[name] = source_q_counts.get(name, 0) + c
                except sqlite3.OperationalError:
                    pass

        try:
            tag_rows = conn.execute(
                "SELECT je.value AS tag, COUNT(*) AS c "
                "FROM articles_meta m, json_each(NULLIF(m.tags, '')) je "
                "WHERE IFNULL(m.category, '') != 'excluded' "
                "GROUP BY je.value "
                "ORDER BY c DESC, je.value ASC "
                "LIMIT ?",
                (top,),
            ).fetchall()
        except sqlite3.OperationalError:
            tag_rows = []
        try:
            source_rows = conn.execute(
                "SELECT source_type, COUNT(*) AS c "
                "FROM articles_meta "
                "WHERE source_type IS NOT NULL AND source_type != '' "
                "AND IFNULL(category, '') != 'excluded' "
                "GROUP BY source_type "
                "ORDER BY c DESC, source_type ASC "
                "LIMIT ?",
                (top,),
            ).fetchall()
        except sqlite3.OperationalError:
            source_rows = []

        def _decorate(rows, q_counts):
            decorated = [
                {
                    "name": r[0],
                    "count": r[1],
                    "query_count": q_counts.get(r[0], 0) if query_ids is not None else None,
                }
                for r in rows
            ]
            # When a query narrows the corpus, surface query-relevant
            # facets first by sorting on query_count desc, breaking ties
            # by corpus count desc.
            if query_ids is not None:
                decorated.sort(key=lambda f: (-(f["query_count"] or 0), -f["count"]))
            return decorated

        return {
            "tags": _decorate(tag_rows, tag_q_counts),
            "source_types": _decorate(source_rows, source_q_counts),
            "query_aware": query_ids is not None,
        }

    @app.get("/api/facets")
    def api_facets(top: int = 15) -> JSONResponse:
        """Return top tags + source_types for the entity sidebar (D7).

        Always corpus-wide here — the query-aware variant is computed only
        inside the `/` index handler where search results are available.
        """
        conn = _get_conn()
        demo_src = state["demo_source"]
        try:
            facets = _compute_facets(conn, top)
            # In demo mode, hide source_types other than the pinned one
            if demo_src:
                facets["source_types"] = [
                    s for s in facets["source_types"] if s["name"] == demo_src
                ]
            return JSONResponse(facets)
        finally:
            conn.close()

    @app.get("/api/axes")
    def api_axes() -> dict[str, Any]:
        conn = _get_conn()
        demo_src = state["demo_source"]
        try:
            if demo_src:
                sql = (
                    "SELECT a.axis_id, COUNT(*) FROM article_axes a "
                    "JOIN articles_meta m ON a.article_id = m.article_id "
                    "WHERE a.axis_id != ? AND m.source_type = ? "
                    "GROUP BY a.axis_id ORDER BY 2 DESC"
                )
                params = (UNCLASSIFIED, demo_src)
            else:
                sql = (
                    "SELECT axis_id, COUNT(*) FROM article_axes "
                    "WHERE axis_id != ? GROUP BY axis_id ORDER BY 2 DESC"
                )
                params = (UNCLASSIFIED,)
            rows = conn.execute(sql, params).fetchall()
        finally:
            conn.close()
        cfg: AxesConfig | None = state.get("axes_config")
        parents = {a.id: a.parent for a in cfg.axes} if cfg else {}
        return {"axes": [{"id": r[0], "parent": parents.get(r[0]), "count": r[1]} for r in rows]}

    @app.get("/api/stats")
    def api_stats() -> JSONResponse:
        """Read-only corpus + index stats (v0.3.3 observability)."""
        from wenji.observability import compute_stats

        conn = _get_conn()
        try:
            return JSONResponse(compute_stats(conn, state.get("axes_config")))
        finally:
            conn.close()

    @app.get("/api/segment")
    def api_segment(q: str = "") -> JSONResponse:
        """Read-only query pipeline trace (v0.3.3 observability)."""
        from wenji.observability import compute_segment_trace

        if not q.strip():
            return JSONResponse(
                status_code=400,
                content={"error": "query parameter 'q' is required"},
            )
        entity_scorer = None
        intent_classifier = None
        searcher = _get_searcher()
        if searcher is not None:
            entity_scorer = getattr(searcher, "entity_scorer", None)
            intent_classifier = getattr(searcher, "intent_classifier", None)
        with _query_lock:
            trace = compute_segment_trace(
                q,
                entity_scorer=entity_scorer,
                intent_classifier=intent_classifier,
            )
        return JSONResponse(trace)

    @app.get("/api/search")
    def api_search(q: str, axis: str | None = None, limit: int | None = None) -> JSONResponse:
        # Explicit per-request limit always wins; unset falls back to
        # search.default_limit from WENJI_CONFIG.
        if limit is None:
            limit = search_cfg.default_limit
        limit = max(0, min(limit, 200))
        s = _get_searcher()
        if s is None:
            return JSONResponse(
                status_code=504,
                content={
                    "error": "search engine starting up",
                    "detail": (
                        "Embedder model files not found. "
                        "Run `wenji download-model` (Group 9) or set WENJI_MODEL_DIR."
                    ),
                },
            )
        demo_src = state["demo_source"]
        # In demo mode the source filter is applied *after* retrieval, so asking
        # the searcher for exactly `limit` rows meant a small limit could be
        # filtered down to nothing (measured: limit=3 returned 0 results on a
        # corpus with plenty of matches). Over-fetch first, truncate last —
        # matching the index route's fetch_limit.
        fetch_limit = max(limit * 5, 50) if demo_src else limit
        try:
            with _query_lock:
                results = s.search(q, axis=axis, limit=fetch_limit)
            if demo_src:
                filter_conn = _get_conn()
                try:
                    results = _post_filter_results(
                        filter_conn, results, tag=None, source_type=demo_src
                    )
                finally:
                    filter_conn.close()
                results = results[:limit]
            _log_search(q, results)
            return JSONResponse({"results": results, "query": q})
        except WenjiError as exc:
            return JSONResponse(status_code=504, content={"error": str(exc)})

    @app.get("/api/aggregate/subtypes")
    def api_aggregate_subtypes() -> JSONResponse:
        """List distinct non-empty subtypes in the corpus, with article counts.

        Used by the chat panel to render a checkbox group instead of asking
        the user to type the exclusion list manually.
        """
        conn = _get_conn()
        demo_src = state["demo_source"]
        try:
            if demo_src:
                sql = (
                    "SELECT subtype, COUNT(*) FROM articles_meta "
                    "WHERE subtype IS NOT NULL AND subtype != '' AND source_type = ? "
                    "GROUP BY subtype ORDER BY 2 DESC"
                )
                params = (demo_src,)
            else:
                sql = (
                    "SELECT subtype, COUNT(*) FROM articles_meta "
                    "WHERE subtype IS NOT NULL AND subtype != '' "
                    "GROUP BY subtype ORDER BY 2 DESC"
                )
                params = ()
            rows = conn.execute(sql, params).fetchall()
        finally:
            conn.close()
        return JSONResponse({"subtypes": [{"name": r[0], "count": r[1]} for r in rows]})

    @app.post("/api/aggregate/topic")
    async def api_aggregate_topic(request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except ValueError:
            raise HTTPException(status_code=400, detail="invalid JSON body") from None
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="body must be a JSON object")
        tag = body.get("tag")
        if not isinstance(tag, str) or not tag.strip():
            raise HTTPException(status_code=400, detail="missing or empty 'tag'")
        k_raw = body.get("k", 5)
        if not isinstance(k_raw, int) or k_raw <= 0:
            raise HTTPException(status_code=400, detail="'k' must be a positive integer")
        k_raw = min(k_raw, 50)
        filter_obj = _build_filter(body.get("filter"), demo_src=state["demo_source"])

        def _run():
            agg = _get_aggregator()
            try:
                return agg.topic_summary(tag, filter=filter_obj, k=k_raw)
            finally:
                agg.db.close()

        result = await run_in_threadpool(_run)
        payload = asdict(result)
        payload["narrative_html"] = _render_narrative(result.narrative)
        # 讓前端能區分「部署未啟用 LLM」（恆常）與「LLM 這次失敗」（暫時）。
        payload["llm_configured"] = state["llm_client"] is not None
        return JSONResponse(payload)

    @app.post("/api/ask")
    async def api_ask(request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except ValueError:
            raise HTTPException(status_code=400, detail="invalid JSON body") from None
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="body must be a JSON object")
        q = body.get("q")
        if not isinstance(q, str) or not q.strip():
            raise HTTPException(status_code=400, detail="missing or empty 'q'")
        k_raw = body.get("k", 5)
        if not isinstance(k_raw, int) or k_raw <= 0:
            raise HTTPException(status_code=400, detail="'k' must be a positive integer")
        k_raw = min(k_raw, 50)
        axis = body.get("axis")
        if axis is not None and not isinstance(axis, str):
            raise HTTPException(status_code=400, detail="'axis' must be a string or null")
        history = _validate_history(body.get("history"))
        filter_obj = _build_filter(body.get("filter"), demo_src=state["demo_source"])

        # Off the event loop: both the lazy model load in _get_asker and the
        # LLM call can take many seconds and would stall every other request.
        def _run():
            asker = _get_asker()
            try:
                answer = asker.ask(
                    q,
                    k=k_raw,
                    axis=axis,
                    filter=filter_obj,
                    history=history,
                    db_lock=_query_lock,
                )
            finally:
                asker.db.close()
            if query_log:
                ids = [r.article_id for r in answer.retrieval]
                # Failed answers are never cached, so None always means "failed now".
                outcome = ask_outcome(ids, answer.answer, failed=answer.answer is None)
                query_log.record("ask", q, ids, outcome)
            return answer

        result = await run_in_threadpool(_run)
        payload = asdict(result)
        payload["narrative_html"] = _render_narrative(result.answer)
        return JSONResponse(payload)

    @app.get("/api/ask/stream")
    def api_ask_stream(
        q: str,
        k: int = 5,
        axis: str | None = None,
        history_b64: str | None = None,
    ) -> Response:
        """Server-sent events variant of ``/api/ask``.

        Emits ``meta`` (citations, as soon as retrieval finishes), then one
        ``delta`` per answer fragment, then ``done``. ``EventSource`` only
        issues GET requests, hence the querystring history parameter.
        """
        if not q.strip():
            raise HTTPException(status_code=400, detail="missing or empty 'q'")
        if k <= 0:
            raise HTTPException(status_code=400, detail="'k' must be a positive integer")
        k = min(k, 50)
        history = None
        if history_b64:
            try:
                decoded = base64.b64decode(history_b64, validate=True).decode("utf-8")
                history_raw = json.loads(decoded)
            except (ValueError, UnicodeDecodeError) as exc:
                raise HTTPException(
                    status_code=400,
                    detail=f"'history_b64' must be base64-encoded JSON: {exc}",
                ) from None
            history = _validate_history(history_raw)
        asker = _get_asker()
        filter_obj = _build_filter(None, demo_src=state["demo_source"])

        def _sse(event: str, data: dict[str, Any]) -> str:
            return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"

        def _events():
            # close() lives here, not in the route body: the generator outlives
            # the request handler and a caller can disconnect mid-stream.
            text_parts: list[str] = []
            article_ids: list[str] = []
            outcome: str | None = None
            retrieved = False
            try:
                for ev in asker.ask_stream(
                    q,
                    k=k,
                    axis=axis,
                    filter=filter_obj,
                    history=history,
                    db_lock=_query_lock,
                ):
                    if ev.kind == "meta":
                        article_ids = [r.article_id for r in ev.retrieval]
                        retrieved = True
                        yield _sse(
                            "meta",
                            {
                                "citations": [asdict(c) for c in ev.citations],
                                "retrieval": [asdict(r) for r in ev.retrieval],
                            },
                        )
                    elif ev.kind == "delta":
                        text_parts.append(ev.text or "")
                        yield _sse("delta", {"text": ev.text})
                    else:
                        # Deltas render progressively as plain text; the final
                        # event carries the markdown-rendered whole so the
                        # client can swap it in (same renderer as POST /api/ask).
                        done_payload: dict[str, Any] = {}
                        full_text = "".join(text_parts)
                        # Before the yield: the client may hang up on receiving it.
                        outcome = ask_outcome(article_ids, full_text, failed=ev.failed)
                        if full_text:
                            done_payload["narrative_html"] = _render_narrative(full_text)
                        yield _sse("done", done_payload)
            except WenjiError as exc:
                logger.warning("ask stream aborted: %s", exc)
                yield _sse("error", {"detail": str(exc)})
            except GeneratorExit:
                # The visitor left; "done" may already have settled the outcome.
                if outcome is None:
                    outcome = "no_results" if retrieved and not article_ids else "interrupted"
                raise
            finally:
                asker.db.close()
                # Still None after a server error, which is not logged (like a 5xx).
                if query_log and outcome:
                    query_log.record("ask", q, article_ids, outcome)

        return _EventStreamResponse(
            _events(),
            headers={
                "Cache-Control": "no-cache",
                # Cloudflare / nginx must not buffer, or the whole point of
                # streaming is lost (verified against the tunnel at rollout).
                "X-Accel-Buffering": "no",
            },
        )

    @app.post("/api/aggregate/concept")
    async def api_aggregate_concept(request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except ValueError:
            raise HTTPException(status_code=400, detail="invalid JSON body") from None
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="body must be a JSON object")
        concept = body.get("concept")
        if not isinstance(concept, str) or not concept.strip():
            raise HTTPException(status_code=400, detail="missing or empty 'concept'")
        top_sources = body.get("top_sources", 4)
        per_source = body.get("per_source", 3)
        if not isinstance(top_sources, int) or top_sources <= 0:
            raise HTTPException(status_code=400, detail="'top_sources' must be a positive integer")
        if not isinstance(per_source, int) or per_source <= 0:
            raise HTTPException(status_code=400, detail="'per_source' must be a positive integer")
        top_sources = min(top_sources, 20)
        per_source = min(per_source, 10)
        filter_obj = _build_filter(body.get("filter"), demo_src=state["demo_source"])

        def _run():
            agg = _get_aggregator()
            try:
                return agg.concept_perspectives(
                    concept,
                    filter=filter_obj,
                    top_sources=top_sources,
                    per_source=per_source,
                )
            finally:
                agg.db.close()

        result = await run_in_threadpool(_run)
        payload = asdict(result)
        payload["narrative_html"] = _render_narrative(result.narrative)
        payload["consensus_html"] = [_render_narrative(c) for c in (result.consensus or [])]
        payload["disagreements_html"] = [_render_narrative(d) for d in (result.disagreements or [])]
        payload["llm_configured"] = state["llm_client"] is not None
        return JSONResponse(payload)

    @app.get("/tags", response_class=HTMLResponse)
    def tags_index(request: Request):
        browser = _get_tag_browser()
        tags = browser.list_tags()
        # Starlette 1.0 dropped the legacy (name, context) signature; passing
        # the dict as the template name raised TypeError → HTTP 500.
        return templates.TemplateResponse(
            request, "tags_index.html", {"tags": tags, "title": "所有標籤"}
        )

    @app.get("/tag/{name}", response_class=HTMLResponse)
    def tag_detail(request: Request, name: str):
        browser = _get_tag_browser()
        detail = browser.get_tag_detail(name)
        if not detail:
            raise HTTPException(status_code=404, detail="Tag not found")
        related = browser.get_related_tags(name)
        return templates.TemplateResponse(
            request, "tag_detail.html", {"tag": detail, "related_tags": related}
        )

    @app.get("/api/tags")
    def api_tags():
        browser = _get_tag_browser()
        return {"tags": [{"name": t[0], "count": t[1]} for t in browser.list_tags()]}

    @app.get("/ask", response_class=HTMLResponse)
    def ask_page(request: Request, q: str = ""):
        """Standalone ask page.

        Server-renders the shell (so ``?q=`` links are shareable and degrade to
        a readable page without JS); answers and citations arrive over SSE.
        """
        return templates.TemplateResponse(request, "ask.html", {"query": q})

    @app.get("/aggregate", response_class=HTMLResponse)
    def aggregate_page(request: Request) -> HTMLResponse:
        """Standalone aggregation page (topic summary / concept comparison).

        Server-renders the shell only; reports arrive via the JSON aggregate
        endpoints from aggregate.js.
        """
        return templates.TemplateResponse(request, "aggregate.html", {"query": ""})

    @app.get("/", response_class=HTMLResponse)
    def index(
        request: Request,
        q: str = "",
        axis: str | None = None,
        tag: str | None = None,
        source_type: str | None = None,
        year: str | None = None,
        limit: int = Query(default=50, ge=1, le=200),
    ) -> HTMLResponse:
        results: list[dict[str, Any]] = []
        candidate_ids: set[str] | None = None
        error_message: str | None = None
        # Demo mode: pre-fill source_type if user is actively searching/browsing
        demo_src = state["demo_source"]
        if demo_src and not source_type and (q or tag or year):
            source_type = demo_src
        # Browse-by-facet: tag/source_type/year without a query lists matching
        # articles directly from articles_meta (newest first), so users can
        # explore a tag in isolation from the article-page tag chips.
        if not q and (tag or source_type or year):
            browse_conn = _get_conn()
            try:
                f_kwargs = {"tag": tag, "source_type": source_type}
                year_int = _parse_year(year)
                if year_int is not None:
                    f_kwargs["pub_year"] = year_int
                f = Filter(**f_kwargs)
                clause, params = f.to_sql_where(table_alias="m")
                sql = (
                    "SELECT m.article_id, m.title, m.source_type, m.category, m.pub_date "
                    "FROM articles_meta m "
                    "WHERE IFNULL(m.category, '') != 'excluded'"
                    + (f" AND {clause}" if clause else "")
                    + " ORDER BY COALESCE(m.pub_date, '') DESC LIMIT ?"
                )
                params.append(limit)
                rows = browse_conn.execute(sql, params).fetchall()
                results = [
                    {
                        "article_id": r[0],
                        "title": r[1],
                        "source_type": r[2],
                        "category": r[3],
                        "pub_date": r[4],
                        "hybrid_score": None,
                        "content_snippet": "",
                    }
                    for r in rows
                ]
            finally:
                browse_conn.close()
        elif q:
            s = _get_searcher()
            if s is None:
                error_message = (
                    "搜尋引擎啟動中（embedder 模型檔尚未就緒）。"
                    "請執行 `wenji download-model` 或設定 WENJI_MODEL_DIR 後重試。"
                )
            else:
                try:
                    # Always pull 50 candidates so (a) the facet sidebar's
                    # query_count reflects the same set the user would see
                    # after clicking, and (b) tag/source_type post-filter
                    # has enough headroom for rare facets.
                    fetch_limit = 50
                    with _query_lock:
                        results = s.search(q, axis=axis, limit=fetch_limit)
                    candidate_ids = {r["article_id"] for r in results}
                    if tag or source_type or year:
                        filter_conn = _get_conn()
                        try:
                            results = _post_filter_results(
                                filter_conn, results, tag=tag, source_type=source_type, year=year
                            )
                        finally:
                            filter_conn.close()
                    results = results[:10]
                    _log_search(q, results)
                except WenjiError as exc:
                    error_message = f"搜尋失敗：{exc}"

        # axes for filter sidebar
        try:
            conn = _get_conn()
            try:
                if demo_src:
                    sql = (
                        "SELECT a.axis_id, COUNT(*) FROM article_axes a "
                        "JOIN articles_meta m ON a.article_id = m.article_id "
                        "WHERE a.axis_id != ? AND m.source_type = ? "
                        "GROUP BY a.axis_id ORDER BY 2 DESC"
                    )
                    params = (UNCLASSIFIED, demo_src)
                else:
                    sql = (
                        "SELECT axis_id, COUNT(*) FROM article_axes "
                        "WHERE axis_id != ? GROUP BY axis_id ORDER BY 2 DESC"
                    )
                    params = (UNCLASSIFIED,)
                axis_rows = conn.execute(sql, params).fetchall()
            finally:
                conn.close()
            cfg: AxesConfig | None = state.get("axes_config")
            axes = []
            for r in axis_rows:
                axis_def = cfg.find_axis(r[0]) if cfg else None
                depth = len(cfg.ancestors(r[0])) if cfg and axis_def else 0
                axes.append(
                    {
                        "id": r[0],
                        "parent": axis_def.parent if axis_def else None,
                        "depth": depth,
                        "count": r[1],
                    }
                )
        except sqlite3.OperationalError:
            axes = []

        # Facet sidebar (top tags + source_types) — best-effort, ignore failures
        try:
            conn = _get_conn()
            try:
                facets = _compute_facets(conn, 15, query_ids=candidate_ids)
                if demo_src:
                    facets["source_types"] = [
                        s for s in facets["source_types"] if s["name"] == demo_src
                    ]
            finally:
                conn.close()
        except sqlite3.OperationalError:
            facets = {"tags": [], "source_types": [], "query_aware": False}

        return templates.TemplateResponse(
            request,
            "index.html",
            {
                "query": q,
                "q": q,
                "axis": axis,
                "tag": tag,
                "source_type": source_type,
                "year": year,
                "topic_shortcuts": web_cfg.topic_shortcuts,
                "hero_title": web_cfg.hero_title,
                "hero_subtitle": web_cfg.hero_subtitle,
                "search_placeholder": web_cfg.search_placeholder,
                "results": results,
                "axes": axes,
                "facets": facets,
                "error": error_message,
            },
        )

    @app.get("/article/{article_id}", response_model=None)
    @app.get("/article/{article_id}.md", response_model=None)
    def article(
        request: Request,
        article_id: str,
        q: str = "",
    ) -> HTMLResponse | PlainTextResponse:
        conn = _get_conn()
        try:
            meta = conn.execute(
                "SELECT article_id, title, source_type, author, pub_date, "
                "category, tags, source_url, description, chunk_count "
                "FROM articles_meta WHERE article_id = ?",
                (article_id,),
            ).fetchone()
            if meta is None:
                raise HTTPException(status_code=404, detail=f"article not found: {article_id}")
            content_row = conn.execute(
                "SELECT content_raw FROM articles_fts WHERE article_id = ?",
                (article_id,),
            ).fetchone()
            content = (content_row[0] if content_row else "") or ""

            # If the article was chunked, list chunk_text_raw + chunk_index in
            # order so the template can render anchorable sections. Otherwise
            # fall back to whole-content render.
            chunk_count = int(meta[9] or 0)
            chunks: list[dict] = []
            matched_indexes: set[int] = set()
            if chunk_count > 0:
                chunk_rows = conn.execute(
                    """
                    SELECT chunk_index, chunk_text_raw
                    FROM chunks_fts
                    WHERE article_id = ?
                    ORDER BY CAST(chunk_index AS INTEGER)
                    """,
                    (article_id,),
                ).fetchall()
                chunks = [
                    {
                        "chunk_index": int(r[0]),
                        "chunk_text": r[1] or "",
                        "chunk_text_html": _render_chunk(r[1] or "", q),
                        "preview": _plain_preview(r[1] or "", 36),
                    }
                    for r in chunk_rows
                ]
                # If a query was passed, mark which chunks match (for highlight + scroll)
                if q.strip():
                    from wenji.search.bm25 import build_fts_query

                    fts_query = build_fts_query(q)
                    if fts_query:
                        try:
                            mrows = conn.execute(
                                """
                                SELECT chunk_index FROM chunks_fts
                                WHERE chunks_fts MATCH ? AND article_id = ?
                                """,
                                (fts_query, article_id),
                            ).fetchall()
                            matched_indexes = {int(r[0]) for r in mrows}
                        except sqlite3.OperationalError:
                            matched_indexes = set()
        finally:
            conn.close()

        import json as _json

        try:
            tag_list = _json.loads(meta[6]) if meta[6] else []
        except _json.JSONDecodeError:
            tag_list = []
        if not isinstance(tag_list, list):
            tag_list = []

        # AEO: Markdown Content Negotiation
        accept_header = request.headers.get("Accept", "")
        if "text/markdown" in accept_header or request.url.path.endswith(".md"):
            md_content = f"# {meta[1]}\n\n"
            md_content += f"- **Date**: {meta[4]}\n"
            md_content += f"- **Author**: {meta[3]}\n"
            md_content += f"- **Source**: {meta[2]}\n\n"
            md_content += content
            return PlainTextResponse(md_content, media_type="text/markdown")

        article_data = {
            "article_id": meta[0],
            "title": meta[1],
            "source_type": meta[2],
            "author": meta[3],
            "pub_date": meta[4],
            "category": meta[5],
            "tags": meta[6],
            "tag_list": tag_list,
            "source_url": meta[7],
            "description": meta[8],
            "content_html": _render_chunk(content or "", q),
            "chunks": chunks,
            "matched_indexes": sorted(matched_indexes),
            "query": q,
        }
        return templates.TemplateResponse(request, "article.html", {"article": article_data})

    return app


# Module-level app for `uvicorn wenji.web.app:app`
app = create_app()
