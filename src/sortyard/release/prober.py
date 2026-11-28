"""The independent prober (SORTYARD-247; HARNESS-V3 section 3.4, step 4; SY-DEC-018).

`probe` checks targets against a product's contract and answers one `Result`:

- `pass`: every target evaluated at least one of its contract's checks, and every assertion
  held;
- `fail`: an assertion failed: the target did not answer, it answered with the wrong status,
  content or headers, or it serves another commit than the candidate or does not say which one
  it serves;
- `fail-empty`: no assertion was evaluated, or a target had no check of its contract to apply.
  That is a failure: a proof that checked nothing proves nothing, and an answering revision
  that serves the candidate is not by that alone a healthy one.

Every probe names its candidate, the full sha the release is of, and every target asserts that
it serves it (SY-DEC-018: a pass from a revision other than the candidate is a failure). A site
whose contract names no place where it serves its commit (`[site.commit]`) cannot pass.

A target is one site at a base URL, in one of two modes. `live` is the site's public URL and
applies the checks marked `always` and `live`; `override` is any other base URL (a Container
Apps revision label URL, say) and applies `always` and `override`. Every answer is fetched once
per run and reused by every check on that URL.

Each request is itself an assertion (`answer`): no answer fails it, and nothing else is
asserted on that URL. A check asserts its status, then each `contains` substring, each line of
`lines_in_order` (an ordered subsequence of the body's trimmed, non-blank lines, compared
without case, as walwarden's verifyLiveSites does), each `headers_present` and each
`headers_equal`. Content is asserted whatever the status, so a 500 page is not excused from its
markers and a 200 is not trusted for its status alone.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from typing import Any

from sortyard.release.contract import Check, Contract, Site
from sortyard.release.web import Answer, NoAnswer
from sortyard.release.web import Site as Port

PASS, FAIL, FAIL_EMPTY = "pass", "fail", "fail-empty"
MODES = ("live", "override")
SHA = re.compile(r"[0-9a-f]{40}")


@dataclass(frozen=True)
class Target:
    site: str
    base: str
    mode: str  # one of MODES


@dataclass(frozen=True)
class Assertion:
    site: str
    url: str
    check: str  # answer, status, contains, line, header, commit
    expected: str
    actual: str
    ok: bool


@dataclass(frozen=True)
class Result:
    product: str
    commit: str
    targets: tuple[Target, ...]
    assertions: tuple[Assertion, ...] = ()
    # Why nothing could be evaluated, when that is so (a contract that cannot be used).
    error: str = ""
    # The sites of targets that had no check of the contract to apply.
    empty: tuple[str, ...] = ()
    verdict: str = field(init=False)

    def __post_init__(self) -> None:
        if not self.assertions or self.empty:
            verdict = FAIL_EMPTY
        elif all(a.ok for a in self.assertions):
            verdict = PASS
        else:
            verdict = FAIL
        object.__setattr__(self, "verdict", verdict)

    @property
    def failed(self) -> list[Assertion]:
        return [a for a in self.assertions if not a.ok]

    @property
    def reason(self) -> str:
        if self.error:
            return self.error
        if self.empty:
            return f"no check of the contract applies to {', '.join(self.empty)}: not proven"
        if self.verdict == FAIL_EMPTY:
            return "no assertion was evaluated: a probe that checked nothing is a failure"
        if self.verdict == PASS:
            return f"all {len(self.assertions)} assertions held"
        first = self.failed[0]
        return (
            f"{len(self.failed)} of {len(self.assertions)} assertions failed; first: "
            f"{first.site} {first.check} at {first.url}: expected {first.expected}, "
            f"got {first.actual}"
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "product": self.product,
            "verdict": self.verdict,
            "reason": self.reason,
            "commit": self.commit,
            "empty": list(self.empty),
            "targets": [asdict(t) for t in self.targets],
            "evaluated": len(self.assertions),
            "failed": len(self.failed),
            "assertions": [asdict(a) for a in self.assertions],
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), sort_keys=False)


def _lines(body: str) -> list[str]:
    return [line.strip().lower() for line in body.splitlines() if line.strip()]


class _Run:
    """One probe: the answers fetched so far and the assertions made."""

    def __init__(self, port: Port) -> None:
        self._port = port
        self._answers: dict[str, Answer | NoAnswer] = {}
        self.assertions: list[Assertion] = []

    def _add(self, site: str, url: str, check: str, expected: str, actual: str, ok: bool) -> None:
        self.assertions.append(Assertion(site, url, check, expected, actual, ok))

    def fetch(self, site: str, url: str) -> Answer | None:
        """The answer at `url`, fetched once per run; the first fetch asserts that it came."""
        if url not in self._answers:
            got = self._port.get(url)
            self._answers[url] = got
            reason = got.reason if isinstance(got, NoAnswer) else f"HTTP {got.status}"
            self._add(site, url, "answer", "an HTTP answer", reason, isinstance(got, Answer))
        got = self._answers[url]
        return got if isinstance(got, Answer) else None

    def check(self, site: str, base: str, check: Check) -> None:
        url = base + check.path
        answer = self.fetch(site, url)
        if answer is None:
            return
        add = self._add
        add(
            site,
            url,
            "status",
            str(check.status),
            str(answer.status),
            answer.status == check.status,
        )
        for marker in check.contains:
            found = marker in answer.body
            add(site, url, "contains", marker, "present" if found else "absent", found)
        lines, cursor = _lines(answer.body), 0
        for expected in check.lines_in_order:
            try:
                cursor = lines.index(expected.lower(), cursor) + 1
                add(site, url, "line", expected, "present in order", True)
            except ValueError:
                add(site, url, "line", expected, "absent, or out of order", False)
        for name in check.headers_present:
            value = answer.headers.get(name, "").strip()
            add(
                site,
                url,
                "header",
                f"{name} present",
                f"{name}: {value or '(absent)'}",
                bool(value),
            )
        for name, wanted in check.headers_equal:
            value = answer.headers.get(name, "").strip()
            add(
                site,
                url,
                "header",
                f"{name}: {wanted}",
                f"{name}: {value or '(absent)'}",
                value.lower() == wanted.lower(),
            )

    def commit(self, site: Site, base: str, candidate: str) -> None:
        """One assertion: the site serves `candidate`, the commit the release is of."""
        source = site.commit
        if source is None:
            self._add(
                site.name,
                base,
                "commit",
                candidate,
                "the contract names no place where this site serves its commit",
                False,
            )
            return
        url = base + source.path
        answer = self.fetch(site.name, url)
        if answer is None:
            return
        found = source.pattern.search(answer.body) if answer.status == 200 else None
        served = found.group(1).lower() if found else ""
        if answer.status != 200:
            actual = f"HTTP {answer.status}"
        elif not served:
            actual = "no commit found"
        else:
            actual = served
        ok = len(served) >= source.length and candidate.startswith(served)
        self._add(
            site.name, url, "commit", candidate[: max(source.length, len(served))], actual, ok
        )


def targets(contract: Contract, site: str | None, base_url: str | None) -> tuple[Target, ...]:
    """What a probe checks: with `base_url`, one site there (`site`, or the contract's only
    one) as an override; without, the named site or every site at its live URL."""
    if base_url is not None:
        if site is None:
            if len(contract.sites) != 1:
                names = ", ".join(s.name for s in contract.sites)
                raise ValueError(f"a base URL is one site's: name it with --site ({names})")
            site = contract.sites[0].name
        contract.site(site)
        if not re.fullmatch(r"https?://[^/\s?#]+", base_url.rstrip("/")):
            raise ValueError(f"--base-url {base_url!r} is not an http(s) origin")
        return (Target(site, base_url.rstrip("/"), "override"),)
    chosen = [contract.site(site)] if site is not None else list(contract.sites)
    return tuple(Target(s.name, s.live, "live") for s in chosen)


def probe(contract: Contract, port: Port, chosen: Iterable[Target], *, commit: str) -> Result:
    """Check every target against the contract, and that it serves `commit`, the candidate's
    full 40-character sha."""
    chosen = tuple(chosen)
    if not SHA.fullmatch(commit):
        return Result(
            contract.product,
            commit,
            chosen,
            error=f"the candidate commit {commit!r} is not a full lowercase sha",
        )
    run = _Run(port)
    empty: list[str] = []
    for target in chosen:
        if target.mode not in MODES:
            return Result(contract.product, commit, chosen, error=f"no mode {target.mode!r}")
        site = contract.site(target.site)
        applied = [c for c in site.checks if c.when in ("always", target.mode)]
        if not applied:
            empty.append(site.name)
        for check in applied:
            run.check(site.name, target.base, check)
        run.commit(site, target.base, commit)
    return Result(contract.product, commit, chosen, tuple(run.assertions), empty=tuple(empty))
