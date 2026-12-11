"""Token accounting and budget-aware text rendering.

Token counting prefers tiktoken (cl100k_base) and is loaded lazily - importing
tiktoken pulls `requests` and costs ~1 s, which matters for one-shot CLI calls.
Set CTXMAP_TOKENIZER=chars to skip it entirely and use a regex/heuristic count
(~7% average error on code, documented in the README).
"""
from __future__ import annotations

import os
import re

_MODE = os.environ.get("CTXMAP_TOKENIZER", "auto").lower()
_RX = re.compile(r"[A-Za-z0-9_]+|[^\sA-Za-z0-9_]")
_state = {"enc": None, "tried": False}


def _encoding():
    if _state["tried"]:
        return _state["enc"]
    _state["tried"] = True
    if _MODE in ("chars", "heuristic", "fast"):
        return None
    try:  # optional dependency
        import tiktoken

        _state["enc"] = tiktoken.get_encoding("cl100k_base")
    except Exception:  # pragma: no cover - no tiktoken / no cache / offline
        _state["enc"] = None
    return _state["enc"]


def count_tokens(text: str) -> int:
    """Estimated LLM tokens for `text`."""
    if not text:
        return 0
    enc = _encoding()
    if enc is not None:
        return len(enc.encode(text, disallowed_special=()))
    return max(1, int(round(len(_RX.findall(text)) * 1.05)))


def tokenizer_name() -> str:
    return "tiktoken:cl100k_base" if _encoding() is not None else "heuristic(words+punct, x1.05)"


def _truncate(text: str, room_tokens: int) -> str:
    """Cut text down to roughly `room_tokens`, preferring a line boundary."""
    if room_tokens <= 0:
        return ""
    # start from an average characters-per-token ratio measured on this text
    ratio = max(2.0, min(6.0, len(text) / max(1, count_tokens(text))))
    chars = int(room_tokens * ratio)
    if len(text) <= chars:
        return text
    cut = text[:chars]
    nl = cut.rfind("\n")
    if nl > chars * 0.4:
        cut = cut[:nl]
    return cut + "\n  … (cut to fit budget; raise --budget or narrow --max-callers)"


def fit(payload: dict, budget: int, must_keep: int | None = None) -> dict:
    """Render a payload within `budget` tokens.

    Sections are ordered by priority. The first `must_keep` section(s) are
    truncated rather than dropped; after the first section that does not fit,
    everything below it is dropped too - so the cut is a clean step down the
    ladder (source > depth-1 neighbours > tests > history > depth-2).
    """
    if must_keep is None:
        must_keep = payload.get("must_keep", 1)
    header = f"{payload['title']}\n{payload['subtitle']}\n"
    used = count_tokens(header)
    kept: list[str] = []
    trimmed: list[str] = []
    stopped = False
    for i, (name, text) in enumerate(payload["sections"]):
        text = text.strip("\n")
        if not text:
            continue
        if stopped:
            trimmed.append(name)
            continue
        cost = count_tokens(text) + 1
        if used + cost <= budget:
            kept.append(text)
            used += cost
        elif i < must_keep:
            room = max(0, budget - used - 4)
            cut = _truncate(text, room)
            kept.append(cut)
            used += count_tokens(cut)
            trimmed.append(f"{name}(truncated)")
        else:
            trimmed.append(name)
            stopped = True

    tail = f"\n[tokens ~{used:,} / {budget:,} · {tokenizer_name()}]"
    if trimmed:
        tail += " trimmed: " + ", ".join(trimmed)
    footer = payload.get("footer", "")
    chunks = [header.strip("\n")]
    if kept:
        chunks.append("\n\n".join(kept))
    if footer.strip():
        chunks.append(footer.strip("\n"))
    text = "\n\n".join(chunks) + "\n" + tail + "\n"
    return {"text": text, "tokens": used, "budget": budget, "trimmed": trimmed, "sections": len(kept)}
