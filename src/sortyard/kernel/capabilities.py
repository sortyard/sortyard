"""The lane capability file: what a lane's work needs to run (HARNESS-V3 section 3.3).

A lane declares, as data, the worker image by digest, its CI (an image by digest, or
`ci = "checks"`: the checks its repositories name, run on its runner pool), the repositories
it pushes to (and the checks a pull request there must pass), the secrets it reads by name, the
services it calls, its runner pool, how many of its items may be in work at once (`slots`), who
resolves a need that fails, and, if it names any, the only projects whose items it takes. It is
turned into typed values here, and refused when it breaks one of the section's two rules:

- **The worker image is the CI image.** Both are pinned by digest and the digests are equal.
  A lane whose CI is checks (`ci = "checks"`) names no CI image (SY-V3-LANE-CI-NOT-AN-IMAGE).
- **No optional credentials.** A secret marked optional cannot be declared.

A task lists its needs against the file as references (`secret:NAME`, `repository:owner/name`,
`service:NAME`, `runner-pool`, `worker-image`), and the needs found inside a worker
(`tool:PROGRAM`, `credential:VARIABLE`, `data:PATH`), which naming declares. A need the lane
does not declare is refused: `Lane.check` refuses one need, and `Lane.needs_for` turns a
task's whole list into the needs to exercise, lane defaults first. `sortyard.kernel.preflight`
exercises them; it checks a task's needs one at a time with `Lane.check`, so that a refused
need is named in a gap item.

Loading is a pure function of the text, as the state table's is. `lane_example.toml`, shipped
next to this module, shows the format.
"""

from __future__ import annotations

import re
import tomllib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import timedelta
from importlib import resources
from typing import Any

from sortyard import providers
from sortyard.kernel.states import parse_duration

WORKER_IMAGE = "worker-image"
RUNNER_POOL = "runner-pool"
REPOSITORY = "repository"
SECRET = "secret"
SERVICE = "service"
# Needs found inside a worker (plan item G2, I116): a program on the image's PATH, a credential
# variable the worker can read, a path it can read. Naming one declares it: whether the lane
# has it is what the probe, run in a pod of the lane's worker image with the lane's secrets,
# finds out (`sortyard.lane.worker.WorkerProbe`).
TOOL = "tool"
CREDENTIAL = "credential"
DATA = "data"
IN_WORKER = (TOOL, CREDENTIAL, DATA)
# Every kind of need. The first two have one instance per lane and take no name.
KINDS = (WORKER_IMAGE, RUNNER_POOL, REPOSITORY, SECRET, SERVICE, *IN_WORKER)
_UNNAMED = frozenset({WORKER_IMAGE, RUNNER_POOL})

_DIGEST = re.compile(r"[^@\s]+@(sha256:[0-9a-f]{64})")
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_id = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}").fullmatch  # the API's ID_PATTERN
# A branch name a lane's bases may list: one `git check-ref-format --branch` takes. Any other
# character is allowed, non-ASCII ones too; git refuses control characters, space, ~ ^ : ? * [ \,
# `..`, `@{`, a component that is empty, starts with `.` or ends with `.lock`, a name that
# ends with `.`, and a branch that starts with `-` or is HEAD. `@` alone is a branch git takes
# (`git check-ref-format --branch @`, refs/heads/@).
_REF_REFUSED = re.compile(r"[\x00-\x20\x7f~^:?*\[\\]|\.\.|@\{")


def branch_name(name: object) -> bool:
    """Whether `name` is a branch name git takes (`git check-ref-format --branch`): text that
    is valid UTF-8 (no unpaired surrogate) and passes git's rules. Anything else (None, a
    number) is not."""
    if not isinstance(name, str):
        return False
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return _branch(name)


def _branch(name: str) -> bool:
    if name == "HEAD" or name.startswith("-") or name.endswith("."):
        return False
    parts = name.split("/")
    return not _REF_REFUSED.search(name) and all(
        part and not part.startswith(".") and not part.endswith(".lock") for part in parts
    )


_REPOSITORY_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*")
# A data need names an absolute path, no `..` part, no empty part: the probe has no clone, and
# the agent runs in one, so a relative path would be read from two places.
_PATH = re.compile(r"/(?!\.\.(/|$))[A-Za-z0-9._-]+(/(?!\.\.(/|$))[A-Za-z0-9._-]+)*")
_CREDENTIAL = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")  # a variable in the worker's environment
_PATTERNS = {REPOSITORY: _REPOSITORY_NAME, DATA: _PATH, CREDENTIAL: _CREDENTIAL}
_FORMS = {REPOSITORY: "owner/name", DATA: "an absolute path", CREDENTIAL: "a variable name"}
_TOP_KEYS = frozenset(
    {"version", "lane", "resolver", "gap-limit", "runner-pool", "slots", "defaults", "images"}
    | {"runners", "acceptance", "review-comment-off"}
    | {"repositories", "secrets", "services", "projects", "bases", "ci", "check-limit", "env"}
)
_ENTRY_KEYS: Mapping[str, frozenset[str]] = {
    "repositories": frozenset({"name", "workflow-files", "checks", "proof", "local-checks"}),
    "secrets": frozenset({"name", "optional", "commands"}),
    "services": frozenset({"name"}),
}


#: The runners a spec may name (`sortyard.kernel.admission`: platform, local-agent, ask).
KNOWN_RUNNERS = ("platform", "local-agent", "ask")
#: A lane file that names no `runners` takes these: asks only where the file lists `ask` (and
#: its feeder entry says `take-asks`, `sortyard.services.feeder.load_fed`).
DEFAULT_RUNNERS = ("platform", "local-agent")
#: Who runs the acceptance test a spec names (`acceptance`): the repository's CI, the default, or
#: a person before a release, by the project's own decision.
ACCEPTANCE_CI, ACCEPTANCE_BY_HAND = "ci", "by-hand"


class CapabilityError(ValueError):
    """The capability file, or a task's needs against it, breaks a rule.

    `rule` is the rule's short name (for example `worker-image-is-ci-image`,
    `no-optional-credentials`, `undeclared-need`); the message names the lane and the value.
    """

    def __init__(self, rule: str, message: str) -> None:
        super().__init__(f"{rule}: {message}")
        self.rule = rule


# A need as a name (G3): what a worker reports missing, and what an item read serves under
# `need`. A worker writes it, and may copy it from what a check printed, so it is taken only in
# the shape of a name: no spaces or quotes, at most 200 characters, no run of 20 or more letters
# and digits, at most 8 digits in all (a token, a key or a hash has them; a program, a variable,
# a service or a path does not).
_NEED_TEXT = re.compile(r"[A-Za-z0-9][A-Za-z0-9@_.:/+-]{0,199}")
_LONG_RUN = re.compile(r"[A-Za-z0-9]{20}")


def plain_need(value: Any) -> bool:
    return (
        isinstance(value, str)
        and _NEED_TEXT.fullmatch(value) is not None
        and _LONG_RUN.search(value) is None
        and sum(c.isdigit() for c in value) <= 8
    )


@dataclass(frozen=True, order=True)
class Need:
    """One thing a task needs, as a reference into the lane's capability file."""

    kind: str
    name: str = ""

    @property
    def text(self) -> str:
        return f"{self.kind}:{self.name}" if self.name else self.kind

    def __str__(self) -> str:
        return self.text

    @classmethod
    def parse(cls, text: object) -> Need:
        """`"secret:NAME"`, `"repository:owner/name"`, `"service:NAME"`, `"tool:PROGRAM"`,
        `"credential:VARIABLE"`, `"data:PATH"`, `"runner-pool"` or `"worker-image"`."""
        if not isinstance(text, str):
            raise CapabilityError("malformed-need", f"a need is a string, not {text!r}")
        kind, separator, name = text.partition(":")
        if kind not in KINDS:
            raise CapabilityError(
                "malformed-need", f"{text!r} names no kind of need (one of {', '.join(KINDS)})"
            )
        if kind in _UNNAMED:
            if separator:
                raise CapabilityError("malformed-need", f"{text!r}: {kind} takes no name")
            return cls(kind)
        if not _PATTERNS.get(kind, _NAME).fullmatch(name):
            form = _FORMS.get(kind, "a name")
            raise CapabilityError("malformed-need", f"{text!r}: {kind} needs {form} after ':'")
        return cls(kind, name)


@dataclass(frozen=True)
class Image:
    """An image pinned by digest: `reference` is `name@sha256:...`, `digest` the `sha256:...`."""

    reference: str
    digest: str


@dataclass(frozen=True)
class Repository:
    """A repository the lane pushes to; `workflow_files` when that includes workflow files.

    `checks` names the checks a pull request there must pass: none given means the base
    branch's required checks, an empty list that the repository runs no pull-request checks.
    """

    name: str
    workflow_files: bool = False
    checks: tuple[str, ...] | None = None
    #: The commands that prove a change works (T1), which the worker, not the model, runs in the
    #: sandbox on the commit it pushes; None when the repository declares none.
    proof: Proof | None = None
    #: The commands the build and fix briefs ask the agent to run before it commits, in order:
    #: the lint, format and type checks the repository's CI runs (sy-builder-ci-parity). Empty
    #: when it declares none, and then the briefs are as they were.
    local_checks: tuple[str, ...] = ()


@dataclass(frozen=True)
class Proof:
    """A repository's proof commands (T1), as a lane file may still give them. Since owner intent
    I123 nothing runs them (the evidence is the repository's CI on the pull request): the key is
    read and checked so that lane files that give it keep loading, and is otherwise ignored."""

    tests: str
    system: str
    seconds: int = 900


#: The proof's limit in seconds when the file gives none, and the most it may give.
PROOF_SECONDS, PROOF_MAX_SECONDS = 900, 7200
PROOF_KINDS = ("tests", "system")


def _local_check(command: object) -> bool:
    """A local check is kept exactly as declared, so the brief hands the agent the command the
    lane names: it must be non-blank and one line (no control character but a tab), because the
    brief carries it inline and a line break or NUL could not reach the agent unchanged."""
    return (
        isinstance(command, str)
        and bool(command.strip())
        and not any((ord(c) < 0x20 and c != "\t") or ord(c) == 0x7F for c in command)
    )


def _repository(entry: Mapping[str, Any], lane: str) -> Repository:
    """One `[[repositories]]` entry of a lane file (or a dependency set) as a `Repository`."""
    workflow_files, where = entry.get("workflow-files", False), f"repository {entry['name']!r}"
    if not isinstance(workflow_files, bool):
        raise _fail("malformed-file", lane, f"{where}: workflow-files is a boolean")
    checks = entry.get("checks")
    if checks is not None and not (
        isinstance(checks, list) and all(isinstance(c, str) and c for c in checks)
    ):
        raise _fail("malformed-file", lane, f"{where}: checks is a list of names")
    proof, raw = None, entry.get("proof")
    if raw is not None:
        if not isinstance(raw, Mapping) or set(raw) - {*PROOF_KINDS, "seconds"}:
            why = "proof is a table of tests, system (commands) and seconds"
            raise _fail("malformed-file", lane, f"{where}: {why}")
        commands = [raw.get(kind) for kind in PROOF_KINDS]
        if not all(isinstance(c, str) and c.strip() and "\x00" not in c for c in commands):
            why = "proof gives both tests and system, each a command"
            raise _fail("malformed-file", lane, f"{where}: {why}")
        seconds = raw.get("seconds", PROOF_SECONDS)
        if type(seconds) is not int or not 0 < seconds <= PROOF_MAX_SECONDS:
            why = f"proof seconds is a whole number from 1 to {PROOF_MAX_SECONDS}"
            raise _fail("malformed-file", lane, f"{where}: {why}")
        proof = Proof(str(commands[0]).strip(), str(commands[1]).strip(), seconds)
    local = entry.get("local-checks", [])
    given = local if isinstance(local, list) else [None]
    if not all(_local_check(c) for c in given):
        why = "local-checks is a list of commands, each one non-blank line"
        raise _fail("malformed-file", lane, f"{where}: {why}")
    return Repository(
        entry["name"],
        workflow_files,
        None if checks is None else tuple(checks),
        proof,
        tuple(local),
    )


@dataclass(frozen=True)
class Lane:
    """A loaded lane capability file."""

    name: str
    resolver: str
    worker_image: Image
    ci_image: Image | None  # None when the lane's CI is checks, not an image
    runner_pool: str
    repositories: Mapping[str, Repository]
    secrets: tuple[str, ...]
    services: tuple[str, ...]
    defaults: tuple[Need, ...]
    gap_limit: timedelta | None = None
    gap_limit_text: str | None = None
    check_limit: timedelta | None = None  # its items' checking limit; None, the state table's
    version: int = 1
    slots: int = 1  # how many of the lane's items may be in work at once
    projects: tuple[str, ...] = ()  # the only projects whose items it takes; none named, any
    #: The only base branches its items may name (SY-LANE-BASE-ALLOWLIST); none named, any.
    bases: tuple[str, ...] = ()
    #: Provider settings given to its agents as literal values ([env]; sortyard.providers
    #: .LANE_ENV names the only ones a lane may give).
    env: Mapping[str, str] = field(default_factory=dict)
    #: The runners whose backlog entries it takes (`runners`; sy-backlog-refuses-unpickable): an
    #: entry naming this lane whose spec.runner is not one of them is refused by the backlog.
    runners: tuple[str, ...] = DEFAULT_RUNNERS
    #: Those of `secrets` marked `commands = true`: the project's own keys, given to the commands
    #: that name them and to no agent's Job (sy-command-project-keys).
    command_secrets: tuple[str, ...] = ()
    #: Who runs the test an item's spec names (`acceptance`): with `by-hand` the briefs ask for no
    #: CI run of it (`sortyard.lane.worker.BY_HAND`).
    acceptance: str = ACCEPTANCE_CI
    #: The projects whose items get no comment of their reviews on their pull requests
    #: (`review-comment-off`; sortyard.services.review_comment); none named, every one's do.
    review_comment_off: tuple[str, ...] = ()

    def declares(self, need: Need) -> bool:
        if need.kind in IN_WORKER:
            return bool(need.name)  # naming it declares it; the probe finds whether it is there
        named = {REPOSITORY: self.repositories, SECRET: self.secrets, SERVICE: self.services}
        return not need.name if need.kind in _UNNAMED else need.name in named.get(need.kind, ())

    def check(self, need: Need | str) -> Need:
        """The need, if this lane declares it; `CapabilityError` (`undeclared-need`) if not."""
        parsed = need if isinstance(need, Need) else Need.parse(need)
        if not self.declares(parsed):
            raise CapabilityError(
                "undeclared-need", f"lane {self.name!r} does not declare {parsed.text!r}"
            )
        return parsed

    def needs_for(self, task_needs: Iterable[Need | str] = ()) -> tuple[Need, ...]:
        """Every need to exercise for a task: the lane's defaults, then the task's own.

        Each appears once, in that order. A need the lane does not declare is refused.
        """
        ordered: dict[Need, None] = dict.fromkeys(self.defaults)
        for need in task_needs:
            ordered.setdefault(self.check(need))
        return tuple(ordered)


def _fail(rule: str, lane: str, message: str) -> CapabilityError:
    return CapabilityError(rule, f"lane {lane!r}: {message}")


def _text(raw: Mapping[str, Any], key: str, lane: str, where: str = "") -> str:
    value = raw.get(key)
    if not isinstance(value, str) or not value.strip():
        raise _fail("missing-field", lane, f"{where}{key} must be a non-empty string")
    return value


def _image(raw: Mapping[str, Any], key: str, lane: str) -> Image:
    reference = _text(raw, key, lane, "images.")
    match = _DIGEST.fullmatch(reference)
    if not match:
        raise _fail(
            "image-by-digest",
            lane,
            f"images.{key} is {reference!r}; an image is pinned as name@sha256:<64 hex digits>",
        )
    return Image(reference, match.group(1))


def _limit(raw: Mapping[str, Any], key: str, lane: str, strict: bool) -> timedelta | None:
    """A duration the file may give under `key`; `strict` takes only a string such as 30m."""
    text = raw.get(key)
    if text is None:
        return None
    try:
        if strict and (not isinstance(text, str) or not re.fullmatch(r"[0-9]+[smhd]", text)):
            raise ValueError(f"not a duration: {text!r} (use a string such as 30m)")
        return parse_duration(str(text))
    except ValueError as error:
        raise _fail("malformed-file", lane, f"{key}: {error}") from error


def _entries(raw: Mapping[str, Any], section: str, lane: str) -> list[Mapping[str, Any]]:
    """The entries of `[[section]]`, each a table with a well-formed, unique name."""
    entries = raw.get(section, [])
    if not isinstance(entries, list) or not all(isinstance(e, Mapping) for e in entries):
        raise _fail("malformed-file", lane, f"{section} must be an array of tables")
    pattern = _REPOSITORY_NAME if section == "repositories" else _NAME
    seen: set[str] = set()
    for entry in entries:
        name = entry.get("name")
        if not isinstance(name, str) or not pattern.fullmatch(name):
            raise _fail("malformed-file", lane, f"{section}: {name!r} is not a valid name")
        unknown = sorted(set(entry) - _ENTRY_KEYS[section])
        if unknown:
            raise _fail("unknown-key", lane, f"{section} {name!r} has unknown keys {unknown}")
        if name in seen:
            raise _fail("duplicate", lane, f"{section} declares {name!r} twice")
        seen.add(name)
    return entries


def _secrets(raw: Mapping[str, Any], lane: str, what: str) -> tuple[tuple[str, ...], ...]:
    """The names `[[secrets]]` declares, and those of them marked `commands = true`; `what` is
    how a refusal calls the file."""
    entries = _entries(raw, "secrets", lane)
    for entry in entries:
        for key in ("optional", "commands"):
            if not isinstance(entry.get(key, False), bool):
                raise _fail("malformed-file", lane, f"secret {entry['name']!r}: {key} is a boolean")
        if entry.get("optional"):
            why = f"is declared optional; {what} either reads a secret or does not declare it"
            raise _fail("no-optional-credentials", lane, f"secret {entry['name']!r} {why}")
    return (
        tuple(entry["name"] for entry in entries),
        tuple(entry["name"] for entry in entries if entry.get("commands")),
    )


def load(text: str) -> Lane:
    """Load a lane capability file from its TOML text, or raise `CapabilityError`."""
    try:
        raw = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        raise CapabilityError("malformed-file", f"not TOML: {error}") from error
    lane = raw.get("lane")
    if not isinstance(lane, str) or not _NAME.fullmatch(lane):
        raise CapabilityError("missing-field", f"lane must be a name, not {lane!r}")
    if type(raw.get("version")) is not int or raw["version"] != 1:
        raise _fail("malformed-file", lane, f"version must be 1, not {raw.get('version')!r}")
    unknown = sorted(set(raw) - _TOP_KEYS)
    if unknown:
        raise _fail("unknown-key", lane, f"unknown keys {unknown}")

    images = raw.get("images")
    if not isinstance(images, Mapping):
        raise _fail("missing-field", lane, '[images] must give worker (and ci, or ci = "checks")')
    unknown = sorted(set(images) - {"worker", "ci"})
    if unknown:
        raise _fail("unknown-key", lane, f"images has unknown keys {unknown}")
    # Its CI is an image (images.ci) or the checks its repositories name (ci = "checks"), not both.
    ci_is_checks = raw.get("ci") == "checks"
    if "ci" in raw and (not ci_is_checks or "ci" in images):
        why = 'ci = "checks" says its CI is checks, and then [images] names no ci'
        raise _fail("ci-is-checks-or-image", lane, f"ci = {raw['ci']!r}: {why}")
    worker = _image(images, "worker", lane)
    ci = None if ci_is_checks else _image(images, "ci", lane)
    if ci and worker.digest != ci.digest:
        digests = f"worker {worker.digest}, ci {ci.digest}"
        raise _fail("worker-image-is-ci-image", lane, f"the image digests differ: {digests}")

    secrets, command_secrets = _secrets(raw, lane, "a lane")
    repositories: dict[str, Repository] = {}
    for entry in _entries(raw, "repositories", lane):
        repositories[entry["name"]] = _repository(entry, lane)
    slots = raw.get("slots", 1)
    if type(slots) is not int or slots < 1:
        raise _fail("malformed-file", lane, f"slots must be a whole number above 0, not {slots!r}")

    projects = raw.get("projects", ())  # when given, distinct project ids, at least one
    ids = [p if isinstance(p, str) else "" for p in projects] if isinstance(projects, list) else []
    if projects != () and (not ids or len({*ids}) < len(ids) or not all(map(_id, ids))):
        raise _fail("malformed-file", lane, f"projects must be distinct project ids: {projects!r}")
    quiet = raw.get("review-comment-off", [])  # distinct project ids; left out, none
    if (
        not isinstance(quiet, list)
        or not all(isinstance(p, str) and _id(p) for p in quiet)
        or len({*quiet}) < len(quiet)
    ):
        why = f"review-comment-off must be distinct project ids: {quiet!r}"
        raise _fail("malformed-file", lane, why)
    bases = raw.get("bases", ())  # when given, distinct branch names, at least one
    names = [b if isinstance(b, str) else "" for b in bases] if isinstance(bases, list) else []
    if bases != () and (not names or len({*names}) < len(names) or not all(map(_branch, names))):
        raise _fail("malformed-file", lane, f"bases must be distinct branch names: {bases!r}")
    env = raw.get("env", {})
    if not isinstance(env, Mapping):
        raise _fail("malformed-file", lane, "env must be a table of strings")
    # Only provider settings (R10): the agent container starts the trusted worker with this
    # environment before anything can filter it, so nothing that changes how it starts. Each
    # name is checked before its value, so a forbidden one is named whatever it is given.
    for name, value in env.items():
        if name not in providers.LANE_ENV:
            allowed = ", ".join(sorted(providers.LANE_ENV))
            raise _fail("lane-env", lane, f"env.{name} is not a provider setting ({allowed})")
        if not isinstance(value, str):
            raise _fail("malformed-file", lane, f"env must be a table of strings: env.{name}")
    runners = raw.get("runners", list(DEFAULT_RUNNERS))
    if (
        not isinstance(runners, list)
        or not runners
        or len(set(runners)) < len(runners)
        or not all(runner in KNOWN_RUNNERS for runner in runners)
    ):
        raise _fail(
            "malformed-file",
            lane,
            f"runners must be distinct runners of {list(KNOWN_RUNNERS)}: {runners!r}",
        )
    acceptance = raw.get("acceptance", ACCEPTANCE_CI)
    if acceptance not in (ACCEPTANCE_CI, ACCEPTANCE_BY_HAND):
        why = f'acceptance is "{ACCEPTANCE_CI}" or "{ACCEPTANCE_BY_HAND}", not {acceptance!r}'
        raise _fail("malformed-file", lane, why)
    gap_limit_text = raw.get("gap-limit")
    gap_limit = _limit(raw, "gap-limit", lane, strict=False)
    check_limit = _limit(raw, "check-limit", lane, strict=True)

    declared = Lane(
        name=lane,
        resolver=_text(raw, "resolver", lane),
        worker_image=worker,
        ci_image=ci,
        runner_pool=_text(raw, "runner-pool", lane),
        repositories=repositories,
        secrets=secrets,
        services=tuple(entry["name"] for entry in _entries(raw, "services", lane)),
        defaults=(),
        gap_limit=gap_limit,
        gap_limit_text=None if gap_limit_text is None else str(gap_limit_text),
        check_limit=check_limit,
        version=1,
        slots=slots,
        projects=tuple(projects),
        bases=tuple(bases),
        env=dict(env),
        runners=tuple(runners),
        command_secrets=command_secrets,
        acceptance=acceptance,
        review_comment_off=tuple(quiet),
    )
    defaults = raw.get("defaults", [])
    if not isinstance(defaults, list):
        raise _fail("malformed-file", lane, "defaults must be a list of needs")
    # Every task needs the lane's worker image and its runner pool; the file adds the rest.
    every = declared.needs_for([WORKER_IMAGE, RUNNER_POOL, *defaults])
    return replace(declared, defaults=every)


def example_text() -> str:
    """The text of the example lane capability file this package ships."""
    return resources.files("sortyard.kernel").joinpath("lane_example.toml").read_text()


# --- the dependency set (plan item G1, I116; SY-DEC-040) ------------------------------------
#
# What a lane's work depends on (its default needs, the repositories it pushes to, the secrets
# it reads, the services it calls, its checking limit) is a definition of kind dependency-set
# in the registry (`sortyard.definitions`), adopted per workspace or project, versioned and
# pinned at admission like the state table. The lane file keeps the rest (images, runner pool,
# resolver, slots, projects) and stays the dependency set of a project that has adopted none.
# An adopted set replaces those keys of the item's lane, whole: what it does not declare, the
# item does not have.

#: The keys of a dependency set: the lane file's keys it takes over, and its format version.
SET_KEYS = frozenset({"version", "defaults", "repositories", "secrets", "services", "check-limit"})
_SET = "dependency-set"  # how a set's errors name it, where a lane's name its lane


@dataclass(frozen=True)
class DependencySet:
    """A loaded dependency set: the needs it declares and its items' checking limit."""

    repositories: Mapping[str, Repository]
    secrets: tuple[str, ...]
    services: tuple[str, ...]
    defaults: tuple[Need, ...]
    check_limit: timedelta | None = None
    command_secrets: tuple[str, ...] = ()  # those of `secrets` marked `commands = true`


def set_record(text: str) -> dict[str, Any]:
    """The checked record of a dependency set's TOML text (its keys as data), or
    `CapabilityError`. `load_set` reads the record back."""
    try:
        raw = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        raise CapabilityError("malformed-file", f"not TOML: {error}") from error
    load_set(raw)
    return raw


def load_set(raw: Mapping[str, Any]) -> DependencySet:
    """A dependency set from its record, or `CapabilityError` naming the rule it breaks."""
    if type(raw.get("version")) is not int or raw["version"] != 1:
        raise _fail("malformed-file", _SET, f"version must be 1, not {raw.get('version')!r}")
    unknown = sorted(set(raw) - SET_KEYS)
    if unknown:
        raise _fail("unknown-key", _SET, f"unknown keys {unknown} (a set holds {sorted(SET_KEYS)})")
    secrets, command_secrets = _secrets(raw, _SET, "a set")
    repositories: dict[str, Repository] = {}
    for entry in _entries(raw, "repositories", _SET):
        repositories[entry["name"]] = _repository(entry, _SET)
    services = tuple(entry["name"] for entry in _entries(raw, "services", _SET))
    named = {REPOSITORY: repositories, SECRET: secrets, SERVICE: services}
    defaults = raw.get("defaults", [])
    if not isinstance(defaults, list):
        raise _fail("malformed-file", _SET, "defaults must be a list of needs")
    needs: dict[Need, None] = {}
    for text in defaults:
        need = Need.parse(text)
        if need.kind in IN_WORKER:
            pass  # naming it declares it: the in-worker probe finds whether the lane has it
        elif need.kind not in _UNNAMED and need.name not in named[need.kind]:
            raise CapabilityError(
                "undeclared-need", f"{_SET}: defaults name {need.text!r}, which it does not declare"
            )
        needs.setdefault(need)
    return DependencySet(
        repositories=repositories,
        secrets=secrets,
        services=services,
        defaults=tuple(needs),
        check_limit=_limit(raw, "check-limit", _SET, strict=True),
        command_secrets=command_secrets,
    )


def with_set(lane: Lane, record: Mapping[str, Any] | None) -> Lane:
    """The lane an item runs on: `lane` with an adopted dependency set's keys in place of its
    file's. No set (None, or the empty record of the default): the lane file, as it is."""
    if not record:
        return lane
    dependencies = load_set(record)
    declared = replace(
        lane,
        repositories=dependencies.repositories,
        secrets=dependencies.secrets,
        command_secrets=dependencies.command_secrets,
        services=dependencies.services,
        check_limit=dependencies.check_limit,
        defaults=(),
    )
    return replace(
        declared, defaults=declared.needs_for([WORKER_IMAGE, RUNNER_POOL, *dependencies.defaults])
    )


def _duration(limit: timedelta) -> str:
    seconds = int(limit.total_seconds())
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if seconds % size == 0:
            return f"{seconds // size}{unit}"
    return f"{seconds}s"


def _quoted(value: str) -> str:
    """`value` as a TOML basic string: a quote, a backslash and every control character escaped,
    so that it reads back as `value` whatever it holds."""
    escaped = "".join(
        "\\" + c if c in '"\\' else f"\\u{ord(c):04x}" if ord(c) < 0x20 or ord(c) == 0x7F else c
        for c in value
    )
    return f'"{escaped}"'


def set_text(lane: Lane) -> str:
    """A lane file's dependencies as the text of a dependency set: what a project adopts as its
    version 1 to run as the lane file runs it (`with_set(lane, set_record(set_text(lane)))`
    is `lane`). Every name is written as a TOML string that reads back as it is."""

    def strings(values: Iterable[str]) -> str:
        return "[" + ", ".join(map(_quoted, values)) + "]"

    lines = ["version = 1"]
    extra = [n.text for n in lane.defaults if n.kind not in _UNNAMED]
    lines.append(f"defaults = {strings(extra)}")
    if lane.check_limit is not None:
        lines.append(f'check-limit = "{_duration(lane.check_limit)}"')
    for repository in lane.repositories.values():
        lines += ["", "[[repositories]]", f"name = {_quoted(repository.name)}"]
        if repository.workflow_files:
            lines.append("workflow-files = true")
        if repository.checks is not None:
            lines.append(f"checks = {strings(repository.checks)}")
        if repository.local_checks:
            lines.append(f"local-checks = {strings(repository.local_checks)}")
    for section, names in (("secrets", lane.secrets), ("services", lane.services)):
        for name in names:
            lines += ["", f"[[{section}]]", f"name = {_quoted(name)}"]
            if section == "secrets" and name in lane.command_secrets:
                lines.append("commands = true")
    return "\n".join(lines) + "\n"
