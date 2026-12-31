"""Acceptance (SY-V3-GITHUB-PORT): the fake GitHub and the HTTP client are both held to GitHub's
published API description.

The description is vendored as `tests/contracts/github/fragment.json` (its README names the
upstream commit). The client under test is the real one, `HttpGitHub`, talking real HTTP to
the fake served in-process. The fake checks every request and every reply against the fragment
as it serves; these tests drive every port call through it, check again here, and prove the
check bites: a reply that departs from the published shape, an undocumented call and an
undocumented field are each caught.
"""

from __future__ import annotations

import copy
import json
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from sortyard.kernel.item import APPROVED as APPROVED_HEAD
from sortyard.kernel.item import (
    ENDED,
    LIMIT_STATUS,
    MERGE_QUEUE,
    NO_PROGRESS,
    QUEUED_OUTCOME,
    RUNNING,
    rules_of,
)
from sortyard.kernel.states import load, shipped_text
from sortyard.lane.github import (
    QUEUED,
    GitHubError,
    HttpGitHub,
    MergeAdapter,
    Observation,
    Target,
    Token,
)
from sortyard.services.check_output import CheckOutput
from sortyard.services.red_main import READ, ActionsGitHub
from tests.fake_github import APP_ID, KEY, PEM, FakeGitHub, FakePull, FakeRepo, serving
from tests.pg import requires_postgres

REPO = "walwarden/app"
ALL = {"contents": "write", "pull_requests": "write", "checks": "read"}


@contextmanager
def github(clock: Callable[[], float] = time.time) -> Iterator[tuple[FakeGitHub, ActionsGitHub]]:
    """The fake, served over HTTP, and the real client pointed at it (with the red-main
    observer's reads, which use the same client)."""
    fake = FakeGitHub(APP_ID, KEY.public_key(), clock=clock)
    with serving(fake) as url:
        yield fake, ActionsGitHub(APP_ID, PEM, base_url=url, clock=clock)


def refused(call: Callable[[], Any]) -> int:
    with pytest.raises(GitHubError) as caught:
        call()
    return caught.value.status


def every_call(fake: FakeGitHub, port: CheckOutput) -> tuple[FakeRepo, Token]:
    """Drive every port call, and every refusal the adapters handle, through the fake."""
    repo = fake.repo(REPO)
    fake.protect(repo, "main", ["test"], strict=True)
    token = port.token(REPO, ALL)
    assert port.find_pull(token, REPO, "sortyard/ITEM-1") is None
    head = fake.push(repo, "sortyard/ITEM-1")
    opened = port.open_pull(token, REPO, branch="sortyard/ITEM-1", base="main", title="ITEM-1")
    found = port.find_pull(token, REPO, "sortyard/ITEM-1")
    assert found is not None and (found.number, found.head) == (opened.number, head)
    assert port.required_checks(token, REPO, "main") == ("test",)
    fake.check(
        repo, head, "test", "failure", output={"title": "T", "summary": "S"}, log=b"one\0\ntwo\n"
    )
    assert [(c.name, c.status, c.conclusion) for c in port.checks(token, REPO, head)] == [
        ("test", "completed", "failure")
    ]
    fake.granted["walwarden"]["actions"] = "read"
    out = port.failed_output(token, REPO, head, ["test"], {"begun": time.monotonic()})
    assert isinstance(out, dict)
    (said,) = out["checks"]
    assert (said["title"], said["summary"]) == ("T", "S") and said["log"].endswith("one\ntwo")
    # A cancelled run re-run (a check run's id is its job's), on a token with actions: write;
    # the new run, queued, is refused a re-run (403).
    fake.granted["walwarden"]["actions"] = "write"
    actions = port.token(REPO, {"actions": "write"})
    (failed,) = port.checks(token, REPO, head)
    port.rerun_job(actions, REPO, failed.id)
    (queued,) = port.checks(token, REPO, head)
    assert queued.status == "queued" and repo.reruns == [failed.id]
    assert refused(lambda: port.rerun_job(actions, REPO, queued.id)) == 403
    # The evidence for a failed attempt (sy-hiccups-infra-steps): its job, the workflow run the
    # job names, and that run's workflow file at the commit it ran on.
    # (A disabled workflow, so the red-main observer's reads below list one live workflow.)
    workflow = fake.workflow(repo, ".github/workflows/ci.yml", name="CI", state="disabled_manually")
    ran = fake.workflow_run(repo, workflow, "failure", branch="sortyard/ITEM-1", head=head)
    repo.texts[(head, ".github/workflows/ci.yml")] = b"name: CI\njobs: {}\n"
    fake.check(
        repo,
        head,
        "test",
        "failure",
        output={"title": "T", "summary": "S"},
        log=b"one\0\ntwo\n",
        steps=[("Tests", "failure")],
        workflow_run=ran,
    )
    (evidenced,) = port.checks(token, REPO, head)
    attempt = port.attempt(REPO, evidenced.id, {"begun": time.monotonic()})
    assert attempt is not None and (attempt.run, attempt.run_head) == (ran, head)
    assert attempt.steps == (("Tests", "failure"),)
    assert attempt.workflow == {"name": "CI", "jobs": {}}
    # A failed check whose log names no test has the run's other failed jobs read: the jobs of
    # its workflow run's attempt are listed (sy-ci-read-jobs-behind-aggregate-check).
    fake.check(repo, head, "result", "failure", log=b"test: failure\n", workflow_run=ran)
    out = port.failed_output(token, REPO, head, ["result"], {"begun": time.monotonic()})
    assert isinstance(out, dict) and out["checks"][0]["failure"]["failed_tests"] == []
    listed = [r for r in fake.replies if r[0] == "actions/list-jobs-for-workflow-run-attempt"]
    assert [job["name"] for job in listed[-1][2]["jobs"]] == ["test", "result"]
    # Refusals: a second pull request, a merge on the wrong head, a merge while behind, an
    # update that expects another head, a branch and a pull request that do not exist.
    assert (
        refused(
            lambda: port.open_pull(token, REPO, branch="sortyard/ITEM-1", base="main", title="x")
        )
        == 422
    )
    assert refused(lambda: port.merge(token, REPO, opened.number, "0" * 40, "squash")) == 409
    fake.push(repo, "main")
    assert refused(lambda: port.merge(token, REPO, opened.number, head, "squash")) == 405
    assert refused(lambda: port.update_branch(token, REPO, opened.number, "0" * 40)) == 422
    assert refused(lambda: port.required_checks(token, REPO, "no-such-branch")) == 404
    port.update_branch(token, REPO, opened.number, head)
    updated = port.find_pull(token, REPO, "sortyard/ITEM-1")
    assert updated is not None and updated.head != head
    # The update is a merge of the base on top of the old head.
    base = repo.refs["refs/heads/main"]
    assert port.parents(token, REPO, updated.head) == (head, base)
    assert port.parents(token, REPO, head) == (repo.commits[head][0],)
    assert port.on_branch(token, REPO, "main", base)
    assert port.on_branch(token, REPO, "main", repo.commits[base][0])
    assert not port.on_branch(token, REPO, "main", head)
    assert not port.on_branch(token, REPO, "main", updated.head)
    assert port.on_branch(token, REPO, "sortyard/ITEM-1", head)
    assert refused(lambda: port.parents(token, REPO, "0" * 40)) == 404
    assert refused(lambda: port.on_branch(token, REPO, "main", "0" * 40)) == 404
    fake.check(repo, updated.head, "test")
    merge_sha = port.merge(token, REPO, opened.number, updated.head, "squash")
    assert repo.refs["refs/heads/main"] == merge_sha
    main = next(ref for ref in port.refs(token, REPO, "heads") if ref.name == "refs/heads/main")
    port.create_ref(token, REPO, "refs/heads/scratch/one", main.sha)
    assert refused(lambda: port.create_ref(token, REPO, "refs/heads/scratch/one", main.sha)) == 422
    port.delete_ref(token, REPO, "refs/heads/scratch/one")
    assert refused(lambda: port.delete_ref(token, REPO, "refs/heads/scratch/one")) == 422
    # A withdrawn item's pull request: a comment with why, then closed (its branch is kept).
    fake.push(repo, "sortyard/ITEM-2")
    second = port.open_pull(token, REPO, branch="sortyard/ITEM-2", base="main", title="ITEM-2")
    port.comment(token, REPO, second.number, "withdrawn: the reason")
    port.close_pull(token, REPO, second.number)
    closed = port.find_pull(token, REPO, "sortyard/ITEM-2")
    assert closed is not None and not closed.open and not closed.merged
    assert repo.pull_of("sortyard/ITEM-2").comments == ["withdrawn: the reason"]
    # The comment of an item's reviews: made once, found by what it begins with, written again.
    made = port.comment(token, REPO, second.number, "<!-- mark --> one")
    assert port.find_comment(token, REPO, second.number, "<!-- mark -->") == made
    assert port.find_comment(token, REPO, second.number, "<!-- other -->") is None
    port.edit_comment(token, REPO, made, "<!-- mark --> two")
    assert repo.pull_of("sortyard/ITEM-2").comments[1:] == ["<!-- mark --> two"]
    assert refused(lambda: port.edit_comment(token, REPO, 999, "x")) == 404
    assert repo.refs.get("refs/heads/sortyard/ITEM-2")
    assert refused(lambda: port.close_pull(token, REPO, opened.number)) == 422  # merged
    assert refused(lambda: port.comment(token, REPO, 999, "x")) == 404
    return repo, token


def test_every_fake_response_matches_the_published_github_schema_for_its_endpoint() -> None:
    """Every fake response matches the published GitHub schema for its endpoint."""
    with github() as (fake, port):
        every_call(fake, port)
        # Credentials GitHub refuses: no access to the repository, no such permission.
        fake.repo("walwarden/other")
        narrow = port.token("walwarden/other", {"contents": "read"})
        assert refused(lambda: port.refs(narrow, REPO, "heads")) == 404
        assert (
            refused(lambda: port.create_ref(narrow, "walwarden/other", "refs/heads/x", "0" * 40))
            == 403
        )
        assert refused(lambda: port.token("walwarden/other", {"administration": "write"})) == 422
        assert refused(lambda: port.token("nobody/nothing", {"contents": "read"})) == 404
        # The red-main observer's reads (src/sortyard/services/red_main.py).
        repo = fake.repos[REPO]
        workflow = fake.workflow(repo, ".github/workflows/ci.yml", "ci")
        fake.workflow_run(repo, workflow, "failure")
        reads = port.token(REPO, READ)
        assert port.default_branch(reads, REPO) == "main"
        (live,) = port.live_workflows(reads, REPO, "main")
        run = port.newest_verdict(reads, REPO, live, "main")
        assert run is not None and run.red and run.workflow == live
        assert port.workflow_files(reads, REPO, "no-such-branch") == frozenset()  # a 404
        assert refused(lambda: port.live_workflows(narrow, REPO, "main")) == 404
        # A revoked token is refused from then on; revoking it again (401) counts as done.
        port.revoke(narrow.value)
        assert refused(lambda: port.refs(narrow, "walwarden/other", "heads")) == 401
        port.revoke(narrow.value)
    fake.verify()
    # Every operation of the vendored fragment was served, and each reply matches its schema
    # (checked here again, apart from the fake's own check).
    contract = fake.contract
    assert {operation for operation, _, _ in fake.replies} == {o.id for o in contract.operations}
    statuses = {status for _, status, _ in fake.replies}
    assert statuses >= {200, 201, 202, 204, 403, 404, 405, 409, 422}
    for operation, status, payload in fake.replies:
        assert contract.response_errors(contract.operation(operation), status, payload) == []

    # The check bites: each successful reply, with one required field dropped or one field of
    # the wrong type, no longer passes; the fake reports it when it serves such a reply.
    damaged = 0
    for operation, status, payload in fake.replies:
        if status >= 300 or not payload:
            continue
        first = payload[0] if isinstance(payload, list) else payload
        if not isinstance(first, dict):
            continue
        for key in ("token", "id", "ref", "sha", "number", "name", "total_count", "message"):
            if key not in first:
                continue
            broken = copy.deepcopy(payload)
            target = broken[0] if isinstance(broken, list) else broken
            target[key] = ["not", "the", "type"]
            assert contract.response_errors(contract.operation(operation), status, broken), (
                operation,
                key,
            )
            damaged += 1
    assert damaged >= 10

    with github() as (wrong, port):
        wrong.repo(REPO)
        token = port.token(REPO, ALL)

        def drop_object(operation: str, payload: Any) -> Any:
            return [{k: v for k, v in each.items() if k != "object"} for each in payload]

        wrong.mutate = drop_object
        with pytest.raises(GitHubError):
            port.refs(token, REPO, "heads")
    assert any("git/list-matching-refs 200 reply" in violation for violation in wrong.violations)
    with pytest.raises(AssertionError):
        wrong.verify()


def test_the_fake_refuses_what_the_published_description_does_not_document() -> None:
    """A call, a query parameter or a body field outside the description is a violation."""

    def send(url: str, method: str, path: str, token: Token, body: Any = None) -> int:
        request = urllib.request.Request(
            url + path,
            data=None if body is None else json.dumps(body).encode(),
            method=method,
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {token.value}",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return int(response.status)
        except urllib.error.HTTPError as error:
            return error.code

    cases: list[tuple[str, str, Any, str]] = [
        ("GET", f"/repos/{REPO}/issues", None, "undocumented call"),
        ("DELETE", f"/repos/{REPO}/pulls/1", None, "undocumented call"),
        ("GET", f"/repos/{REPO}/pulls?branch=x", None, "undocumented query parameter branch"),
        ("GET", f"/repos/{REPO}/pulls?state=merged", None, "query state"),
        ("POST", f"/repos/{REPO}/git/refs", {"ref": "refs/heads/x"}, "body"),
        ("POST", f"/repos/{REPO}/git/refs", None, "no body where one is required"),
        ("POST", f"/repos/{REPO}/pulls", None, "no body where one is required"),
        ("PUT", f"/repos/{REPO}/pulls/1/merge", {"head_sha": "abc"}, "undocumented body field"),
        ("PUT", f"/repos/{REPO}/pulls/1/merge", {"merge_method": "fast"}, "pulls/merge: body"),
    ]
    for method, path, body, expected in cases:
        with github() as (fake, port):
            fake.repo(REPO)
            token = port.token(REPO, ALL)
            assert send(fake.url, method, path, token, body) in (404, 422)
        assert any(expected in violation for violation in fake.violations), (path, fake.violations)


def test_the_http_client_sends_the_documented_method_path_and_body_for_each_port_call() -> None:
    """The HTTP client sends the documented method, path and body for each port call."""
    with github() as (fake, port):
        repo, token = every_call(fake, port)
    fake.verify()  # no request departed from the documented parameters and body schemas
    contract = fake.contract
    for seen in fake.requests:
        operation = contract.operation(seen.operation)
        assert (seen.method, seen.template) == (operation.method, operation.template)
        assert contract.request_errors(operation, seen.query, seen.body) == []
        assert seen.headers["x-github-api-version"] == "2022-11-28"

    def sent(operation: str) -> list[tuple[str, str, Any, Any]]:
        return [(s.method, s.path, dict(s.query) or None, s.body) for s in fake.seen(operation)]

    pull = repo.pull_of("sortyard/ITEM-1")
    assert sent("apps/get-repo-installation") == [
        ("GET", f"/repos/{REPO}/installation", None, None)
    ]
    installation = fake.replies[0][2]["id"]
    assert sent("apps/create-installation-access-token") == [
        (
            "POST",
            f"/app/installations/{installation}/access_tokens",
            None,
            {"repositories": ["app"], "permissions": ALL},
        ),
        (
            "POST",
            f"/app/installations/{installation}/access_tokens",
            None,
            {"repositories": ["app"], "permissions": {"actions": "read"}},
        ),
        (
            "POST",
            f"/app/installations/{installation}/access_tokens",
            None,
            {"repositories": ["app"], "permissions": {"actions": "write"}},
        ),
        (
            "POST",
            f"/app/installations/{installation}/access_tokens",
            None,
            {"repositories": ["app"], "permissions": {"actions": "read", "contents": "read"}},
        ),
        (  # the read of a failed check's jobs behind it, on one token that reads Actions
            "POST",
            f"/app/installations/{installation}/access_tokens",
            None,
            {"repositories": ["app"], "permissions": {"actions": "read"}},
        ),
    ]
    rerun = sent("actions/re-run-job-for-workflow-run")[0]
    assert rerun[0] == "POST" and rerun[1].endswith("/rerun") and rerun[2:] == (None, None)
    job = sent("actions/download-job-logs-for-workflow-run")[0]
    assert job[:2] == ("GET", f"/repos/{REPO}/actions/jobs/{job[1].split('/')[-2]}/logs")
    listing = {"head": "walwarden:sortyard/ITEM-1", "state": "all", "per_page": "100"}
    assert sent("pulls/list")[0] == ("GET", f"/repos/{REPO}/pulls", listing, None)
    assert sent("pulls/get")[0] == ("GET", f"/repos/{REPO}/pulls/{pull.number}", None, None)
    assert sent("pulls/create")[0] == (
        "POST",
        f"/repos/{REPO}/pulls",
        None,
        {"head": "sortyard/ITEM-1", "base": "main", "title": "ITEM-1", "body": ""},
    )
    assert sent("repos/get-branch")[0] == ("GET", f"/repos/{REPO}/branches/main", None, None)
    checks = sent("checks/list-for-ref")[0]
    assert checks[0] == "GET" and checks[1].endswith("/check-runs")
    assert checks[2] == {"per_page": "100", "page": "1"}
    update = sent("pulls/update-branch")[-1]
    assert update[:2] == ("PUT", f"/repos/{REPO}/pulls/{pull.number}/update-branch")
    assert set(update[3]) == {"expected_head_sha"}
    merge = sent("pulls/merge")[-1]
    assert merge[:2] == ("PUT", f"/repos/{REPO}/pulls/{pull.number}/merge")
    assert merge[3] == {"sha": pull.head, "merge_method": "squash"}
    commit = sent("git/get-commit")[0]
    assert commit == ("GET", f"/repos/{REPO}/git/commits/{pull.head}", None, None)
    compared = sent("repos/compare-commits")[0]
    assert compared[:3] == ("GET", f"/repos/{REPO}/compare/main...{pull.synced}", {"per_page": "1"})
    assert sent("git/list-matching-refs") == [
        ("GET", f"/repos/{REPO}/git/matching-refs/heads", None, None)
    ]
    created = sent("git/create-ref")[0]
    assert created[:2] == ("POST", f"/repos/{REPO}/git/refs")
    assert created[3]["ref"] == "refs/heads/scratch/one" and len(created[3]["sha"]) == 40
    assert sent("git/delete-ref")[0][:2] == ("DELETE", f"/repos/{REPO}/git/refs/heads/scratch/one")

    # The App's own token goes only to the two App endpoints; everything else carries the
    # installation token that was minted.
    for seen in fake.requests:
        scheme, _, credential = seen.headers["authorization"].partition(" ")
        assert scheme == "Bearer"
        if seen.operation.startswith("apps/"):
            assert credential.count(".") == 2 and credential != token.value
        else:  # the Actions token reads the job and its log, and the evidence's workflow file
            evidence = seen.operation == "repos/get-content" and "ref" in seen.query
            assert credential == token.value or seen.operation.startswith("actions/") or evidence


def test_the_checks_of_a_commit_are_read_across_pages() -> None:
    """More check runs than one page holds are all read."""
    with github() as (fake, port):
        repo = fake.repo(REPO)
        token = port.token(REPO, ALL)
        head = fake.push(repo, "sortyard/ITEM-1")
        for index in range(230):
            fake.check(repo, head, f"check-{index:03}", "failure" if index == 229 else "success")
        runs = port.checks(token, REPO, head)
    fake.verify()
    assert len(runs) == 230 and [run.name for run in runs if run.failed] == ["check-229"]
    assert [seen.query["page"] for seen in fake.seen("checks/list-for-ref")] == ["1", "2", "3"]


def test_the_fake_refuses_an_app_token_github_would_refuse() -> None:
    """A JSON web token signed by another key, or one that lives too long, mints nothing."""
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048).private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    now = [1_800_000_000.0]
    fake = FakeGitHub(APP_ID, KEY.public_key(), clock=lambda: now[0])
    with serving(fake) as url:
        fake.repo(REPO)
        assert refused(lambda: HttpGitHub(APP_ID, other, base_url=url).token(REPO, ALL)) == 401
        late = HttpGitHub(APP_ID, PEM, base_url=url, clock=lambda: now[0] + 3600)
        assert refused(lambda: late.token(REPO, ALL)) == 401
        assert (
            refused(
                lambda: HttpGitHub("1", PEM, base_url=url, clock=lambda: now[0]).token(REPO, ALL)
            )
            == 401
        )
        port = HttpGitHub(APP_ID, PEM, base_url=url, clock=lambda: now[0])
        token = port.token(REPO, ALL)
        assert port.refs(token, REPO, "heads")
        now[0] += 3601  # the installation token has expired
        assert refused(lambda: port.refs(token, REPO, "heads")) == 401
    assert fake.minted() == [token.value]
    fake.verify()


def test_a_redirect_is_refused_and_the_credential_goes_to_no_other_host() -> None:
    """A redirect is an error: the host it points at sees no request, so no credential."""
    arrived: list[str | None] = []

    class Elsewhere(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            arrived.append(self.headers.get("Authorization"))
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"[]")

        def log_message(self, format: str, *args: Any) -> None:
            return

    class Redirects(Elsewhere):
        target = ""

        def do_GET(self) -> None:
            self.send_response(301)
            self.send_header("Location", self.target + self.path)
            self.send_header("Content-Length", "0")
            self.end_headers()

    servers = [ThreadingHTTPServer(("127.0.0.1", 0), each) for each in (Elsewhere, Redirects)]
    threads = [
        threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        for server in servers
    ]
    for thread in threads:
        thread.start()
    try:
        elsewhere, redirecting = (f"http://localhost:{s.server_address[1]}" for s in servers)
        Redirects.target = elsewhere
        port = HttpGitHub(APP_ID, PEM, base_url=redirecting)
        token = Token("ghs_" + "s" * 36, "", {})
        with pytest.raises(GitHubError) as caught:
            port.refs(token, REPO, "heads")
        assert caught.value.status == 301 and arrived == []
        assert refused(lambda: port.token(REPO, ALL)) == 301 and arrived == []
        # The redirect is real: a client that follows redirects ends up at the other host.
        request = urllib.request.Request(f"{redirecting}/x", headers={"Authorization": "none"})
        with urllib.request.urlopen(request, timeout=10) as response:
            assert response.read() == b"[]"
        assert len(arrived) == 1
    finally:
        for server, thread in zip(servers, threads, strict=True):
            server.shutdown()
            server.server_close()
            thread.join()


def test_a_pull_request_is_opened_only_by_a_token_that_reads_contents() -> None:
    """GitHub refuses to open a pull request for a token with pull_requests:write alone, with a
    422 whose errors say "not all refs are readable" (SORTYARD-178, seen on the estate canary),
    and opens it once the token reads contents too. The fake answers the same, in the
    documented validation-error shape."""
    with github() as (fake, port):
        repo = fake.repo(REPO)
        fake.push(repo, "sortyard/ITEM-1")
        short = port.token(REPO, {"pull_requests": "write"})
        with pytest.raises(GitHubError) as caught:
            port.open_pull(short, REPO, branch="sortyard/ITEM-1", base="main", title="ITEM-1")
        assert (caught.value.status, caught.value.said) == (422, "Validation Failed")
        (said,) = [payload for name, status, payload in fake.replies if status == 422]
        assert said["errors"] == [
            {"resource": "PullRequest", "code": "custom", "message": "not all refs are readable"}
        ]
        assert repo.pulls == []
        enough = port.token(REPO, {"pull_requests": "write", "contents": "read"})
        opened = port.open_pull(enough, REPO, branch="sortyard/ITEM-1", base="main", title="ITEM-1")
        assert [pull.number for pull in repo.pulls] == [opened.number]
        fake.verify()


# The merge queue (sy-merge-queue-v2): the merge adapter, through the real HTTP client, against
# the fake's GraphQL endpoint and its REST description. The item's merging stay is the call the
# item workflow sends; the detail a look leaves on the stay is carried to the next one, as the
# stay's saved detail is.

ITEM = "ITEM-1"
BRANCH = "sortyard/ITEM-1"


def _target(tenant: str, item: str) -> Target:
    return Target(REPO, "main", branch=f"sortyard/{item}")


def _merging(head: str, **detail: Any) -> dict[str, Any]:
    return {
        "item": ITEM,
        "tenant": "walwarden",
        "state": "merging",
        "owner": "merge-adapter",
        "dispatch": 4,
        "attempt": 1,
        "cause": "outcome",
        "action": None,
        "detail": {"head": head, APPROVED_HEAD: head, **detail},
    }


def _look(adapter: MergeAdapter, stay: dict[str, Any]) -> Observation:
    """One look; what a waiting look says is kept on the stay, as the stay's detail is."""
    seen = adapter.observe(stay)
    if seen.outcome in (None, QUEUED_OUTCOME) and QUEUED in seen.detail:
        stay["detail"][QUEUED] = seen.detail[QUEUED]
    return seen


def _approved_green(fake: FakeGitHub, port: ActionsGitHub, *, queue: bool) -> FakePull:
    repo = fake.repo(REPO)
    fake.protect(repo, "main", ["test"])
    if queue:
        fake.require_queue(repo, "main")
    fake.push(repo, BRANCH)
    token = port.token(REPO, ALL)
    port.open_pull(token, REPO, branch=BRANCH, base="main", title=ITEM)
    pull = repo.pull_of(BRANCH)
    fake.check(repo, pull.head, "test")
    return pull


def test_with_a_queue_required_merging_enqueues_and_the_item_is_merged_when_github_merges_it() -> (
    None
):
    """CASE 1. With a queue required, merging enqueues the pull request (GraphQL
    enqueuePullRequest) and the item stays merging until GitHub reports it merged."""
    with github() as (fake, port):
        pull = _approved_green(fake, port, queue=True)
        repo, head = fake.repos[REPO], pull.head
        before = repo.refs["refs/heads/main"]
        adapter = MergeAdapter(port, _target)
        stay = _merging(head)
        enqueued = _look(adapter, stay)
        assert enqueued.outcome is None and "merge queue" in enqueued.detail["waiting"]
        assert pull.queued is not None and not pull.merged and pull.merges == 0
        assert [(kind, variables) for kind, variables, _, _ in fake.graphql][-1] == (
            "mutation",
            {"id": f"PR_{pull.number}_{REPO}", "head": head},
        )
        assert fake.seen("pulls/merge") == []  # never merged directly
        # In the queue, the item stays merging, look after look.
        for _ in range(2):
            waiting = _look(adapter, stay)
            assert waiting.outcome is None and "in the merge queue" in waiting.detail["waiting"]
        assert repo.refs["refs/heads/main"] == before
        assert sum(1 for kind, *_ in fake.graphql if kind == "mutation") == 1
        # GitHub's queue merges it: merged, with the queue's merge commit.
        sha = fake.queue_merges(repo, pull)
        merged = _look(adapter, stay)
        assert merged.reply() == {
            "outcome": "merged",
            "detail": {"pull": pull.number, "head": head, "reviewed": head, "sha": sha},
        }
        assert fake.seen("pulls/merge") == []
    fake.verify()
    assert all(status == 200 and "errors" not in reply for _, _, status, reply in fake.graphql)


def test_a_queue_ejection_sends_the_item_to_its_checks_naming_the_failing_check() -> None:
    """CASE 2. An ejection, from a failing merge_group check or a conflict, sends the item back
    to its checks (`moved`) naming the failing check, with what it said; a second ejection on
    the same head is no-progress, which the table puts to a person."""
    with github() as (fake, port):
        pull = _approved_green(fake, port, queue=True)
        repo, head = fake.repos[REPO], pull.head
        adapter = MergeAdapter(port, _target)
        takes = sorted(load(shipped_text()).state("merging").next)
        assert NO_PROGRESS in takes

        def ejected(check: str | None) -> Observation:
            stay = _merging(head, outcomes=takes)
            assert _look(adapter, stay).outcome is None  # enqueued
            group = pull.queued
            assert group is not None
            if check is not None:  # the merge group's own check run fails
                fake.check(repo, group, check, "failure", output={"title": "T", "summary": "S"})
                fake.eject(repo, pull, f"required status check {check} failed")
            else:
                fake.eject(repo, pull, "Merge conflict")
            return _look(adapter, stay)

        first = ejected("test")
        assert first.outcome == "moved"
        assert first.detail["failed"] == ["test"] and first.detail["head"] == head
        assert first.detail["finding"] == (
            f"ejected from the merge queue at head {head}: checks failed: test"
        )
        assert first.detail["ejections"] == 1 and first.detail["group"] != head
        (said,) = first.detail["output"]["checks"]
        assert (said["title"], said["summary"]) == ("T", "S")
        # Back on the same head (no new commit), ejected again: no progress, for a person.
        second = ejected(None)
        assert second.outcome == NO_PROGRESS and second.detail["ejections"] == 2
        assert "Merge conflict" in second.detail["finding"]
        assert f"ejected head {head} again" in second.detail["reason"]
        # The table sends that to its decision, which it never answers itself.
        table = load(shipped_text())
        decision = table.state("merging").next[NO_PROGRESS]
        assert NO_PROGRESS in rules_of(table).never_outcomes[decision]
        assert not pull.merged and fake.seen("pulls/merge") == []
    fake.verify()


@requires_postgres
def test_without_a_queue_the_merge_step_is_unchanged() -> None:
    """CASE 3. Without a queue the merge adapter merges directly, as before."""
    with github() as (fake, port):
        pull = _approved_green(fake, port, queue=False)
        adapter = MergeAdapter(port, _target)
        merged = _look(adapter, _merging(pull.head))
        assert merged.outcome == "merged" and pull.merged and pull.merges == 1
        assert [(s.method, s.body) for s in fake.seen("pulls/merge")] == [
            ("PUT", {"sha": pull.head, "merge_method": "squash"})
        ]
        assert all(kind == "query" for kind, *_ in fake.graphql)  # read, never enqueued
    fake.verify()


# The user flow (sy-merge-queue-v2), through the product's own entry points: an item started on
# the shipped table runs in the real item workflow on the engine's test server; every owner but
# the merge adapter is scripted (its checks green, its review approving the pull request's
# head), and the merge adapter is the real one, through the real HTTP client, against the fake
# GitHub. The test is the observer the runtime runs: it looks at each open merging stay (the
# stay's saved counts read back, as the store's `open_stays` gives them) and sends the outcome
# a look found to the item, as the runtime's poller does.


def _queue_flow(
    play: Callable[[Any, FakeGitHub, FakePull, Callable[[], Any], Callable[[], Any]], Any],
    *,
    grant: bool = True,
    computing: int = 0,
    probe: Callable[[Callable[[Mapping[str, Any]], Any], Mapping[str, Any]], Any] | None = None,
    pinned: Callable[[Any], Any] | None = None,
    withheld: bool = False,
) -> Any:
    """Run `play(kernel, fake, pull, observe, settled)` with an item waiting in its first
    merging stay on an approved, green head of a pull request whose base requires a queue.

    Wired as the runtime wires it: the item's record is the kernel's Ledger on a real,
    migrated Postgres; the merge adapter counts in, and reads back, the open stay's saved
    detail through the store (`Items.count_in_stay`, `Items.stay_detail`); and `observe` is
    the production observer's look at the open stay `Items.open_stays` reads. `probe`, given,
    stands in for the merging limit's ask (its call, the adapter): a probe that fails, say.
    `pinned`, given, makes the table the item is started on (and carries) from the shipped
    one: a table pinned before a change, say. `withheld`: GitHub mints the merge step's token
    (the grant is there) but answers with fewer permissions than asked, none for the queue.
    Returns (play's result, the fakes, the item's runs as Postgres keeps them)."""
    import asyncio

    from sortyard.engine import Registry
    from sortyard.engine.testing import time_skipping_engine
    from sortyard.kernel.item import LIMIT_STATUS, register, start_item
    from sortyard.kernel.observer import Observer
    from sortyard.kernel.states import shipped
    from sortyard.kernel.store import Items
    from tests.test_item_workflow import Booked, Kernel, booked

    with github() as (fake, port):
        pull = _approved_green(fake, port, queue=True)
        # GitHub still calculating mergeability for this many reads of the pull request.
        pull.computing = computing
        if not grant:  # the App's installation lacks merge_queues: write
            fake.granted["walwarden"].pop("merge_queues", None)
        if withheld:
            fake.withheld.add("merge_queues")
        head = pull.head
        green = {"outcome": "green", "detail": {"head": head, "pull": pull.number}}
        approved = {"outcome": "approved", "detail": {"head": head}}
        fakes = Booked(
            script={
                "checking": [green],
                "checking-after-fix": [green, green, green],
                "reviewing": [approved, approved],
            }
        )
        with booked(fakes) as runs:
            items = Items(fakes.books._connect)
            adapter = MergeAdapter(
                port,
                _target,
                count=lambda stay, key, head, said: items.count_in_stay(stay, key, head, said),
                saved=lambda stay: items.stay_detail(stay),
                queue_of=items.queue_head,
                keep_queue=items.keep_queue,
            )
            replies: list[Any] = []

            def merge_owner(call: Mapping[str, Any]) -> Any:
                """The merge adapter as the item workflow's owner step runs it."""
                fakes.calls.append(call)
                if probe is not None and call.get("cause") == LIMIT_STATUS:
                    return probe(adapter, call)
                return adapter(call)

            def look(stay: Mapping[str, Any]) -> Any:
                reply = adapter(stay)
                replies.append(reply)
                return reply

            table = shipped() if pinned is None else pinned(shipped())
            owners = {s.owner: fakes.owner for s in table.states.values() if s.owner is not None}
            owners["merge-adapter"] = merge_owner
            registry = Registry()
            register(registry, owners=owners, decide=fakes.decide, record=fakes.record, table=table)

            async def scenario() -> Any:
                async with time_skipping_engine() as skipping:
                    worker = asyncio.create_task(skipping.engine.run_worker(registry))
                    try:
                        k = Kernel(skipping.engine, skipping.clock, fakes)
                        observer = Observer(k.engine, items.open_stays, {"merge-adapter": look})
                        identifier = await start_item(
                            k.engine, ITEM, tenant="acme", table=table, merge_gate=True
                        )
                        if grant and not withheld:  # without the grant it leaves at once
                            await k.idle_in(identifier, "merging")

                        async def observe() -> Any:
                            """The production observer's look at the open merging stay, read
                            from the store; the adapter's reply (its outcome sent on)."""
                            (stay,) = [s for s in items.open_stays() if s["item"] == ITEM]
                            assert stay["state"] == "merging", stay
                            replies.clear()
                            await observer.look(stay)
                            return replies[-1] if replies else None

                        async def settled() -> None:
                            """Until the item waits in a merging stay its owner has answered."""
                            await k.idle_in(identifier, "merging")

                        return await play(k, fake, pull, observe, settled), identifier
                    finally:
                        worker.cancel()
                        await asyncio.gather(worker, return_exceptions=True)

            result = asyncio.run(asyncio.wait_for(scenario(), 120))
            kept = runs()
    fake.verify()
    return result, fakes, kept


def _item_states(fakes: Any) -> list[str]:
    return [e["state"] for e in fakes.events if e["item"] == ITEM]


@requires_postgres
def test_an_approved_green_item_is_enqueued_stays_merging_and_is_merged_when_github_merges_it() -> (
    None
):
    """CASE 1, as the user sees it: the approved green item is enqueued (never merged
    directly), stays merging past its 30-minute limit while GitHub's queue holds it, and is
    merged when the queue merges it."""
    from datetime import timedelta

    async def play(k: Any, fake: FakeGitHub, pull: FakePull, observe: Any, settled: Any) -> Any:
        repo = fake.repos[REPO]
        assert pull.queued is not None and not pull.merged
        mutations = [c for c in fake.graphql if c[0] == "mutation"]
        assert len(mutations) == 1 and mutations[0][2] == 200 and "errors" not in mutations[0][3]
        # Three limits pass with the head in the queue: the item stays merging.
        for _ in range(3):
            await k.clock.advance(timedelta(minutes=31))
            await asyncio_sleep()
        assert await observe() is None
        assert _item_states(k.fakes)[-1] == "merging"
        assert "decision" not in _item_states(k.fakes)
        sha = fake.queue_merges(repo, pull)
        reply = await observe()
        assert reply["outcome"] == "merged" and reply["detail"]["sha"] == sha
        while _item_states(k.fakes)[-1:] != ["merged"]:
            await asyncio_sleep()
        return sha

    _, fakes, _ = _queue_flow(play)
    states = _item_states(fakes)
    assert states[-1] == "merged", states
    assert "decision" not in states
    # Asked at each limit, the merge adapter said the queue still held the head; one merging
    # stay throughout, never the REST merge.
    asked = [c for c in fakes.calls_for("merging") if c.get("cause") == "limit-status"]
    assert len(asked) >= 3
    assert len({c["dispatch"] for c in fakes.calls_for("merging")}) == 1


@requires_postgres
def test_an_ejected_item_returns_to_checks_naming_the_check_and_a_second_ejection_waits_for_a_person() -> (  # noqa: E501
    None
):
    """CASE 2, as the user sees it: the queue ejects the item for its merge group's failing
    check (GitHub's event naming the merge group's commit, not the head): the item goes back to
    its checks with that check named. Green again and enqueued again on the same head, a
    conflict ejects it a second time: no progress, a decision for a person, never a fix."""

    async def play(k: Any, fake: FakeGitHub, pull: FakePull, observe: Any, settled: Any) -> Any:
        repo = fake.repos[REPO]
        group = pull.queued
        assert group is not None
        fake.check(repo, group, "test", "failure", output={"title": "T", "summary": "S"})
        fake.eject(repo, pull, "FAILED_CHECKS")
        first = await observe()
        assert first["outcome"] == "moved"
        assert first["detail"]["failed"] == ["test"] and first["detail"]["group"] == group
        assert first["detail"]["finding"] == (
            f"ejected from the merge queue at head {pull.head}: checks failed: test"
        )
        # Back through its checks (green again), to merging, enqueued again.
        while len(k.fakes.calls_for("merging")) < 2:
            await asyncio_sleep()
        await settled()
        assert pull.queued is not None
        fake.eject(repo, pull, "MERGE_CONFLICT")
        second = await observe()
        assert second["outcome"] == NO_PROGRESS and second["detail"]["ejections"] == 2
        while _item_states(k.fakes)[-1:] != ["escalated"]:
            await asyncio_sleep()
        return first

    _, fakes, runs = _queue_flow(play)
    # The item's record, as Postgres keeps it: the check stay the ejection sent it back to names
    # the merge group's failed check, for a person (and the fix) to see.
    (back,) = [r for r in runs if r["from_state"] == "merging" and r["cause"] == "outcome"]
    assert back["state"] == "checking-after-fix", runs
    assert back["detail"]["failed"] == ["test"], back
    assert "checks failed: test" in back["detail"]["finding"], back
    states = _item_states(fakes)
    first_merging = states.index("merging")
    assert states[first_merging + 1] == "checking-after-fix", states
    assert states[first_merging + 1 :] == [
        "checking-after-fix",
        "merging",
        "decision",
        "escalated",  # the decision service never answers no-progress: a person does
    ], states
    assert fakes.questions and fakes.questions[-1].get("cause") == NO_PROGRESS


def test_a_head_removed_from_the_queue_by_hand_or_merged_is_not_sent_back_to_its_checks() -> None:
    """A removal that is no ejection (a person's dequeue) is a person's, never a red check;
    a pinned table's second ejection waits for its limit, whose default is a decision."""
    with github() as (fake, port):
        pull = _approved_green(fake, port, queue=True)
        repo, head = fake.repos[REPO], pull.head
        adapter = MergeAdapter(port, _target)
        takes = sorted(load(shipped_text()).state("merging").next)
        stay = _merging(head, outcomes=takes)
        assert _look(adapter, stay).outcome is None
        fake.eject(repo, pull, "MANUAL")
        by_hand = _look(adapter, stay)
        assert by_hand.outcome == NO_PROGRESS and "MANUAL" in by_hand.detail["finding"]
        # A pinned table (its merging takes no no-progress): never `conflict`, to a fix.
        pinned = _merging(head)
        assert _look(adapter, pinned).outcome is None
        fake.eject(repo, pull, "FAILED_CHECKS")
        assert _look(adapter, pinned).outcome == "moved"
        pinned = _merging(head)
        assert _look(adapter, pinned).outcome is None
        fake.eject(repo, pull, "MERGE_CONFLICT")
        again = _look(adapter, pinned)
        assert again.outcome is None and "a person decides" in again.detail["waiting"]
    fake.verify()


async def asyncio_sleep() -> None:
    import asyncio

    await asyncio.sleep(0.05)


def test_a_behind_head_on_the_queue_path_is_enqueued_never_brought_up_to_date() -> None:
    """The queue tests the head on the base itself: a head GitHub calls behind, or the
    limit's retry that asks for a branch update, is enqueued as approved, with no update-branch
    (which would change the approved head and ask for its checks and review again)."""
    with github() as (fake, port):
        pull = _approved_green(fake, port, queue=True)
        repo, head = fake.repos[REPO], pull.head
        repo.strict.add("main")
        fake.push(repo, "main")  # the base moves on: the head is behind it
        adapter = MergeAdapter(port, _target)
        stay = _merging(head, outcomes=sorted(load(shipped_text()).state("merging").next))
        stay["action"] = "update-branch"  # the limit's retry
        seen = _look(adapter, stay)
        assert seen.outcome is None and seen.detail["waiting"] == "enqueued in the merge queue"
        assert pull.head == head and pull.updates == 0 and pull.queued is not None
        assert fake.seen("pulls/update-branch") == []
    fake.verify()


def _mutations(fake: FakeGitHub) -> int:
    return sum(1 for kind, *_ in fake.graphql if kind == "mutation")


@requires_postgres
def test_an_operator_removes_a_queued_pull_and_the_limit_probe_reports_no_progress() -> None:
    """CASE 4: an operator removes the queued pull request from the queue. At the merging
    limit the probe (the workflow's own call) reads the queue state the observer saved on the
    stay: the head was enqueued and is out of the queue, unmerged. It does not enqueue it again,
    and answers no-progress, a decision for a person."""
    from datetime import timedelta

    async def play(k: Any, fake: FakeGitHub, pull: FakePull, observe: Any, settled: Any) -> Any:
        assert pull.queued is not None and _mutations(fake) == 1
        assert await observe() is None  # the observer's look saves the queue state
        pull.queued = None  # dequeued by an operator; GitHub has recorded no removal yet
        await k.clock.advance(timedelta(minutes=31))
        while _item_states(k.fakes)[-1:] != ["escalated"]:
            await asyncio_sleep()
        assert pull.queued is None and _mutations(fake) == 1  # never enqueued again
        return None

    _, fakes, _ = _queue_flow(play)
    states = _item_states(fakes)
    assert states[states.index("merging") :] == ["merging", "decision", "escalated"], states
    assert fakes.questions and fakes.questions[-1].get("cause") == NO_PROGRESS
    asked = [c for c in fakes.calls_for("merging") if c.get("cause") == "limit-status"]
    assert len(asked) == 1 and asked[0]["detail"].get(MERGE_QUEUE) is True


@requires_postgres
def test_an_operator_dequeue_github_recorded_is_no_progress_at_the_limit_too() -> None:
    """CASE 4, with GitHub's removal event recorded (a person's dequeue): no-progress, not
    enqueued again."""
    from datetime import timedelta

    async def play(k: Any, fake: FakeGitHub, pull: FakePull, observe: Any, settled: Any) -> Any:
        assert await observe() is None
        fake.eject(fake.repos[REPO], pull, "MANUAL")
        await k.clock.advance(timedelta(minutes=31))
        while _item_states(k.fakes)[-1:] != ["escalated"]:
            await asyncio_sleep()
        assert pull.queued is None and _mutations(fake) == 1
        return None

    _, fakes, _ = _queue_flow(play)
    assert fakes.questions and fakes.questions[-1].get("cause") == NO_PROGRESS


@requires_postgres
def test_without_the_merge_queues_grant_merging_stops_for_a_person_and_nothing_is_enqueued() -> (
    None
):
    """CASE 6: the App's installation lacks merge_queues: write on a repository whose base
    requires a queue. Merging stops for a person, naming the missing grant; nothing is
    enqueued, and nothing is merged directly."""

    async def play(k: Any, fake: FakeGitHub, pull: FakePull, observe: Any, settled: Any) -> Any:
        while _item_states(k.fakes)[-1:] != ["escalated"]:
            await asyncio_sleep()
        assert pull.queued is None and not pull.merged
        assert _mutations(fake) == 0 and fake.seen("pulls/merge") == []
        return None

    _, fakes, _ = _queue_flow(play, grant=False)
    states = _item_states(fakes)
    assert states[states.index("merging") :] == ["merging", "decision", "escalated"], states
    question = fakes.questions[-1]
    assert question.get("cause") == NO_PROGRESS
    assert "merge_queues: write" in json.dumps(question)


def _before_the_queue(table: Any) -> Any:
    """`table` as an item pinned before the merge queue carries it: its merging takes no
    `no-progress`."""
    from dataclasses import replace

    merging = table.states["merging"]
    taken = {k: v for k, v in merging.next.items() if k != NO_PROGRESS}
    return replace(table, states={**table.states, "merging": replace(merging, next=taken)})


@requires_postgres
@pytest.mark.parametrize("pin", ["shipped", "pinned-before-the-queue"])
@pytest.mark.parametrize("minted", [False, True], ids=["mint-refused", "mint-without-grant"])
def test_without_merge_queues_write_the_open_human_question_names_the_missing_grant(
    minted: bool, pin: str
) -> None:
    """sy-merge-queue-v3 review run 6, finding 5: an item whose App lacks merge_queues: write
    (GitHub refuses the mint that asks for it, or mints the token with fewer permissions than
    asked) is never enqueued, on the shipped table and on one pinned before the queue (its
    merging takes no no-progress). It waits for a person, and the question a person sees open
    names the missing grant, not a generic limit question."""

    async def play(k: Any, fake: FakeGitHub, pull: FakePull, observe: Any, settled: Any) -> Any:
        while _item_states(k.fakes)[-1:] != ["escalated"]:  # waits for a person
            await asyncio_sleep()
        assert pull.queued is None and not pull.merged
        assert _mutations(fake) == 0 and fake.seen("pulls/merge") == []
        return None

    pinned = _before_the_queue if pin == "pinned-before-the-queue" else None
    # Refused: the installation lacks the grant, and GitHub refuses the mint that asks for it.
    # Minted: GitHub mints the token (201) with fewer permissions than asked, none for the queue.
    _, fakes, runs = _queue_flow(play, grant=minted, withheld=minted, pinned=pinned)
    assert fakes.calls_for("merging"), "the merge step ran"
    # The question a person sees open: the escalated stay, as Postgres keeps it (the last).
    held = runs[-1]
    assert held["state"] == "escalated", runs
    question = held["detail"]["question"]
    assert question["state"] == "merging", question
    assert question.get("cause") != "limit", question
    assert "merge_queues: write" in json.dumps(question["detail"]), question
    states = _item_states(fakes)
    assert states[-1] == "escalated" and "merged" not in states, states


@pytest.mark.parametrize("minted", [False, True], ids=["mint-refused", "mint-without-grant"])
def test_without_merge_queues_write_nothing_is_enqueued_on_either_pin(minted: bool) -> None:
    """The merge step alone, through the real client against GitHub: with the mint refused, or
    a 201 whose token lacks merge_queues, no enqueue mutation and no REST merge is sent, on the
    shipped table (no-progress, naming the grant) and a pinned one (ended, naming it)."""
    with github() as (fake, port):
        pull = _approved_green(fake, port, queue=True)
        if minted:
            fake.withheld.add("merge_queues")
        else:
            fake.granted["walwarden"].pop("merge_queues", None)
        adapter = MergeAdapter(port, _target)
        takes = sorted(load(shipped_text()).state("merging").next)
        seen = _look(adapter, _merging(pull.head, outcomes=takes, **{MERGE_QUEUE: True}))
        assert seen.outcome == NO_PROGRESS and seen.detail["missing"] == "merge_queues: write"
        pinned = _look(adapter, _merging(pull.head))
        assert pinned.outcome == ENDED and "merge_queues: write" in pinned.detail["reason"]
        assert pull.queued is None and _mutations(fake) == 0 and fake.seen("pulls/merge") == []
        minted_tokens = [
            r
            for r in fake.replies
            if r[0] == "apps/create-installation-access-token" and r[1] == 201
        ]
        if minted:  # GitHub granted the token, without the queue: the client read that reply
            assert minted_tokens and all(
                "merge_queues" not in r[2].get("permissions", {}) for r in minted_tokens
            ), minted_tokens
    fake.verify()


def test_without_the_grant_the_merge_step_refuses_to_enqueue() -> None:
    """CASE 6, at the merge step itself: no token is minted for the queue, nothing enqueued."""
    with github() as (fake, port):
        pull = _approved_green(fake, port, queue=True)
        fake.granted["walwarden"].pop("merge_queues", None)
        adapter = MergeAdapter(port, _target)
        takes = sorted(load(shipped_text()).state("merging").next)
        seen = _look(adapter, _merging(pull.head, outcomes=takes))
        assert seen.outcome == NO_PROGRESS and "merge_queues: write" in seen.detail["finding"]
        # A table pinned before the queue (its merging takes no no-progress): the stay ends by
        # its failure route, the missing grant its reason, which the decision's question names.
        pinned = _look(adapter, _merging(pull.head))
        assert pinned.outcome == ENDED and pinned.detail["route"] == "failure"
        assert "merge_queues: write" in pinned.detail["reason"]
        assert pull.queued is None and _mutations(fake) == 0
        assert fake.seen("pulls/merge") == []


def _saving(port: Any) -> tuple[MergeAdapter, dict[str, Any]]:
    """A merge adapter whose stay detail is saved as the store saves it (`count`, `saved`)."""
    saved: dict[str, Any] = {}

    def count(stay: Any, key: str, sha: str, said: str | None) -> int:
        before = saved.get(key) or {}
        n = 0 if said is None else int(before.get("count") or 0) + 1
        saved[key] = {"head": sha, "count": n, "said": said}
        return n

    return MergeAdapter(port, _target, count=count, saved=lambda stay: dict(saved)), saved


def test_a_redelivered_owner_call_reads_the_saved_queue_state_and_never_enqueues_again() -> None:
    """The owner's call delivered again (its first reply lost): with the head in the queue it
    answers queued, so the workflow arms its limit's probe; after an operator removed it, it
    enqueues nothing, from the queue state the store saved, not the call's."""
    with github() as (fake, port):
        pull = _approved_green(fake, port, queue=True)
        adapter, _ = _saving(port)
        takes = sorted(load(shipped_text()).state("merging").next)

        def call() -> dict[str, Any]:  # the workflow's call, as dispatched: no saved state
            return _merging(pull.head, outcomes=takes, **{MERGE_QUEUE: True})

        assert adapter.observe(call()).outcome == QUEUED_OUTCOME and _mutations(fake) == 1
        again = adapter.observe(call())  # delivered again: GitHub already holds the head
        assert again.outcome == QUEUED_OUTCOME and _mutations(fake) == 1
        pull.queued = None  # an operator dequeues; GitHub has recorded no removal yet
        later = adapter.observe(call())
        assert later.outcome == QUEUED_OUTCOME and _mutations(fake) == 1
        assert pull.queued is None
    fake.verify()


def test_the_limit_probe_never_merges_or_updates_when_the_queue_is_no_longer_required() -> None:
    """The queue is turned off after the head was enqueued and removed: the merging limit's
    probe reads the saved queue state and merges nothing directly (no REST merge, no branch
    update), on a table that takes no-progress and on a pinned one."""
    with github() as (fake, port):
        pull = _approved_green(fake, port, queue=True)
        repo = fake.repos[REPO]
        adapter, _ = _saving(port)
        takes = sorted(load(shipped_text()).state("merging").next)
        enqueued = adapter.observe(_merging(pull.head, outcomes=takes, **{MERGE_QUEUE: True}))
        assert enqueued.outcome == QUEUED_OUTCOME
        pull.queued = None  # dequeued by an operator
        repo.queue.discard("main")  # and the queue turned off
        for outcomes in (takes, None):
            probe = _merging(pull.head, **{MERGE_QUEUE: True})
            if outcomes is not None:
                probe["detail"]["outcomes"] = outcomes
            probe["cause"] = LIMIT_STATUS
            seen = adapter.observe(probe)
            assert seen.outcome in (NO_PROGRESS, None) and seen.outcome != RUNNING
            assert (seen.outcome == NO_PROGRESS) == (outcomes is not None)
        assert not pull.merged and fake.seen("pulls/merge") == []
        assert fake.seen("pulls/update-branch") == [] and _mutations(fake) == 1
    fake.verify()


def test_an_ejection_reads_the_group_the_removal_names_not_a_stale_saved_one() -> None:
    """GitHub rebuilt the merge group after one ahead of it left the queue; the rebuilt group
    failed before the stay looked again. The ejection names the check that failed on the group
    GitHub's removal names, not on the group the stay saved."""
    with github() as (fake, port):
        pull = _approved_green(fake, port, queue=True)
        repo = fake.repos[REPO]
        adapter, saved = _saving(port)
        takes = sorted(load(shipped_text()).state("merging").next)
        stay = _merging(pull.head, outcomes=takes, **{MERGE_QUEUE: True})
        assert adapter.observe(stay).outcome == QUEUED_OUTCOME
        old = pull.queued
        assert old is not None and saved[QUEUED]["said"] == old
        fake.check(repo, old, "test", "success")
        rebuilt = fake.commit(repo, [repo.refs["refs/heads/main"], pull.head], by_github=True)
        pull.queued = rebuilt
        fake.check(repo, rebuilt, "test", "failure", output={"title": "T", "summary": "S"})
        fake.eject(repo, pull, "FAILED_CHECKS")
        seen = adapter.observe(stay)
        assert seen.outcome == "moved", seen
        assert seen.detail["group"] == rebuilt and seen.detail["failed"] == ["test"]
    fake.verify()


def test_a_graphql_error_shows_no_credential_and_enterprise_graphql_is_at_api_graphql() -> None:
    """A GraphQL error (answered 200) echoing a credential no pattern knows is shown with it
    taken out, as a REST error's is; and a GitHub Enterprise Server's REST root /api/v3 asks
    GraphQL at /api/graphql."""
    secret = "Zq8vN2pLx7Rk4Tw9Ym3Hs6Jd1Fc5Gb0Ae_Ux"
    paths: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            paths.append(self.path)
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            found = self.path == "/api/graphql"
            body = json.dumps(
                {"errors": [{"message": f"Bad credentials for token {secret} here"}]}
                if found
                else {"message": "Not Found"}
            ).encode()
            self.send_response(200 if found else 404)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}/api/v3"
        client = HttpGitHub(APP_ID, PEM, base_url=base)
        with pytest.raises(GitHubError) as caught:
            client.merge_queue(Token("ghs_" + "a" * 36, "", {}), REPO, 1)
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
    assert paths == ["/api/graphql"]
    assert caught.value.status == 422
    assert secret not in str(caught.value) and secret not in caught.value.said
    assert "[credential]" in caught.value.said


@requires_postgres
def test_a_queue_probe_that_fails_never_falls_back_to_the_merge_retry() -> None:
    """The merging limit's probe of a queued stay fails (GitHub, or the store, unreadable):
    the stay stays on its read-only path, a limit at a time, never the limit's merge retry
    (a new dispatch that would enqueue the head again); unread three limits in a row, it is
    no-progress, a person's."""
    from datetime import timedelta

    def failing(adapter: Any, call: Mapping[str, Any]) -> Any:
        raise RuntimeError("the queue's state could not be read")

    async def play(k: Any, fake: FakeGitHub, pull: FakePull, observe: Any, settled: Any) -> Any:
        assert pull.queued is not None and _mutations(fake) == 1
        pull.queued = None  # an operator dequeues it
        for _ in range(4):
            await k.clock.advance(timedelta(minutes=31))
            await asyncio_sleep()
        while _item_states(k.fakes)[-1:] != ["escalated"]:
            await k.clock.advance(timedelta(minutes=31))
            await asyncio_sleep()
        assert pull.queued is None and _mutations(fake) == 1  # never enqueued again
        assert fake.seen("pulls/merge") == []
        return None

    _, fakes, _ = _queue_flow(play, probe=failing)
    states = _item_states(fakes)
    assert states[states.index("merging") :] == ["merging", "decision", "escalated"], states
    assert len({c["dispatch"] for c in fakes.calls_for("merging")}) == 1
    assert fakes.questions and fakes.questions[-1].get("cause") == NO_PROGRESS
