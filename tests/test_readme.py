"""Acceptance: the README is one short page a stranger can follow, and docs/develop.md carries the
quickstart by hand."""

from __future__ import annotations

import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parent.parent


def test_the_readme_is_short_with_no_broken_link_and_the_quickstart_is_whole() -> None:
    readme = (ROOT / "README.md").read_text()
    assert len(readme.splitlines()) <= 150
    links = re.findall(r"\]\((?!https?:|#)([^)#\s]+)", readme)
    assert links and [link for link in links if not (ROOT / link).exists()] == []
    quickstart = (ROOT / "docs" / "develop.md").read_text().split("## Quickstart", 1)[1]
    for step in (
        "kind create cluster",
        "docker build -t ghcr.io/sortyard/sortyard:",
        "kind load docker-image",
        "helm install sortyard charts/sortyard",
        "kubectl port-forward",
        "/readyz",
        "pip install -e '.[dev]'",
    ):
        assert step in quickstart, step
