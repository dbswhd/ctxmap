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
# Bound long identifiers and encoded data so a whole line cannot count as one token.
_RX = re.compile(r"[A-Za-z0-9_]{1,16}|[^\sA-Za-z0-9_]")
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


def fit(payload: dict, budget: int, must_keep: int | None = None, *, details: bool = False, telemetry: bool = True) -> dict:
    """Render ordered sections, keeping the final text within the token budget."""
    budget = max(0, budget)
    if must_keep is None:
        must_keep = payload.get("must_keep", 1)
    sections = [(i, name, text.strip("\n")) for i, (name, text) in enumerate(payload["sections"])
                if text.strip("\n")]
    title = payload["title"]
    header = f"{title}\n{payload['subtitle']}".strip("\n")

    def append(left: str, right: str) -> str:
        return f"{left}\n\n{right}" if left and right else left or right

    # Reserve a visible warning before fitting anything that may consume the last token.
    # A complete pack needs no reservation. The index footer is optional.
    notice = ""
    required = bool(sections and sections[0][0] < must_keep)
    if (count_tokens(header) > (budget // 2 if required else budget)
            or count_tokens(append(header, "\n\n".join(t for _, _, t in sections))) > budget):
        notice = "trimmed: …" if budget >= count_tokens("trimmed: …") else "…"
        if payload.get("kind") == "symbol" and budget >= 512:
            # Reserve the longest normal symbol warning, including the retry hint.
            labels = {"source": "source(truncated)", "callers": "callers(locations)",
                      "tests": "tests(locations)"}
            notice = "trimmed: " + ", ".join(labels.get(name, name) for _, name, _ in sections)
            notice += f" · retry --budget {budget * 2}"
    room = max(0, budget - count_tokens(notice) - (2 if notice else 0))
    header_budget = room // 2 if required else room
    header_cut = count_tokens(header) > header_budget
    if header_cut:
        header = title if count_tokens(title) <= header_budget else _truncate(
            title, lambda text: count_tokens(text) <= header_budget,
        )

    # If a symbol's source or neighbours would be lost, keep caller/test locations
    # ahead of optional sections. Leave at least half the body budget for source.
    compact = {}
    reserve = ""
    alternatives = payload.get("compact", {})
    if notice and alternatives:
        priority = set(alternatives) | {"candidates"}
        last = max(i for i, name, _ in sections if name in priority)
        prefix = "\n\n".join(t for i, _, t in sections if i <= last)
        if count_tokens(append(header, prefix)) > room:
            places = [(i, name, alternatives.get(name, t)) for i, name, t in sections if name in priority]
            summary = "\n\n".join(t for _, _, t in places)
            if count_tokens(summary) <= (room - count_tokens(header)) // 2:
                compact = alternatives
                reserve = summary
                sections = sections[:1] + places + [s for s in sections[1:] if s[1] not in priority]

    footer = payload.get("footer", "").strip("\n")
    text = header
    kept = 0
    trimmed = ["header(truncated)"] if header_cut else []
    section_details = []
    stopped = False
    for i, name, source in sections:
        def accepts(part: str) -> bool:
            candidate = append(text, part)
            if reserve and name == "source":
                candidate = append(candidate, reserve)
            return count_tokens(append(candidate, notice)) <= budget

        part = ""
        if not stopped:
            if accepts(source):
                part = source
            elif i < must_keep:
                close = "\n…" + ("\n```" if source.startswith("## Source\n```") else "")
                if accepts(close):
                    prefix = _truncate(source, lambda part: accepts(part + close))
                    part = prefix + close if prefix else ""
                else:
                    part = _truncate(source, accepts)
            else:
                stopped = True
        if part:
            text = append(text, part)
            kept += 1
        truncated = bool(part) and part != source
        if name in compact and part:
            truncated = True
            trimmed.append(f"{name}(locations)")
        elif part != source:
            trimmed.append(f"{name}(truncated)" if truncated else name)
        if details:
            section_details.append({"name": name, "text": part, "tokens": count_tokens(part or source),
                                    "kept": bool(part), "truncated": truncated})

    # Prefer section names over telemetry when space is tight.
    note = ""
    if trimmed:
        summary = "trimmed: " + ", ".join(trimmed)
        retry = f" · retry --budget {budget * 2}" if payload.get("kind") == "symbol" else ""
        for label in (summary + retry, summary, "trimmed: …", "…"):
            if count_tokens(append(text, label)) <= budget:
                note = label
                break
    with_footer = append(text, footer)
    if count_tokens(append(with_footer, note)) <= budget:
        text = with_footer
    plain = append(text, note)
    tokens = count_tokens(plain)
    if text and telemetry:
        label = f" / {budget:,} · {tokenizer_name()}]" + (f" {note}" if note else "")
        guess = count_tokens(append(text, f"[tokens ~{tokens:,}{label}"))
        candidate = append(text, f"[tokens ~{guess:,}{label}")
        size = count_tokens(candidate)
        if size <= budget:
            plain, tokens = candidate, size
    text = plain
    out = {"text": text, "tokens": tokens, "budget": budget, "trimmed": trimmed, "sections": kept}
    if details:
        out["section_details"] = section_details
    return out
