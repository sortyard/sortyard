import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { App } from "../App";

// A contract-level fake of the three calls this screen makes (GET /v1/session, GET and PUT
// provider-config, as spec/openapi.json describes them), holding the configuration in memory.
const BASE = "/v1/workspaces/ws-1/provider-config";
const ACTOR = { kind: "operator", id: "op-admin" };

function defaults() {
  const entry = (stage: string, provider: string, model: string, effort: string | null) => ({
    stage,
    provider,
    model,
    effort,
    source: "default",
    applied: false,
    updated_by: null,
    updated_at: null,
  });
  return [
    entry("build", "claude", "opus", null),
    entry("fix", "claude", "opus", null),
    entry("review", "codex", "gpt-6.2-sol", "high"),
    entry("view", "claude", "opus", null),
  ];
}

let config = defaults();

function fakeApi(role: string, projectId: string | null = null, putStatus = 200) {
  const fn = vi.fn(async (url: string, init?: RequestInit) => {
    const auth = (init?.headers as Record<string, string> | undefined)?.Authorization;
    if (auth !== "Bearer sy_secret") return new Response("{}", { status: 401 });
    const method = init?.method ?? "GET";
    if (url === "/v1/session")
      return Response.json({ workspace_id: "ws-1", role, project_id: projectId, expires_at: "x" });
    if (url.endsWith("/item-projects")) return Response.json({ items: [] });
    if (url === BASE && method === "GET") return Response.json({ items: config });
    const m = url.match(/^\/v1\/workspaces\/ws-1\/provider-config\/(\w+)$/);
    if (m && method === "PUT") {
      if (role !== "admin" || projectId !== null)
        return Response.json(
          { type: "about:blank", title: "Forbidden", status: 403, detail: "admin only" },
          { status: 403 },
        );
      if (putStatus !== 200)
        return Response.json(
          { type: "about:blank", title: "Unprocessable", status: putStatus, detail: "model must be a non-empty token" },
          { status: putStatus },
        );
      const body = JSON.parse(String(init?.body));
      expect(Object.keys(body).sort()).toEqual(["effort", "model", "provider"]);
      const after = {
        stage: m[1],
        ...body,
        source: "stored",
        applied: false,
        updated_by: ACTOR,
        updated_at: "2026-12-03T12:00:00Z",
      };
      config = config.map((e) => (e.stage === m[1] ? after : e));
      return Response.json(after);
    }
    return new Response("{}", { status: 404 });
  });
  vi.stubGlobal("fetch", fn);
  return fn;
}

beforeEach(() => {
  sessionStorage.clear();
  localStorage.clear();
  sessionStorage.setItem("sortyard.token", "sy_secret");
  config = defaults();
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

async function openProviders() {
  render(<App />);
  fireEvent.click(await screen.findByRole("button", { name: "Settings" }));
  return screen.findByRole("region", { name: "Review" });
}

test("an admin changes review's model and effort and saves; a viewer sees the same values read-only", async () => {
  const fn = fakeApi("admin");
  const review = await openProviders();
  const r = within(review);
  expect(r.getByText("Policy default")).toBeTruthy();
  expect((r.getByLabelText("Provider") as HTMLSelectElement).value).toBe("codex");
  expect((r.getByLabelText("Model") as HTMLInputElement).value).toBe("gpt-6.2-sol");
  const save = r.getByRole("button", { name: "Save review" }) as HTMLButtonElement;
  expect(save.disabled).toBe(true); // nothing changed yet

  fireEvent.change(r.getByLabelText("Model"), { target: { value: "gpt-6.3" } });
  fireEvent.change(r.getByLabelText("Effort"), { target: { value: "medium" } });
  expect(save.disabled).toBe(false);
  fireEvent.click(save);

  const audit = await r.findByRole("status");
  expect(audit.textContent).toContain("Saved by operator op-admin");
  expect(audit.textContent).toContain("codex · gpt-6.2-sol · effort high → codex · gpt-6.3 · effort medium");
  expect(r.getByText("Set for this workspace")).toBeTruthy();
  const put = fn.mock.calls.find(([, init]) => init?.method === "PUT");
  expect(put?.[0]).toBe(`${BASE}/review`);
  expect(JSON.parse(String(put?.[1]?.body))).toEqual({ provider: "codex", model: "gpt-6.3", effort: "medium" });
  expect((put?.[1]?.headers as Record<string, string>).Authorization).toBe("Bearer sy_secret");
  // The other stages are untouched.
  expect(within(screen.getByRole("region", { name: "Build" })).getByText("Policy default")).toBeTruthy();

  // A viewer, signed in afresh, sees what the admin stored, with nothing to edit or save.
  cleanup();
  fakeApi("viewer");
  const seen = within(await openProviders());
  await waitFor(() => expect((seen.getByLabelText("Model") as HTMLInputElement).value).toBe("gpt-6.3"));
  expect((seen.getByLabelText("Effort") as HTMLSelectElement).value).toBe("medium");
  expect((seen.getByLabelText("Provider") as HTMLSelectElement).value).toBe("codex");
  expect(seen.getByText("Set for this workspace")).toBeTruthy();
  expect(seen.getByText(/Updated by operator op-admin/)).toBeTruthy();
  for (const field of ["Provider", "Model", "Effort"])
    expect((seen.getByLabelText(field) as HTMLInputElement).disabled).toBe(true);
  expect(screen.queryByRole("button", { name: /^Save/ })).toBeNull();
  expect(screen.getByText(/Only a workspace admin can change it/)).toBeTruthy();
});

test("an operator, and an admin token confined to a project, get it read-only", async () => {
  const fn = fakeApi("operator");
  await openProviders();
  expect(screen.queryByRole("button", { name: /^Save/ })).toBeNull();
  cleanup();
  fakeApi("admin", "p1");
  await openProviders();
  expect(screen.queryByRole("button", { name: /^Save/ })).toBeNull();
  expect(screen.getByText(/confined to a project/)).toBeTruthy();
  expect(fn.mock.calls.some(([, init]) => init?.method === "PUT")).toBe(false);
});

test("a refused save shows the API's reason and keeps the edit; an invalid model cannot be saved", async () => {
  fakeApi("admin", null, 422);
  const r = within(await openProviders());
  fireEvent.change(r.getByLabelText("Model"), { target: { value: "has space" } });
  expect((r.getByRole("button", { name: "Save review" }) as HTMLButtonElement).disabled).toBe(true);
  expect(r.getByText(/A model is letters, digits/)).toBeTruthy();
  fireEvent.change(r.getByLabelText("Model"), { target: { value: "gpt-x" } });
  fireEvent.click(r.getByRole("button", { name: "Save review" }));
  const alert = await r.findByRole("alert");
  expect(alert.textContent).toContain("Not saved (422): model must be a non-empty token");
  expect((r.getByLabelText("Model") as HTMLInputElement).value).toBe("gpt-x");
  expect(r.getByText("Policy default")).toBeTruthy();
});

test("a failed load offers Retry", async () => {
  let up = false;
  const inner = fakeApi("admin");
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init?: RequestInit) =>
      url === BASE && !up ? new Response("{}", { status: 503 }) : inner(url, init),
    ),
  );
  render(<App />);
  fireEvent.click(await screen.findByRole("button", { name: "Settings" }));
  await screen.findByText(/the provider configuration did not load/);
  up = true;
  fireEvent.click(screen.getByRole("button", { name: "Retry" }));
  await screen.findByRole("region", { name: "Review" });
});
