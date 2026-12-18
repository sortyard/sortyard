#!/usr/bin/env python3
"""Generate docs/system/index.json: a machine-readable manifest of the system docs.

    python3 docs/system/index.py            # write docs/system/index.json
    python3 docs/system/index.py --check    # exit non-zero if the file on disk is stale

Read-only on everything but index.json. One entry per Markdown page under docs/system/ (index.json
and this script aside), each with its path, title, a one-line summary, the commit it was last
checked against, and who it is for. The manifest lets a reader (a person or an agent) see the doc
set and each page's freshness without opening every file; scripts/ci/docs_freshness.py reads the
same field to flag a page that has aged out.

Each page carries its checked-against commit in its own text, in any of the forms the set already
uses:

    **Checked against:** sortyard `37b8da53` (main, 2026-12-18).
    Checked against `c8cd61d4`.
    <!-- Checked against: 37b8da53 (2026-12-18) -->

Audience is "everyone", "operator" or "contributor", taken from a page's own
`<!-- audience: ... -->` comment when it has one, else from where the page sits (the mapping
below). The commit's date is read from git when the commit is in the local history; a page whose
commit git does not know gets a null date, not a guess.
"""

from __future__ import annotations

import json
import pathlib
import re
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parents[2]
SYSTEM = ROOT / "docs" / "system"
INDEX = SYSTEM / "index.json"
SELF = pathlib.Path(__file__).resolve()

# A page's audience, by where it sits, when it does not declare its own.
AUDIENCE_BY_NAME = {
    "README.md": "everyone",
    "concepts.md": "everyone",
    "item-life.md": "everyone",
    "roadmap.md": "everyone",
    "where-we-are.md": "operator",
    "operations.md": "operator",
    "doctrine.md": "operator",
    "decisions.md": "contributor",
}
AUDIENCE_BY_DIR = {"components": "contributor", "subsystems": "contributor"}

_COMMIT = re.compile(
    r"checked\s+against[:*\s]*(?:sortyard\s*)?`([0-9a-f]{7,40})`"
    r"|checked\s+against:\s*([0-9a-f]{7,40})",
    re.IGNORECASE,
)
_AUDIENCE = re.compile(r"<!--\s*audience:\s*(everyone|operator|contributor)\s*-->", re.IGNORECASE)


def commit_of(text: str) -> str | None:
    m = _COMMIT.search(text)
    if not m:
        return None
    return m.group(1) or m.group(2)


def audience_of(path: pathlib.Path, text: str) -> str:
    m = _AUDIENCE.search(text)
    if m:
        return m.group(1).lower()
    if path.parent.name in AUDIENCE_BY_DIR:
        return AUDIENCE_BY_DIR[path.parent.name]
    return AUDIENCE_BY_NAME.get(path.name, "contributor")


def title_of(text: str, fallback: str) -> str:
    for line in text.splitlines():
        if line.startswith("# "):
            return line[2:].strip()
    return fallback


def summary_of(text: str) -> str:
    """The first prose paragraph after the title, as one line. Paragraphs are blank-line
    separated blocks; this skips the title and any block that is a heading, an HTML comment, a
    table, a fenced block, or the checked-against / components / state header (a block that
    mentions "Checked against", whose value can wrap across lines)."""
    lines = text.splitlines()
    # Drop everything up to and including the first title line.
    body: list[str] = []
    seen_title = False
    for line in lines:
        if not seen_title:
            if line.startswith("# "):
                seen_title = True
            continue
        body.append(line)

    block: list[str] = []
    for line in [*body, ""]:
        if line.strip():
            block.append(line.strip())
            continue
        if not block:
            continue
        head = block[0]
        joined = " ".join(block)
        skip = (
            head.startswith("#")
            or head.startswith("<!--")
            or head.startswith("|")
            or head.startswith("```")
            or "Checked against" in joined
        )
        if not skip:
            summary = re.sub(r"\s+", " ", joined).strip()
            if len(summary) > 280:
                summary = summary[:277].rstrip() + "…"
            return summary
        block = []
    return ""


def commit_date(commit: str, cache: dict[str, str | None]) -> str | None:
    if commit in cache:
        return cache[commit]
    try:
        out = subprocess.run(
            ["git", "-C", str(ROOT), "show", "-s", "--format=%cI", commit],
            capture_output=True,
            text=True,
            check=True,
        )
        cache[commit] = out.stdout.strip() or None
    except (subprocess.CalledProcessError, FileNotFoundError):
        cache[commit] = None
    return cache[commit]


def build() -> dict:
    date_cache: dict[str, str | None] = {}
    pages = []
    for path in sorted(SYSTEM.rglob("*.md")):
        rel = path.relative_to(ROOT).as_posix()
        text = path.read_text(encoding="utf-8")
        commit = commit_of(text)
        pages.append(
            {
                "page": rel,
                "title": title_of(text, path.stem),
                "summary": summary_of(text),
                "checked_against": commit,
                "checked_against_date": commit_date(commit, date_cache) if commit else None,
                "audience": audience_of(path, text),
            }
        )
    try:
        head = subprocess.run(
            ["git", "-C", str(ROOT), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    except (subprocess.CalledProcessError, FileNotFoundError):
        head = None
    return {
        "note": "Generated by docs/system/index.py. Do not edit by hand.",
        "repo_head": head,
        "count": len(pages),
        "pages": pages,
    }


def render(manifest: dict) -> str:
    return json.dumps(manifest, indent=2, ensure_ascii=False) + "\n"


def main(argv: list[str]) -> int:
    check = "--check" in argv[1:]
    manifest = build()
    # repo_head moves every commit; it is not part of the staleness a --check guards.
    rendered = render(manifest)
    if check:
        if not INDEX.exists():
            print(f"{INDEX.relative_to(ROOT)} is missing; run: python3 docs/system/index.py")
            return 1
        on_disk = json.loads(INDEX.read_text(encoding="utf-8"))
        fresh = json.loads(rendered)
        on_disk.pop("repo_head", None)
        fresh.pop("repo_head", None)
        if on_disk != fresh:
            print(f"{INDEX.relative_to(ROOT)} is stale; run: python3 docs/system/index.py")
            return 1
        print(f"{INDEX.relative_to(ROOT)} is up to date ({manifest['count']} pages).")
        return 0
    INDEX.write_text(rendered, encoding="utf-8")
    print(f"wrote {INDEX.relative_to(ROOT)} ({manifest['count']} pages)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
