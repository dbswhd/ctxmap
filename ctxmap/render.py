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


def _truncate(text: str, accepts) -> str:
    """Return a fitting prefix, preferably ending at a complete line."""
    low, high = 0, len(text)
    while low < high:
        mid = (low + high + 1) // 2
        if accepts(text[:mid]):
            low = mid
        else:
            high = mid - 1
    cut = text[:low]
    stripped = cut.rstrip()
    if accepts(stripped):
        cut = stripped
    newline = cut.rfind("\n")
    return cut[:newline] if newline > len(cut) * 0.65 and accepts(cut[:newline]) else cut


def fit(payload: dict, budget: int, must_keep: int | None = None, *, details: bool = False) -> dict:
    """Render ordered sections, keeping the final text within the token budget."""
    budget = max(0, budget)
    if must_keep is None:
        must_keep = payload.get("must_keep", 1)
    sections = [(i, name, text.strip("\n")) for i, (name, text) in enumerate(payload["sections"])
                if text.strip("\n")]
    title = payload["title"]
    header = f"{title}\n{payload['subtitle']}".strip("\n")
    header_budget = budget // 2 if sections and sections[0][0] < must_keep else budget
    if count_tokens(header) > header_budget:
        header = title if count_tokens(title) <= header_budget else _truncate(
            title, lambda text: count_tokens(text) <= header_budget,
        )

    def append(left: str, right: str) -> str:
        return f"{left}\n\n{right}" if left and right else left or right

    footer = payload.get("footer", "").strip("\n")
    text = header
    kept = 0
    trimmed = []
    section_details = []
    stopped = False
    for i, name, source in sections:
        def accepts(part: str) -> bool:
            return count_tokens(append(text, part)) <= budget

        part = ""
        if not stopped:
            if accepts(source):
                part = source
            elif i < must_keep:
                part = _truncate(source, accepts)
            else:
                stopped = True
        if part:
            text = append(text, part)
            kept += 1
        truncated = bool(part) and part != source
        if part != source:
            trimmed.append(f"{name}(truncated)" if truncated else name)
        if details:
            section_details.append({"name": name, "text": part, "tokens": count_tokens(part or source),
                                    "kept": bool(part), "truncated": truncated})

    with_footer = append(text, footer)
    if count_tokens(with_footer) <= budget:
        text = with_footer
    tokens = count_tokens(text)
    suffix = " trimmed: " + ", ".join(trimmed) if trimmed else ""
    if text:
        for note in dict.fromkeys((suffix, "")):
            label = f" / {budget:,} · {tokenizer_name()}]{note}"
            guess = count_tokens(append(text, f"[tokens ~{tokens:,}{label}"))
            candidate = append(text, f"[tokens ~{guess:,}{label}")
            size = count_tokens(candidate)
            if size <= budget:
                text, tokens = candidate, size
                break
    out = {"text": text, "tokens": tokens, "budget": budget, "trimmed": trimmed, "sections": kept}
    if details:
        out["section_details"] = section_details
    return out
