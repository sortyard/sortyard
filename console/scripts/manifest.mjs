// After `vite build`: write a .gz sibling (fflate, pure JS and pinned, so the bytes do not depend
// on the host Node's zlib or OS header byte) for every built file, then MANIFEST.json with the
// sha256 of every built file and source_digest (SY-DEC-023). tests/test_console_bundle.py
// recomputes both; keep sourceDigest() and its Python twin identical.
import { createHash } from "node:crypto";
import { execFileSync } from "node:child_process";
import { existsSync, readdirSync, readFileSync, statSync, writeFileSync } from "node:fs";
import { dirname, join, relative, sep } from "node:path";
import { fileURLToPath } from "node:url";
import { gzipSync } from "fflate";

const consoleDir = join(dirname(fileURLToPath(import.meta.url)), "..");
// SORTYARD_CONSOLE_OUT: build somewhere else (scripts/console-ci.sh rebuilds outside the checkout).
const staticDir =
  process.env.SORTYARD_CONSOLE_OUT ?? join(consoleDir, "..", "src", "sortyard", "console", "static");

const sha256 = (data) => createHash("sha256").update(data).digest("hex");

function walk(dir, skip = () => false) {
  const out = [];
  for (const name of readdirSync(dir).sort()) {
    const path = join(dir, name);
    if (skip(path)) continue;
    if (statSync(path).isDirectory()) out.push(...walk(path, skip));
    else out.push(path);
  }
  return out;
}

const rel = (base, path) => relative(base, path).split(sep).join("/");

const EXTERNAL = ["../spec/console-catalog.schema.json"];

// Sources: every file under console/ that git tracks or would add (ignored files such as .DS_Store and
// node_modules are not sources), package-lock.json included.
// Without git (the image build copies no .git): every file but node_modules/ (what
// console/.gitignore ignores) and .DS_Store, which is what git lists in a clean checkout, so the
// image's digest is the checkout's (ci.yml's image smoke compares them).
function sourceFiles() {
  try {
    return execFileSync("git", ["ls-files", "-z", "--cached", "--others", "--exclude-standard"], {
      cwd: consoleDir,
      maxBuffer: 1 << 28,
      stdio: ["ignore", "pipe", "ignore"],
    })
      .toString("utf8")
      .split("\0");
  } catch {
    const skip = (path) => /(^|[\\/])(node_modules|\.DS_Store)$/.test(path);
    return walk(consoleDir, skip).map((path) => rel(consoleDir, path));
  }
}

function sourceDigest() {
  const h = createHash("sha256");
  const listed = sourceFiles().filter((f) => f && existsSync(join(consoleDir, f)));
  const files = [...new Set(listed)].sort((a, b) => Buffer.compare(Buffer.from(a), Buffer.from(b))); // code point order, as pytest's sorted()
  // Inputs outside console/ the renderer imports (twin of EXTERNAL in tests/test_console_bundle.py).
  for (const f of [...files, ...EXTERNAL]) h.update(`${f}\0${sha256(readFileSync(join(consoleDir, f)))}\n`);
  return h.digest("hex");
}

// Third-party notices: the license text of every runtime dependency (and installed peer) the bundle ships, plus tailwindcss (MIT and
// Apache-2.0 require it to travel with copies). Each package's own LICENSE file, as installed.
function thirdPartyNotices() {
  const seen = new Map();
  const visit = (name) => {
    if (seen.has(name)) return;
    const dir = join(consoleDir, "node_modules", name);
    const pkg = JSON.parse(readFileSync(join(dir, "package.json"), "utf8"));
    const file = readdirSync(dir).find((f) => /^licen[sc]e(\.md|\.txt)?$/i.test(f));
    const text = file
      ? readFileSync(join(dir, file), "utf8").replace(/\r\n?/g, "\n").trim()
      : `No license file ships with the package; declared license: ${pkg.license}.`;
    seen.set(name, { version: pkg.version, license: pkg.license, text });
    for (const dep of Object.keys(pkg.dependencies ?? {})) visit(dep);
    // A peer dependency ships too when the package imports it (recharts bundles react-is into the
    // chart chunk), so every required peer is followed. An optional one (recharts' @types/react) is
    // not: it is only there when something else installs it, and it is not shipped code.
    for (const dep of Object.keys(pkg.peerDependencies ?? {})) {
      if (!pkg.peerDependenciesMeta?.[dep]?.optional) visit(dep);
    }
  };
  const root = JSON.parse(readFileSync(join(consoleDir, "package.json"), "utf8"));
  // tailwindcss is a dev dependency, but its generated stylesheet ships in the bundle (MIT).
  for (const name of [...Object.keys(root.dependencies), "tailwindcss"]) visit(name);
  return [...seen.entries()]
    .sort(([a], [b]) => (a < b ? -1 : 1))
    .map(([n, d]) => `${n} ${d.version} (${d.license})\n${"-".repeat(40)}\n${d.text}\n`)
    .join("\n\n");
}
// Source copied into console/src (not installed from npm), so thirdPartyNotices() cannot see it.
const SHADCN_NOTICE = `shadcn/ui (components copied into console/src/components/ui: Alert, Badge, Button, Card, Code Block, Collapsible, Input, Native Select, Table, Trace) (MIT)
${"-".repeat(40)}
MIT License

Copyright (c) 2023 shadcn

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
`;
// The chevron in console/src/components/ui/icons.tsx is Lucide's (ISC), whose icons derive in part
// from Feather (MIT); copied as an SVG path, so neither package is installed for thirdPartyNotices().
const LUCIDE_NOTICE = `Lucide (icon copied into console/src/components/ui/icons.tsx: chevron-right) (ISC; portions from Feather, MIT)
${"-".repeat(40)}
ISC License

Copyright (c) for portions of Lucide are held by Cole Bemis 2013-2022 as part of Feather (MIT). All other copyright (c) for Lucide are held by Lucide Contributors 2022.

Permission to use, copy, modify, and/or distribute this software for any
purpose with or without fee is hereby granted, provided that the above
copyright notice and this permission notice appear in all copies.

THE SOFTWARE IS PROVIDED "AS IS" AND THE AUTHOR DISCLAIMS ALL WARRANTIES
WITH REGARD TO THIS SOFTWARE INCLUDING ALL IMPLIED WARRANTIES OF
MERCHANTABILITY AND FITNESS. IN NO EVENT SHALL THE AUTHOR BE LIABLE FOR
ANY SPECIAL, DIRECT, INDIRECT, OR CONSEQUENTIAL DAMAGES OR ANY DAMAGES
WHATSOEVER RESULTING FROM LOSS OF USE, DATA OR PROFITS, WHETHER IN AN
ACTION OF CONTRACT, NEGLIGENCE OR OTHER TORTIOUS ACTION, ARISING OUT OF
OR IN CONNECTION WITH THE USE OR PERFORMANCE OF THIS SOFTWARE.

---

The MIT License (MIT) (for portions of Lucide derived from Feather)

Copyright (c) 2013-2022 Cole Bemis

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
`;
writeFileSync(
  join(staticDir, "THIRD-PARTY-NOTICES.txt"),
  `Third-party software in the Sortyard console bundle\n\n${thirdPartyNotices()}\n\n${SHADCN_NOTICE}\n\n${LUCIDE_NOTICE}`,
);

for (const path of walk(staticDir)) {
  if (path.endsWith(".gz") || rel(staticDir, path) === "MANIFEST.json") continue;
  writeFileSync(`${path}.gz`, gzipSync(readFileSync(path), { level: 9, mtime: 0 }));
}

const files = new Map();
for (const path of walk(staticDir)) {
  const name = rel(staticDir, path);
  if (name === "MANIFEST.json") continue;
  files.set(name, sha256(readFileSync(path)));
}
const manifest = { source_digest: sourceDigest(), files: Object.fromEntries(files) };
writeFileSync(join(staticDir, "MANIFEST.json"), `${JSON.stringify(manifest, null, 2)}\n`);
