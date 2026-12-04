// Writes src/views/get-operations.json: every GET operation of spec/openapi.json a viewer may call
// (x-sortyard-roles; the API's view validator holds bindings to the same rule), operationId to path
// template. Admin- or operator-only GETs (the sign-in polls, which write sign-in state and
// credentials) are left out, so a stored view is never read through them. The view runtime reads it to turn a binding's operation into the one URL it reads,
// and nothing else (a binding naming no GET operation is never called). `--check` exits 1 when the
// file differs from the spec; src/views/operations.test.ts runs the same comparison.
import { readFileSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const consoleDir = join(dirname(fileURLToPath(import.meta.url)), "..");

export function getOperations(openapi) {
  const out = {};
  for (const [path, item] of Object.entries(openapi.paths)) {
    if (item.get?.operationId && item.get["x-sortyard-roles"]?.includes("viewer")) out[item.get.operationId] = path;
  }
  return Object.fromEntries(Object.entries(out).sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0)));
}

export const render = (openapi) => JSON.stringify(getOperations(openapi), null, 1) + "\n";

if (process.argv[1] && fileURLToPath(import.meta.url) === process.argv[1]) {
  const openapi = JSON.parse(readFileSync(join(consoleDir, "../spec/openapi.json"), "utf8"));
  const target = join(consoleDir, "src/views/get-operations.json");
  const text = render(openapi);
  if (process.argv.includes("--check")) {
    if (readFileSync(target, "utf8") !== text) {
      console.error("src/views/get-operations.json differs from spec/openapi.json: run node scripts/operations.mjs");
      process.exit(1);
    }
  } else writeFileSync(target, text);
}
