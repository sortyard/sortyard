"""Acceptance (sy-layered-persistence, CASE 1-4): the layer-stack format, its checks and compose.

In-process: `sortyard.layers` loads and checks a stack (R10: only repo and scratch writable),
`compose` gives a Job of a mode its ordered layers, and the definitions registry checks a
`layer-stack` text through the same validator and defaults to the image's stack.
"""

from __future__ import annotations

import pytest

from sortyard import definitions, layers

PROJECT_AGENT_SOURCE = "repo-base:AGENTS.md,.agents"
ORDER = ["org", "project-agent", "job-class", "workflow-phase", "item", "repo", "scratch"]


def stack(*entries: tuple[str, bool] | tuple[str, bool, list[str]], version: int = 1) -> str:
    text = f"version = {version}\n"
    for entry in entries:
        name, writable = entry[0], entry[1]
        source = PROJECT_AGENT_SOURCE if name == "project-agent" else f"{name}-src"
        text += f'\n[[layer]]\nname = "{name}"\nsource = "{source}"\n'
        text += f"writable = {'true' if writable else 'false'}\n"
        if len(entry) == 3:
            text += f"modes = {entry[2]!r}\n".replace("'", '"')
    return text


def full(**writable: bool) -> list[tuple[str, bool]]:
    return [(n, writable.get(n.replace("-", "_"), n in ("repo", "scratch"))) for n in ORDER]


def test_the_image_stack_has_seven_layers_and_only_repo_and_scratch_write() -> None:
    """CASE 1."""
    loaded = layers.load(layers.IMAGE.read_text())
    assert layers.IMAGE.name == "layer_stack.toml" and layers.IMAGE.parent.name == "sortyard"
    assert [layer.name for layer in loaded.layers] == ORDER
    assert [layer.name for layer in loaded.layers if layer.writable] == ["repo", "scratch"]
    assert all(layer.source for layer in loaded.layers)


@pytest.mark.parametrize("lower", ORDER[:5])
def test_a_writable_lower_layer_is_refused_by_name(lower: str) -> None:
    """CASE 2: any of the first five marked writable (R10)."""
    with pytest.raises(layers.StackError) as refused:
        layers.load(stack(*full(**{lower.replace("-", "_"): True})))
    assert any(f"layer {lower!r}" in r and "read-only" in r for r in refused.value.reasons)


@pytest.mark.parametrize(
    ("entries", "named"),
    [
        (full(repo=False), "'repo'"),
        ([e for e in full() if e[0] != "scratch"], "'scratch'"),
        ([*full()[:5], ("memory", False), *full()[5:]], "'memory'"),
        ([*full()[:5], ("item", False), *full()[5:]], "'item'"),
        ([*full()[:4], ("repo", True), ("item", False), ("scratch", True)], "'item'"),
    ],
    ids=["repo-read-only", "no-scratch", "unknown", "twice", "repo-below-item"],
)
def test_a_broken_stack_is_refused_naming_the_layer(
    entries: list[tuple[str, bool]], named: str
) -> None:
    """CASE 2: repo read-only, no scratch, an unknown name, a name twice, repo below item."""
    with pytest.raises(layers.StackError) as refused:
        layers.load(stack(*entries))
    assert any(named in reason for reason in refused.value.reasons), refused.value.reasons


def test_the_version_and_each_field_are_checked() -> None:
    assert layers.errors(stack(*full(), version=2))
    assert layers.errors(stack(("repo", True), ("scratch", True))) == []
    assert layers.errors(stack(("repo", True, ["build", "deploy"]), ("scratch", True)))
    assert layers.errors('version = 1\n[[layer]]\nname = "repo"\nwritable = true\n')
    assert layers.errors("not toml [")


@pytest.mark.parametrize(
    "text",
    ["version = 1\n", "version = 1\nlayer = []\n", 'version = 1\nlayer = "repo"\n'],
    ids=["omitted", "empty", "not-a-list"],
)
def test_a_stack_without_a_layer_list_names_the_missing_layers(text: str) -> None:
    found = layers.errors(text)
    assert any("layer 'repo': missing" in r for r in found), found
    assert any("layer 'scratch': missing" in r for r in found), found


def test_an_empty_or_repeated_modes_list_is_accepted() -> None:
    entries: list[tuple[str, bool] | tuple[str, bool, list[str]]] = list(full())
    entries[2] = ("job-class", False, [])
    entries[3] = ("workflow-phase", False, ["build", "build"])
    record = layers.to_record(layers.load(stack(*entries)))
    for mode in layers.JOB_MODES:
        names = [layer.name for layer in layers.compose(record, mode)]
        assert "job-class" not in names
        assert ("workflow-phase" in names) == (mode == "build")


def test_compose_leaves_out_a_layer_whose_modes_do_not_include_the_mode() -> None:
    """CASE 3."""
    entries: list[tuple[str, bool] | tuple[str, bool, list[str]]] = list(full())
    entries[2] = ("job-class", False, ["build", "fix"])
    record = layers.to_record(layers.load(stack(*entries)))
    assert layers.from_record(record) == layers.load(stack(*entries))
    review = layers.compose(record, "review")
    assert [layer.name for layer in review] == [n for n in ORDER if n != "job-class"]
    build = layers.compose(record, "build")
    assert [layer.name for layer in build] == ORDER
    assert build[2] == layers.Layer("job-class", "job-class-src", False)
    assert [layer.name for layer in build if layer.writable] == ["repo", "scratch"]
    with pytest.raises(ValueError):
        layers.compose(record, "deploy")


def test_definitions_check_delegates_to_the_layer_validator() -> None:
    """CASE 4."""
    text = layers.IMAGE.read_text()
    errors, record = definitions.check(definitions.LAYER_STACK, text)
    assert errors == [] and record == layers.to_record(layers.load(text))
    opened = stack(*full(item=True))
    errors, record = definitions.check(definitions.LAYER_STACK, opened)
    assert record is None and errors == layers.errors(opened) and errors
    default = definitions.default(definitions.LAYER_STACK)
    assert (default.scope, default.version, default.text) == ("default", None, text)
    assert default.record == layers.to_record(layers.shipped())
    assert definitions.LAYER_STACK in definitions.KINDS
    assert definitions.LAYER_STACK in definitions.ALL_KINDS
    assert definitions.LAYER_STACK in definitions.FOLLOWABLE


def test_a_project_agent_source_is_paths_of_the_repository_at_its_base() -> None:
    """sy-project-agent-layer CASE 1: repo-base:AGENTS.md,.agents is accepted, and the image's
    stack names the repository's conventions."""
    loaded = layers.load(stack(*full()))
    assert loaded.layers[1] == layers.StackLayer("project-agent", PROJECT_AGENT_SOURCE, False)
    assert layers.repo_base_paths(PROJECT_AGENT_SOURCE) == ("AGENTS.md", ".agents")
    image = {layer.name: layer.source for layer in layers.shipped().layers}
    assert image["project-agent"] == "repo-base:AGENTS.md,CLAUDE.md,.agents"


@pytest.mark.parametrize(
    ("source", "why"),
    [
        ("repo-base:/etc/AGENTS.md", "absolute"),
        ("repo-base:AGENTS.md,../secrets", ".."),
        ("repo-base:docs/../../x", ".."),
        ("repo-base:", "empty"),
        ("repo-base:AGENTS.md,", "empty"),
        ("project-agent-memory", "repo-base:"),
        ("https://example.invalid/AGENTS.md", "repo-base:"),
    ],
    ids=["absolute", "dotdot", "dotdot-inside", "empty-list", "empty-entry", "memory", "scheme"],
)
def test_a_project_agent_source_of_another_shape_is_refused_naming_the_layer(
    source: str, why: str
) -> None:
    """CASE 1: an absolute path, a path with .., an empty path list and another scheme."""
    text = stack(*full()).replace(PROJECT_AGENT_SOURCE, source)
    with pytest.raises(layers.StackError) as refused:
        layers.load(text)
    named = [r for r in refused.value.reasons if "layer 'project-agent'" in r]
    assert named and why in named[0], refused.value.reasons
