"""CASE 5 of the spec stage's scope comparison (SY-DEC-045, spec.ask), and the path rules of
`admission.widening_reasons`: which texts it reads, which paths are workflow paths, and what in
the ask allows one."""

from __future__ import annotations

from sortyard.kernel.admission import widening_reasons


def reason(path: str) -> str:
    return f"widens-ask: the spec names {path}, which the ask does not"


def test_src_and_tests_paths_and_prose_about_github_actions_widen_nothing() -> None:
    """CASE 5."""
    spec = {
        "outcome": "src/sortyard/widget.py counts to ten",
        "cases": ["CASE 1. tests/test_widget.py presses ten times.", "OUT OF SCOPE: x"],
        "acceptance": [{"test": "tests/test_widget.py", "name": "counts"}],
    }
    assert widening_reasons(spec, "The widget shows the count") == []
    prose = {**spec, "outcome": "the widget counts, and GitHub Actions runs its test in CI"}
    assert widening_reasons(prose, "The widget shows the count") == []


def test_every_text_is_read_but_the_ask() -> None:
    for key in ("outcome", "cases", "acceptance", "feasibility", "holds"):
        value = {"outcome": ".github/workflows/a.yml"}[key] if key == "outcome" else None
        spec = {key: value or [{"name": "x", "test": ".github/workflows/a.yml"}]}
        assert widening_reasons(spec, "count") == [reason(".github/workflows/a.yml")], key
    assert widening_reasons({"ask": ".github/workflows/a.yml"}, "count") == []


def test_workflow_paths_are_under_workflows_or_actions_or_the_workflows_directory() -> None:
    spec = {
        "outcome": "edit `.github/workflows/ci.yml`, .github/actions/setup/action.yml.",
        "cases": ["CASE 1. every file in .github/workflows/ is linted", "docs/.github.md"],
    }
    assert widening_reasons(spec, "count") == [
        reason(".github/workflows/ci.yml"),
        reason(".github/actions/setup/action.yml"),
        reason(".github/workflows"),
    ]
    assert widening_reasons({"outcome": ".github/CODEOWNERS"}, "count") == []


def test_the_ask_allows_a_path_by_name_by_directory_or_by_saying_workflow_files() -> None:
    spec = {"outcome": ".github/workflows/ci.yml and .github/actions/setup/action.yml"}
    assert widening_reasons(spec, "Edit .github/workflows/ci.yml") == [
        reason(".github/actions/setup/action.yml")
    ]
    assert widening_reasons(spec, "Everything in .github/workflows and .github/actions") == []
    assert widening_reasons(spec, "Touch .github/workflows/ only") == [
        reason(".github/actions/setup/action.yml")
    ]
    assert widening_reasons(spec, "Fix the Workflow File") == []
    assert widening_reasons(spec, "fix the WORKFLOW FILES") == []
    # Naming one workflow file does not name its siblings.
    other = {"outcome": ".github/workflows/release.yml"}
    assert widening_reasons(other, "Edit .github/workflows/ci.yml") == [
        reason(".github/workflows/release.yml")
    ]
