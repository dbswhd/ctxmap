import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "docs" / "agent_ab"))
import pytest  # noqa: E402

if sys.platform != "darwin":
    pytest.skip("the A/B runner is macOS only", allow_module_level=True)
import ab  # noqa: E402


def test_schedule_is_balanced_sequential_and_reversed():
    plan = ab.schedule(list("abcdef"))
    assert len(plan) == 24
    pairs = [(plan[i], plan[i + 1]) for i in range(0, 24, 2)]
    assert all(x["pair"] == y["pair"] and {x["cond"], y["cond"]} == {"A", "B"} for x, y in pairs)
    first = {x["pair"]: x["cond"] for x, _ in pairs}
    assert sorted(first[f"{t}-1"] for t in "abcdef") == list("AAABBB")
    assert all(first[f"{t}-1"] != first[f"{t}-2"] for t in "abcdef")


def event(**kw):
    return json.dumps(kw)


def test_parse_counts_each_call_once_and_keeps_missing_usage_null():
    use = {"type": "tool_use", "id": "1", "name": "Edit", "input": {}}
    bash = {"type": "tool_use", "id": "2", "name": "Bash", "input": {"command": "pytest -q"}}
    out = {"type": "tool_result", "tool_use_id": "2", "content": "1 failed, 3 passed"}
    lines = [event(type="assistant", message={"content": [use]}),
             event(type="assistant", message={"content": [use, bash]}),
             event(type="user", message={"content": [out]}), "not json"]
    got = ab.parse(lines)
    assert got["tools"] == {"Edit": 1, "Bash": 1}
    assert got["tokens"] is None and got["first_verify_pass"] is False and got["started"]
    usage = {"inputTokens": 1, "outputTokens": 2, "cacheReadInputTokens": 3, "cacheCreationInputTokens": 4}
    got = ab.parse(lines + [event(type="result", subtype="success", num_turns=2,
                                  modelUsage={"m": usage, "n": usage})])
    assert got["tokens"] == {"input": 2, "output": 4, "cache_read": 6, "cache_write": 8, "thinking": None}


def run(pair, cond, passed, seconds, tokens=10, **kw):
    t = None if tokens is None else {"input": tokens, "output": 0, "cache_read": 0, "cache_write": 0}
    return {"pair": pair, "task": pair[:-2], "cond": cond, "tests_pass": passed, "seconds": seconds,
            "tokens": t, "tools": {"Bash": 1}, "timed_out": False, "end": "success",
            "weakening": False, "ctxmap_mentions": 0} | kw


def test_summary_pairs_only_double_successes_and_charges_failures():
    got = ab.summarize([run("x-1", "A", True, 10), run("x-1", "B", True, 6),
                        run("x-2", "A", True, 20), run("x-2", "B", False, 100),
                        run("y-1", "A", True, 5, ctxmap_mentions=1), run("y-1", "B", True, 5, None)])
    assert got["success"] == {"A": [2, 3], "B": [2, 3]}
    assert got["discordant"] == {"a_only": 1, "b_only": 1}
    assert got["per_success"]["B"]["seconds"] == 55.5
    assert got["per_success"]["B"]["tokens"] is None
    assert got["tasks"]["x"]["seconds"]["diff"] == -4 and got["tasks"]["y"]["both_success_pairs"] == 0
    assert got["overall"]["seconds"]["b_lower"] == 1


def test_weakening_flags_removed_tests_and_skips_but_not_renames():
    head = b"diff --git a/tests/t.py b/tests/t.py\n"
    assert ab.weakening(head + b"-    def test_a(self):\n")
    assert ab.weakening(head + b"+    @skip\n")
    assert not ab.weakening(head + b"-    def test_a(self):\n-        Old\n+    def test_a(self):\n+        New\n")
