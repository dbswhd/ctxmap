import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ctxmap import store  # noqa: E402


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


def write(root: Path, rel: str, text: str) -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


@pytest.fixture()
def repo(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    _git(root, "init", "-q")
    write(root, "app/__init__.py", "")
    write(root, "app/core.py", '''"""core helpers."""


def parse(text):
    return normalize(text)


def normalize(text):
    return text.strip().lower()


def main(argv=None):
    return parse(" x ")
''')
    write(root, "app/cli.py", '''from app.core import main

if __name__ == "__main__":
    main()
''')
    write(root, "app/other.py", '''from app.core import parse


def handle(payload):
    return parse(payload)
''')
    write(root, "tests/test_core.py", '''from app.core import parse


def test_parse():
    assert parse(" A ") == "a"


def test_normalize_indirect():
    assert parse("B") == "b"
''')
    write(root, "README.md", "# proj\n")
    _git(root, "add", "-A")
    _git(root, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init")
    return root


@pytest.fixture()
def indexed(repo):
    conn = store.connect(repo)
    check = store.update(repo, conn)
    yield repo, conn, check
    conn.close()


@pytest.fixture()
def repo_ctx(tmp_path):
    """Repo where a real `execute()` competes with `conn.execute(...)` noise."""
    root = tmp_path / "noisy"
    root.mkdir()
    _git(root, "init", "-q")
    write(root, "app/__init__.py", "")
    write(root, "app/db.py", '''def execute(sql, params=()):
    return (sql, params)


def connect():
    return object()
''')
    write(root, "app/service.py", '''from app.db import connect, execute


def run_query(sql):
    conn = connect()
    recorded = execute(sql, (1,))
    conn.execute(sql)
    return conn.execute(sql, (2,))
''')
    write(root, "app/unrelated.py", '''def execute(x):
    return x


def other():
    return execute("SELECT 1")  # same bare name, different module, no import
''')
    _git(root, "add", "-A")
    _git(root, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init")
    conn = store.connect(root)
    store.update(root, conn)
    yield root, conn, store.counters(conn)
    conn.close()
