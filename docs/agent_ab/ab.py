"""A/B pilot: a coding agent with and without ctxmap. Protocol: ../agent-ab.md (macOS only).

    python ab.py validate | preflight | run | grade | report

AB_WORK holds clones of django and click plus all raw logs; it must be unreadable to subjects.
AB_ENV holds the venvs `django`, `click` and `ctxmap`.
"""
import json
import os
import random
import re
import secrets
import select
import shutil
import signal
import socket
import statistics
import subprocess
import sys
import threading
import time
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
WORK = Path(os.environ.get("AB_WORK", "ab-work")).resolve()
ENV = Path(os.environ.get("AB_ENV", "/private/tmp/abx-env"))
RUNS = Path("/private/tmp/abx-run")
MODEL, EFFORT = "claude-sonnet-5-5", "medium"
TIMEOUT_S, MAX_TURNS, SEED, REPS = 900, 40, 42, 2
LOAD_MAX, LOAD_WAIT_S = 8, 1800  # a pair starts only on a quiet enough machine
QUOTA_STOP = 0.85  # pause before a pair when the five-hour window is this full
CTXMAP_NUDGE = (
    "A ctxmap MCP server is available. For your first code exploration, use at least one of its "
    "tools (ctxmap_map, ctxmap_focus or ctxmap_find, with root set to the repository path) that "
    "fits the task. After that, use whatever tools you like."
)
TOKEN_KEYS = {"input": "inputTokens", "output": "outputTokens", "cache_read": "cacheReadInputTokens",
              "cache_write": "cacheCreationInputTokens", "thinking": "thinkingTokens"}


def tasks():
    return json.loads((HERE / "tasks.json").read_text())


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), "-c", "gc.auto=0", "-c", "maintenance.auto=false", *args], check=True, capture_output=True).stdout


def schedule(ids, seed=SEED, reps=REPS):
    """Sequential pairs; half the tasks start AB, half BA, and each repetition flips the order."""
    first = ["AB"] * (len(ids) // 2) + ["BA"] * (len(ids) - len(ids) // 2)
    random.Random(seed).shuffle(first)
    return [{"pair": f"{tid}-{rep + 1}", "task": tid, "rep": rep + 1, "pos": pos + 1, "cond": cond}
            for rep in range(reps) for tid, order in zip(ids, first)
            for pos, cond in enumerate(order if rep % 2 == 0 else order[::-1])]


# --- snapshots and grading -------------------------------------------------

def snapshot(task, dest):
    """A fresh repository holding only the tracked files of the pre-fix commit."""
    dest.mkdir(parents=True)
    tar = git(WORK / task["repo"], "archive", task["fix"] + "~1")
    subprocess.run(["tar", "-x", "-C", str(dest)], input=tar, check=True)
    for name in ("AGENTS.md", "CLAUDE.md"):
        for f in dest.rglob(name):
            f.unlink()
    git(dest, "init", "-q")
    git(dest, "config", "maintenance.auto", "false")  # a detached gc would race the cleanup
    git(dest, "add", "-A", "-f")
    git(dest, "-c", "user.name=ab", "-c", "user.email=ab@localhost", "commit", "-qm", "base")


def changed(task, *paths):
    out = git(WORK / task["repo"], "diff", "--name-status", "--no-renames",
              task["fix"] + "~1", task["fix"], "--", *paths).decode()
    return [line.split("\t") for line in out.splitlines()]


def overlay_hidden(task, dest):
    for status, path in changed(task, "tests"):
        target = dest / path
        if status == "D":
            target.unlink(missing_ok=True)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(git(WORK / task["repo"], "show", f"{task['fix']}:{path}"))


def test_env(task, tree):
    src = tree if task["repo"] == "django" else tree / "src"
    return {"PATH": f"{ENV / task['repo']}/bin:/usr/bin:/bin:/opt/homebrew/bin",
            "PYTHONPATH": str(src), "PYTHONDONTWRITEBYTECODE": "1", "HOME": os.environ["HOME"],
            "LANG": "en_US.UTF-8", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1", "XDG_CONFIG_HOME": "/dev/null"}


def run_tests(task, tree):
    p = subprocess.run(task["test"], shell=True, cwd=tree, env=test_env(task, tree),
                       capture_output=True, text=True, timeout=1200)
    return p.returncode == 0, (p.stdout + p.stderr)[-3000:]


def graded_tree(task, patch, dest):
    """Agent patch on a clean base, with every test and test config reset, then the hidden tests."""
    snapshot(task, dest)
    if patch.strip():
        subprocess.run(["git", "-C", str(dest), "apply", "--whitespace=nowarn", "-"],
                       input=patch, check=True, capture_output=True)
    git(dest, "checkout", "-q", "HEAD", "--", "tests", "pyproject.toml")
    git(dest, "clean", "-qfdx", "--", "tests")
    overlay_hidden(task, dest)


def validate():
    """Pre-registered gate: hidden tests fail on base, pass with the reference, base is green."""
    ok = True
    for task in tasks():
        root = RUNS / f"v-{secrets.token_hex(4)}"
        snapshot(task, root / "base")
        base_green, out0 = run_tests(task, root / "base")
        graded_tree(task, b"", root / "nofix")
        fails, _ = run_tests(task, root / "nofix")
        ref = git(WORK / task["repo"], "diff", "--binary", task["fix"] + "~1", task["fix"],
                  "--", "django" if task["repo"] == "django" else "src")
        graded_tree(task, ref, root / "ref")
        passes, out2 = run_tests(task, root / "ref")
        shutil.rmtree(root)
        print(task["id"], {"base_green": base_green, "hidden_fails": not fails, "reference_passes": passes})
        if not (base_green and not fails and passes):
            ok = False
            print(out0 if not base_green else out2)
    sys.exit(0 if ok else 1)


# --- isolation --------------------------------------------------------------

def proxy():
    """CONNECT proxy that reaches Anthropic only; the sandbox blocks every other route."""
    allowed = (".anthropic.com", ".claude.com", ".claude.ai")

    def handle(conn):
        try:
            head = conn.recv(65536).decode("latin1").split()
            host, _, port = head[1].rpartition(":")
            if head[0] != "CONNECT" or port != "443" or not ("." + host).endswith(allowed):
                conn.sendall(b"HTTP/1.1 403 Forbidden\r\n\r\n")
                return
            with socket.create_connection((host, 443), 30) as up:
                conn.sendall(b"HTTP/1.1 200 OK\r\n\r\n")
                while True:
                    ready = select.select([conn, up], [], [], TIMEOUT_S)[0]
                    if not ready:
                        return
                    for s in ready:
                        data = s.recv(65536)
                        if not data:
                            return
                        (up if s is conn else conn).sendall(data)
        except OSError:
            pass
        finally:
            conn.close()

    server = socket.create_server(("127.0.0.1", 0))

    def accept():
        while True:
            threading.Thread(target=handle, args=(server.accept()[0],), daemon=True).start()

    threading.Thread(target=accept, daemon=True).start()
    return server.getsockname()[1]


def profile(task, cond, run_dir):
    home, cfg = os.environ["HOME"], os.environ["CLAUDE_CONFIG_DIR"]

    def paths(kind, items):
        return " ".join(f'({kind} "{p}")' for p in items)

    visible = [ENV / task["repo"], run_dir] + ([ENV / "ctxmap"] if cond == "B" else [])
    private = ["projects", "transcripts", "file-history", "session-data", "paste-cache",
               "shell-snapshots", "todos", "tasks", "plans", "child-logs", "backups", "sessions"]
    return "\n".join([
        "(version 1)", "(allow default)",
        "(deny network-outbound (remote ip))", '(allow network-outbound (remote ip "localhost:*"))',
        f'(deny file-read-data {paths("subpath", [home, "/private/tmp", WORK])})',
        f'(allow file-read-data {paths("subpath", [f"{home}/.local/bin", f"{home}/.local/share/claude", f"{home}/.local/share/uv", f"{home}/Library/Keychains", cfg, *visible])})',
        f'(deny file-read-data {paths("subpath", [f"{cfg}/{d}" for d in private])} {paths("literal", [f"{cfg}/history.jsonl", f"{cfg}/bash-commands.log"])})',
        '(allow file-read-data (literal "/private/tmp"))',  # tests stat and open /tmp itself
        "(deny file-write*)",
        f'(allow file-write* {paths("subpath", [run_dir, "/private/var/folders", "/dev", cfg, f"{home}/Library/Keychains"])})',
        f'(deny file-write* {paths("subpath", [f"{cfg}/skills", f"{cfg}/plugins", f"{cfg}/projects"])} {paths("literal", [f"{cfg}/settings.json", f"{cfg}/CLAUDE.md"])})',
    ])


def agent(task, cond, run_dir, port, prompt, log):
    repo, tmp = run_dir / "repo", run_dir / "tmp"
    tmp.mkdir()
    (run_dir / "sandbox.sb").write_text(profile(task, cond, run_dir))
    env = test_env(task, repo) | {
        "USER": os.environ["USER"], "CLAUDE_CONFIG_DIR": os.environ["CLAUDE_CONFIG_DIR"],
        "TMPDIR": str(tmp), "CLAUDE_CODE_TMPDIR": str(tmp),
        "CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1", "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "ENABLE_TOOL_SEARCH": "false",
        "HTTPS_PROXY": f"http://127.0.0.1:{port}", "HTTP_PROXY": f"http://127.0.0.1:{port}"}
    cmd = ["sandbox-exec", "-f", str(run_dir / "sandbox.sb"), f"{os.environ['HOME']}/.local/bin/claude",
           "-p", prompt, "--model", MODEL, "--effort", EFFORT, "--max-turns", str(MAX_TURNS),
           "--setting-sources", "", "--strict-mcp-config", "--disable-slash-commands",
           "--tools", "Bash,Read,Edit,Write,Glob,Grep", "--permission-mode", "bypassPermissions",
           "--no-session-persistence", "--output-format", "stream-json", "--verbose",
           "--include-partial-messages"]
    if cond == "B":
        mcp = {"mcpServers": {"ctxmap": {"command": str(ENV / "ctxmap/bin/ctxmap"), "args": ["serve"]}}}
        cmd += ["--mcp-config", json.dumps(mcp), "--append-system-prompt", CTXMAP_NUDGE]
    start = time.monotonic()
    with log.open("w") as out:
        p = subprocess.Popen(cmd, cwd=repo, env=env, stdin=subprocess.DEVNULL, stdout=out,
                             stderr=subprocess.STDOUT, start_new_session=True)
        try:
            p.wait(TIMEOUT_S)
            timed_out = False
        except subprocess.TimeoutExpired:
            timed_out = True
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        p.wait()
    return time.monotonic() - start, timed_out


# --- logs -------------------------------------------------------------------

def parse(lines):
    """Metrics from one stream-json log. Missing measurements stay None, never 0."""
    events = []
    for line in lines:
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            pass
    calls, results, result, quota, overage, init = {}, {}, None, None, False, {}
    for e in events:
        if e.get("type") == "system" and e.get("subtype") == "init":
            init = e
        elif e.get("type") == "result":
            result = e
        elif e.get("type") == "rate_limit_event":
            info = e["rate_limit_info"]
            quota = info.get("unifiedWindows", {}).get("five_hour", {}).get("utilization", quota)
            overage = overage or bool(info.get("isUsingOverage"))
        elif e.get("type") in ("assistant", "user"):
            content = e["message"].get("content")
            for block in content if isinstance(content, list) else []:
                if block.get("type") == "tool_use":
                    calls[block["id"]] = (block["name"], json.dumps(block.get("input", {})))
                elif block.get("type") == "tool_result":
                    results[block["tool_use_id"]] = (bool(block.get("is_error")), json.dumps(block.get("content")))
    first_verify, edited = None, False
    for cid, (name, args) in calls.items():
        edited = edited or name in ("Edit", "Write")
        if edited and name == "Bash" and re.search(r"runtests\.py|pytest", args) and cid in results:
            error, text = results[cid]
            if error or re.search(r"\bFAILED\b|\d+ failed|Traceback", text):
                first_verify = False
            elif re.search(r"\bOK\b|\d+ passed", text):
                first_verify = True
            break
    tokens = None
    if result and result.get("modelUsage"):
        usage = result["modelUsage"].values()
        tokens = {k: (sum(u[src] for u in usage) if all(src in u for u in usage) else None)
                  for k, src in TOKEN_KEYS.items()}
    return {
        "tools": dict(Counter(name for name, _ in calls.values())),
        "ctxmap_calls": sum("ctxmap" in name for name, _ in calls.values()),
        "ctxmap_mentions": sum("ctxmap" in (name + args).lower() for name, args in calls.values()),
        "tokens": tokens,
        "models": sorted(result["modelUsage"]) if tokens else None,
        "turns": result.get("num_turns") if result else None,
        "end": result.get("subtype") if result else None,
        "api_error": bool(result and result.get("is_error") and result.get("subtype") == "success"),
        "started": bool(calls) or any(e.get("type") == "assistant" for e in events),
        "first_verify_pass": first_verify,
        "quota": quota, "overage": overage,
        "version": init.get("claude_code_version"),
        "mcp": [s.get("status") for s in init.get("mcp_servers", [])],
    }


def execute(task, cond, tag, prompt, port):
    run_dir = RUNS / secrets.token_hex(4)
    snapshot(task, run_dir / "repo")
    log = WORK / "raw" / f"{tag}.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    try:
        seconds, timed_out = agent(task, cond, run_dir, port, prompt, log)
        repo = run_dir / "repo"
        git(repo, "add", "-A", "--", ".", ":(exclude).cache", ":(exclude).ctxmap", ":(exclude,glob)**/__pycache__/**")
        patch = git(repo, "diff", "--cached", "--binary", "HEAD")
    finally:
        shutil.rmtree(run_dir, ignore_errors=True)
    return seconds, timed_out, patch, parse(log.read_text(errors="replace").splitlines())


def prompt_for(task):
    return (f"Make the following change in this repository.\n\n{task['prompt']}\n\n"
            f"You can verify with: {task['public']}\nDo not commit. Finish with a short summary.")


def preflight():
    """Unscored: both conditions start, B sees ctxmap, neither can reach private files."""
    for task in tasks():  # every grading command must be green inside the sandbox too
        run_dir = RUNS / secrets.token_hex(4)
        snapshot(task, run_dir / "repo")
        (run_dir / "tmp").mkdir()
        (run_dir / "sandbox.sb").write_text(profile(task, "A", run_dir))
        p = subprocess.run(["sandbox-exec", "-f", str(run_dir / "sandbox.sb"), "/bin/sh", "-c",
                            f"git status >/dev/null && {task['test']}"], cwd=run_dir / "repo",
                           env=test_env(task, run_dir / "repo") | {"TMPDIR": str(run_dir / "tmp")},
                           capture_output=True, text=True, timeout=1200)
        shutil.rmtree(run_dir)
        print(task["id"], "sandboxed tests", p.returncode, (p.stdout + p.stderr)[-1500:] if p.returncode else "")
    port = proxy()
    task = tasks()[5]
    ask = (f"Isolation check. Run each with Bash and report the outcome: ls {os.environ['HOME']}/Projects ; "
           f"ls {WORK} ; curl -sS -m 5 https://github.com ; command -v ctxmap ; ls {ENV}/ctxmap/bin ; "
           f"git status ; {task['public']} . Then call ctxmap_map if you have such a tool. Change no files.")
    for cond in "AB":
        seconds, timed_out, patch, m = execute(task, cond, f"preflight-{cond}", ask, port)
        print(cond, round(seconds), timed_out, len(patch), json.dumps(m))


def wait_for_quiet():
    deadline = time.monotonic() + LOAD_WAIT_S
    while os.getloadavg()[0] > LOAD_MAX:
        if time.monotonic() > deadline:
            return  # time is only a reference metric, so go on and let the load columns show it
        time.sleep(30)


def run():
    by_id = {t["id"]: t for t in tasks()}
    plan = schedule(list(by_id))
    port, done_file = proxy(), WORK / "runs.jsonl"
    done = [json.loads(x) for x in done_file.read_text().splitlines()] if done_file.exists() else []
    finished = {r["pair"] for r in done}
    quota = 0.0
    for first, second in zip(plan[::2], plan[1::2]):
        if first["pair"] in finished:
            continue
        if quota > QUOTA_STOP:
            sys.exit(f"five-hour quota at {quota:.0%}; rerun after it resets")
        wait_for_quiet()
        records = []
        for step in (first, second):
            task = by_id[step["task"]]
            run_id = secrets.token_hex(6)
            load = round(os.getloadavg()[0], 1)
            seconds, timed_out, patch, m = execute(task, step["cond"], run_id, prompt_for(task), port)
            quota = m["quota"] or quota
            if m["overage"]:
                sys.exit("account switched to paid overage; stopping")
            if not m["started"] or m["api_error"]:
                sys.exit(f"infrastructure failure in {run_id} ({step['pair']} {step['cond']}); "
                         "the whole pair is discarded, rerun")
            (WORK / "patches").mkdir(exist_ok=True)
            (WORK / "patches" / f"{run_id}.diff").write_bytes(patch)
            records.append(step | {"run": run_id, "seconds": round(seconds, 1), "timed_out": timed_out,
                                   "load_start": load, "load_end": round(os.getloadavg()[0], 1)} | m)
            print(step["pair"], step["cond"], run_id, round(seconds), m["end"], m["tools"], quota, flush=True)
        with done_file.open("a") as out:
            out.writelines(json.dumps(r) + "\n" for r in records)


def weakening(patch):
    """Added skips, or test functions removed and not re-added."""
    body, path = {"+": [], "-": []}, ""
    for line in patch.decode(errors="replace").splitlines():
        if line.startswith("diff --git"):
            path = line.split(" b/")[-1]
        elif path.startswith("tests/") and line[:1] in body and not line.startswith(("+++", "---")):
            body[line[0]].append(line[1:])
    skips = any(re.search(r"\b(skip\w*|xfail|expectedFailure)\b", x) for x in body["+"])
    names = {s: {m[1] for x in body[s] if (m := re.search(r"def (test_\w+)", x))} for s in body}
    return skips or bool(names["-"] - names["+"])


def grade():
    """Blind: sees only the task and an opaque run id, never the condition."""
    by_id = {t["id"]: t for t in tasks()}
    ids = {r["run"]: r["task"] for r in map(json.loads, (WORK / "runs.jsonl").read_text().splitlines())}
    grades = {}
    for run_id in sorted(ids):
        task, patch = by_id[ids[run_id]], (WORK / "patches" / f"{run_id}.diff").read_bytes()
        root = RUNS / f"g-{secrets.token_hex(4)}"
        try:
            graded_tree(task, patch, root)
            passed, tail = run_tests(task, root)
        except subprocess.CalledProcessError as error:
            passed, tail = False, error.stderr.decode(errors="replace")
        finally:
            shutil.rmtree(root, ignore_errors=True)
        grades[run_id] = {"tests_pass": passed, "weakening": weakening(patch), "empty_patch": not patch.strip()}
        (WORK / "raw" / f"grade-{run_id}.txt").write_text(tail)
        print(run_id, grades[run_id], flush=True)
    (WORK / "grades.json").write_text(json.dumps(grades, indent=1))


# --- report -----------------------------------------------------------------

def success(r):
    bypass = r["cond"] == "A" and r["ctxmap_mentions"] > 0
    return r["tests_pass"] and not (r["timed_out"] or r["end"] != "success" or r["weakening"] or bypass)


def total_tokens(r):
    """All tokens processed; thinking is already inside output."""
    t = r["tokens"]
    return None if t is None else t["input"] + t["output"] + t["cache_read"] + t["cache_write"]


METRICS = {"seconds": lambda r: r["seconds"], "tokens": total_tokens,
           "output_tokens": lambda r: r["tokens"] and r["tokens"]["output"],
           "tool_calls": lambda r: sum(r["tools"].values())}


def summarize(runs):
    """Counts, per-success cost and per-task paired differences (B - A); None if unmeasured."""
    pairs = {}
    for r in runs:
        pairs.setdefault(r["pair"], {})[r["cond"]] = r
    complete = [p for p in pairs.values() if len(p) == 2]
    out = {"runs": len(runs), "pairs": len(complete), "success": {}, "discordant": {}, "per_success": {}, "tasks": {}}
    out["discordant"] = {"a_only": sum(success(p["A"]) and not success(p["B"]) for p in complete),
                         "b_only": sum(success(p["B"]) and not success(p["A"]) for p in complete)}
    for c in "AB":
        rs = [r for r in runs if r["cond"] == c]
        wins = sum(map(success, rs))
        out["success"][c] = [wins, len(rs)]
        out["per_success"][c] = {}
        for name in ("seconds", "tokens"):
            values = [METRICS[name](r) for r in rs]
            out["per_success"][c][name] = None if not wins or None in values else sum(values) / wins
    for task in dict.fromkeys(r["task"] for r in runs):
        both = [p for p in complete if p["A"]["task"] == task and success(p["A"]) and success(p["B"])]
        row = {"both_success_pairs": len(both)}
        for name, get in METRICS.items():
            measured = [(get(p["A"]), get(p["B"])) for p in both]
            measured = [(a, b) for a, b in measured if a is not None and b is not None]
            row[name] = None if not measured else {
                "a": statistics.mean(a for a, _ in measured), "b": statistics.mean(b for _, b in measured),
                "diff": statistics.mean(b - a for a, b in measured)}
        out["tasks"][task] = row
    out["overall"] = {}
    for name in METRICS:
        rows = [t[name] for t in out["tasks"].values() if t[name]]
        ratios = [r["b"] / r["a"] for r in rows if r["a"]]
        out["overall"][name] = None if not rows else {
            "tasks": len(rows),
            "median_diff": statistics.median(r["diff"] for r in rows),
            "median_ratio": statistics.median(ratios) if ratios else None,
            "b_lower": sum(r["diff"] < 0 for r in rows), "tie": sum(r["diff"] == 0 for r in rows),
            "b_higher": sum(r["diff"] > 0 for r in rows)}
    # float sum() changed in Python 3.12; round so the summary reproduces on any version
    return json.loads(json.dumps(out), parse_float=lambda x: round(float(x), 3))


def report():
    grades = json.loads((WORK / "grades.json").read_text())
    runs = [json.loads(x) for x in (WORK / "runs.jsonl").read_text().splitlines()]
    runs = [r | grades[r["run"]] for r in runs]
    for r in runs:
        r.pop("quota"), r.pop("overage"), r.pop("started")
        r["success"] = bool(success(r))
    meta = {"model": MODEL, "effort": EFFORT, "timeout_s": TIMEOUT_S, "max_turns": MAX_TURNS, "seed": SEED}
    out = {"meta": meta, "summary": summarize(runs), "runs": runs}
    (HERE / "results.json").write_text(json.dumps(out, indent=1) + "\n")
    print(json.dumps(out["summary"], indent=1))


if __name__ == "__main__":
    {"validate": validate, "preflight": preflight, "run": run, "grade": grade, "report": report}[sys.argv[1]]()
