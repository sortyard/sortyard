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


def test_workflow_mentions_are_read_from_the_raw_text() -> None:
    """Any word containing `.github/workflows` or `.github/actions/` (any case, `\\` as a
    separator) is a reason, as written; `.github/CODEOWNERS` and `docs/.github.md` are not."""
    spec = {
        "outcome": "edit `.github/workflows/ci.yml`, .github/actions/setup/action.yml.",
        "cases": ["CASE 1. every file in .github/workflows/ is linted", "docs/.github.md"],
    }
    assert widening_reasons(spec, "count") == [
        reason("`.github/workflows/ci.yml`"),
        reason(".github/actions/setup/action.yml"),
        reason(".github/workflows/"),
    ]
    assert widening_reasons({"outcome": ".github/CODEOWNERS"}, "count") == []
    assert widening_reasons({"outcome": ".github/actions"}, "count") == []
    for written in (
        "__.github/workflows/ci.yml__",
        "/__.github/workflows/ci.yml__",
        "`.github/workflows_`",
        ".github/workflows-backup/example.yml",
        "tests/fixtures/.github/workflows/ci.yml",
        ".github/workflows/CI.yml",
        ".GITHUB/WORKFLOWS/ci.yml",
        ".github\\workflows\\ci.yml",
        "./.github/workflows/ci.yml",
    ):
        assert widening_reasons({"outcome": f"Update {written} now"}, "count") == [
            reason(written)
        ], written


def test_the_ask_authorizes_no_workflow_mention() -> None:
    """Whatever the ask names (the path, its directory, `workflow files`), it allows nothing."""
    spec = {"outcome": ".github/workflows/ci.yml and .github/actions/setup/action.yml"}
    both = [reason(".github/workflows/ci.yml"), reason(".github/actions/setup/action.yml")]
    for ask in (
        "Edit .github/workflows/ci.yml and .github/actions/setup/action.yml",
        "Everything in .github/workflows and .github/actions",
        "fix the WORKFLOW FILES",
    ):
        assert widening_reasons(spec, ask) == both, ask
    # Case variants are distinct mentions, each its own reason.
    variants = {"outcome": ".github/workflows/ci.yml, .github/workflows/CI.yml"}
    assert widening_reasons(variants, "count") == [
        reason(".github/workflows/ci.yml"),
        reason(".github/workflows/CI.yml"),
    ]
