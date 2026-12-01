// After `vite build`: write a .gz sibling for every built file, then MANIFEST.json with the
// sha256 of every built file and source_digest (SY-DEC-023). tests/test_console_bundle.py
// recomputes both; keep sourceDigest() and its Python twin identical.
import { createHash } from "node:crypto";
import { readdirSync, readFileSync, statSync, writeFileSync } from "node:fs";
import { dirname, join, relative, sep } from "node:path";
import { fileURLToPath } from "node:url";
import { gzipSync } from "node:zlib";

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

for (const path of walk(staticDir)) {
  if (path.endsWith(".gz") || path.endsWith("MANIFEST.json")) continue;
  writeFileSync(`${path}.gz`, gzipSync(readFileSync(path), { level: 9 }));
}

const files = {};
for (const path of walk(staticDir)) {
  const name = rel(staticDir, path);
  if (name === "MANIFEST.json") continue;
  files[name] = sha256(readFileSync(path));
}
const manifest = { source_digest: sourceDigest(), files };
writeFileSync(join(staticDir, "MANIFEST.json"), `${JSON.stringify(manifest, null, 2)}\n`);
