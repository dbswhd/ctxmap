"""`serve --git-status`: the status-based listing must equal `git ls-files`, or step aside."""
import json
import shutil
import subprocess

import pytest
from conftest import _git, write

from ctxmap import mcp_server, store


def commit(root, message="c"):
    _git(root, "add", "-A")
    _git(root, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", message)


@pytest.fixture(params=["true", "false"], ids=["untracked-cache", "no-cache"])
def primed(repo, request):
    """A repo with an empty-but-known deep directory, plus a listing that has seen it once."""
    _git(repo, "config", "core.untrackedCache", request.param)
    write(repo, ".gitignore", "hide.py\n")
    write(repo, "a/b/c/deep.py", "")
    write(repo, "a/.gitignore", "local.py\n")
    commit(repo)
    _git(repo, "status")  # prime the user's untracked cache
    listing = store.GitStatusListing()
    listing(repo)
    return repo, listing


def check(repo, listing, monkeypatch, mode):
    """Same paths in the same order as ls-files; `mode` says which route produced them."""
    calls, run = [], subprocess.run

    def record(argv, *args, **kwargs):
        calls.append(argv)
        return run(argv, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(subprocess, "run", record)
        got = listing(repo)
    assert got == store.tracked_files(repo)
    listed = [c for c in calls if "ls-files" in c]
    assert ("reuse" if not listed else "dirs" if all("--" in c for c in listed) else "full") == mode
    return got


def edit(repo, _):
    write(repo, "app/core.py", "def changed(): pass\n")


def delete(repo, _):
    (repo / "app/core.py").unlink()


def odd_names(repo, _):
    write(repo, "app/한 글\n1.py", "")
    write(repo, "app/-dash and space.py", "")


def deep_file(repo, _):
    write(repo, "a/b/c/new.py", "")


def new_directory(repo, _):
    write(repo, "fresh/new.py", "")


def staged(repo, _):
    write(repo, "app/new.py", "")
    _git(repo, "add", "app/new.py")


def staged_delete_kept_on_disk(repo, _):
    _git(repo, "rm", "-q", "-r", "--cached", "a")


def staged_moves_and_deletes(repo, _):
    _git(repo, "mv", "app/core.py", "app/zzz.py")
    _git(repo, "rm", "-q", "app/other.py")
    write(repo, "0-first.py", "")
    write(repo, "app-x.py", "")  # sorts before "app/" in byte order
    _git(repo, "add", "0-first.py", "app-x.py")


def odd_directories(repo, _):
    write(repo, "[x] */\n.py", "")
    write(repo, ":(top)/n.py", "")
    write(repo, "fresh/deep/er.py", "")
    write(repo, "fresh/.gitignore", "skip.py\n")
    write(repo, "fresh/skip.py", "")
    write(repo, "zz-loose.py", "")


def nested_repository(repo, _):
    write(repo, "vendor-repo/inner.py", "")
    _git(repo / "vendor-repo", "init", "-q")
    write(repo, "fresh/sub/inner.py", "")
    _git(repo / "fresh/sub", "init", "-q")


def submodule(repo, tmp):
    write(tmp, "lib/lib.py", "")
    _git(tmp / "lib", "init", "-q")
    commit(tmp / "lib")
    _git(repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(tmp / "lib"), "lib")


def ignored(repo, _):
    write(repo, "hide.py", "")


def forced(repo, _):
    write(repo, "hide.py", "")
    _git(repo, "add", "-f", "hide.py")


def intent_to_add(repo, _):
    write(repo, "app/new.py", "")
    _git(repo, "add", "-N", "app/new.py")


def readded_as_intent(repo, _):
    _git(repo, "rm", "-q", "--cached", "app/core.py")
    _git(repo, "add", "-N", "app/core.py")


def intent_entry_deleted_from_disk(repo, _):
    _git(repo, "rm", "-q", "--cached", "app/core.py")
    _git(repo, "add", "-N", "app/core.py")
    (repo / "app/core.py").unlink()


def file_to_directory(repo, _):
    (repo / "app/core.py").unlink()
    write(repo, "app/core.py/inside.py", "")


def modify_delete_conflict(repo, _):
    _git(repo, "checkout", "-qb", "side")
    write(repo, "app/core.py", "side = 1\n")
    commit(repo)
    _git(repo, "checkout", "-q", "-")
    _git(repo, "rm", "-q", "app/core.py")
    _git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "gone")
    merge = subprocess.run(["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t",
                            "merge", "-q", "side"], capture_output=True)
    assert merge.returncode


def removed_from_index(repo, _):
    _git(repo, "rm", "-q", "--cached", "app/core.py")


def nested_ignore(repo, _):
    write(repo, "a/local.py", "")
    write(repo, "a/other.py", "")
    write(repo, "a/.gitignore", "other.py\n")


def info_exclude(repo, _):
    write(repo, "app/new.py", "")
    write(repo, ".git/info/exclude", "new.py\n")


def external_excludes(repo, tmp):
    (tmp / "excludes").write_text("new.py\n")
    _git(repo, "config", "core.excludesFile", str(tmp / "excludes"))
    write(repo, "app/new.py", "")


def file_to_symlink(repo, tmp):
    (repo / "app/core.py").unlink()
    (repo / "app/core.py").symlink_to(tmp / "outside.py")


def directory_to_symlink(repo, tmp):
    shutil.move(repo / "app", tmp / "outside")
    (repo / "app").symlink_to(tmp / "outside", target_is_directory=True)


@pytest.mark.parametrize("change, mode", [
    (lambda *_: None, "reuse"), (edit, "reuse"), (delete, "reuse"), (odd_names, "reuse"),
    (deep_file, "reuse"), (new_directory, "dirs"), (staged, "reuse"), (ignored, "reuse"),
    (forced, "reuse"), (intent_to_add, "reuse"), (removed_from_index, "reuse"), (nested_ignore, "reuse"),
    (info_exclude, "reuse"), (external_excludes, "reuse"), (file_to_symlink, "reuse"),
    (directory_to_symlink, "reuse"), (staged_delete_kept_on_disk, "dirs"), (staged_moves_and_deletes, "reuse"),
    (readded_as_intent, "reuse"), (intent_entry_deleted_from_disk, "reuse"), (file_to_directory, "dirs"), (modify_delete_conflict, "reuse"), (odd_directories, "dirs"), (nested_repository, "dirs"), (submodule, "reuse"),
])
def test_matches_ls_files(primed, tmp_path, monkeypatch, change, mode):
    repo, listing = primed
    check(repo, listing, monkeypatch, "reuse")
    change(repo, tmp_path)
    check(repo, listing, monkeypatch, mode)


def test_ignore_rules_apply_and_lift_between_requests(primed, monkeypatch):
    repo, listing = primed
    write(repo, "app/new.py", "")
    assert "app/new.py" in check(repo, listing, monkeypatch, "reuse")
    write(repo, ".git/info/exclude", "new.py\n")
    assert "app/new.py" not in check(repo, listing, monkeypatch, "reuse")
    write(repo, ".git/info/exclude", "")
    assert "app/new.py" in check(repo, listing, monkeypatch, "reuse")


def test_follows_commits_branches_resets_and_conflicts(primed, monkeypatch):
    repo, listing = primed
    start = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    _git(repo, "checkout", "-qb", "side")
    write(repo, "app/core.py", "side = 1\n")
    write(repo, "app/side.py", "")
    commit(repo)
    assert "app/side.py" in check(repo, listing, monkeypatch, "reuse")
    _git(repo, "checkout", "-q", "-")
    assert "app/side.py" not in check(repo, listing, monkeypatch, "reuse")
    write(repo, "app/core.py", "main = 1\n")
    commit(repo)
    merge = subprocess.run(["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t",
                            "merge", "-q", "side"], capture_output=True)
    assert merge.returncode
    check(repo, listing, monkeypatch, "reuse")
    _git(repo, "reset", "-q", "--hard", start)
    check(repo, listing, monkeypatch, "reuse")


def test_replace_ref_cannot_hide_behind_a_cached_commit_id(primed, monkeypatch):
    repo, listing = primed
    check(repo, listing, monkeypatch, "reuse")
    _git(repo, "checkout", "-qb", "other")
    write(repo, "app/extra.py", "")
    commit(repo)
    _git(repo, "checkout", "-q", "-")
    _git(repo, "replace", "HEAD", "other")
    check(repo, listing, monkeypatch, "reuse")


@pytest.mark.parametrize("setup", [
    lambda repo: write(repo, ".git/info/sparse-checkout", "/*\n"),
    lambda repo: (repo / ".git").rename(repo.parent / "gitdir") and (repo / ".git").symlink_to(repo.parent / "gitdir"),
], ids=["sparse", "symlinked-git-dir"])
def test_unsupported_layouts_keep_ls_files(primed, monkeypatch, setup):
    repo, listing = primed
    setup(repo)
    check(repo, listing, monkeypatch, "full")


def test_subdirectory_linked_worktree_unborn_and_non_git_keep_ls_files(repo, tmp_path, monkeypatch):
    linked = tmp_path / "linked"
    _git(repo, "worktree", "add", "-q", str(linked))
    unborn, plain = tmp_path / "unborn", tmp_path / "plain"
    write(unborn, "a.py", "")
    _git(unborn, "init", "-q")
    write(plain, "a.py", "")
    for root in (repo / "app", linked, unborn, plain):
        listing = store.GitStatusListing()
        listing(root)
        check(root, listing, monkeypatch, "full")


def test_environment_redirect_keeps_ls_files(primed, monkeypatch):
    repo, listing = primed
    monkeypatch.setenv("GIT_DIR", str(repo / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(repo))
    check(repo, listing, monkeypatch, "full")


def test_every_root_change_lists_in_full(primed, tmp_path, monkeypatch):
    repo, listing = primed
    other = tmp_path / "other"
    write(other, "other.py", "")
    _git(other, "init", "-q")
    commit(other)
    assert check(other, listing, monkeypatch, "full") == ["other.py"]
    check(repo, listing, monkeypatch, "full")
    check(repo, listing, monkeypatch, "reuse")


@pytest.mark.parametrize("broken", ["status", "ls-tree"])
def test_git_failure_falls_back_and_total_failure_keeps_the_index(primed, monkeypatch, broken):
    repo, listing = primed
    session = store.UpdateSession(listing)
    with store.connect(repo) as conn:
        store.update(repo, conn, session=session)
        before = conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
        run, failing = subprocess.run, {broken}

        def flaky(argv, *args, **kwargs):
            if failing & set(argv):
                raise subprocess.CalledProcessError(1, argv, stderr=b"fatal: broken")
            return run(argv, *args, **kwargs)

        monkeypatch.setattr(subprocess, "run", flaky)
        assert listing(repo) == store.tracked_files(repo)
        failing.add("ls-files")
        failing.add("status")
        with pytest.raises(subprocess.CalledProcessError):
            store.update(repo, conn, session=session)
        assert conn.execute("SELECT COUNT(*) FROM files").fetchone()[0] == before


def test_status_does_not_start_fsmonitor(primed, monkeypatch):
    repo, listing = primed
    _git(repo, "config", "core.fsmonitor", "true")
    calls, run = [], subprocess.run
    monkeypatch.setattr(subprocess, "run", lambda argv, *a, **k: calls.append(argv) or run(argv, *a, **k))
    listing(repo)
    status = next(c for c in calls if "status" in c)
    assert "core.fsmonitor=false" in status and "--no-optional-locks" in status


@pytest.mark.parametrize("enabled", [False, True])
def test_only_opted_in_focus_uses_status(repo, monkeypatch, capsys, enabled):
    calls, run = [], subprocess.run

    def record(argv, *args, **kwargs):
        calls.append(argv)
        return run(argv, *args, **kwargs)

    def request(tool, arguments):
        return json.dumps({"method": "tools/call", "id": 1, "params": {"name": tool, "arguments": arguments}})

    def stdin():
        yield request("ctxmap_focus", {"target": "parse"})
        write(repo, "app/added.py", "def added_later(): pass\n")
        calls.clear()
        yield request("ctxmap_focus", {"target": "added_later", "detail": True})
        assert any("status" in c for c in calls) is enabled
        assert any("ls-files" in c for c in calls) is not enabled
        calls.clear()
        yield request("ctxmap_find", {"pattern": "added_later"})
        assert any("ls-files" in c for c in calls) and not any("core.fsmonitor=false" in c for c in calls)
        (repo / "app/added.py").unlink()
        yield request("ctxmap_focus", {"target": "added_later"})

    monkeypatch.setattr(subprocess, "run", record)
    monkeypatch.setattr(mcp_server.sys, "stdin", stdin())
    assert mcp_server.serve(str(repo), git_status=enabled) == 0
    out = [json.loads(line)["result"] for line in capsys.readouterr().out.splitlines()]
    assert "def added_later" in out[1]["content"][0]["text"]
    assert "def added_later" not in out[3]["content"][0]["text"]
