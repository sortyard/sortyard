"""Acceptance (SY-DEC-042 Build entry 1, CASE 1-4): one loader for entry-point adapters.

`sortyard.plugins.load` and `load_all` over test entry points (`importlib.metadata.entry_points`
patched as tests/test_auth_adapter.py does), and the credential store and auth provider
resolved through them with no change in behaviour.
"""

from __future__ import annotations

from collections import Counter
from importlib import metadata
from typing import Any

import pytest

from sortyard import plugins
from sortyard.auth import discovery
from sortyard.auth.oidc import from_environ
from sortyard.auth.ports import AuthConfigError
from sortyard.plugins import PluginError, load, load_all
from sortyard.secrets import CredentialStoreError, store
from sortyard.secrets.kubernetes import KubernetesCredentialStore

GROUP = "sortyard.test_plugins"


class Alpha:
    made = 0

    def __init__(self) -> None:
        Alpha.made += 1


class Beta:
    pass


@pytest.fixture
def loads(monkeypatch: pytest.MonkeyPatch) -> Counter[str]:
    """Entry points `alpha` and `beta` of GROUP; the count of each entry point's loads."""
    counts: Counter[str] = Counter()
    targets = {"alpha": Alpha, "beta": Beta}
    real = metadata.entry_points

    def load_point(self: metadata.EntryPoint) -> Any:
        counts[self.name] += 1
        return targets[self.name]

    def entry_points(**kwargs: Any) -> Any:
        if kwargs.get("group") == GROUP:
            monkeypatch.setattr(metadata.EntryPoint, "load", load_point)
            return [
                metadata.EntryPoint("alpha", "tests.test_plugins:Alpha", GROUP),
                metadata.EntryPoint("beta", "tests.test_plugins:Beta", GROUP),
            ]
        return real(**kwargs)

    monkeypatch.setattr(metadata, "entry_points", entry_points)
    return counts


def test_load_returns_the_class_without_instantiating_it(loads: Counter[str]) -> None:
    Alpha.made = 0
    assert load(GROUP, "alpha") is Alpha
    assert Alpha.made == 0
    assert loads == Counter({"alpha": 1})


def test_a_missing_name_names_the_group_the_name_and_the_installed(loads: Counter[str]) -> None:
    with pytest.raises(PluginError) as caught:
        load(GROUP, "gamma")
    text = str(caught.value)
    assert GROUP in text and "gamma" in text and "alpha" in text and "beta" in text
    assert (caught.value.group, caught.value.name, caught.value.known) == (
        GROUP,
        "gamma",
        ("alpha", "beta"),
    )
    assert loads == Counter()


def test_builtin_stands_in_only_when_no_entry_point_has_the_name(loads: Counter[str]) -> None:
    assert load(GROUP, "gamma", builtin=lambda: Beta) is Beta
    assert load(GROUP, "alpha", builtin=lambda: Beta) is Alpha


def test_load_all_returns_each_in_order(loads: Counter[str]) -> None:
    assert load_all(GROUP, ["beta", "alpha"]) == [Beta, Alpha]
    assert load_all(GROUP, ["alpha", "beta"]) == [Alpha, Beta]


def test_load_all_with_a_missing_name_loads_none(loads: Counter[str]) -> None:
    with pytest.raises(PluginError) as caught:
        load_all(GROUP, ["alpha", "missing"])
    assert caught.value.name == "missing" and "missing" in str(caught.value)
    assert loads["alpha"] == 0 and loads["beta"] == 0


def test_the_credential_store_resolves_through_the_loader(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, str]] = []
    real = plugins.load

    def spy(group: str, name: str, **kwargs: Any) -> object:
        calls.append((group, name))
        return real(group, name, **kwargs)

    monkeypatch.setattr(plugins, "load", spy)
    assert store.resolve({}) is KubernetesCredentialStore
    assert calls == [("sortyard.credential_stores", "kubernetes")]
    with pytest.raises(CredentialStoreError) as caught:
        store.resolve({"SORTYARD_CREDENTIAL_STORE": "nope"})
    assert str(caught.value) == (
        "SORTYARD_CREDENTIAL_STORE='nope' names no credential store "
        "(entry point group sortyard.credential_stores); known: kubernetes"
    )


def test_the_auth_provider_resolves_through_the_loader(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, str]] = []
    real = plugins.load

    def spy(group: str, name: str, **kwargs: Any) -> object:
        calls.append((group, name))
        return real(group, name, **kwargs)

    monkeypatch.setattr(plugins, "load", spy)
    assert discovery.resolve({}) is from_environ
    assert calls == [("sortyard.auth_providers", "oidc")]
    with pytest.raises(AuthConfigError) as caught:
        discovery.resolve({"SORTYARD_AUTH_PROVIDER": "nonesuch"})
    assert str(caught.value) == (
        "SORTYARD_AUTH_PROVIDER='nonesuch' names no auth provider "
        "(entry point group sortyard.auth_providers); known: oidc, token"
    )


def test_the_defaults_stand_in_before_their_entry_points_are_installed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real = metadata.entry_points
    empty = {store.GROUP, discovery.GROUP}
    monkeypatch.setattr(
        metadata,
        "entry_points",
        lambda **kw: [] if kw.get("group") in empty else real(**kw),
    )
    assert store.resolve({}) is KubernetesCredentialStore
    assert discovery.resolve({}) is from_environ
    with pytest.raises(AuthConfigError, match=r"known: oidc$"):
        discovery.resolve({"SORTYARD_AUTH_PROVIDER": "token"})
    with pytest.raises(CredentialStoreError, match=r"known: kubernetes$"):
        store.resolve({"SORTYARD_CREDENTIAL_STORE": "mine"})
