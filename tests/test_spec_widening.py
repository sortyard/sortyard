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


def test_a_workflow_directory_is_matched_as_a_whole_directory_name() -> None:
    """A longer directory name (`workflows-backup`, `workflows.bak`, `actions_old`) is not a
    workflow directory: an ask naming one allows no workflow path, and a spec naming only one
    widens nothing."""
    ci = {"outcome": ".github/workflows/ci.yml"}
    for near in (
        ".github/workflows-backup/example.yml",
        ".github/workflows.bak/example.yml",
        ".github/workflows_old/example.yml",
        ".github/actions-old/setup/action.yml",
    ):
        assert widening_reasons(ci, f"Restore {near}") == [reason(".github/workflows/ci.yml")]
        assert widening_reasons({"outcome": f"Restore {near}"}, "count") == []


def test_a_workflow_path_inside_markdown_or_a_longer_path_is_still_read() -> None:
    """Markdown emphasis around a path, `./`, a `\\` separator or another case does not hide
    it from the comparison (nor from the ask's allowance)."""
    ci = ".github/workflows/ci.yml"
    for written in (
        f"Update __{ci}__",
        f"Update **{ci}**, then",
        f"Update _{ci}_.",
        f"Update ~~{ci}~~",
        f"Update *{ci}*",
        f"Update ./{ci}",
        "Update .github\\workflows\\ci.yml",
    ):
        assert widening_reasons({"outcome": written}, "count") == [reason(ci)], written
        assert widening_reasons({"outcome": written}, f"Edit {ci}") == [], written
    upper = ".GitHub/Workflows/ci.yml"
    assert widening_reasons({"outcome": upper}, "count") == [reason(upper)]
    assert widening_reasons({"outcome": upper}, f"Edit {ci}") == []
    assert widening_reasons(
        {"outcome": "__.github/workflows__ and .github/actions/a/x_y.yml"}, "count"
    ) == [
        reason(".github/workflows"),
        reason(".github/actions/a/x_y.yml"),
    ]
