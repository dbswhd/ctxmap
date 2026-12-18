import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from ctxmap.inspect_output import preview
from ctxmap.render import count_tokens


def cli(*args, data=b""):
    return subprocess.run([sys.executable, "-m", "ctxmap", *args], input=data, capture_output=True)


def test_passthrough_and_bypass(tmp_path):
    data = "a\r\n한글\nlast".encode()
    path = tmp_path / "a b.md"
    path.write_bytes(data)
    assert cli("inspect", data=data).stdout == cli("read", str(path)).stdout == data
    assert cli("read", str(path), "--lines", "1:2").stdout == data[:-4]
    assert cli("read", str(path), "--lines", "3:3").stdout == b"last"
    assert cli("read", str(path), "--lines", "0:3").returncode == 2
    assert cli("inspect", data=b"\x00").returncode == 2
    assert cli("inspect", "--budget", "0").returncode == 2


def test_recover_pipe_and_groups():
    raw = b"01:02:03 busy\n"*500 + b"FAILed abc\nTimeoutError: x\n"
    out = cli("inspect", "--budget", "256", data=raw)
    assert out.returncode == 0
    text = out.stdout.decode()
    assert text.count("busy") == 1 and "[x500]" in text
    assert "FAILed abc" in text and "TimeoutError: x" in text
    command = shlex.split(text.split("full: ")[1].split(" · ")[0])
    path = Path(command[2])
    try:
        assert path.stat().st_mode & 0o077 == 0
        assert cli(*command[1:]).stdout == raw
    finally:
        path.unlink()


def test_diff_and_large_diagnostics():
    diff = "diff --git a/a b/a\n--- a/a\n+++ b/a\n@@ -1 +1 @@\n-old\n+new\n"
    out = preview(diff + "log\n"*400, mode="inspect", path="a", budget=160)
    assert "[+1 -1]" in out and "-old" in out and "+new" in out
    source = ("data "*3000 + "fatal: broken\n") + "error: 403\n"
    out = preview(source, mode="inspect", path="a", budget=160)
    assert "fatal" in out and "[partial]" in out and "diagnostic groups incomplete" in out
    assert count_tokens(out) <= 160


@pytest.mark.parametrize("mode", ["read", "inspect"])
def test_budget_and_location(mode):
    text = "".join(f"line {i}\n" for i in range(500)) + "def target():\n    return 3\n"
    out = preview(text, mode=mode, path="a b.py", budget=180, query="target")
    assert count_tokens(out) <= 180
    assert "501: def target()" in out and "'a b.py' --lines 1:502" in out


def test_first_line_reports_diff_totals_and_grouped_candidates():
    diff = ("\033[1mdiff --git a/a b/a\033[0m\n--- a/a\n+++ b/a\n@@ -1 +1,2 @@\n"
            "-old\n\033[32m+new\033[0m\n+next\n@@ -10 +11 @@\n-before\n+after\n"
            "diff --git a/b b/b\nBinary files a/b and b/b differ\n"
            "diff --git a/c b/c\n@@ -1 +0,0 @@\n-deleted\n")
    text = diff + "01:02:03 error: network\n" * 300 + "01:02:04 error: network\n"
    out = preview(text, mode="inspect", path="change.diff", budget=256)
    header = out.splitlines()[0]
    assert "3 files · +3 -3 · 1 diagnostic candidate ·" in header
    assert "full: ctxmap read change.diff" in header and "omitted" in header
    assert count_tokens(out) <= 256


def test_first_line_distinguishes_zero_candidates_and_incomplete_groups():
    text = "progress\n" * 500
    header = preview(text, mode="inspect", path="a", budget=128).splitlines()[0]
    assert "0 diagnostic candidates" in header and " files" not in header
    errors = "".join(f"error: {i}\n" for i in range(200))
    out = preview(errors, mode="inspect", path="a", budget=128)
    assert "200 diagnostic candidates" in out.splitlines()[0]
    assert "diagnostic groups incomplete" in out.splitlines()[0]
    assert out.index("diagnostic groups incomplete") < out.index("full: ")
    assert count_tokens(out) <= 128


def test_diff_words_are_not_runtime_errors_and_following_logs_survive():
    patch = ("diff --git a/error.py b/error.py\n--- a/error.py\n+++ b/error.py\n"
             "@@ -1,2 +1,2 @@ def test_failure():\n"
             " error: same text\n-raise ValueError()\n+raise RuntimeError()\n")
    body = patch + "error: same text\n" + "progress\n"*200
    out = preview(body, mode="inspect", path="check.log", budget=256)
    assert "1 file · +1 -1 · 1 diagnostic candidate · first at line 8" in out.splitlines()[0]
    assert "8: error: same text" in out
    assert "0 diagnostic candidates" in preview(
        patch + "progress\n"*200, mode="inspect", path="check.log", budget=256)


def test_report_upstream_status_even_with_empty_output():
    failed = cli("inspect", "--exit-code", "17")
    assert failed.returncode == 17
    assert b"exit 17" in failed.stdout and b"0 diagnostic candidates" in failed.stdout
    success = cli("inspect", "--exit-code", "0", data=b"error: simulated\n")
    assert success.returncode == 0
    assert "exit 0 · 1 line ·".encode() in success.stdout and success.stdout.endswith(b"error: simulated\n")
    assert cli("inspect", "--exit-code", "256").returncode == 2
    assert cli("inspect", "--exit-code", "17", data=b"\0").returncode == 17


def test_status_budget_overflow_has_recoverable_stdin():
    data = b"item\n" * max(n for n in range(1, 129) if count_tokens("item\n" * n) <= 128)
    assert count_tokens(data.decode()) <= 128
    out = cli("inspect", "--budget", "128", "--exit-code", "7", data=data)
    assert out.returncode == 7 and b"exit 7" in out.stdout
    assert count_tokens(out.stdout.decode()) <= 128
    cmd = shlex.split(out.stdout.decode().split("full: ")[1].split(" · ")[0])
    try:
        assert cli(*cmd[1:]).stdout == data
    finally:
        Path(cmd[2]).unlink()
