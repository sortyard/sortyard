// The console's runtime validator against spec/console-catalog.schema.json: spec/console-catalog.cases.json
// lists components, each valid or not; tests/test_console_catalog.py runs the same table through
// jsonschema, and the two must give the same answer (name-only parity is not enough).
import { describe, expect, test } from "vitest";
import cases from "../../../spec/console-catalog.cases.json";
import { isValidComponent } from "./components";

describe("the cases table", () => {
  test.each(cases.cases.map((c, i) => [i, JSON.stringify(c.component), c] as const))("%i %s", (_i, _s, c) => {
    expect(isValidComponent(c.component)).toBe(c.valid);
  });
});
