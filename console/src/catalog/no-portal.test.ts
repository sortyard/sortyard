// The catalog renders into the container it is given: no portal and no shadow root, so the inert
// test's comparison of the container's DOM sees everything a component can put on the page.
import { readdirSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { expect, test } from "vitest";

test("nothing under console/src/catalog, subdirectories included, uses createPortal or attachShadow", () => {
  const dir = import.meta.dirname;
  const sources = (readdirSync(dir, { recursive: true }) as string[]).filter(
    (f) => /\.(tsx?|jsx?|mjs|cjs)$/.test(f) && f !== "no-portal.test.ts",
  );
  expect(sources.length).toBeGreaterThan(0);
  for (const f of sources) {
    const text = readFileSync(join(dir, f), "utf8");
    expect(text, f).not.toMatch(/createPortal|attachShadow/);
  }
});
