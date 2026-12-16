"""CASE 5 and CASE 7 of the spec stage's scope comparison (SY-DEC-045, spec.ask): the path rules
of `admission.widening_reasons`, which texts it reads, which tokens are `.github` paths and what
in the ask authorizes one."""

from __future__ import annotations

from sortyard.kernel.admission import widening_reasons

CI = ".github/workflows/ci.yml"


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
        value = CI if key == "outcome" else [{"name": "x", "test": CI}]
        assert widening_reasons({key: value}, "count") == [reason(CI)], key
    assert widening_reasons({"ask": CI}, "count") == []


def test_tokens_are_split_on_whitespace_and_backticks_only() -> None:
    spec = {"outcome": f"edit `{CI}`, and `{CI}` again; .github/actions/setup/action.yml."}
    assert widening_reasons(spec, "count") == [
        reason(CI),
        reason(".github/actions/setup/action.yml."),
    ]
    assert widening_reasons(spec, f"Edit `{CI}` and .github/actions/setup/action.yml.") == []


def test_only_a_token_with_exactly_the_same_components_authorizes() -> None:
    """CASE 7: in the ask, emphasis around the path, a lookalike directory, a nested path, another
    case, the directory alone or prose authorize nothing."""
    spec = {"outcome": f"Update {CI} now"}
    assert widening_reasons(spec, f"Add a lint step to {CI}") == []
    assert widening_reasons(spec, f"Add a lint step to `{CI}`") == []
    for ask in (
        f"Update /__{CI}__",
        f"Update __{CI}__",
        "Update .github/workflows_/x",
        "Update `.github/workflows_`",
        f"Update tests/fixtures/{CI}",
        "Update .GitHub/Workflows/ci.yml",
        "Update .github/workflows/CI.yml",
        "Update .github/workflows and .github/workflows/",
        f"Update ./{CI} or {CI}.",
        "Fix the workflow files so CI caches pip",
    ):
        assert widening_reasons(spec, ask) == [reason(CI)], ask


def test_a_written_spec_path_is_guarded_only_by_its_first_two_whole_components() -> None:
    """A token is a guarded path only when its components start with exactly `.github` and then
    exactly `workflows` or `actions`; nothing is searched for inside a token, so the lookalike
    directory `.github/workflows_`, a nested path, another case or Markdown around the path is
    not one."""
    for written in (
        CI,
        ".github/workflows",
        ".github/workflows/",
        ".github/actions/setup/action.yml",
    ):
        assert widening_reasons({"outcome": f"Update {written} now"}, "count") == [
            reason(written)
        ], written
    for written in (
        ".github/workflows_",
        ".github/workflows_/x",
        ".github/workflows-backup/example.yml",
        ".github/actionsx/a.yml",
        f"/__{CI}__",
        f"tests/fixtures/{CI}",
        ".GitHub/Workflows/ci.yml",
        ".github/Workflows/ci.yml",
        ".github/CODEOWNERS",
        ".github",
        "docs/.github.md",
        "x.github.io",
    ):
        assert widening_reasons({"outcome": f"Update {written} now"}, "count") == [], written
    lookalike = {"outcome": f"Edit `.github/workflows_` and {CI}"}
    assert widening_reasons(lookalike, "The widget shows the count") == [reason(CI)]
