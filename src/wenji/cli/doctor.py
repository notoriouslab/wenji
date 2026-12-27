"""``wenji doctor`` — db consistency health check.

Read-only. Reports L2 (cross-table derived-from sanity, sub-rules c/d/e)
+ L3 (sample MATCH validation) inconsistencies. Exit 0 if OK, 1 if any
issue detected. ``--llm`` additionally calls each configured LLM provider
once; without it no network request is made. Optional ``--sample-keywords``
CSV overrides the default Chinese keyword set for non-Chinese corpora.
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import typer


def _check_llm() -> bool:
    """Ask every configured provider one short question; True if none failed."""
    from wenji.aggregate.provider import llm_from_env

    client = llm_from_env()
    if client is None:
        typer.echo("LLM: not configured (set WENJI_LLM_BASE_URL, _API_KEY and _MODEL)")
        return True
    ok = True
    typer.echo("LLM:")
    for role, provider in client.providers:
        started = time.monotonic()
        try:
            provider.chat([{"role": "user", "content": "請只回覆一個字：好"}])
            outcome = f"OK ({time.monotonic() - started:.1f}s)"
        except Exception as exc:  # report every provider, whatever went wrong
            ok = False
            outcome = f"FAIL ({getattr(exc, 'reason', type(exc).__name__)})"
        typer.echo(f"  {role} ({provider.model}): {outcome}")
    return ok


def command(
    db: Path = typer.Option(
        Path(os.environ.get("WENJI_DB_PATH", "data/wenji.db")),
        help="SQLite DB path (defaults to $WENJI_DB_PATH or data/wenji.db).",
    ),
    sample_keywords: str = typer.Option(
        "",
        "--sample-keywords",
        help=(
            "CSV of keywords for FTS sample MATCH validation. "
            "Empty / whitespace = use default Chinese set "
            "(神, 人, 心, 天, 之)."
        ),
    ),
    llm: bool = typer.Option(
        False,
        "--llm",
        help="Also call each configured LLM provider once (uses a little quota).",
    ),
) -> None:
    """Check wenji db consistency, and optionally the LLM providers."""
    from wenji.core.db import connect
    from wenji.observability.health import DEFAULT_SAMPLE_KEYWORDS, check_consistency

    if not db.exists():
        typer.echo(f"error: DB not found at {db}", err=True)
        sys.exit(2)

    parsed = [k.strip() for k in sample_keywords.split(",") if k.strip()]
    keywords = tuple(parsed) if parsed else DEFAULT_SAMPLE_KEYWORDS

    conn = connect(db)
    try:
        report = check_consistency(conn, keywords)
    finally:
        conn.close()

    typer.echo(report.format())
    llm_ok = _check_llm() if llm else True
    sys.exit(0 if report.ok and llm_ok else 1)
