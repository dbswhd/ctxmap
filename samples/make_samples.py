"""Regenerate `samples/` from a throwaway demo project.

The samples in this directory must not come from anyone's private repository, so
this script builds a tiny key=value service in a temporary directory, gives it a
short git history, and runs `ctxmap` against it.  Running it needs nothing but
the repository itself:

    python samples/make_samples.py

It writes `01-map.txt`, `02-focus.txt` and `03-find.txt` next to itself and
prints the other outputs (depth-2 util filter, stats, working tree) that the
README quotes.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SAMPLES = Path(__file__).resolve().parent
DEMO = Path(tempfile.gettempdir()) / "ctxmap-demo" / "tiny-service"

FILES = {
    "tiny_service/__init__.py": '''"""tiny-service: parse and store key=value payloads."""

__version__ = "0.1.0"
''',
    "tiny_service/pairs.py": '''"""Encode and decode ``key=value`` pairs."""


def encode_pair(key, value):
    return f"{key}={value}"


def build_query(params):
    return "&".join(encode_pair(k, v) for k, v in params.items())


def decode_query(text):
    return dict(decode_pair(part) for part in text.split("&") if part)


def decode_pair(part):
    key, _, value = part.partition("=")
    return key, value
''',
    "tiny_service/store.py": '''"""A dict-backed store."""


class Store:
    def __init__(self):
        self._items = {}

    def upsert(self, key, value):
        self._items[key] = value
        return value

    def get(self, key):
        return self._items.get(key)
''',
    "tiny_service/service.py": '''"""Wire the decoder to the store."""

from tiny_service.pairs import decode_query
from tiny_service.store import Store

FIELDS = ("name", "count")


def handle(payload, store=None):
    store = store or Store()
    for key, value in decode_query(payload).items():
        store.upsert(key, value)
    return {key: store.get(key) for key in FIELDS}
''',
    "tiny_service/formatting.py": '''"""Human-readable output for stored pairs."""


def format_value(value):
    return "" if value is None else str(value)


def format_row(key, value):
    return f"{key}: {format_value(value)}"


def format_report(items):
    return "\\n".join(format_row(k, v) for k, v in items.items())
''',
    "tiny_service/reports.py": '''"""Turn a payload into a report."""

from tiny_service.formatting import format_report
from tiny_service.service import handle


def report(payload):
    return format_report(handle(payload))
''',
    "tiny_service/fsutil.py": '''"""File helpers."""


def read_text(path):
    return retry_io(lambda: open(path, encoding="utf-8").read())


def retry_io(fn, attempts=3):
    for attempt in range(attempts):
        try:
            return fn()
        except OSError:
            if attempt == attempts - 1:
                raise
''',
    "tiny_service/app.py": '''"""Run the service over a payload file."""

from tiny_service.fsutil import read_text
from tiny_service.reports import report


def run(path):
    return report(read_text(path))
''',
    "tiny_service/cli.py": '''import sys

from tiny_service.app import run


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    print(run(argv[0]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
''',
    "tests/test_pairs.py": '''from tiny_service.pairs import build_query, decode_query


def test_build_query_joins_pairs():
    assert build_query({"name": "a", "count": "2"}) == "name=a&count=2"


def test_decode_query_splits_pairs():
    assert decode_query("name=a&count=2") == {"name": "a", "count": "2"}
''',
    "tests/test_service.py": '''from tiny_service.service import handle


def test_handle_stores_every_pair():
    assert handle("name=a&count=2") == {"name": "a", "count": "2"}


def test_handle_fills_missing_fields():
    assert handle("count=7") == {"name": None, "count": "7"}
''',
    "tests/test_app.py": '''from tiny_service.app import run


def test_run_reads_a_payload_file(tmp_path):
    path = tmp_path / "payload.txt"
    path.write_text("name=a&count=2", encoding="utf-8")
    assert run(str(path)) == "name: a\\ncount: 2"
''',
    "README.md": """# tiny-service

A small demo project used to produce the output samples in ctxmap's `samples/`.
""",
}

SECOND_COMMIT = {
    "tests/test_store.py": '''from tiny_service.store import Store


def test_upsert_then_get():
    store = Store()
    store.upsert("name", "a")
    assert store.get("name") == "a"


def test_missing_key_is_none():
    assert Store().get("nope") is None
''',
    "tests/test_formatting.py": '''from tiny_service.formatting import format_report, format_row


def test_format_row_marks_missing_values():
    assert format_row("name", None) == "name: "


def test_format_report_keeps_insertion_order():
    assert format_report({"b": 1, "a": 2}) == "b: 1\\na: 2"
''',
}


def git(root: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(root), "-c", "user.email=demo@example.com",
         "-c", "user.name=Demo", *args],
        check=True, capture_output=True,
    )


def build_demo() -> None:
    shutil.rmtree(DEMO.parent, ignore_errors=True)
    for rel, text in FILES.items():
        path = DEMO / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    git(DEMO, "init", "-q")
    git(DEMO, "add", "-A")
    git(DEMO, "commit", "-qm", "init: tiny key=value service")
    for rel, text in SECOND_COMMIT.items():
        (DEMO / rel).write_text(text, encoding="utf-8")
    git(DEMO, "add", "-A")
    git(DEMO, "commit", "-qm", "feat: report formatting")


def run(*args: str) -> str:
    env = {**os.environ, "PYTHONPATH": str(REPO)}
    out = subprocess.run(
        [sys.executable, "-m", "ctxmap", *args, "--root", str(DEMO)],
        cwd=str(REPO), env=env, capture_output=True, text=True,
    )
    if out.returncode not in (0, 1):
        sys.stderr.write(out.stderr)
        raise SystemExit(f"ctxmap {' '.join(args)} failed ({out.returncode})")
    return out.stdout.rstrip() + "\n"


def banner(title: str) -> None:
    print(f"\n{'=' * 78}\n{title}\n{'=' * 78}")


def main() -> int:
    build_demo()

    samples = {
        "01-map.txt": run("map", "--budget", "1200"),
        "02-focus.txt": run("focus", "handle", "--budget", "1800"),
        "03-find.txt": run("find", "handle", "--budget", "1800"),
    }
    for name, text in samples.items():
        (SAMPLES / name).write_text(text, encoding="utf-8")
        print(f"wrote samples/{name}")

    banner("find utf-8 (util filter in Downstream)")
    print(run("find", "utf-8", "--budget", "1800"))
    banner("focus run (Depth 2)")
    print(run("focus", "run", "--budget", "1800"))
    for _ in range(3):                       # warm runs, so `stats` shows steady numbers
        run("map", "--budget", "1200")
    banner("stats after a few runs")
    print(run("stats"))

    # a working-tree state: two edits and one untracked file
    pairs = DEMO / "tiny_service/pairs.py"
    pairs.write_text(pairs.read_text(encoding="utf-8").replace(
        'return "&".join(encode_pair(k, v) for k, v in params.items())',
        'return "&".join(f"{k}={v}" for k, v in params.items() if v is not None)',
    ), encoding="utf-8")
    store = DEMO / "tiny_service/store.py"
    store.write_text(store.read_text(encoding="utf-8").replace(
        "    def get(self, key):\n        return self._items.get(key)\n",
        "    def get(self, key, default=None):\n        return self._items.get(key, default)\n",
    ), encoding="utf-8")
    (DEMO / "tests/test_decode.py").write_text(
        "from tiny_service.pairs import decode_pair\n\n\n"
        "def test_decode_pair_splits_once():\n"
        "    assert decode_pair('a=b=c') == ('a', 'b=c')\n",
        encoding="utf-8",
    )
    banner("map with a working tree")
    print(run("map", "--budget", "1200"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
