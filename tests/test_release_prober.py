"""Acceptance (SY-V3-RELEASE-PROBER, SORTYARD-247): zero assertions is a failure; wrong marker is
a failure; healthy passes.

The prober, its contract loader and its HTTP client are the real ones, run in-process; the
sites are `tests/fake_site.py`, served over real HTTP, loaded with what walwarden's sites
served on 2026-11-28 (`tests/contracts/walwarden/`). Every fake is verified after use: the probe
sent only what a read-only probe may send.

must_catch: a run with zero evaluated assertions reported as pass; a 200 with the wrong content
reported as pass; a pass obtained from a revision other than the candidate (ticket comment of
2026-11-28, SY-DEC-018). must_allow: a healthy site passing. And from the brief: a target that
did not answer is a failure.
"""

from __future__ import annotations

import json
import pathlib
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest

from sortyard.release import cli
from sortyard.release.contract import Contract, load, parse
from sortyard.release.prober import FAIL, FAIL_EMPTY, PASS, Result, Target, probe, targets
from sortyard.release.web import HttpSite
from tests.fake_site import FakeSite, Page, closed_port, serving, sites, snapshot

CANDIDATE = "a12e0dd6cabb923c70bcf89b39a12736d68c5f98"  # walwarden main when the snapshot was taken
OTHER = "b34f1aa0000000000000000000000000000000aa"
# Another commit with the candidate's 7-character prefix: only the full sha tells them apart.
SAME_PREFIX = CANDIDATE[:7] + "f" * 33
WALWARDEN = load("walwarden")
SHIPPED = pathlib.Path(__file__).parent.parent / "src/sortyard/release/contracts/walwarden.toml"


def run(contract: Contract, chosen: list[Target], commit: str = CANDIDATE) -> Result:
    return probe(contract, HttpSite(timeout=2.0), chosen, commit=commit)


@contextmanager
def origin(site: str, fake: FakeSite | None = None) -> Iterator[tuple[FakeSite, list[Target]]]:
    """A walwarden site served as a Container Apps origin, and the override target at it."""
    fake = fake or snapshot(site, edge=False, commit=CANDIDATE)
    with serving(fake) as url:
        yield fake, [Target(site, url, "override")]
    fake.verify()


@contextmanager
def live(commit: str | None = CANDIDATE) -> Iterator[list[Target]]:
    """Both walwarden sites served as their public hosts (through the edge), as live targets,
    serving `commit` at /commit.txt (None: as walwarden serves them today, without it)."""
    fakes = {name: snapshot(name, edge=True, commit=commit) for name in ("web", "docs")}
    with sites(fakes) as urls:
        yield [Target(name, url, "live") for name, url in urls.items()]
    for fake in fakes.values():
        fake.verify()


def cli_run(argv: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, dict[str, Any]]:
    code = cli.main(argv)
    printed = capsys.readouterr().out.strip().splitlines()
    assert len(printed) == 1, "one JSON result, one line"
    return code, json.loads(printed[0])


# --- must_allow: a healthy site passing ---------------------------------------------------


def test_a_healthy_site_passes_live() -> None:
    with live() as chosen:
        result = run(WALWARDEN, chosen)
    assert result.verdict == PASS, result.reason
    # Not vacuous: both sites, every kind of assertion the live proof makes, and the commit.
    for site in ("web", "docs"):
        checked = {a.check for a in result.assertions if a.site == site}
        assert checked == {"answer", "status", "contains", "line", "header", "commit"}, site
    # The live checks do not include the origin-only health route.
    assert not any(a.url.endswith("/api/health") for a in result.assertions)


def test_walwarden_as_it_serves_today_fails_only_on_its_commit() -> None:
    """walwarden serves no /commit.txt yet (WALWARDEN-248): every other assertion holds, and
    each site fails its commit assertion, so no walwarden probe passes until it does."""
    with live(commit=None) as chosen:
        result = run(WALWARDEN, chosen)
    assert result.verdict == FAIL
    assert [(a.site, a.check, a.actual) for a in result.failed] == [
        ("web", "commit", "HTTP 404"),
        ("docs", "commit", "HTTP 404"),
    ]


def test_a_healthy_canary_serving_the_candidate_passes(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with origin("web") as (fake, chosen):
        result = run(WALWARDEN, chosen, commit=CANDIDATE)
        assert result.verdict == PASS, result.reason
        assert [a.actual for a in result.assertions if a.check == "commit"] == [CANDIDATE]
        assert any(a.url.endswith("/api/health") for a in result.assertions)
        # The entry point, against the same origin.
        argv = ["probe", "--product", "walwarden", "--site", "web", "--base-url", chosen[0].base]
        code, printed = cli_run([*argv, "--commit", CANDIDATE], capsys)
    assert (code, printed["verdict"], printed["failed"]) == (0, PASS, 0)
    assert printed["evaluated"] == len(result.assertions) > 100
    assert printed["commit"] == CANDIDATE
    # Every request was asked once per run, however many checks read it.
    assert len(fake.requests) == 2 * len(set(fake.requests))


# --- must_catch: zero evaluated assertions reported as pass ---------------------------------


ORIGIN_ONLY = """
product = "probe-test"
source = "a test"
[[site]]
name = "web"
live = "{live}"
[site.commit]
path = "/commit.txt"
[[site.check]]
path = "/api/health"
when = "override"
status = 200
"""


def test_zero_evaluated_assertions_is_a_failure(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = FakeSite({"/api/health": Page("ok"), "/commit.txt": Page(CANDIDATE)})
    with serving(fake) as url:
        contract = parse(ORIGIN_ONLY.format(live=url))
        # Probed live, the one check (origin only) does not apply. The revision answers and
        # serves the candidate, and every assertion made holds, but no check of the contract
        # was evaluated: that is not a pass.
        result = run(contract, [Target("web", url, "live")])
        assert [(a.check, a.ok) for a in result.assertions] == [("answer", True), ("commit", True)]
        assert (result.verdict, result.empty) == (FAIL_EMPTY, ("web",))
        assert "no check of the contract applies to web" in result.reason
        # Through the entry point, with the contract as a file: exit 1, never 0.
        path = tmp_path / "contract.toml"
        path.write_text(ORIGIN_ONLY.format(live=url))
        argv = ["probe", "--contract", str(path), "--commit", CANDIDATE]
        code, printed = cli_run(argv, capsys)
        assert (code, printed["verdict"], printed["empty"]) == (1, FAIL_EMPTY, ["web"])
        # The same contract at an override evaluates its check, and passes.
        assert run(contract, [Target("web", url, "override")]).verdict == PASS
    fake.verify()


def test_no_targets_and_no_assertions_are_never_a_pass() -> None:
    assert run(WALWARDEN, []).verdict == FAIL_EMPTY
    assert Result("walwarden", CANDIDATE, ()).verdict == FAIL_EMPTY


def test_a_contract_or_target_that_cannot_be_used_is_a_failure_not_a_pass(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    broken = tmp_path / "broken.toml"
    broken.write_text('product = "x"\nsource = "y"\n[[site]]\nname = "web"\nlive = "https://x"\n')
    for argv in (
        ["probe", "--contract", str(broken)],  # a site with no checks
        ["probe", "--contract", str(tmp_path / "missing.toml")],
        ["probe", "--product", "no-such-product"],
        ["probe", "--product", "walwarden", "--site", "nope"],
        # walwarden has two sites: a base URL must say whose it is.
        ["probe", "--product", "walwarden", "--base-url", "https://canary.example"],
        ["probe", "--product", "walwarden", "--site", "web", "--base-url", "ftp://x"],
    ):
        code, printed = cli_run([*argv, "--commit", CANDIDATE], capsys)
        assert (code, printed["verdict"], printed["evaluated"]) == (1, FAIL_EMPTY, 0), argv
        assert printed["reason"], argv
    # A probe without a candidate does not run at all.
    with pytest.raises(SystemExit) as caught:
        cli.main(["probe", "--product", "walwarden"])
    assert caught.value.code == 2


# --- a target that did not answer -----------------------------------------------------------


def test_a_target_that_does_not_answer_is_a_failure() -> None:
    nobody = closed_port()
    result = run(WALWARDEN, [Target("web", nobody, "override")])
    assert result.verdict == FAIL
    # One failed `answer` per URL asked, and nothing asserted on what never came.
    assert {a.check for a in result.assertions} == {"answer"}
    assert all(not a.ok and "no answer" in a.actual for a in result.assertions)

    slow = snapshot("web", edge=False, commit=CANDIDATE)
    slow.delay = 3.0  # the client waits 2
    with origin("web", slow) as (_, chosen):
        assert run(WALWARDEN, chosen).verdict == FAIL

    broken = snapshot("web", edge=False, commit=CANDIDATE)
    broken.garbage = True
    with origin("web", broken) as (_, chosen):
        assert run(WALWARDEN, chosen).verdict == FAIL


def test_an_answer_cut_short_of_its_length_is_a_failure() -> None:
    """Every page arrives 100 bytes short of its Content-Length (the connection then closes):
    a part of a page is no answer, even where the part holds every marker."""
    cut = snapshot("web", edge=False, commit=CANDIDATE)
    cut.short_by = 100
    with origin("web", cut) as (_, chosen):
        result = run(WALWARDEN, chosen)
    assert result.verdict == FAIL
    assert {a.check for a in result.assertions} == {"answer"}
    assert all("ended at" in a.actual for a in result.failed)


def test_one_site_down_fails_the_whole_live_probe() -> None:
    with live() as chosen:
        # Both sites healthy first: nothing fails before the outage.
        healthy = run(WALWARDEN, chosen)
        assert (healthy.verdict, healthy.failed) == (PASS, [])
        docs_down = [
            t if t.site == "web" else Target("docs", closed_port(), "live") for t in chosen
        ]
        result = run(WALWARDEN, docs_down)
    assert result.verdict == FAIL
    # The outage is what failed: docs' requests went unanswered, web held every assertion.
    assert result.failed and all(
        (a.site, a.check) == ("docs", "answer") and "no answer" in a.actual for a in result.failed
    )
    assert [a for a in result.assertions if a.site == "web"] == [
        a for a in healthy.assertions if a.site == "web"
    ]


# --- must_catch: a 200 with the wrong content reported as pass ------------------------------


def _changed(site: str, path: str, body: str, *, edge: bool = False) -> FakeSite:
    fake = snapshot(site, edge=edge, commit=CANDIDATE)
    page = fake.pages[path]
    fake.pages[path] = Page(body, page.status, page.headers)
    return fake


WEB_ROBOTS = snapshot("web", edge=False).pages["/robots.txt"].body
SITEMAP_FIRST = "Sitemap: https://walwarden.com/sitemap.xml\n" + WEB_ROBOTS.rsplit("\n\n", 1)[0]
DOCS_SITEMAP = snapshot("docs", edge=False).pages["/sitemap.xml"].body


@pytest.mark.parametrize(
    ("site", "path", "body", "missing"),
    [
        # Cloudflare's managed robots.txt, or an origin that lost its Content-Signal line.
        ("web", "/robots.txt", WEB_ROBOTS.replace("Content-Signal:", "X-Signal:"), "Content-"),
        # A generated rule gone.
        ("web", "/robots.txt", WEB_ROBOTS.replace("Disallow: /e2e\n", ""), "Disallow: /e2e"),
        # Every line present, but out of order: the sitemap line first.
        ("web", "/robots.txt", SITEMAP_FIRST, "Sitemap:"),
        # A 200 page that is not the site at all.
        ("web", "/robots.txt", "<html>Welcome to nginx!</html>", "User-Agent: *"),
        ("docs", "/sitemap.xml", DOCS_SITEMAP.replace("<urlset", "<sitemapindex"), "<urlset"),
        ("web", "/api/health", '{"ok":true,"service":"walwarden-worker"}', "walwarden-web"),
        ("web", "/api/health", "", '"ok":true'),
    ],
)  # fmt: skip
def test_a_200_with_the_wrong_content_is_a_failure(
    site: str, path: str, body: str, missing: str
) -> None:
    with origin(site, _changed(site, path, body)) as (fake, chosen):
        result = run(WALWARDEN, chosen)
        assert fake.pages[path].status == 200
    assert result.verdict == FAIL
    assert all(a.ok for a in result.assertions if a.check == "status"), "every status was 200"
    assert any(missing in a.expected for a in result.failed), result.failed


def test_live_content_without_the_edge_is_a_failure() -> None:
    """At the public host the answer must come through Cloudflare, as verifyLiveSites asks."""
    bare = snapshot("web", edge=False, commit=CANDIDATE)
    with serving(bare) as url:
        result = run(WALWARDEN, [Target("web", url, "live")])
    assert result.verdict == FAIL
    assert {a.check for a in result.failed} == {"header"}
    bare.verify()


def test_a_wrong_status_is_a_failure_even_with_the_right_content() -> None:
    fake = snapshot("web", edge=False, commit=CANDIDATE)
    fake.pages["/robots.txt"].status = 500
    fake.pages["/sitemap.xml"] = Page("", 301, {"Location": "/elsewhere"})
    with origin("web", fake) as (_, chosen):
        result = run(WALWARDEN, chosen)
    assert result.verdict == FAIL
    assert sorted(a.actual for a in result.failed if a.check == "status") == ["301", "500"]
    # The redirect was not followed: the redirect target was never asked.
    assert ("GET", "/elsewhere") not in fake.requests


# --- must_catch: a pass obtained from a revision other than the candidate -------------------


def test_a_revision_serving_another_commit_is_a_failure(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with origin("web") as (_, chosen):
        # Everything else about this revision is healthy.
        assert run(WALWARDEN, chosen).verdict == PASS
        result = run(WALWARDEN, chosen, commit=OTHER)
        argv = ["probe", "--product", "walwarden", "--site", "web", "--base-url", chosen[0].base]
        code, printed = cli_run([*argv, "--commit", OTHER], capsys)
    assert result.verdict == FAIL
    assert [(a.check, a.expected, a.actual) for a in result.failed] == [
        ("commit", OTHER, CANDIDATE)
    ]
    assert (code, printed["verdict"]) == (1, FAIL)


def test_two_commits_sharing_a_prefix_are_told_apart(capsys: pytest.CaptureFixture[str]) -> None:
    """The commit is compared whole: a revision of one commit never passes for another that
    shares its first 7 (or 39) characters, either way round."""
    near = CANDIDATE[:39] + ("0" if CANDIDATE[39] != "0" else "1")
    for served, candidate in (
        (CANDIDATE, SAME_PREFIX),
        (SAME_PREFIX, CANDIDATE),
        (CANDIDATE, near),
    ):
        assert served[:7] == candidate[:7] and served != candidate
        with origin("web", snapshot("web", edge=False, commit=served)) as (_, chosen):
            result = run(WALWARDEN, chosen, commit=candidate)
            base = chosen[0].base
            argv = ["probe", "--product", "walwarden", "--site", "web", "--base-url", base]
            code, printed = cli_run([*argv, "--commit", candidate], capsys)
        assert [(a.check, a.actual) for a in result.failed] == [("commit", served)]
        assert (code, printed["verdict"]) == (1, FAIL)


@pytest.mark.parametrize(
    ("body", "status", "actual"),
    [
        ("", 200, "not a full sha: ''"),  # built without the sha
        (CANDIDATE[:7], 200, f"not a full sha: {CANDIDATE[:7]!r}"),  # a prefix only
        (f"sha={CANDIDATE}", 200, "not a full sha"),  # more than the sha
        (f"{CANDIDATE}\n{OTHER}", 200, "not a full sha"),
        ("<html>not found</html>", 200, "not a full sha"),  # a catch-all page
        (CANDIDATE.upper(), 200, "not a full sha"),
        (CANDIDATE, 503, "HTTP 503"),
    ],
)
def test_a_revision_that_does_not_show_the_candidate_is_a_failure(
    body: str, status: int, actual: str
) -> None:
    fake = snapshot("web", edge=False)
    fake.pages["/commit.txt"] = Page(body, status, {"Content-Type": "text/plain"})
    with origin("web", fake) as (_, chosen):
        result = run(WALWARDEN, chosen, commit=CANDIDATE)
    assert result.verdict == FAIL
    assert [a.check for a in result.failed] == ["commit"]
    assert result.failed[0].actual.startswith(actual), result.failed[0].actual


def test_a_commit_source_that_finds_nothing_is_a_failed_assertion_never_a_crash(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Through the entry point: a commit body with no sha in it is a failed commit assertion in
    the JSON result, and a contract still naming a pattern (which could capture nothing) is
    refused at load. Either way one JSON result, exit 1."""
    fake = FakeSite({"/api/health": Page("ok"), "/commit.txt": Page("sha=")})
    with serving(fake) as url:
        path = tmp_path / "contract.toml"
        path.write_text(ORIGIN_ONLY.format(live=url))
        argv = ["probe", "--contract", str(path), "--base-url", url, "--commit", CANDIDATE]
        code, printed = cli_run(argv, capsys)
        assert (code, printed["verdict"]) == (1, FAIL)
        failed = [a for a in printed["assertions"] if not a["ok"]]
        assert [(a["check"], a["actual"]) for a in failed] == [("commit", "not a full sha: 'sha='")]

        patterned = ORIGIN_ONLY.format(live=url).replace(
            'path = "/commit.txt"', "path = \"/\"\npattern = 'sha=([0-9a-f]+)?'"
        )
        path.write_text(patterned)
        code, printed = cli_run(argv, capsys)
        assert (code, printed["verdict"], printed["evaluated"]) == (1, FAIL_EMPTY, 0)
        assert "unknown keys ['pattern']" in str(printed["reason"])
    fake.verify()


def test_a_site_that_serves_no_commit_cannot_pass_a_probe_for_a_candidate() -> None:
    """A contract site that names no commit source fails its commit assertion, though every
    other assertion holds."""
    no_source = parse(SHIPPED.read_text().replace('[site.commit]\npath = "/commit.txt"\n', ""))
    assert all(site.commit is None for site in no_source.sites)
    with origin("docs") as (_, chosen):
        result = run(no_source, chosen, commit=CANDIDATE)
    assert result.verdict == FAIL
    assert [(a.check, a.ok) for a in result.failed] == [("commit", False)]
    assert "names no place" in result.failed[0].actual


def test_a_candidate_that_is_not_a_full_sha_is_refused() -> None:
    with origin("web") as (_, chosen):
        for commit in ("a12e0dd", CANDIDATE.upper(), CANDIDATE + "0", ""):
            result = run(WALWARDEN, chosen, commit=commit)
            assert (result.verdict, result.assertions) == (FAIL_EMPTY, ()), commit


# --- targets ---------------------------------------------------------------------------------


def test_targets_are_the_live_sites_or_one_site_at_an_override() -> None:
    assert targets(WALWARDEN, None, None) == (
        Target("web", "https://walwarden.com", "live"),
        Target("docs", "https://docs.walwarden.com", "live"),
    )
    assert targets(WALWARDEN, "docs", None) == (
        Target("docs", "https://docs.walwarden.com", "live"),
    )
    label = "https://walwarden-web---canary.example.azurecontainerapps.io/"
    assert targets(WALWARDEN, "web", label) == (Target("web", label.rstrip("/"), "override"),)
    with pytest.raises(ValueError, match="--site"):
        targets(WALWARDEN, None, label)
