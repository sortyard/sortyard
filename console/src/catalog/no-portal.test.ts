// The catalog renders into the container it is given: no portal and no shadow root, so the inert
// test's comparison of the container's DOM sees everything a component can put on the page.
// This is a tripwire for the names written literally, plus their \u escapes. A name assembled at run
// time, or spelled across a JavaScript line continuation (a backslash-newline) inside one string
// literal, is out of its scope: the guarantee is that model text renders only as a React text node
// through text.tsx, which the inert DOM test checks.
import { readdirSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { expect, test } from "vitest";

test("nothing under console/src/catalog, subdirectories included, uses createPortal or attachShadow", () => {
  const dir = import.meta.dirname;
  const sources = (readdirSync(dir, { recursive: true }) as string[]).filter(
    (f) => /\.([cm]?[tj]sx?)$/.test(f) && f !== "no-portal.test.ts",
  );
  expect(sources.length).toBeGreaterThan(0);
  for (const f of sources) {
    const text = readFileSync(join(dir, f), "utf8");
    // Read `\u0061ttachShadow`, `\u{61}ttachShadow` and `\x61` spellings as the engine does.
    const decoded = text
      .replace(/\\u\{([0-9a-fA-F]+)\}/g, (_, h) => String.fromCodePoint(parseInt(h, 16)))
      .replace(/\\u([0-9a-fA-F]{4})|\\x([0-9a-fA-F]{2})/g, (_, a, b) => String.fromCharCode(parseInt(a ?? b, 16)));
    expect(decoded, f).not.toMatch(/createPortal|attachShadow/);
    expect(text, f).not.toMatch(/createPortal|attachShadow/);
  }
});
