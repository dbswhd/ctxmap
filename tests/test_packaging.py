"""Packaging: the name that ships to PyPI and the command people type."""
from __future__ import annotations

import pytest
import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def conf() -> dict:
    return tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))


def test_distribution_name_is_the_pypi_one():
    # `ctxmap` is taken on PyPI, so the distribution is `ctxmap-mcp`
    # while the command stays `ctxmap`.
    project = conf()["project"]
    assert project["name"] == "ctxmap-mcp"
    assert project["scripts"] == {"ctxmap": "ctxmap.cli:main"}


def test_readme_files_both_exist_and_point_at_each_other():
    project = conf()["project"]
    assert project["readme"] == "README.md"
    for name, other in (("README.md", "README.ko.md"), ("README.ko.md", "README.md")):
        text = (ROOT / name).read_text(encoding="utf-8")
        assert (ROOT / other).is_file()
        assert f"]({other})" in text, f"{name} must link to {other}"


def test_preview_images_are_referenced_and_present():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    images = set(re.findall(r"!\[[^\]]*\]\((docs/[^)]+)\)", readme))
    assert images == {"docs/preview-graph.png", "docs/preview-spotlight.png"}
    for rel in images:
        assert (ROOT / rel).is_file(), rel


def test_publish_workflow_uses_trusted_publishing():
    path = ROOT / ".github" / "workflows" / "publish.yml"
    if not path.is_file():
        pytest.skip("publish.yml is not in this checkout yet")
    workflow = path.read_text(encoding="utf-8")
    assert "pypa/gh-action-pypi-publish@release/v1" in workflow
    assert "id-token: write" in workflow
    assert "types: [published]" in workflow
    assert "workflow_dispatch" in workflow
