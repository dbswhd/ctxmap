from ctxmap import query, render, store
from ctxmap.mcp_server import _handle

from conftest import _git, write


def test_mcp_focus_can_follow_a_config_match_and_show_both_diffs(repo, monkeypatch):
    monkeypatch.setenv("CTXMAP_NO_LOG", "1")
    path = write(repo, "deploy/[service].yml", "name: api\nport: 8000\nother: value\n")
    _git(repo, "--literal-pathspecs", "add", "--", "deploy/[service].yml")
    _git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "deploy config")
    path.write_text("name: api\nport: 9000\nother: value\n")
    _git(repo, "--literal-pathspecs", "add", "--", "deploy/[service].yml")
    path.write_text("name: api\nport: 9001\nother: value\n")

    def call(name, **arguments):
        return _handle({"method": "tools/call", "id": 1, "params": {
            "name": name, "arguments": {"root": str(repo), **arguments},
        }})["result"]

    found = call("ctxmap_find", pattern="port: 9001")
    assert "deploy/[service].yml" in found["content"][0]["text"]
    focused = call("ctxmap_focus", target="deploy/[service].yml:2")
    assert not focused["isError"]
    text = focused["content"][0]["text"]
    assert "2| port: 9001" in text
    assert "1| name:" not in text
    assert "Git diff · Staged" in text and "+port: 9000" in text
    assert "Git diff · Unstaged" in text and "+port: 9001" in text


def test_focus_accepts_new_scripts_within_the_budget(indexed):
    repo, conn, check = indexed
    write(repo, "deploy.sh", "#!/bin/sh\n" + "echo 'ready'\n" * 180)
    payload = query.focus_payload(repo, conn, "deploy.sh:90-96", check)
    wide = render.fit(payload, 2400)["text"]
    narrow = render.fit(payload, 160)

    assert payload["kind"] == "file"
    assert "90| echo 'ready'" in wide and "97| echo 'ready'" not in wide
    assert "Git diff · Untracked" in wide
    assert "more diff lines" in wide
    assert narrow["tokens"] <= 180


def test_focus_excludes_secret_ignored_and_non_text_paths(indexed, tmp_path):
    repo, conn, check = indexed
    write(repo, ".gitignore", "ignored.txt\n")
    write(repo, "ignored.txt", "ignored contents\n")
    write(repo, "deploy/.env.production", "SECRET=example\n")
    write(repo, "deploy/.env", "SECRET=example\n")
    path = write(repo, "asset.bin", "")
    path.write_bytes(b"binary\0contents")
    outside = write(tmp_path, "outside.txt", "outside contents\n")
    (repo / "link.txt").symlink_to(outside)
    (repo / "secret.txt").symlink_to(repo / "deploy/.env")
    _git(repo, "add", "-f", "--", "deploy/.env", "deploy/.env.production", "asset.bin", "link.txt", "secret.txt")

    for target in ("deploy/.env", "deploy/.env.production:1", "asset.bin", "ignored.txt",
                   "link.txt", "secret.txt", "../outside.txt", str(outside), ".git/config",
                   ".cache/ctxmap/index.db"):
        assert query.focus_payload(repo, conn, target, check)["kind"] == "missing", target


def test_focus_shows_a_staged_config_before_the_first_commit(tmp_path):
    _git(tmp_path, "init", "-q")
    write(tmp_path, "service.yml", "port: 9000\n")
    _git(tmp_path, "add", "service.yml")
    with store.connect(tmp_path) as conn:
        payload = query.focus_payload(tmp_path, conn, "service.yml", {})
    assert any("Git diff · Staged" in text and "+port: 9000" in text for _, text in payload["sections"])


def test_relations_saved_to_file_retains_visible_locations(repo, tmp_path):
    import os
    import subprocess
    import sys

    command = [sys.executable, "-m", "ctxmap", "focus", "parse", "--root", str(repo), "--relations"]
    env = dict(os.environ, CTXMAP_NO_LOG="1", CTXMAP_TOKENIZER="chars")
    direct = subprocess.run(command, env=env, capture_output=True, check=True)
    assert not direct.stderr
    dest = tmp_path / "report"
    with dest.open("wb") as stream:
        saved = subprocess.run(command, env=env, stdout=stream, stderr=subprocess.PIPE, check=True)
    assert dest.read_bytes() == direct.stdout
    assert b"Callers:" in saved.stderr and b"Tests: test_parse" in saved.stderr
    assert len(saved.stderr.splitlines()) == 1
    with dest.open("wb") as stream:
        subprocess.run(command, env=env, stdout=stream, stderr=subprocess.STDOUT, check=True)
    assert dest.read_bytes() == direct.stdout
    with dest.open("wb") as stream:
        result = subprocess.run(command + ["--json"], env=env, stdout=stream, stderr=subprocess.PIPE, check=True)
    assert not result.stderr


def test_redirect_notice_does_not_infer_missing_edges_from_trimmed_output():
    from ctxmap.cli import _relation_notice

    assert "trimmed" in _relation_notice(dict(kind="symbol", text="## ", trimmed=["tests"]))
    assert "unresolved" in _relation_notice(dict(kind="missing"))
    assert "no caller/test locations shown" in _relation_notice(
        dict(kind="symbol", text="## Callees (1 by name)\nfoo", trimmed=[]))
