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


def _css_refs(text: str) -> list[str]:
    found = re.findall(r"url\(\s*['\"]?([^'\")\s]+)", text)
    found += re.findall(r"@import\s*['\"]([^'\"]+)", text)
    for iset in re.findall(r"image-set\(((?:[^()]|\([^()]*\))*)\)", text, re.I):
        iset = re.sub(r"\btype\([^)]*\)", "", iset, flags=re.I)  # format hints, not files
        found += re.findall(r"""['"]([^'"]+)['"]""", iset)
    return found


def _runs_at_once(text: str, m: re.Match[str]) -> bool:
    """An arrow-wrapped import() (`x(()=>import("./a.js"),deps).then(...)`, Vite's entry shape)
    is lazy unless the wrapping call is chained at once; `onclick=()=>import(..)` is lazy."""
    if re.search(
        r"\bawait\s+[\w$.]+\(\s*(?:\(\s*\)|[\w$]+)\s*=>\s*$",
        text[max(0, m.start() - 120) : m.start()],
    ):
        return True  # top-level await of the wrapper starts the download now
    return bool(re.match(r"\s*(?:,[^;{}]{0,300}?)?\)\s*\.then\(", text[m.end() : m.end() + 400]))


def _top_level_dynamic_imports(text: str) -> list[tuple[int, int]]:
    """Spans of import("...") calls outside any function body (brace depth 0): the module
    runs them on load, so their targets are initial load. Calls inside functions are lazy."""
    spans, depth, i, quote = [], 0, 0, ""
    call = re.compile(r"""import\(\s*["'`][^"'`]*["'`]\s*\)""")
    while i < len(text):
        c = text[i]
        if quote:
            if c == "\\":
                i += 1
            elif c == quote:
                quote = ""
        elif c in "\"'`":
            m = call.match(text, i - 7) if text[max(0, i - 7) : i].endswith("import(") else None
            if (
                m
                and depth == 0
                and (not text[: m.start()].endswith("=>") or _runs_at_once(text, m))
            ):
                spans.append(m.span())
                i = m.end() - 1
            else:
                quote = c
        elif c == "{":
            depth += 1
        elif c == "}":
            depth = max(0, depth - 1)
        i += 1
    return spans


def _initial_files(static: Path) -> set[str]:
    """index.html plus everything it loads, transitively: stylesheet url()/@import and static JS
    imports, resolved against the referencing file. import() inside a function is lazy; at module
    top level it runs on load and counts."""
    html = (static / "index.html").read_text()
    pending = []
    attr = re.compile(
        r"""\b(src|href|srcset|imagesrcset|poster|data|content)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'>]+))""",
        re.I,
    )
    tag = re.compile(r"""<([a-zA-Z][\w-]*)((?:"[^"]*"|'[^']*'|[^>"'])*)>""")
    not_loaded = re.compile(
        r"canonical|alternate|next|prev|author|help|license|search|prefetch|prerender", re.I
    )
    for t in tag.finditer(html):
        name_, attrs = t.group(1).lower(), t.group(2)
        rel = re.search(r"""\brel\s*=\s*["']?([^"'>]*)""", attrs, re.I)
        for m in attr.finditer(attrs):
            kind = m.group(1).lower()
            # navigation links are requested only when followed
            if kind == "href" and (name_ != "link" or (rel and not_loaded.search(rel.group(1)))):
                continue
            value = m.group(2) or m.group(3) or m.group(4) or ""
            parts = value.split(",") if kind.endswith("srcset") else [value]
            for part in parts:
                url = part.split()[0] if part.split() else ""
                if url.startswith("/console/"):
                    pending.append(url[len("/console/") :])
                elif (
                    url
                    and kind != "content"
                    and not re.match(r"(?:data:|[a-z][a-z0-9+.-]*:|//|/|#)", url, re.I)
                ):
                    # document-relative: index.html is served at /console/
                    pending.append(posixpath.normpath(url))
    # inline CSS: <style> blocks and style="" attributes; the document is served at /console/
    inline = re.findall(r"<style\b[^>]*>(.*?)</style>", html, re.I | re.S)
    inline += [
        a or b for a, b in re.findall(r"""\bstyle\s*=\s*(?:"([^"]*)"|'([^']*)')""", html, re.I)
    ]
    for ref in (r for t in inline for r in _css_refs(t)):
        if ref.startswith("/console/"):
            pending.append(ref[len("/console/") :])
        elif not re.match(r"(?:data:|[a-z][a-z0-9+.-]*:|//|/|#)", ref, re.I):
            pending.append(posixpath.normpath(ref))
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
            found = _css_refs(text)
        else:
            found = re.findall(r"""(?:\bfrom|\bimport)\s*['"]([^'"]+)['"]""", text)
            eager = _top_level_dynamic_imports(text)
            for a, b in eager:
                found += re.findall(r"""["']([^"']+)["']""", text[a:b])
            # assets the entry script renders: string literals naming a file in the bundle, but
            # not lazy chunks: dynamic import() targets and Vite's dependency table for them
            lazy = text
            # Vite's dependency arrays follow each wrapped import(): only the eager calls' count
            table_m = re.search(r"\.f\s*=\s*\[([^\]]*)\]", text)
            table = re.findall(r"""["']([^"']+)["']""", table_m.group(1)) if table_m else []
            deps_re = re.compile(r"\s*\)?\s*,\s*(?:__vite__mapDeps\(\[([\d,\s]*)\]\)|\[([^\]]*)\])")
            deps: list[str] = []
            for _a, b in eager:
                d = deps_re.match(text, b)
                if d and d.group(1) is not None:
                    deps += [
                        table[int(i)] for i in re.findall(r"\d+", d.group(1)) if int(i) < len(table)
                    ]
                elif d:
                    deps += re.findall(r"""["']([^"']+)["']""", d.group(2))
            for a, b in reversed(eager):
                lazy = lazy[:a] + lazy[b:]  # counted above as imports
            lazy = re.sub(
                r"""\bimport\(\s*["'`][^"'`]*["'`]\s*\)(?:\s*\)?\s*,\s*(?:__vite__mapDeps\(\[[\d,\s]*\]\)|\[[^\]]*\]))?""",
                "import()",
                lazy,
            )
            lazy = re.sub(r"\b[\w$]+\.f\s*=\s*\[[^\]]*\]", "", lazy)
            lits = re.findall(
                r"""["'`]([^"'`\s]+\.[A-Za-z0-9]{2,5}(?:[?#][^"'`\s]*)?)["'`]""", lazy
            )
            for lit in lits + deps:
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


def test_initial_load_counts_a_vite_wrapped_import_chained_at_once(tmp_path: Path) -> None:
    (tmp_path / "assets").mkdir()
    (tmp_path / "index.html").write_text('<script type=module src="/console/assets/a.js"></script>')
    (tmp_path / "assets" / "a.js").write_text(
        'P(()=>import("./page.js"),__vite__mapDeps([0])).then(m=>m.mount());'
    )
    (tmp_path / "assets" / "page.js").write_text("export const mount=()=>{};")
    assert _initial_files(tmp_path) == {"index.html", "assets/a.js", "assets/page.js"}


def test_initial_load_counts_inline_css_urls(tmp_path: Path) -> None:
    (tmp_path / "assets").mkdir()
    (tmp_path / "index.html").write_text(
        "<style>body{background:url(/console/assets/a.png)}</style>"
        '<i style="background:url(b.png)">'
    )
    for n in ("a.png", "b.png"):
        (tmp_path / "assets" / n).write_bytes(b"x")
    (tmp_path / "b.png").write_bytes(b"x")
    assert _initial_files(tmp_path) == {"index.html", "assets/a.png", "b.png"}


def test_initial_load_counts_a_chunk_the_entry_imports_at_once(tmp_path: Path) -> None:
    (tmp_path / "assets").mkdir()
    (tmp_path / "index.html").write_text('<script type=module src="/console/assets/a.js"></script>')
    (tmp_path / "assets" / "a.js").write_text(
        'import("./page.js").then(m=>m.mount());function f(){return import("./lazy.js")}'
    )
    (tmp_path / "assets" / "page.js").write_text("export const mount=()=>{};")
    (tmp_path / "assets" / "lazy.js").write_text("x")
    assert _initial_files(tmp_path) == {"index.html", "assets/a.js", "assets/page.js"}


def test_initial_load_ignores_image_set_format_hints(tmp_path: Path) -> None:
    (tmp_path / "assets").mkdir()
    (tmp_path / "index.html").write_text('<link rel="stylesheet" href="/console/assets/a.css">')
    (tmp_path / "assets" / "a.css").write_text(
        'a{background:image-set("i.webp" type("image/webp") 1x)}'
    )
    (tmp_path / "assets" / "i.webp").write_bytes(b"x")
    assert _initial_files(tmp_path) == {"index.html", "assets/a.css", "assets/i.webp"}


def _site(tmp_path: Path, html: str, entry: str, files: dict[str, bytes]) -> set[str]:
    (tmp_path / "assets").mkdir()
    (tmp_path / "index.html").write_text(html)
    (tmp_path / "assets" / "entry.js").write_text(entry)
    for n, b in files.items():
        (tmp_path / "assets" / n).write_bytes(b)
    return _initial_files(tmp_path)


_SCRIPT = '<script type="module" src="/console/assets/entry.js"></script>'


def test_initial_load_counts_a_top_level_await_of_a_wrapped_import(tmp_path: Path) -> None:
    entry = 'const m=await x(()=>import("./big.js"),["assets/big.js"]);'
    got = _site(tmp_path, _SCRIPT, entry, {"big.js": b"x"})
    assert "assets/big.js" in got


def test_initial_load_charges_only_eager_imports_their_vite_deps(tmp_path: Path) -> None:
    entry = (
        'function __vite__mapDeps(i,m=__vite__mapDeps,d=(m.f||(m.f=["assets/a.js","assets/b.js"])))'
        "{return i.map(i=>d[i])}"
        'await x(()=>import("./a.js"),__vite__mapDeps([0]));'
        'onclick=()=>x(()=>import("./b.js"),__vite__mapDeps([1]));'
    )
    got = _site(tmp_path, _SCRIPT, entry, {"a.js": b"x", "b.js": b"x"})
    assert "assets/a.js" in got and "assets/b.js" not in got


def test_initial_load_ignores_navigation_links(tmp_path: Path) -> None:
    html = _SCRIPT + '<a href="/console/views">views</a><link rel="canonical" href="/console/">'
    assert _site(tmp_path, html, "1;", {}) == {"index.html", "assets/entry.js"}
