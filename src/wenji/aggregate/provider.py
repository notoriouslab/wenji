"""Build the configured LLM client from ``WENJI_LLM_*`` environment variables.

Shared by the web app and the CLI, so neither has to import the other.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable

from wenji.aggregate.llm import FallbackLLMClient, LLMClient
from wenji.config.llm import load_llm_extra_body_from_env

logger = logging.getLogger(__name__)

PRIMARY_PREFIX = "WENJI_LLM_"
FALLBACK_PREFIX = "WENJI_LLM_FALLBACK_"

_REQUIRED = ("BASE_URL", "API_KEY", "MODEL")

_ALLOWED_LLM_BASE_URL_PREFIXES = (
    "https://",
    "http://localhost",
    "http://127.0.0.1",
    "http://100.",
)


def _missing(prefix: str) -> list[str]:
    names = [prefix + field for field in _REQUIRED]
    return [name for name in names if not os.environ.get(name, "").strip()]


def _output_transform_from_env() -> Callable[[str], str] | None:
    """Pick the Traditional-Chinese conversion applied to model output, if any.

    Opt-in because wenji is domain-neutral; some models occasionally slip into
    Simplified even when asked for Traditional.
    """
    from wenji.core.zh import to_traditional, to_traditional_keep_wording

    mode = os.environ.get("WENJI_LLM_OUTPUT_ZH", "").strip().lower()
    if mode == "tw":
        return to_traditional_keep_wording
    if mode == "twp":
        return to_traditional
    if mode:
        logger.warning("WENJI_LLM_OUTPUT_ZH must be tw or twp; ignoring it")
    legacy = os.environ.get("WENJI_LLM_OUTPUT_S2TWP", "").strip().lower()
    return to_traditional if legacy in {"1", "true", "yes", "on"} else None


def _llm_client_from_env(prefix: str = PRIMARY_PREFIX) -> LLMClient | None:
    """Build one LLMClient from the *prefix* variables, or None when unset.

    The base URL must start with one of ``_ALLOWED_LLM_BASE_URL_PREFIXES``;
    anything else is treated as unset to prevent SSRF via env injection.
    The timeout and output conversion are shared by every provider.
    """
    if _missing(prefix):
        return None
    base_url, api_key, model = (os.environ[prefix + field].strip() for field in _REQUIRED)
    if not base_url.startswith(_ALLOWED_LLM_BASE_URL_PREFIXES):
        logger.warning(
            # Not the value: a URL can carry credentials.
            "%sBASE_URL not in allowed prefixes; treating as unset",
            prefix,
        )
        return None
    timeout = min(float(os.environ.get("WENJI_LLM_TIMEOUT", "10.0")), 30.0)
    return LLMClient(
        base_url=base_url,
        model=model,
        api_key=api_key,
        timeout=timeout,
        output_transform=_output_transform_from_env(),
        extra_body=load_llm_extra_body_from_env(prefix + "EXTRA_BODY"),
    )


def llm_from_env() -> FallbackLLMClient | None:
    """Return the primary provider plus its optional backup, or None when unset.

    A backup without a primary counts as unconfigured. A half-configured
    backup is ignored with a warning naming the missing variables.
    """
    primary = _llm_client_from_env()
    if primary is None:
        return None
    providers = [("primary", primary)]
    missing = _missing(FALLBACK_PREFIX)
    if not missing:
        backup = _llm_client_from_env(FALLBACK_PREFIX)
        if backup is not None:
            providers.append(("backup", backup))
    elif len(missing) < len(_REQUIRED):
        logger.warning("LLM fallback ignored; missing %s", ", ".join(missing))
    return FallbackLLMClient(providers)
