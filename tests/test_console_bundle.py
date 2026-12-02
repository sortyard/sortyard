"""The committed console bundle is the one MANIFEST.json names, built from the console/ tree
as it is (SY-DEC-023). No node needed: this runs on every pytest run."""

import gzip
import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONSOLE = ROOT / "console"
STATIC = ROOT / "src" / "sortyard" / "console" / "static"
BUDGET = 400 * 1024


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def source_digest(console: Path = CONSOLE) -> str:
    """The twin of sourceDigest() in console/scripts/manifest.mjs."""
    files = sorted(
        p.relative_to(console).as_posix()
        for p in console.rglob("*")
        if p.is_file() and "node_modules" not in p.relative_to(console).parts[:1]
    )
    h = hashlib.sha256()
    for f in files:
        h.update(f"{f}\0{_sha((console / f).read_bytes())}\n".encode())
    return h.hexdigest()


def _manifest() -> dict[str, object]:
    manifest: dict[str, object] = json.loads((STATIC / "MANIFEST.json").read_text())
    return manifest


def _built() -> set[str]:
    return {
        p.relative_to(STATIC).as_posix()
        for p in STATIC.rglob("*")
        if p.is_file() and p.relative_to(STATIC).as_posix() != "MANIFEST.json"
    }


def test_committed_files_match_the_manifest() -> None:
    files = _manifest()["files"]
    assert isinstance(files, dict)
    assert set(files) == _built()
    for name, digest in files.items():
        assert _sha((STATIC / name).read_bytes()) == digest, name


def test_every_built_file_has_a_gz_sibling() -> None:
    built = _built()
    for name in built:
        if not name.endswith(".gz"):
            assert f"{name}.gz" in built, name
            assert (
                gzip.decompress((STATIC / f"{name}.gz").read_bytes())
                == (STATIC / name).read_bytes()
            )


def test_source_digest_matches_console_tree() -> None:
    assert _manifest()["source_digest"] == source_digest(), (
        "console/ changed without a rebuild: run `npm run build` in console/ and commit static/"
    )


def test_a_changed_source_file_fails_the_digest(tmp_path: Path) -> None:
    copy = tmp_path / "console"
    for p in CONSOLE.rglob("*"):
        rel = p.relative_to(CONSOLE)
        if p.is_file() and rel.parts[0] != "node_modules":
            (copy / rel).parent.mkdir(parents=True, exist_ok=True)
            (copy / rel).write_bytes(p.read_bytes())
    assert source_digest(copy) == _manifest()["source_digest"]
    (copy / "src" / "App.tsx").write_text("// changed\n", encoding="utf-8")
    assert source_digest(copy) != _manifest()["source_digest"]


def shipped_gzip_total(static: Path = STATIC) -> int:
    """Everything under static/ except MANIFEST.json: its .gz sibling's size, or its own size
    where it has none. A .gz file follows the same rule: it counts at its own
    size unless a .gz.gz sibling exists. This bounds any initial load from above, so
    nothing is parsed for what loads at startup."""
    names = {p.relative_to(static).as_posix() for p in static.rglob("*") if p.is_file()} - {
        "MANIFEST.json"
    }
    total = 0
    for name in names:
        gz = f"{name}.gz"
        total += (static / (gz if gz in names else name)).stat().st_size
    return total


def test_shipped_total_is_within_the_gzip_budget() -> None:
    total = shipped_gzip_total()
    assert total <= BUDGET, f"static/ ships {total} bytes gzipped; budget {BUDGET}"


def test_adding_any_file_counts_toward_the_budget(tmp_path: Path) -> None:
    static = tmp_path / "static"
    (static / "assets").mkdir(parents=True)
    (static / "MANIFEST.json").write_text("{}" * 10000)
    (static / "index.html").write_bytes(b"x" * 5000)
    (static / "index.html.gz").write_bytes(b"x" * 100)
    assert shipped_gzip_total(static) == 200
    (static / "assets" / "a.png").write_bytes(b"y" * 7000)  # no sibling: its own size
    assert shipped_gzip_total(static) == 7200
    (static / "assets" / "b.js").write_bytes(b"z" * 900)
    (static / "assets" / "b.js.gz").write_bytes(b"z" * 50)
    assert shipped_gzip_total(static) == 7300
    (static / "sub").mkdir()
    (static / "sub" / "big.bin").write_bytes(b"q" * (BUDGET + 1))
    assert shipped_gzip_total(static) > BUDGET


def test_a_gz_file_with_its_own_gz_sibling_counts_at_the_sibling(tmp_path: Path) -> None:
    (tmp_path / "sample").write_bytes(b"a" * 1000)
    (tmp_path / "sample.gz").write_bytes(b"b" * 500)
    (tmp_path / "sample.gz.gz").write_bytes(b"c" * 100)
    assert shipped_gzip_total(tmp_path) == 500 + 100 + 100
