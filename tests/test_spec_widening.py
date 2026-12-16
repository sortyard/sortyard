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


def test_a_written_spec_naming_github_in_any_form_is_compared_by_components() -> None:
    """The lookalike directory `.github/workflows_` in a spec is its own path, compared by
    components; Markdown, nesting and case around `.github` in a spec are held as written."""
    lookalike = {"outcome": "Edit `.github/workflows_/x`"}
    assert widening_reasons(lookalike, f"Edit {CI} and .github/workflows") == [
        reason(".github/workflows_/x")
    ]
    assert widening_reasons(lookalike, "Edit .github/workflows_/x") == []
    for written in (
        f"/__{CI}__",
        f"__{CI}__",
        f"tests/fixtures/{CI}",
        ".GitHub/Workflows/ci.yml",
        ".github\\workflows\\ci.yml",
        f"./{CI}",
        ".github/CODEOWNERS",
        ".github",
    ):
        assert widening_reasons({"outcome": f"Update {written} now"}, f"Edit {CI}") == [
            reason(written)
        ], written
    assert widening_reasons({"outcome": "docs/.github.md and x.github.io"}, "count") == []
