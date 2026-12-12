"""Session handoff note: `docs/HANDOFF.md`, written by the agent, checked against git.

The note is a file, not a row.  A session that is about to be cut short writes down
what it was doing; the next session reads the same file back.  Keeping it in the
repository means the note is committed next to the work it describes, so `git diff`
and review see what was claimed and what happened afterwards - which a row in the
index could never show.

The index only caches which commit the note was written against (`handoff_commit`,
`handoff_at` in the existing `meta` table).  `.cache/ctxmap/index.db` is a rebuildable
cache, so both values are repeated in the note's first comment: delete the cache and
the baseline is read back out of `docs/HANDOFF.md` itself.

Three readers share one note:

  * `ctxmap handoff` - a fresh session asks what moved since the note was written
    (committed *and* uncommitted changes) and whether the "next step" it names is
    still open or already in the tree.
  * `ctxmap handoff --set` / MCP `handoff_write` - the agent writes it before it stops.
    Nothing writes it for the agent: a hook cannot know the goal, and scraping the
    transcript put "안녕" there.
  * `ctxmap handoff --brief` / `ctxmap hook session-start` - the same pack squeezed
    into a few lines and about 100 tokens, which is what a SessionStart hook can
    afford to inject.

Nothing here may break a query or a hook: no note, no git or a rewritten baseline
commit all end in one short line (or silence) rather than an exception.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import tempfile
from datetime import datetime
from pathlib import Path

from . import gitx, store

NOTE = "docs/HANDOFF.md"
PLACEHOLDER = "_(자동 — 이어받는 세션이 채움)_"  # left in notes the removed --auto wrote; read as empty
_SKIP_PREFIXES = store.SKIP_PREFIXES
BRIEF_CHARS = 320  # ~120 tokens without importing a tokenizer; this runs in a hook

# (key, heading `--set` writes, headings accepted when reading)
SECTIONS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("goal", "목표", ("목표", "goal", "goals", "objective")),
    ("done", "지금까지", ("지금까지", "done", "so far", "progress")),
    ("next", "다음 한 수", ("다음 한 수", "next", "next step")),
    ("files", "건드린 파일", ("건드린 파일", "files", "changed files", "touched files", "files touched")),
    ("decided", "정한 것", ("정한 것", "결정한 것", "decided", "decisions")),
    ("open", "열린 것", ("열린 것", "open", "open questions", "todo", "todos")),
    ("never", "금지", ("금지", "never", "do not", "don't", "forbidden")),
)
HEADINGS = {key: heading for key, heading, _ in SECTIONS}
_ALIASES = {alias.lower(): key for key, _, aliases in SECTIONS for alias in aliases}

_AT_RX = re.compile(r"at:\s*(\S+)")
_COMMIT_RX = re.compile(r"commit:\s*([0-9a-fA-F]{7,40})")
_TOKEN_RX = re.compile(r"[A-Za-z_][A-Za-z0-9_./-]*")  # ASCII only: Korean particles stay out
_LINE_RX = re.compile(r"^\s*(?:[-*+]\s*)?`?([^`\s]+)`?\s*$")


# --------------------------------------------------------------------------- #
# note format
# --------------------------------------------------------------------------- #
def _canon(heading: str) -> str:
    text = heading.strip().strip("*`").rstrip(":").strip().lower()
    return _ALIASES.get(text, "")


def parse_note(text: str) -> dict:
    """A note -> {sections, extra, commit, at}. Unknown headings are kept in `extra`
    so a hand-written section survives the next `--set`."""
    out: dict = {"sections": {}, "extra": [], "commit": "", "at": ""}
    if not text:
        return out
    first_heading = re.search(r"(?m)^## ", text)
    body_start = first_heading.start() if first_heading else len(text)
    head = text[:body_start]
    comment = re.search(r"<!--(.*?)-->", head, re.S)
    if comment:
        m = _COMMIT_RX.search(comment.group(1))
        out["commit"] = m.group(1) if m else ""
        m = _AT_RX.search(comment.group(1))
        out["at"] = m.group(1) if m else ""
    else:  # no comment: accept a bare `commit: abc1234` line
        m = _COMMIT_RX.search(head)
        out["commit"] = m.group(1) if m else ""

    key, heading, buf = "", "", []

    def flush() -> None:
        nonlocal key, heading, buf
        plain = "\n".join(buf).strip("\n")
        if key:
            out["sections"][key] = plain
        elif heading:
            out["extra"].append((heading, plain))
        buf = []

    for line in text[body_start:].splitlines():
        if line.startswith("## "):
            flush()
            heading, key = line[3:].strip(), _canon(line[3:])
        else:
            buf.append(line)
    flush()
    return out


def render_note(sections: dict, extra: list[tuple[str, str]], commit: str, at: str) -> str:
    """The seven headings always in this order: an empty one stays, it is a prompt."""
    lines = ["# HANDOFF", f"<!-- commit: {commit or 'none'} · at: {at or 'none'} -->", ""]
    for key, heading, _ in SECTIONS:
        lines.append(f"## {heading}")
        body = (sections.get(key) or "").strip("\n")
        if body:
            lines.append(body)
        lines.append("")
    for heading, body in extra:
        lines.append(f"## {heading}")
        if body.strip("\n"):
            lines.append(body.strip("\n"))
        lines.append("")
    return "\n".join(lines).rstrip("\n") + "\n"


def note_files(body: str) -> list[str]:
    """`건드린 파일` -> paths: one per line, bullets and backticks tolerated."""
    paths = []
    for line in (body or "").splitlines():
        m = _LINE_RX.match(line)
        if m:
            value = m.group(1).rstrip(".,;")
            if value:
                paths.append(value)
    return paths


def _merge(old: dict, new: dict) -> dict:
    """Sections the new body fills win; sections it leaves empty keep what they had."""
    sections = {}
    for key, _, _ in SECTIONS:
        fresh = (new["sections"].get(key) or "").strip("\n")
        kept = (old["sections"].get(key) or "").strip("\n")
        sections[key] = fresh or kept
    extra: list[tuple[str, str]] = list(old.get("extra") or [])
    for item in new.get("extra") or []:
        if item[0] not in [e[0] for e in extra]:
            extra.append(item)
    return {"sections": sections, "extra": extra}


# --------------------------------------------------------------------------- #
# baseline: the note's comment is the durable copy, `meta` the cache
# --------------------------------------------------------------------------- #
def _meta(root: Path) -> dict:
    db = store.db_path(root)
    if not db.exists():
        return {}
    try:
        conn = sqlite3.connect(str(db), timeout=5)
        try:
            rows = conn.execute(
                "SELECT key, value FROM meta WHERE key IN ('handoff_commit', 'handoff_at', 'handoff_hash')"
            ).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return {}
    return {row[0]: row[1] for row in rows}


def _store_meta(root: Path, commit: str, at: str, body_hash: str = "") -> bool:
    pairs = [("handoff_commit", commit), ("handoff_at", at)]
    if body_hash:
        pairs.append(("handoff_hash", body_hash))
    try:
        conn = store.connect(root)
        try:
            conn.executemany("INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)", pairs)
            conn.commit()
        finally:
            conn.close()
    except (sqlite3.Error, OSError):
        return False
    return True


def _baseline(root: Path, parsed: dict) -> tuple[str, str]:
    """(commit, where it came from). The note wins: it is what a reviewer reads."""
    if parsed.get("commit"):
        return parsed["commit"], "note"
    meta = _meta(root)
    if meta.get("handoff_commit"):
        return meta["handoff_commit"], "meta"
    return "", ""


def _exists(root: Path, commit: str) -> bool:
    return bool(gitx._run(root, "rev-parse", "--verify", "--quiet", f"{commit}^{{commit}}"))


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="minutes")


def _ago(ts: str) -> str:
    try:
        then = datetime.fromisoformat(ts)
        if then.tzinfo is None:
            then = then.astimezone()
        seconds = (datetime.now(then.tzinfo) - then).total_seconds()
    except (ValueError, OSError):
        return ""
    if seconds < 0:
        return "just now"
    if seconds < 90:
        return f"{int(seconds)}s ago"
    if seconds < 5400:
        return f"{int(seconds / 60)}m ago"
    if seconds < 172800:
        return f"{int(seconds / 3600)}h ago"
    return f"{int(seconds / 86400)}d ago"


# --------------------------------------------------------------------------- #
# what changed since the baseline
# --------------------------------------------------------------------------- #
def _plain(path: str) -> str:
    """`git diff --numstat` spells a rename `old => new` or `dir/{a => b}.py`."""
    if "=>" not in path:
        return path
    left, _, right = path.rpartition("=>")
    right = right.strip().strip("}")
    if "{" in left:
        return (left.rsplit("{", 1)[0] + right).replace("//", "/").strip()
    return right.strip()


def _churn(raw: str) -> dict[str, tuple[int, int]]:
    out: dict[str, tuple[int, int]] = {}
    for line in raw.splitlines():
        fields = line.split("\t")
        if len(fields) != 3:
            continue
        added, removed, path = fields
        if not (added.isdigit() and removed.isdigit()):
            continue  # binary: "-"
        out[path] = out[_plain(path)] = (int(added), int(removed))
    return out


def _count_lines(path: Path) -> int | None:
    """Lines in a new file: the `+96` column `git diff` cannot give an untracked file."""
    try:
        if path.stat().st_size > 2_000_000:
            return None
        data = path.read_bytes()
    except OSError:
        return None
    if b"\0" in data[:8000]:
        return None
    return data.count(b"\n") + (0 if data.endswith(b"\n") or not data else 1)


def changes(root: Path, baseline: str) -> list[dict]:
    """Every file that differs from `baseline`: committed after it, staged, or
    uncommitted in the working tree (`git diff <commit>`), plus untracked files no
    diff can see (`git status --porcelain`)."""
    names = gitx._run(root, "diff", baseline, "--name-status", "-M", "--no-color")
    churn = _churn(gitx._run(root, "diff", baseline, "--numstat", "-M", "--no-color"))
    rows: list[dict] = []
    seen: set[str] = set()
    for line in names.splitlines():
        fields = [f for f in line.split("\t") if f]
        if len(fields) < 2:
            continue
        path = fields[-1].strip()
        stats = churn.get(path) or (None, None)
        rows.append({"path": path, "status": fields[0][:1], "added": stats[0], "removed": stats[1]})
        seen.add(path)
    for entry in gitx._status_entries(root):
        path = entry["path"]
        if not entry["untracked"] or path in seen:
            continue
        rows.append({"path": path, "status": "??", "added": _count_lines(root / path), "removed": 0})
        seen.add(path)
    rows = [r for r in rows if r["path"] != NOTE and not r["path"].startswith(_SKIP_PREFIXES)]
    rows.sort(key=lambda r: r["path"])
    return rows


def _touched(root: Path, baseline: str) -> list[str]:
    """Paths to write into `건드린 파일`: since the previous baseline, or the working
    tree when there is none yet."""
    base = baseline if baseline and _exists(root, baseline) else gitx._run(root, "rev-parse", "--short", "HEAD")
    if not base:
        return []
    return [r["path"] for r in changes(root, base)]


# --------------------------------------------------------------------------- #
# direction check: does the next step already exist in the tree?
# --------------------------------------------------------------------------- #
def _tokens(text: str) -> set[str]:
    return {t.strip("./-").lower() for t in _TOKEN_RX.findall(text or "") if len(t.strip("./-")) >= 3}


def _names(path: str) -> set[str]:
    """Ways a next step can name this file: full path, basename, stem, dotted module."""
    stem = path[:-3] if path.endswith(".py") else path
    names = {path, Path(path).name, Path(path).stem, stem.replace("/", ".")}
    return {n.lower() for n in names if len(n) >= 3}


def _symbols(root: Path, paths: list[str]) -> dict[str, set[str]]:
    """Symbol names defined in these files, when an index already exists to ask."""
    db = store.db_path(root)
    if not paths or not db.exists():
        return {}
    try:
        conn = sqlite3.connect(str(db), timeout=5)
        try:
            rows = conn.execute(
                f"SELECT file, name FROM symbols WHERE kind <> 'module' AND file IN ({','.join('?' * len(paths))})",
                paths,
            ).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return {}
    out: dict[str, set[str]] = {}
    for file, name in rows:
        out.setdefault(file, set()).add(name)
    return out


def _mark(root: Path, rows: list[dict], text: str) -> None:
    want = _tokens(text)
    if not want or not rows:
        return
    table = _symbols(root, [r["path"] for r in rows])
    for row in rows:
        names = _names(row["path"]) | {s.lower() for s in table.get(row["path"], set())}
        hit = names & want
        row["mention"] = sorted(hit)[0] if hit else ""


def _direct_children(root: Path, path: str) -> list[str]:
    """Existing files next to a path the note mentions (cheap: one directory)."""
    try:
        folder = (root / path).parent
        return sorted(p.name for p in folder.iterdir() if p.is_file())
    except OSError:
        return []


def _near(root: Path, path: str) -> str:
    """"Did you mean ...?" for a `[gone]` path: the closest name in that directory."""
    import difflib

    name = Path(path).name
    matches = difflib.get_close_matches(name, _direct_children(root, path), n=1, cutoff=0.6)
    if not matches:
        return ""
    parent = str(Path(path).parent)
    return matches[0] if parent in ("", ".") else f"{parent}/{matches[0]}"


def _direction(res: dict) -> str:
    step = res["next_step"]
    if not step:
        return f"[check] next step is empty - write one in {NOTE}"
    if len(step) > 90:
        step = step[:87].rstrip() + "..."
    hits = []
    seen: set[str] = set()
    for row in res["stale"] + res["new"]:
        if row.get("mention") and row["path"] not in seen:
            seen.add(row["path"])
            hits.append(row)
    if hits:
        first = hits[0]
        more = f" (+{len(hits) - 1} more)" if len(hits) > 1 else ""
        return (
            f'[check] next step "{step}" -> already there: {first["path"]} '
            f"({first['status']}){more}; decide whether it is done"
        )
    return f'[check] next step "{step}" -> not among the changed files; continue from it'


# --------------------------------------------------------------------------- #
# payload
# --------------------------------------------------------------------------- #
def payload(root: str | os.PathLike) -> dict:
    """Everything `ctxmap handoff` knows, without rendering a line of it."""
    root = Path(root).resolve()
    res: dict = {
        "note": NOTE,
        "status": "ok",
        "message": "",
        "git": False,
        "head": "",
        "baseline": "",
        "baseline_source": "",
        "commits_since": None,
        "note_at": "",
        "next_step": "",
        "goal": "",
        "stale": [],
        "gone": [],
        "new": [],
        "note_files": [],
    }
    try:
        text = (root / NOTE).read_text(encoding="utf-8")
    except OSError:
        text = ""
    if not text:
        res["status"] = "no-note"
        res["message"] = f"no {NOTE} yet - write one with `ctxmap handoff --set`"
        return res
    parsed = parse_note(text)
    sections = parsed["sections"]
    res["note_at"] = parsed["at"] or _meta(root).get("handoff_at", "")
    # An auto-written placeholder is an empty section, not something to report as the step.
    for key, section in (("next_step", "next"), ("goal", "goal")):
        value = sections.get(section) or ""
        res[key] = "" if value.strip() == PLACEHOLDER else " ".join(value.split())
    res["note_files"] = note_files(sections.get("files", ""))

    head = gitx._run(root, "rev-parse", "--short", "HEAD")
    res["head"] = head
    res["git"] = bool(gitx._run(root, "rev-parse", "--git-dir"))
    if not res["git"]:
        res["status"] = "not-git"
        res["message"] = "not a git repository - the note is readable, change tracking is off"
    elif not head:
        res["status"] = "no-commits"
        res["message"] = "no commits yet - nothing to compare the note against"
    if res["status"] != "ok":
        return res

    baseline, source = _baseline(root, parsed)
    res["baseline"], res["baseline_source"] = baseline, source
    if not baseline:
        res["status"] = "no-baseline"
        res["message"] = "no baseline recorded - run `ctxmap handoff --set` to record one"
    elif not _exists(root, baseline):
        res["status"] = "baseline-missing"
        res["message"] = (
            f"baseline {baseline} is not in this repository (history rewritten?) - run `ctxmap handoff --set` again"
        )
    else:
        res["commits_since"] = int(gitx._run(root, "rev-list", "--count", f"{baseline}..HEAD") or 0)
        listed = set(res["note_files"])
        changed = changes(root, baseline)
        res["gone"] = [
            {"path": p, "status": "D", "near": _near(root, p)}
            for p in res["note_files"]
            if not (root / p).exists()
        ]
        gone = {r["path"] for r in res["gone"]}
        res["stale"] = [r for r in changed if r["path"] not in gone]
        res["new"] = [r for r in changed if r["status"] in ("A", "??") and r["path"] not in listed]

    _mark(root, res["stale"] + res["new"] + res["gone"], res["next_step"])
    return res


def needs_attention(res: dict) -> bool:
    """`--check`: the note no longer describes the tree."""
    return bool(res["stale"]) or bool(res["gone"])


def _churn_text(row: dict) -> str:
    if row.get("added") is None:
        return ""
    return f"+{row['added']} -{row.get('removed') or 0}"


def _item(row: dict, width: int, tail: str = "") -> str:
    churn = _churn_text(row)
    line = f"  {row['status']:<2} {row['path']:<{width}}"
    return (line if not churn else f"{line} {churn}") + tail


def render(res: dict, full: bool = False, limit: int = 12) -> str:
    """The pack a fresh session reads: at most `limit` lines, check line always kept."""
    if res["status"] in ("no-note", "not-git", "no-commits", "no-baseline", "baseline-missing"):
        return f"ctxmap handoff: {res['message']}\n"

    since = res["commits_since"] or 0
    header = f"note {NOTE} · baseline {res['baseline']} (+{since} commit{'s' if since != 1 else ''})"
    when = _ago(res["note_at"]) if res["note_at"] else ""
    if when:
        header += f" · written {when}"

    body: list[str] = []
    if res["stale"]:
        body.append(f"[stale] {len(res['stale'])} changed since {res['baseline']}")
        width = max((len(r["path"]) for r in res["stale"]), default=0)
        body += [
            _item(r, min(width, 48), "  <- next step names it" if r.get("mention") else "")
            for r in res["stale"]
        ]
    else:
        body.append(f"[stale] nothing changed since {res['baseline']}")
    if res["gone"]:
        body.append(f"[gone] {len(res['gone'])} listed in the note, missing now")
        body += [
            _item(
                r,
                0,
                "  (in note · not on disk)" + (f" · did you mean {r['near']}?" if r.get("near") else ""),
            )
            for r in res["gone"]
        ]
    if res["new"]:
        body.append(f"[new] {len(res['new'])} not in the note")
        width = max((len(r["path"]) for r in res["new"]), default=0)
        body += [
            _item(r, min(width, 48), "  <- next step names it" if r.get("mention") else "")
            for r in res["new"]
        ]
    check = _direction(res)
    if full:
        return "\n".join([header, *body, check]) + "\n"

    kept: list[str] = []
    dropped = 0
    for line in body:
        if 1 + len(kept) + 1 + 1 > limit:  # header + kept + this line + check
            dropped += 1
            continue
        kept.append(line)
    if dropped:
        while kept and 1 + len(kept) + 1 + 1 > limit:
            kept.pop()
            dropped += 1
        kept.append(f"  ... {dropped} more lines - ctxmap handoff --full")
    return "\n".join([header, *kept, check]) + "\n"


def _step_short(step: str, width: int = 60) -> str:
    step = " ".join((step or "").split())
    return step if len(step) <= width else step[: width - 3].rstrip() + "..."


def brief(res: dict) -> str:
    """What a `SessionStart` hook injects: two lines, no file list, under ~120 tokens.

    Names go in and the agent reads them back with `ctxmap handoff` (progressive
    disclosure): injecting the whole note is noise, and the note is one command away.
    """
    if res["status"] == "no-note":
        return ""  # an empty "nothing here" line is still noise in the context
    if res["status"] in ("not-git", "no-commits", "no-baseline", "baseline-missing"):
        return f"handoff: {res['message']}\n"
    # No next step written (an auto note): the goal is the next most useful line.
    label = "다음" if res["next_step"] else "목표"
    step = _step_short(res["next_step"] or res["goal"])
    hit = len({r["path"] for r in res["stale"] + res["new"] if r.get("mention")})
    when = (res["note_at"] or "")[:16]
    first = f"HANDOFF {res['baseline']} {when} · {label}: {step or '(비어 있음)'}"
    if hit:
        first += f" · 이미 있음 {hit}"
    second = (
        f"변경 {len(res['stale'])} · 없어짐 {len(res['gone'])} · 새 파일 {len(res['new'])}"
        "  (자세히: ctxmap handoff)"
    )
    text = f"{first}\n{second}\n"
    while len(text) > BRIEF_CHARS and len(step) > 12:
        step = _step_short(step, len(step) - 8)
        text = f"HANDOFF {res['baseline']} {when} · {label}: {step}{f' · 이미 있음 {hit}' if hit else ''}\n{second}\n"
    return text


def check_line(res: dict) -> str:
    """One line for `--check` (pre-commit, CI): the verdict and nothing to read."""
    if res["status"] == "no-note":
        return f"ctxmap handoff: no {NOTE} - nothing to check"
    if res["status"] in ("not-git", "no-commits", "no-baseline", "baseline-missing"):
        return f"ctxmap handoff: {res['message']}"
    if needs_attention(res):
        bits = []
        if res["stale"]:
            bits.append(f"{len(res['stale'])} changed since {res['baseline']}")
        if res["gone"]:
            bits.append(f"{len(res['gone'])} in the note but missing")
        return "[stale] " + " · ".join(bits)
    return f"[ok] no changes since {res['baseline']}"


# --------------------------------------------------------------------------- #
# writing: --set / handoff_write (a session writes its own note)
# --------------------------------------------------------------------------- #
def _commit_and_time(root: Path) -> tuple[str, str]:
    return gitx._run(root, "rev-parse", "--short", "HEAD"), _now()


def _save(root: Path, text: str, commit: str, at: str, body_hash: str = "") -> dict:
    """Write the note through a temp file and `os.replace`: three agents can share one
    project, and a reader must never see half a note."""
    path = root / NOTE
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".HANDOFF.", suffix=".md", dir=str(path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(text)
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    except OSError as exc:
        return {"note": NOTE, "written": False, "error": str(exc), "baseline": commit, "at": at}
    stored = _store_meta(root, commit, at, body_hash) if commit else False
    return {"note": NOTE, "written": True, "baseline_stored": stored, "baseline": commit, "at": at}


def _body_hash(sections: dict, extra: list) -> str:
    """What the note says, without its baseline/time comment: same words, same hash."""
    raw = json.dumps([sections, extra], ensure_ascii=False, sort_keys=True)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def write_note(root: str | os.PathLike, body: str | None = None) -> dict:
    """Write `docs/HANDOFF.md` and record the baseline commit.

    Without `body` an existing note is only re-dated, which is what a session that is
    pausing wants.  With `body` the sections it carries win, sections it leaves empty
    keep what they had, and `건드린 파일` is filled from git when nobody wrote it -
    that list is what `gone`/`new` compare against later.
    """
    root = Path(root).resolve()
    try:
        old_text = (root / NOTE).read_text(encoding="utf-8")
    except OSError:
        old_text = ""
    old = parse_note(old_text) if old_text else {"sections": {}, "extra": []}
    new = parse_note(body) if body else {"sections": {}, "extra": []}
    merged = _merge(old, new)
    sections = merged["sections"]
    commit, at = _commit_and_time(root)
    filled: list[str] = []
    if not sections["files"] and commit:
        filled = _touched(root, old.get("commit") or _meta(root).get("handoff_commit", ""))
        if filled:
            sections["files"] = "\n".join(filled)
    text = render_note(sections, merged["extra"], commit, at)
    res = _save(root, text, commit, at, _body_hash(sections, merged["extra"]))
    res.update(
        {
            "sections": sections,
            "filled": filled,
            "blank": [HEADINGS[k] for k, _, _ in SECTIONS if not sections[k]],
        }
    )
    return res
