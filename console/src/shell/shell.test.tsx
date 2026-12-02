import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { App } from "../App";

const SESSION = { workspace_id: "ws-1", role: "operator", project_id: null, expires_at: "x" };

function mockApi(sessionStatus = 200, projectsStatus = 200) {
  const fn = vi.fn(async (url: string) => {
    if (url === "/v1/session") return new Response(JSON.stringify(SESSION), { status: sessionStatus });
    if (url.endsWith("/item-projects"))
      return new Response(JSON.stringify({ items: [{ project_id: "p1", counts: {} }] }), {
        status: projectsStatus,
      });
    return new Response("{}", { status: 404 });
  });
  vi.stubGlobal("fetch", fn);
  return fn;
}

beforeEach(() => {
  sessionStorage.clear();
  localStorage.clear();
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

async function signIn() {
  fireEvent.change(screen.getByLabelText("API token"), { target: { value: "sy_secret" } });
  fireEvent.click(screen.getByText("Sign in"));
}

test("a valid token reaches the shell with role and workspace; token only in sessionStorage", async () => {
  const fn = mockApi();
  render(<App />);
  await signIn();
  await screen.findByText("operator");
  expect(screen.getByTestId("workspace").textContent).toBe("ws-1");
  expect(sessionStorage.getItem("sortyard.token")).toBe("sy_secret");
  expect(JSON.stringify({ ...localStorage })).not.toContain("sy_secret");
  for (const [url] of fn.mock.calls) expect(String(url)).not.toContain("sy_secret");
  await screen.findByText("p1");
  fireEvent.change(screen.getByLabelText("Project"), { target: { value: "p1" } });
  expect(sessionStorage.getItem("sortyard.project")).toBe("p1");
  fireEvent.click(screen.getByText("Sign out"));
  expect(sessionStorage.getItem("sortyard.token")).toBeNull();
  await screen.findByText("Sign in to Sortyard");
});

test("a rejected token stays on sign-in", async () => {
  mockApi(401);
  render(<App />);
  await signIn();
  await screen.findByRole("alert");
  expect(sessionStorage.getItem("sortyard.token")).toBeNull();
});

test("a 401 on any call returns to sign-in", async () => {
  sessionStorage.setItem("sortyard.token", "sy_secret");
  mockApi(200, 401);
  render(<App />);
  await waitFor(() => expect(screen.getByText("Sign in to Sortyard")).toBeTruthy());
  expect(sessionStorage.getItem("sortyard.token")).toBeNull();
});
