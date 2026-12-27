"""Optional Traditional-Chinese normalisation for model output.

wenji is domain-neutral, so Simplified→Traditional conversion is opt-in
(``WENJI_LLM_OUTPUT_ZH``, or the older ``WENJI_LLM_OUTPUT_S2TWP``) and depends
on the optional ``opencc`` extra.
A model asked for Traditional Chinese usually complies, but some models
occasionally slip into Simplified; this is the belt-and-suspenders guarantee
for Traditional-Chinese deployments.
"""

from __future__ import annotations

import functools


@functools.cache
def _converter(config: str):
    try:
        from opencc import OpenCC
    except ImportError as exc:  # pragma: no cover - exercised via error message test
        raise RuntimeError(
            "Traditional-Chinese output conversion is enabled "
            "(WENJI_LLM_OUTPUT_ZH or WENJI_LLM_OUTPUT_S2TWP) but opencc is not installed. "
            "Install the optional dependency: pip install 'wenji[s2twp]'."
        ) from exc
    return OpenCC(config)


def to_traditional(text: str) -> str:
    """Convert Simplified Chinese to Taiwan-standard Traditional (``s2twp``).

    No-op for empty text; idempotent on text that is already Traditional.
    Raises :class:`RuntimeError` if opencc is not installed.
    """
    if not text:
        return text
    return _converter("s2twp").convert(text)


def to_traditional_keep_wording(text: str) -> str:
    """Convert characters only (``s2tw``), keeping the author's words.

    ``s2twp`` also swaps in Taiwanese computing terms, which rewrites correct
    prose: ``證明文件`` becomes ``證明檔案``. An original ``台`` is kept too, since
    official names use it as often as ``臺``.
    """
    if not text:
        return text
    converted = _converter("s2tw").convert(text)
    if len(converted) != len(text):
        return converted
    return "".join(
        "台" if (old, new) == ("台", "臺") else new
        for old, new in zip(text, converted, strict=True)
    )
