import shutil

import pytest

import bench


def test_score_counts_extras_misses_and_followups():
    expected = ({"a", "b"}, {"test_a", "test_b"})
    result = bench.score(expected, ({"a", "noise", "more"}, {"test_a"}, [20, 13]))
    assert result["caller_precision"] == 1 / 3
    assert result["caller_recall"] == result["test_recall"] == .5
    assert result["total_tokens"] == 33
    assert not result["task_success"]
    assert not bench.score(expected, (expected[0], expected[1] | {"extra"}, [1]))["task_success"]
    assert bench.score(expected, (set(), set(), [1]))["caller_precision"] == 0


@pytest.mark.skipif(not shutil.which("rg"), reason="requires ripgrep")
def test_retrieval_benchmark():
    report = bench.quality(repeats=1)
    for method in ("focus", "rg"):
        result = report[method]
        assert result["p95_ms"] > 0
        assert result["total_tokens"] == sum(sum(t["response_tokens"]) for t in result["tasks"].values())
        assert result["tasks"]["discount"]["task_success"]
        assert result["tasks"]["double"]["task_success"]
    assert report["rg"]["tasks"]["subtotal"]["caller_precision"] == .5
    assert report["focus"]["tasks"]["subtotal"]["task_success"]
    assert all(len(task["response_tokens"]) == 1 for task in report["focus"]["tasks"].values())


def test_edit_requires_direct_sites_and_preserves_unrelated_calls():
    callers, tests = bench.GOLD["subtotal"]
    assert bench.edit_success("subtotal", {"callers": callers, "tests": tests})
    assert not bench.edit_success("subtotal", {"callers": [], "tests": tests})
    assert not bench.edit_success("subtotal", {"callers": callers, "tests": []})
    assert not bench.edit_success("subtotal", {"callers": callers | {"other.py:unrelated"}, "tests": tests})


@pytest.mark.parametrize("trimmed,expected", [(["callees"], 1), (["callers(truncated)"], 2), (["tests"], 2)])
def test_retry_only_for_requested_sections(monkeypatch, trimmed, expected):
    monkeypatch.setattr(bench.store, "update", lambda *a, **kw: {})
    monkeypatch.setattr(bench.query, "focus_payload", lambda *a, **kw: {})
    monkeypatch.setattr(bench.render, "fit", lambda _, budget: {"tokens": budget, "trimmed": trimmed, "text": ""})
    assert bench.focus_task(None, None, "subject")[2] == [256, 1800][:expected]
