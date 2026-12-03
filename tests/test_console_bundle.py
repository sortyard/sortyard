"""The built console bundle is the one MANIFEST.json names, built from the console/ tree as it
is (SY-DEC-023, SY-DEC-030). The bundle is a build output, not in git: `npm ci && npm run build`
in console/ writes it, as ci.yml's test job and the image build do. Where it is not built these
checks skip, naming the build; with SORTYARD_REQUIRE_CONSOLE=1 (ci.yml) they fail instead."""

import gzip
import hashlib
import json
import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
CONSOLE = ROOT / "console"
STATIC = ROOT / "src" / "sortyard" / "console" / "static"
BUDGET = 400 * 1024
REQUIRE = "SORTYARD_REQUIRE_CONSOLE"


def require_built() -> None:
    """Skip (fail under SORTYARD_REQUIRE_CONSOLE=1) when the bundle has not been built."""
    if (STATIC / "MANIFEST.json").is_file():
        return
    why = (
        f"the console is not built ({STATIC} has no MANIFEST.json): "
        "run `npm ci && npm run build` in console/"
    )
    if os.environ.get(REQUIRE) == "1":
        pytest.fail(f"{why}; {REQUIRE}=1 requires it")
    pytest.skip(why)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _source_files(console: Path) -> list[str]:
    """Files git tracks or would add under console/: ignored files (.DS_Store, node_modules)
    are not sources."""
    out = subprocess.run(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        cwd=console,
        capture_output=True,
        check=True,
    ).stdout.decode()
    return sorted({f for f in out.split("\0") if f and (console / f).is_file()})


# Inputs outside console/ that the bundle is built from (the renderer imports the catalog schema):
# hashed after the console files, under their path relative to console/. The twin of EXTERNAL.
EXTERNAL = ["../spec/console-catalog.schema.json"]


def source_digest(console: Path = CONSOLE, files: list[str] | None = None) -> str:
    """The twin of sourceDigest() in console/scripts/manifest.mjs."""
    h = hashlib.sha256()
    for f in [*(_source_files(console) if files is None else sorted(files)), *EXTERNAL]:
        h.update(f"{f}\0{_sha((console / f).read_bytes())}\n".encode())
    return h.hexdigest()


def _manifest() -> dict[str, object]:
    require_built()
    manifest: dict[str, object] = json.loads((STATIC / "MANIFEST.json").read_text())
    return manifest


def _files_under(root: Path) -> set[str]:
    """Every file under root, following directory symlinks as setuptools' graft does
    (Path.rglob does not). A directory reached twice (a symlink cycle or alias) is an error:
    following it would enumerate paths without bound."""
    found: set[str] = set()
    seen: set[str] = set()
    for dirpath, dirs, filenames in os.walk(root, followlinks=True):
        real = os.path.realpath(dirpath)
        assert real not in seen, f"{dirpath} is reached twice (symlink cycle or alias)"
        seen.add(real)
        # Check children before os.walk descends into them, so a cycle is cut at once.
        for d in dirs:
            child = os.path.realpath(os.path.join(dirpath, d))
            assert child not in seen and child != real, f"{dirpath}/{d}: symlink cycle or alias"
        for f in filenames:
            found.add((Path(dirpath) / f).relative_to(root).as_posix())
    return found


def _built() -> set[str]:
    return _files_under(STATIC) - {"MANIFEST.json"}


def test_built_files_match_the_manifest() -> None:
    files = _manifest()["files"]
    assert isinstance(files, dict)
    assert set(files) == _built()
    for name, digest in files.items():
        assert _sha((STATIC / name).read_bytes()) == digest, name


def test_every_built_file_has_a_gz_sibling() -> None:
    require_built()
    built = _built()
    for name in built:
        # A .gz file is itself a built file: with a .gz.gz sibling it is that sibling's
        # payload and is charged at the sibling, so the sibling must be a real gzip of it.
        if not name.endswith(".gz") or f"{name}.gz" in built:
            assert f"{name}.gz" in built, name
            assert (
                gzip.decompress((STATIC / f"{name}.gz").read_bytes())
                == (STATIC / name).read_bytes()
            ), name


def test_source_digest_matches_console_tree() -> None:
    assert _manifest()["source_digest"] == source_digest(), (
        "console/ changed since the bundle was built: run `npm run build` in console/"
    )


def test_a_changed_source_file_fails_the_digest(tmp_path: Path) -> None:
    copy = tmp_path / "console"
    names = _source_files(CONSOLE)
    for name in names:
        (copy / name).parent.mkdir(parents=True, exist_ok=True)
        (copy / name).write_bytes((CONSOLE / name).read_bytes())
    for ext in EXTERNAL:
        (tmp_path / ext[3:]).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / ext[3:]).write_bytes((CONSOLE / ext).read_bytes())
    assert source_digest(copy, names) == _manifest()["source_digest"]
    (copy / "src" / "App.tsx").write_text("// changed\n", encoding="utf-8")
    assert source_digest(copy, names) != _manifest()["source_digest"]
    (copy / "src" / "App.tsx").write_bytes((CONSOLE / "src" / "App.tsx").read_bytes())
    (tmp_path / "spec" / "console-catalog.schema.json").write_text("{}\n", encoding="utf-8")
    assert source_digest(copy, names) != _manifest()["source_digest"], "the schema is a build input"


def test_an_ignored_file_is_not_a_source(tmp_path: Path) -> None:
    import subprocess

    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-q")
    (tmp_path / ".gitignore").write_text(".DS_Store\n", encoding="utf-8")
    (tmp_path / "console").mkdir()
    (tmp_path / "console" / "a.ts").write_text("a\n", encoding="utf-8")
    git("add", ".")
    tree = tmp_path / "console"
    (tmp_path / "spec").mkdir()
    (tmp_path / "spec" / "console-catalog.schema.json").write_text("{}\n", encoding="utf-8")
    before = source_digest(tree)
    (tree / ".DS_Store").write_bytes(b"x")
    assert source_digest(tree) == before


def shipped_gzip_total(static: Path = STATIC) -> int:
    """The shipped payload: each file under static/ (MANIFEST.json aside) counted once, at its
    .gz sibling's size where it has one (what a gzip-accepting browser downloads), else at its
    own size. A `<name>.gz` beside a shipped `<name>` is that file's compressed form, not a file
    of its own, so it is not counted again (SY-DEC-023, amended). A .gz with no such source is
    a file of its own and counts like any other."""
    names = _files_under(static) - {"MANIFEST.json"}
    compressed = {name for name in names if name.endswith(".gz") and name[:-3] in names}
    total = 0
    for name in names - compressed:
        gz = f"{name}.gz"
        total += (static / (gz if gz in names else name)).stat().st_size
    return total


def test_shipped_total_is_within_the_gzip_budget() -> None:
    require_built()
    total = shipped_gzip_total()
    assert total <= BUDGET, f"static/ ships {total} bytes gzipped; budget {BUDGET}"


def test_adding_any_file_counts_toward_the_budget(tmp_path: Path) -> None:
    static = tmp_path / "static"
    (static / "assets").mkdir(parents=True)
    (static / "MANIFEST.json").write_text("{}" * 10000)
    (static / "index.html").write_bytes(b"x" * 5000)
    (static / "index.html.gz").write_bytes(b"x" * 100)
    # A file and its .gz are one shipped file, counted once at the .gz's size.
    assert shipped_gzip_total(static) == 100
    (static / "assets" / "a.png").write_bytes(b"y" * 7000)  # no sibling: its own size
    assert shipped_gzip_total(static) == 7100
    (static / "assets" / "b.js").write_bytes(b"z" * 900)
    (static / "assets" / "b.js.gz").write_bytes(b"z" * 50)
    assert shipped_gzip_total(static) == 7150
    (static / "assets" / "lone.gz").write_bytes(b"w" * 30)  # a .gz with no source: a file
    assert shipped_gzip_total(static) == 7180
    (static / "sub").mkdir()
    (static / "sub" / "big.bin").write_bytes(b"q" * (BUDGET + 1))
    assert shipped_gzip_total(static) > BUDGET


def test_a_file_and_its_gz_are_not_both_counted(tmp_path: Path) -> None:
    (tmp_path / "app.js").write_bytes(b"a" * 1000)
    (tmp_path / "app.js.gz").write_bytes(b"b" * 300)
    assert shipped_gzip_total(tmp_path) == 300  # not 300 + 300, nor 1000 + 300
    (tmp_path / "app.js.gz.gz").write_bytes(b"c" * 100)  # compressed forms of one file
    assert shipped_gzip_total(tmp_path) == 300
    # The built bundle: every .gz there has its source, so the total is each source's .gz.
    require_built()
    names = _files_under(STATIC) - {"MANIFEST.json"}
    sources = {n for n in names if not (n.endswith(".gz") and n[:-3] in names)}
    assert all(f"{n}.gz" in names for n in sources)
    assert shipped_gzip_total() == sum((STATIC / f"{n}.gz").stat().st_size for n in sources)
