import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { App } from "../App";

const SESSION = {
  workspace_id: "ws-estate",
  role: "admin",
  actor: { kind: "operator", id: "principal-1" },
  project_id: null,
  expires_at: "x",
};

// The API as the browser sees it after an identity-provider sign-in: the session is a cookie the
// console never reads, so a request with no Authorization header is the signed-in person.
function mockApi({ provider = true, signedIn = false, signOutStatus = 204, authStalls = false } = {}) {
  let session = signedIn;
  const fn = vi.fn(async (url: string, init?: RequestInit) => {
    const headers = (init?.headers ?? {}) as Record<string, string>;
    if (url === "/v1/auth" && authStalls) return new Promise<Response>(() => {});
    if (url === "/v1/auth")
      return new Response(JSON.stringify({ enabled: provider, label: provider ? "Google" : null }), { status: 200 });
    if (url === "/v1/auth/sign-out") {
      if (signOutStatus !== 204) return new Response("{}", { status: signOutStatus });
      session = false;
      return new Response(null, { status: 204 });
    }
    if (headers.Authorization !== undefined || !session) return new Response("{}", { status: 401 });
    if (url === "/v1/session") return new Response(JSON.stringify(SESSION), { status: 200 });
    if (url.endsWith("/item-projects"))
      return new Response(JSON.stringify({ items: [{ project_id: "p1", counts: {} }] }), { status: 200 });
    return new Response("{}", { status: 404 });
  });
  vi.stubGlobal("fetch", fn);
  return fn;
}

beforeEach(() => {
  sessionStorage.clear();
  window.history.replaceState(null, "", "/console/");
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

test("the sign-in screen offers the identity provider; the token field is break-glass only", async () => {
  mockApi();
  render(<App />);
  const button = await screen.findByText("Sign in with Google");
  const form = button.closest("form");
  expect(form?.getAttribute("method")).toBe("post");
  expect(form?.getAttribute("action")).toBe("/v1/auth/start");
  expect(screen.queryByLabelText("API token")).toBeNull();
  expect(screen.queryByRole("alert")).toBeNull(); // no session yet is not an error
  fireEvent.click(screen.getByText("Break-glass: sign in with an API token"));
  expect(screen.getByLabelText("API token")).toBeTruthy();
});

test("a claim code is optional, behind a link, on the same sign-in", async () => {
  mockApi();
  render(<App />);
  fireEvent.click(await screen.findByText("I have an owner claim code"));
  const field = screen.getByLabelText("Owner claim code") as HTMLInputElement;
  expect(field.name).toBe("claim");
  expect(field.closest("form")?.getAttribute("action")).toBe("/v1/auth/start");
});

test("a sign-in waiting on another account's owner claim says so, without the address", async () => {
  mockApi();
  window.history.replaceState(null, "", "/console/?sign_in_error=owner_pending");
  render(<App />);
  const alert = await screen.findByRole("alert");
  expect(alert.textContent).toBe("This workspace is waiting for its owner to sign in with a different account.");
});

test("with no identity provider configured, the token field is shown", async () => {
  mockApi({ provider: false });
  render(<App />);
  await screen.findByLabelText("API token");
  expect(screen.queryByText(/Sign in with/)).toBeNull();
  expect(screen.getByText(/No identity provider is configured/)).toBeTruthy();
});

test("the session cookie signs in: no token is kept, calls name the checked principal", async () => {
  const fn = mockApi({ signedIn: true });
  render(<App />);
  await screen.findByText("p1");
  expect(screen.getByTestId("workspace").textContent).toBe("ws-estate");
  expect(sessionStorage.getItem("sortyard.token")).toBeNull();
  const calls = fn.mock.calls.filter(([url]) => String(url) !== "/v1/auth");
  const header = (init?: RequestInit) => (init?.headers as Record<string, string>)["X-Sortyard-Console"];
  for (const [, init] of calls) expect((init?.headers as Record<string, string>).Authorization).toBeUndefined();
  // The startup check is sent before the console knows whose session it holds; then its actor.
  expect(header(calls[0][1])).toBe("1");
  expect(header(calls[calls.length - 1][1])).toBe("principal-1");
  fireEvent.click(screen.getByText("Sign out"));
  await screen.findByText("Sign in with Google");
  expect(fn.mock.calls.some(([url, init]) => url === "/v1/auth/sign-out" && init?.method === "POST")).toBe(true);
});

test("a refused sign-in is explained, and the reason leaves the address", async () => {
  mockApi();
  window.history.replaceState(null, "", "/console/?sign_in_error=second_factor_missing#work");
  render(<App />);
  const alert = await screen.findByRole("alert");
  expect(alert.textContent).toContain("second factor");
  await waitFor(() => expect(window.location.search).toBe(""));
  expect(window.location.hash).toBe("#work");
});

test("an unknown or malformed reason is shown as a plain refusal", async () => {
  mockApi();
  window.history.replaceState(null, "", "/console/?sign_in_error=%3Cscript%3E");
  render(<App />);
  const alert = await screen.findByRole("alert");
  expect(alert.textContent).toBe("The sign-in was refused (refused). Try again.");
});

test("a sign-out the API did not confirm does not claim to be signed out", async () => {
  const fn = mockApi({ signedIn: true, signOutStatus: 503 });
  render(<App />);
  await screen.findByText("p1");
  fireEvent.click(screen.getByText("Sign out"));
  await screen.findByText("Sortyard is not answering.");
  expect(screen.queryByText("Sign in with Google")).toBeNull();
  expect(fn.mock.calls.some(([url]) => url === "/v1/auth/sign-out")).toBe(true);
});

test("break-glass stays reachable while the console asks whether a provider is configured", async () => {
  mockApi({ authStalls: true });
  render(<App />);
  fireEvent.click(await screen.findByText("Break-glass: sign in with an API token"));
  expect(screen.getByLabelText("API token")).toBeTruthy();
});
