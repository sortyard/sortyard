// After `vite build`: write a .gz sibling (fflate, pure JS and pinned, so the bytes do not depend
// on the host Node's zlib or OS header byte) for every built file, then MANIFEST.json with the
// sha256 of every built file and source_digest (SY-DEC-023). tests/test_console_bundle.py
// recomputes both; keep sourceDigest() and its Python twin identical.
import { createHash } from "node:crypto";
import { readdirSync, readFileSync, statSync, writeFileSync } from "node:fs";
import { dirname, join, relative, sep } from "node:path";
import { fileURLToPath } from "node:url";
import { gzipSync } from "fflate";

const consoleDir = join(dirname(fileURLToPath(import.meta.url)), "..");
const staticDir = join(consoleDir, "..", "src", "sortyard", "console", "static");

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

// Sources: every file under console/ except node_modules, package-lock.json included.
function sourceDigest() {
  const h = createHash("sha256");
  const files = walk(consoleDir, (p) => rel(consoleDir, p) === "node_modules")
    .map((p) => rel(consoleDir, p))
    .sort();
  for (const f of files) h.update(`${f}\0${sha256(readFileSync(join(consoleDir, f)))}\n`);
  return h.digest("hex");
}

// Third-party notices: the license text of every runtime dependency the bundle ships, plus tailwindcss (MIT and
// Apache-2.0 require it to travel with copies). Each package's own LICENSE file, as installed.
function thirdPartyNotices() {
  const seen = new Map();
  const visit = (name) => {
    if (seen.has(name)) return;
    const dir = join(consoleDir, "node_modules", name);
    const pkg = JSON.parse(readFileSync(join(dir, "package.json"), "utf8"));
    const file = readdirSync(dir).find((f) => /^licen[sc]e(\.md|\.txt)?$/i.test(f));
    const text = file
      ? readFileSync(join(dir, file), "utf8").trim()
      : `No license file ships with the package; declared license: ${pkg.license}.`;
    seen.set(name, { version: pkg.version, license: pkg.license, text });
    for (const dep of Object.keys(pkg.dependencies ?? {})) visit(dep);
  };
  const root = JSON.parse(readFileSync(join(consoleDir, "package.json"), "utf8"));
  // tailwindcss is a dev dependency, but its generated stylesheet ships in the bundle (MIT).
  for (const name of [...Object.keys(root.dependencies), "tailwindcss"]) visit(name);
  return [...seen.entries()]
    .sort(([a], [b]) => (a < b ? -1 : 1))
    .map(([n, d]) => `${n} ${d.version} (${d.license})\n${"-".repeat(40)}\n${d.text}\n`)
    .join("\n\n");
}
writeFileSync(
  join(staticDir, "THIRD-PARTY-NOTICES.txt"),
  `Third-party software in the Sortyard console bundle\n\n${thirdPartyNotices()}`,
);

for (const path of walk(staticDir)) {
  if (path.endsWith(".gz") || path.endsWith("MANIFEST.json")) continue;
  writeFileSync(`${path}.gz`, gzipSync(readFileSync(path), { level: 9, mtime: 0 }));
}

const files = {};
for (const path of walk(staticDir)) {
  const name = rel(staticDir, path);
  if (name === "MANIFEST.json") continue;
  files[name] = sha256(readFileSync(path));
}
const manifest = { source_digest: sourceDigest(), files };
writeFileSync(join(staticDir, "MANIFEST.json"), `${JSON.stringify(manifest, null, 2)}\n`);
