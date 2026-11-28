"""The release queue's GitHub port (SORTYARD-245, SY-DEC-020).

`ReleaseGitHub` is the port: the head of a branch, a commit's first parent, the merged pull
requests of a commit, the runs of a workflow that are not finished, a `workflow_dispatch` that
answers with its run, a run read by id, and the images a run named. `HttpReleaseGitHub` is the
real client, over the kernel's GitHub App client (`sortyard.lane.github.HttpGitHub`: the same
App, a token never printed, an error that carries no reply body). Tests hold it, and the strict
fake GitHub (`tests/fake_github.py`), to GitHub's published description
(`tests/contracts/github/fragment.json`).

How a run names its images: a job of the dispatched run writes one notice annotation per site,
titled `sortyard-release-image`, whose message is the site name, a space and the image
reference pinned by digest (`registry/repository@sha256:<64 hex>`), as walwarden's build prints
it. The workflow command is `::notice title=sortyard-release-image::web <reference>`.

Tokens. Reads get a token with `READS` and the dispatch one with `DISPATCH` only: the GitHub
App needs actions write and checks, contents and pull requests read on the product's
repository. A token is minted for one repository and kept until five minutes before it expires.
"""

from __future__ import annotations

import re
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol, TypeVar

from sortyard.lane.github import GitHubError, HttpGitHub, Token

# The permissions of GitHub's table for each call (permissions required for GitHub Apps).
READS = {"actions": "read", "checks": "read", "contents": "read", "pull_requests": "read"}
DISPATCH = {"actions": "write"}
ANNOTATION = "sortyard-release-image"
DIGEST_PINNED = re.compile(r"[^\s@]+@sha256:[0-9a-f]{64}")
# A run in any of these states is not finished: it holds, or waits for, the product's runner.
UNFINISHED = ("queued", "in_progress", "waiting", "requested", "pending")
PAGE = 100
# Pages read of a run's jobs, or of one job's annotations, before the read fails: never a
# verdict on part of what the run said.
MAX_PAGES = 10
KEEP_TOKEN_UNTIL = timedelta(minutes=5)  # before it expires
_Item = TypeVar("_Item")


@dataclass(frozen=True)
class Run:
    """A workflow run, as far as a release reads it."""

    id: int
    url: str
    status: str
    conclusion: str | None

    @property
    def finished(self) -> bool:
        return self.status == "completed"

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "url": self.url,
            "status": self.status,
            "conclusion": self.conclusion,
        }


class ReleaseGitHub(Protocol):
    """What a release asks of GitHub. `repository` is always `owner/name`."""

    def head(self, repository: str, branch: str) -> str:
        """The commit the branch is at."""

    def first_parent(self, repository: str, sha: str) -> str | None:
        """The commit's first parent; None for a root commit."""

    def pulls(self, repository: str, sha: str) -> tuple[int, ...]:
        """The numbers of the merged pull requests that brought the commit in."""

    def unfinished_runs(self, repository: str, workflow: str) -> tuple[int, ...]:
        """The runs of the workflow (its file name) that are queued or in progress."""

    def dispatch(self, repository: str, workflow: str, ref: str, inputs: Mapping[str, str]) -> Run:
        """Start the workflow on `ref` with `inputs` (a `workflow_dispatch`): its run."""

    def run(self, repository: str, run_id: int) -> Run: ...

    def images(self, repository: str, run_id: int) -> dict[str, list[str]]:
        """By site, every distinct image reference the run's jobs named, read from every page
        of its jobs and their annotations (see the module docstring)."""


def _expires(token: Token) -> datetime:
    try:
        return datetime.fromisoformat(token.expires_at.replace("Z", "+00:00"))
    except ValueError:
        return datetime.now(UTC)  # unreadable: used once, then minted again


class HttpReleaseGitHub(HttpGitHub):
    """The port over GitHub's REST API, as the GitHub App."""

    def __init__(self, app_id: str, private_key: bytes, **options: Any) -> None:
        super().__init__(app_id, private_key, **options)
        self._kept: dict[tuple[str, str], Token] = {}
        self._lock = threading.Lock()

    def _token(self, repository: str, permissions: Mapping[str, str]) -> Token:
        key = (repository, ",".join(f"{k}:{v}" for k, v in sorted(permissions.items())))
        with self._lock:
            kept = self._kept.get(key)
            if kept is None or _expires(kept) - datetime.now(UTC) < KEEP_TOKEN_UNTIL:
                kept = self._kept[key] = self.token(repository, permissions)
            return kept

    def head(self, repository: str, branch: str) -> str:
        path = f"/repos/{repository}/branches/{branch}"
        token = self._token(repository, READS)
        return self._read(lambda r: str(r["commit"]["sha"]), "GET", path, token)

    def first_parent(self, repository: str, sha: str) -> str | None:
        path = f"/repos/{repository}/git/commits/{sha}"
        token = self._token(repository, READS)
        parents = self._read(lambda r: [str(p["sha"]) for p in r["parents"]], "GET", path, token)
        return parents[0] if parents else None

    def pulls(self, repository: str, sha: str) -> tuple[int, ...]:
        path = f"/repos/{repository}/commits/{sha}/pulls"
        token = self._token(repository, READS)
        merged = self._read(
            lambda r: [int(each["number"]) for each in r if each["merged_at"]],
            "GET",
            path,
            token,
            query={"per_page": PAGE},
        )
        return tuple(sorted(set(merged)))

    def unfinished_runs(self, repository: str, workflow: str) -> tuple[int, ...]:
        path = f"/repos/{repository}/actions/workflows/{workflow}/runs"
        token = self._token(repository, READS)
        found: set[int] = set()
        for status in UNFINISHED:
            found.update(
                self._read(
                    lambda r: [int(each["id"]) for each in r["workflow_runs"]],
                    "GET",
                    path,
                    token,
                    query={"status": status, "per_page": PAGE},
                )
            )
        return tuple(sorted(found))

    def dispatch(self, repository: str, workflow: str, ref: str, inputs: Mapping[str, str]) -> Run:
        path = f"/repos/{repository}/actions/workflows/{workflow}/dispatches"
        token = self._token(repository, DISPATCH)
        body = {"ref": ref, "inputs": dict(inputs), "return_run_details": True}

        def shape(reply: Any) -> Run:
            return Run(int(reply["workflow_run_id"]), str(reply["html_url"]), "queued", None)

        return self._read(shape, "POST", path, token, body=body)

    def run(self, repository: str, run_id: int) -> Run:
        path = f"/repos/{repository}/actions/runs/{run_id}"
        token = self._token(repository, READS)

        def shape(reply: Any) -> Run:
            conclusion = reply["conclusion"]
            return Run(
                int(reply["id"]),
                str(reply["html_url"]),
                str(reply["status"]),
                None if conclusion is None else str(conclusion),
            )

        return self._read(shape, "GET", path, token)

    def _pages(
        self,
        shape: Callable[[Any], list[_Item]],
        path: str,
        token: Token,
        query: Mapping[str, Any],
    ) -> list[_Item]:
        """Every page of a list, read until a page comes back short. More than `MAX_PAGES` is
        an error: nothing is judged on a part of the list."""
        found: list[_Item] = []
        for page in range(1, MAX_PAGES + 1):
            listed = self._read(shape, "GET", path, token, query={**query, "page": page})
            found += listed
            if len(listed) < PAGE:
                return found
        raise GitHubError(0, "GET", path, f"more than {MAX_PAGES} pages")

    def images(self, repository: str, run_id: int) -> dict[str, list[str]]:
        token = self._token(repository, READS)
        checks = self._pages(
            lambda r: [int(str(job["check_run_url"]).rsplit("/", 1)[1]) for job in r["jobs"]],
            f"/repos/{repository}/actions/runs/{run_id}/jobs",
            token,
            {"filter": "latest", "per_page": PAGE},
        )
        found: dict[str, list[str]] = {}
        for check in checks:
            notes = self._pages(
                lambda r: [(each["title"], each["message"]) for each in r],
                f"/repos/{repository}/check-runs/{check}/annotations",
                token,
                {"per_page": PAGE},
            )
            for title, message in notes:
                site, _, image = str(message or "").strip().partition(" ")
                named = found.setdefault(site, []) if title == ANNOTATION and site else None
                # The same reference named twice is one image; two references are two.
                if named is not None and image.strip() and image.strip() not in named:
                    named.append(image.strip())
        return {site: named for site, named in found.items() if named}


__all__ = [
    "ANNOTATION",
    "DIGEST_PINNED",
    "DISPATCH",
    "READS",
    "GitHubError",
    "HttpReleaseGitHub",
    "ReleaseGitHub",
    "Run",
]
