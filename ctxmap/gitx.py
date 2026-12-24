"""Thin git helpers used by map ("working tree", "recent files") and focus ("history of this file")."""
from __future__ import annotations

import subprocess
from pathlib import Path


def _run(root: str | Path, *args: str, strip: bool = True, allow_difference: bool = False,
         timeout: float = 20) -> str:
    try:
        out = subprocess.run(
            ["git", "-C", str(root), *args],
            capture_output=True, text=True, errors="replace", timeout=timeout,
        )
        if out.returncode != 0 and not (allow_difference and out.returncode == 1):
            return ""
        return out.stdout.strip() if strip else out.stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def toplevel(path: str | Path) -> str:
    """Root of the working tree around `path`, or "" outside one."""
    top = _run(path, "rev-parse", "--show-toplevel", strip=False).removesuffix("\n")
    # Folder names may end in spaces; an undecodable one must not name some other folder.
    return top if top and Path(top).is_dir() else ""


def head(root: str | Path) -> tuple[str, str]:
    line = _run(root, "log", "-1", "--format=%h%x1f%ad%x1f%s", "--date=short")
    parts = line.split("\x1f")
    return (parts[0], parts[2]) if len(parts) == 3 else ("", "")


def recent_files(root: str | Path, n: int = 5) -> list[dict]:
    """Last n commits with the files they touched (capped at 4 paths each)."""
    raw = _run(root, "log", f"-n {max(n, 5)}", "--no-merges", "--name-only", "--format=%x02%h%x1f%ad%x1f%s", "--date=short")
    commits: list[dict] = []
    for block in raw.split("\x02"):
        block = block.strip("\n")
        if not block:
            continue
        lines = block.splitlines()
        meta = lines[0].split("\x1f")
        if len(meta) < 3:
            continue
        files = [f.strip() for f in lines[1:] if f.strip()]
        commits.append({"hash": meta[0], "date": meta[1], "subject": meta[2], "files": files[:6], "n_files": len(files)})
    return commits


def file_log(root: str | Path, path: str, n: int = 3) -> list[dict]:
    raw = _run(root, "log", f"-n {n}", "--format=%h%x1f%ad%x1f%s", "--date=short", "--", path)
    out = []
    for line in raw.splitlines():
        parts = line.split("\x1f")
        if len(parts) == 3:
            out.append({"hash": parts[0], "date": parts[1], "subject": parts[2]})
    return out


def file_status(root: Path, path: str) -> str:
    entries = _run(root, "--literal-pathspecs", "ls-files", "--stage", "--others",
                   "--exclude-standard", "-z", "--", path, strip=False).split("\0")
    if path in entries:
        return "untracked"
    return "tracked" if any(entry.partition("\t")[2] == path for entry in entries) else ""


def file_diffs(root: Path, path: str, status: str) -> list[tuple[str, str]]:
    options = ("--no-color", "--no-ext-diff", "--no-textconv", "--unified=2")
    if status == "untracked":
        patch = _run(root, "diff", "--no-index", *options, "--", "/dev/null", path,
                     strip=False, allow_difference=True)
        return [("Untracked", patch)]
    return [
        (title, _run(root, "--literal-pathspecs", "diff", *args, *options, "--", path, strip=False))
        for title, args in (("Staged", ("--cached",)), ("Unstaged", ()))
    ]


# --------------------------------------------------------------------------- #
# working tree
# --------------------------------------------------------------------------- #
_SKIP_PREFIXES = (".cache/ctxmap/", ".ctxmap/")  # the index lives here and is not "work in progress"


def _status_label(x: str, y: str) -> str:
    """Collapse a porcelain XY pair to the two-character label the map shows."""
    if x == "?" and y == "?":
        return "??"
    if "U" in (x, y) or (x, y) == ("A", "A") or (x, y) == ("D", "D"):
        return "UU"  # unmerged
    if "R" in (x, y):
        return "R"
    if "C" in (x, y):
        return "C"
    if "A" in (x, y):
        return "A"
    if "D" in (x, y):
        return "D"
    return "M"


def _status_entries(root: str | Path, *, timeout: float = 20) -> list[dict]:
    """`git status --porcelain -z -uall` -> one dict per changed path.

    Staged and unstaged changes both count (`git status` reports the path once,
    with X/Y telling which side moved).  Untracked files are `??`, and deleted
    paths are kept so the map can say a symbol file is gone rather than stale.
    """
    raw = _run(root, "--no-optional-locks", "status", "--porcelain", "-z", "--untracked-files=all",
               strip=False, timeout=timeout)
    if not raw:
        return []
    parts = raw.split("\0")
    out: list[dict] = []
    i = 0
    while i < len(parts):
        entry = parts[i]
        i += 1
        if len(entry) < 4:
            continue
        x, y, path = entry[0], entry[1], entry[3:]
        renamed_from = ""
        if "R" in (x, y) or "C" in (x, y):
            # -z keeps the original path as the next NUL-separated field
            if i < len(parts):
                renamed_from = parts[i]
                i += 1
        if not path or path.startswith(_SKIP_PREFIXES):
            continue
        out.append({
            "path": path.replace("\\", "/"),
            "status": _status_label(x, y),
            "staged": x not in (" ", "?"),
            "renamed_from": renamed_from.replace("\\", "/"),
            "untracked": x == "?" and y == "?",
            "deleted": "D" in (x, y),
            "added": 0,
            "removed": 0,
        })
    return out


def _numstat(root: str | Path) -> dict[str, tuple[int, int]]:
    """`git diff HEAD --numstat` -> path -> (insertions, deletions), staged included."""
    raw = _run(root, "diff", "HEAD", "--numstat", "--no-color", "-M")
    out: dict[str, tuple[int, int]] = {}
    for line in raw.splitlines():
        fields = line.split("\t")
        if len(fields) != 3:
            continue
        added, removed, path = fields
        if not (added.isdigit() and removed.isdigit()):
            continue  # binary (-/-)
        path = path.replace("\\", "/")
        if "=>" in path:  # rename: "old => new" or "dir/{a => b}.py"
            path = path.rsplit("=>", 1)[-1].strip().strip("}")
            path = path.replace("//", "/").lstrip("/")
        out[path] = (int(added), int(removed))
    return out


def working_tree(root: str | Path) -> dict:
    """Files under edit right now, with churn numbers when git can diff them.

    Returns `{"files": [{path, status, untracked, deleted, added, removed, ...}],
    "staged": n, "unstaged": n}`.  An empty `files` list means a clean tree (or
    not a repository), which `map` renders as no section at all.
    """
    files = _status_entries(root)
    if not files:
        return {"files": [], "staged": 0, "unstaged": 0, "insertions": 0, "deletions": 0}
    churn = _numstat(root)
    for f in files:
        added, removed = churn.get(f["path"], (0, 0))
        f["added"], f["removed"] = added, removed
    ins = sum(f["added"] for f in files)
    dele = sum(f["removed"] for f in files)
    return {
        "files": files,
        "staged": sum(1 for f in files if f["staged"]),
        "unstaged": sum(1 for f in files if not f["staged"]),
        "insertions": ins,
        "deletions": dele,
    }
