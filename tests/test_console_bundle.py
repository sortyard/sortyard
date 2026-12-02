"""The committed console bundle is the one MANIFEST.json names, built from the console/ tree
as it is (SY-DEC-023). No node needed: this runs on every pytest run."""

import gzip
import hashlib
import json
import posixpath
import re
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


def _initial_files(static: Path) -> set[str]:
    """index.html plus everything it loads, transitively: stylesheet url()/@import and static JS
    imports, resolved against the referencing file. Dynamic import() is not initial load."""
    html = (static / "index.html").read_text()
    pending = []
    attr = re.compile(
        r"""\b(src|href|srcset|imagesrcset|poster|data|content)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'>]+))""",
        re.I,
    )
    for m in attr.finditer(html):
        value = m.group(2) or m.group(3) or m.group(4) or ""
        parts = value.split(",") if m.group(1).lower().endswith("srcset") else [value]
        for part in parts:
            url = part.split()[0] if part.split() else ""
            if url.startswith("/console/"):
                pending.append(url[len("/console/") :])
            elif (
                url
                and m.group(1).lower() != "content"
                and not re.match(r"(?:data:|[a-z][a-z0-9+.-]*:|//|/|#)", url, re.I)
            ):
                # document-relative: index.html is served at /console/
                pending.append(posixpath.normpath(url))
    assert pending, "index.html references no assets"
    seen = {"index.html"}
    while pending:
        name = pending.pop().split("#")[0].split("?")[0]
        if name in seen:
            continue
        seen.add(name)
        path = static / name
        assert path.is_file(), f"initial load references missing {name}"
        if path.suffix not in (".css", ".js", ".mjs"):
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        if path.suffix == ".css":
            found = re.findall(r"url\(\s*['\"]?([^'\")\s]+)", text)
            found += re.findall(r"@import\s*['\"]([^'\"]+)", text)
            for iset in re.findall(r"image-set\(((?:[^()]|\([^()]*\))*)\)", text, re.I):
                found += re.findall(r"""['"]([^'"]+)['"]""", iset)
        else:
            found = re.findall(r"""(?:\bfrom|\bimport)\s*['"]([^'"]+)['"]""", text)
            # assets the entry script renders: string literals naming a file in the bundle, but
            # not lazy chunks: dynamic import() targets and Vite's dependency table for them
            lazy = re.sub(r"""\bimport\(\s*["'`][^"'`]*["'`]\s*\)""", "import()", text)
            lazy = re.sub(r"\b\w+\.f\s*=\s*\[[^\]]*\]", "", lazy)
            for lit in re.findall(
                r"""["'`]([^"'`\s]+\.[A-Za-z0-9]{2,5}(?:[?#][^"'`\s]*)?)["'`]""", lazy
            ):
                lit = lit.split("#")[0].split("?")[0]
                # Vite resolves preload paths (assets/x.css) against /console/, not the chunk
                cands = (
                    [lit[len("/console/") :]]
                    if lit.startswith("/console/")
                    else [
                        posixpath.normpath(posixpath.join(posixpath.dirname(name), lit)),
                        posixpath.normpath(lit),
                    ]
                )
                for cand in cands:
                    if (static / cand).is_file() and cand not in seen:
                        pending.append(cand)
        for ref in found:
            if re.match(r"(?:data:|[a-z][a-z0-9+.-]*:|//|#)", ref, re.I):
                continue
            if ref.startswith("/console/"):
                pending.append(ref[len("/console/") :])
            elif ref.startswith(".") or path.suffix == ".css":
                # CSS url(bg.png) is relative to the stylesheet; JS bare specifiers are packages
                target = posixpath.normpath(posixpath.join(posixpath.dirname(name), ref))
                pending.append(target)
    return seen


def test_initial_load_is_within_the_gzip_budget() -> None:
    total = sum(len((STATIC / f"{n}.gz").read_bytes()) for n in _initial_files(STATIC))
    assert total <= BUDGET, f"initial load is {total} bytes gzipped; budget {BUDGET}"


def test_initial_load_counts_assets_the_stylesheet_loads(tmp_path: Path) -> None:
    (tmp_path / "assets").mkdir()
    (tmp_path / "index.html").write_text('<link rel="stylesheet" href="/console/assets/a.css">')
    (tmp_path / "assets" / "a.css").write_text("body{background:url(./bg.png)}")
    (tmp_path / "assets" / "bg.png").write_bytes(b"x")
    assert _initial_files(tmp_path) == {"index.html", "assets/a.css", "assets/bg.png"}


def test_initial_load_counts_srcset_images(tmp_path: Path) -> None:
    (tmp_path / "assets").mkdir()
    (tmp_path / "index.html").write_text(
        '<img srcset="/console/assets/a.webp 1x, /console/assets/b.webp 2x">'
        '<link rel="preload" as="image" imagesrcset="/console/assets/c.webp 800w">'
    )
    for n in "abc":
        (tmp_path / "assets" / f"{n}.webp").write_bytes(b"x")
    assert _initial_files(tmp_path) == {
        "index.html",
        "assets/a.webp",
        "assets/b.webp",
        "assets/c.webp",
    }


def test_initial_load_counts_bare_relative_stylesheet_urls(tmp_path: Path) -> None:
    (tmp_path / "assets").mkdir()
    (tmp_path / "index.html").write_text('<link rel="stylesheet" href="/console/assets/a.css">')
    (tmp_path / "assets" / "a.css").write_text(
        "body{background:url(bg.png)} i{background:url('img/i.png')}"
    )
    for n in ("bg.png", "img/i.png"):
        (tmp_path / "assets" / n).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / "assets" / n).write_bytes(b"x")
    assert _initial_files(tmp_path) == {
        "index.html",
        "assets/a.css",
        "assets/bg.png",
        "assets/img/i.png",
    }


def test_initial_load_counts_single_quoted_html_and_script_rendered_images(tmp_path: Path) -> None:
    (tmp_path / "assets").mkdir()
    (tmp_path / "index.html").write_text(
        "<script type=module src='/console/assets/a.js'></script><img src='/console/assets/h.webp'>"
    )
    (tmp_path / "assets" / "a.js").write_text('const u="/console/assets/i.webp",v="./j.webp";')
    for n in ("h.webp", "i.webp", "j.webp"):
        (tmp_path / "assets" / n).write_bytes(b"x")
    assert _initial_files(tmp_path) == {
        "index.html",
        "assets/a.js",
        "assets/h.webp",
        "assets/i.webp",
        "assets/j.webp",
    }


def test_initial_load_counts_script_images_with_a_query_string(tmp_path: Path) -> None:
    (tmp_path / "assets").mkdir()
    (tmp_path / "index.html").write_text('<script type=module src="/console/assets/a.js"></script>')
    (tmp_path / "assets" / "a.js").write_text('const u="/console/assets/k.webp?v=2";')
    (tmp_path / "assets" / "k.webp").write_bytes(b"x")
    assert _initial_files(tmp_path) == {"index.html", "assets/a.js", "assets/k.webp"}


def test_initial_load_counts_vite_preload_paths_and_document_relative_urls(tmp_path: Path) -> None:
    (tmp_path / "assets").mkdir()
    (tmp_path / "index.html").write_text(
        '<script type=module src="/console/assets/a.js"></script><img src="./assets/banner.webp">'
    )
    (tmp_path / "assets" / "a.js").write_text('const s="assets/s.css";')
    (tmp_path / "assets" / "s.css").write_text("x{}")
    (tmp_path / "assets" / "banner.webp").write_bytes(b"x")
    assert _initial_files(tmp_path) == {
        "index.html",
        "assets/a.js",
        "assets/s.css",
        "assets/banner.webp",
    }


def test_initial_load_counts_quoted_image_set_urls(tmp_path: Path) -> None:
    (tmp_path / "assets").mkdir()
    (tmp_path / "index.html").write_text('<link rel="stylesheet" href="/console/assets/a.css">')
    (tmp_path / "assets" / "a.css").write_text(
        "a{background:image-set(\"./i.png\" 1x, url(j.png) 2x)} b{background:image-set('k.png' 1x)}"
    )
    for n in ("i.png", "j.png", "k.png"):
        (tmp_path / "assets" / n).write_bytes(b"x")
    assert _initial_files(tmp_path) == {
        "index.html",
        "assets/a.css",
        "assets/i.png",
        "assets/j.png",
        "assets/k.png",
    }


def test_initial_load_excludes_lazy_chunks_and_their_dependency_table(tmp_path: Path) -> None:
    (tmp_path / "assets").mkdir()
    (tmp_path / "index.html").write_text('<script type=module src="/console/assets/a.js"></script>')
    (tmp_path / "assets" / "a.js").write_text(
        'const d=(m.f||(m.f=["assets/panel.js","assets/panel.css"]));'
        'btn.onclick=()=>import("./panel.js");'
    )
    (tmp_path / "assets" / "panel.js").write_text("export{}")
    (tmp_path / "assets" / "panel.css").write_text("x{}")
    assert _initial_files(tmp_path) == {"index.html", "assets/a.js"}
