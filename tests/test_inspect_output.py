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
