"""One GitHub App per set of repositories (SY-GITHUB-APP-PER-REPO).

A deployment has a default App (`SORTYARD_GITHUB_APP_ID`, `SORTYARD_GITHUB_APP_KEY_FILE`) and
may name more in `SORTYARD_GITHUB_APPS`, a JSON list with one entry per App:

  [{"name": "sortyard", "app-id": "6000359", "key-file": "/var/run/.../private-key.pem",
    "repositories": ["sortyard/sortyard", "other-owner/*"]}]

`Apps` is the GitHub port (`sortyard.lane.github.GitHub`) over all of them: every call for a
repository goes to the App whose `repositories` match it, else to the default App. An exact
`owner/name` beats `owner/*`; names compare without case, as GitHub's do. A repository two
Apps match at the same precedence is refused when the router is built, as is an entry that is
not `owner/name` or `owner/*`. The kernel service and the red-main observer build it at start,
so a wrong entry stops them there (status 2, the reason named).

It lives outside the counted kernel packages (SY-DEC-010, SY-DEC-022): it is deployment wiring;
lane code sees only the port.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Generic, TypeVar

from sortyard.kernel.item import Payload
from sortyard.lane.github import Attempt, Check, Pull, Queue, Ref, Token
from sortyard.services.check_output import CheckOutput

ENV = "SORTYARD_GITHUB_APPS"
NAME = re.compile(r"^[a-z0-9]([a-z0-9-]{0,40}[a-z0-9])?$")
PATTERN = re.compile(r"^[A-Za-z0-9_.-]+/([A-Za-z0-9_.-]+|\*)$")
C = TypeVar("C", bound=CheckOutput)


@dataclass(frozen=True)
class App:
    """One App besides the default: its key is read, never shown."""

    name: str
    app_id: str
    key: bytes = field(repr=False)
    repositories: tuple[str, ...]


def apps_from(text: str, read: Callable[[str], bytes]) -> tuple[App, ...]:
    """The Apps of `SORTYARD_GITHUB_APPS`, each key read with `read` (a path). `ValueError`
    names the App and what is wrong, never a key."""
    try:
        listed = json.loads(text) if text.strip() else []
    except ValueError:
        raise ValueError(f"{ENV} is not JSON") from None
    if not isinstance(listed, list):
        raise ValueError(f"{ENV} is a JSON list of Apps")
    apps: list[App] = []
    for each in listed:
        name = str(each.get("name", "")) if isinstance(each, dict) else ""
        if not NAME.fullmatch(name) or name in {app.name for app in apps}:
            raise ValueError(f"{ENV}: {name!r} is not a unique App name of a-z, 0-9 and dashes")
        app_id, path = str(each.get("app-id") or ""), str(each.get("key-file") or "")
        repositories = each.get("repositories")
        if not app_id or not path or not isinstance(repositories, list) or not repositories:
            raise ValueError(f"{ENV}: App {name} needs app-id, key-file and repositories")
        try:
            key = read(path)
        except OSError as error:
            raise ValueError(f"{ENV}: App {name}: cannot read its key ({error.strerror})") from None
        if not key.strip():
            raise ValueError(f"{ENV}: App {name}: its key file is empty")
        apps.append(App(name, app_id, key, tuple(str(r) for r in repositories)))
    return tuple(apps)


class Apps(Generic[C]):
    """The GitHub port over the default App and the routed ones, `{name: (repositories, client)}`.

    `of(repository)` is the client that serves a repository; every port call goes to it."""

    def __init__(
        self, default: C, routed: Mapping[str, tuple[Sequence[str], C]] | None = None
    ) -> None:
        self.default = default
        self._routes: dict[str, tuple[str, C]] = {}
        for name, (repositories, client) in (routed or {}).items():
            for pattern in repositories:
                if not PATTERN.fullmatch(pattern):
                    raise ValueError(f"App {name}: {pattern!r} is not owner/name or owner/*")
                key = pattern.lower()
                other = self._routes.setdefault(key, (name, client))[0]
                if other != name:
                    raise ValueError(f"{pattern} is matched by two Apps: {other} and {name}")

    @classmethod
    def build(cls, default: C, apps: Sequence[App], make: Callable[[str, bytes], C]) -> Apps[C]:
        """The router over `make(app_id, key)` for each App; `ValueError` names a bad one."""
        routed: dict[str, tuple[Sequence[str], C]] = {}
        for app in apps:
            try:
                routed[app.name] = (app.repositories, make(app.app_id, app.key))
            except (ValueError, TypeError) as error:  # TypeError: a key that wants a password
                raise ValueError(f"{ENV}: App {app.name}: its key: {error}") from None
        return cls(default, routed)

    def of(self, repository: str) -> C:
        exact = self._routes.get(repository.lower())
        owned = self._routes.get(repository.split("/", 1)[0].lower() + "/*")
        return (exact or owned or ("", self.default))[1]

    def token(self, repository: str, permissions: Mapping[str, str]) -> Token:
        return self.of(repository).token(repository, permissions)

    def revoke(self, token: str) -> None:
        # Authenticated with the token itself, not an App's: any client of the host revokes it.
        self.default.revoke(token)

    def find_pull(self, token: Token, repository: str, branch: str) -> Pull | None:
        return self.of(repository).find_pull(token, repository, branch)

    def open_pull(
        self, token: Token, repository: str, *, branch: str, base: str, title: str, body: str = ""
    ) -> Pull:
        return self.of(repository).open_pull(
            token, repository, branch=branch, base=base, title=title, body=body
        )

    def required_checks(self, token: Token, repository: str, branch: str) -> tuple[str, ...]:
        return self.of(repository).required_checks(token, repository, branch)

    def checks(self, token: Token, repository: str, sha: str) -> tuple[Check, ...]:
        return self.of(repository).checks(token, repository, sha)

    def failed_output(
        self,
        token: Token,
        repository: str,
        sha: str,
        names: Sequence[str],
        call: Payload,
        **pinned: Any,
    ) -> dict[str, Any] | str:
        return self.of(repository).failed_output(token, repository, sha, names, call, **pinned)

    def workflow_of(self, token: Token, repository: str, job: int) -> str:
        return self.of(repository).workflow_of(token, repository, job)

    def head_ci(
        self,
        repository: str,
        branch: str,
        names: Sequence[str] | None = None,
        base: str | None = None,
    ) -> dict[str, Any]:
        """What CI said on a work branch's head, for its fix brief, read by the App that serves
        the repository with a token of its own (sy-fix-brief-carries-ci-failures)."""
        return self.of(repository).head_ci(repository, branch, names, base)

    def rerun_job(self, token: Token, repository: str, run_id: int) -> None:
        self.of(repository).rerun_job(token, repository, run_id)

    def attempt(self, repository: str, job: int, call: Payload) -> Attempt | None:
        return self.of(repository).attempt(repository, job, call)

    def update_branch(self, token: Token, repository: str, number: int, head: str) -> None:
        self.of(repository).update_branch(token, repository, number, head)

    def pull(self, token: Token, repository: str, number: int) -> Pull:
        return self.of(repository).pull(token, repository, number)

    def comment(self, token: Token, repository: str, number: int, body: str) -> int:
        return self.of(repository).comment(token, repository, number, body)

    def edit_comment(self, token: Token, repository: str, comment: int, body: str) -> None:
        self.of(repository).edit_comment(token, repository, comment, body)

    def find_comment(
        self, token: Token, repository: str, number: int, marker: str, known: int | None = None
    ) -> int | None:
        return self.of(repository).find_comment(token, repository, number, marker, known)

    def close_pull(self, token: Token, repository: str, number: int) -> None:
        self.of(repository).close_pull(token, repository, number)

    def merge(self, token: Token, repository: str, number: int, head: str, method: str) -> str:
        return self.of(repository).merge(token, repository, number, head, method)

    def merge_queue(self, token: Token, repository: str, number: int) -> Queue:
        return self.of(repository).merge_queue(token, repository, number)

    def enqueue(self, token: Token, repository: str, pull_id: str, head: str) -> Queue:
        return self.of(repository).enqueue(token, repository, pull_id, head)

    def parents(self, token: Token, repository: str, sha: str) -> tuple[str, ...]:
        return self.of(repository).parents(token, repository, sha)

    def made_by_github(self, token: Token, repository: str, sha: str) -> bool:
        return self.of(repository).made_by_github(token, repository, sha)

    def on_branch(self, token: Token, repository: str, branch: str, sha: str) -> bool:
        return self.of(repository).on_branch(token, repository, branch, sha)

    def refs(self, token: Token, repository: str, prefix: str) -> tuple[Ref, ...]:
        return self.of(repository).refs(token, repository, prefix)

    def create_ref(self, token: Token, repository: str, ref: str, sha: str) -> None:
        self.of(repository).create_ref(token, repository, ref, sha)

    def delete_ref(self, token: Token, repository: str, ref: str) -> None:
        self.of(repository).delete_ref(token, repository, ref)
