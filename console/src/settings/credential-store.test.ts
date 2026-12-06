import { expect, test } from "vitest";
import { slugifyCredentialName } from "./credential-store";

// The console mirror of slots.slugify in the API: the same typed names slugify the
// same way, so the name the page promises ("Will be stored as: ...") is the name the
// API stores.
test("a typed credential name is slugified, never refused for its shape", () => {
  const cases: Record<string, string> = {
    Hessian: "hessian",
    "My Team_2": "my-team-2",
    "  spaced   out ": "spaced-out",
    "Héllo, World!": "hllo-world",
    "--lead--trail--": "lead-trail",
    "team-b": "team-b",
    "team--blue": "team--blue",
    "a\u0085b": "ab",
    "a\ufeffb": "a-b",
    "a\u00a0b": "a-b",
    ["a".repeat(45)]: "a".repeat(40),
    ["ab-".repeat(15)]: Array(13).fill("ab").join("-"),
    "!!!": "",
    "": "",
    ___: "",
  };
  for (const [typed, expected] of Object.entries(cases)) {
    expect(slugifyCredentialName(typed), typed).toBe(expected);
    expect(slugifyCredentialName(expected), typed).toBe(expected);
  }
});
