import { act, cleanup, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";
import { App } from "../App";

const SESSION = {
  workspace_id: "ws-1",
  role: "admin",
  actor: { kind: "operator", id: "principal-1" },
  project_id: null,
  expires_at: "x",
};
const MINUTE = 60_000;

// The API with a person's cookie session (or a break-glass token's); `extend` answers each extension.
function mockApi(extend: () => Response, signedIn = true) {
  const extended: Record<string, string>[] = [];
  const fn = vi.fn(async (url: string, init?: RequestInit) => {
    if (url === "/v1/session/extend") {
      expect(init?.method).toBe("POST");
      extended.push(init?.headers as Record<string, string>);
      return extend();
    }
    if (url === "/v1/auth") return Response.json({ enabled: true, label: "Google" });
    if (url === "/v1/session") return signedIn ? Response.json(SESSION) : Response.json({}, { status: 401 });
    if (url === "/v1/auth/sign-out") return new Response(null, { status: 204 });
    if (/\/(item-projects|subscriptions)$/.test(url)) return Response.json({ items: [] });
    return Response.json({}, { status: 404 });
  });
  vi.stubGlobal("fetch", fn);
  return extended;
}

const pass = (ms: number) => act(() => vi.advanceTimersByTimeAsync(ms));

beforeEach(() => {
  sessionStorage.clear();
  vi.useFakeTimers();
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("an open console keeps its person signed in", () => {
  test("CASE 5: it extends at start and every 30 minutes, hidden or not", async () => {
    const extended = mockApi(() => Response.json({ expires_at: "y" }));
    render(<App />);
    await pass(1000);
    expect(screen.getByText("Sign out")).toBeTruthy();
    expect(extended).toHaveLength(1);
    expect(extended[0]["X-Sortyard-Console"]).toBe("principal-1");
    expect(extended[0].Authorization).toBeUndefined();
    await pass(28 * MINUTE);
    expect(extended).toHaveLength(1);
    await pass(2 * MINUTE);
    expect(extended).toHaveLength(2);
    vi.spyOn(document, "visibilityState", "get").mockReturnValue("hidden");
    document.dispatchEvent(new Event("visibilitychange"));
    await pass(60 * MINUTE);
    expect(extended).toHaveLength(4);
  });

  test("CASE 5: a failure shows nothing and is tried again at the next turn", async () => {
    const answers = [
      () => Response.json({ title: "Unauthorized" }, { status: 401 }),
      () => Response.json({ title: "Service Unavailable" }, { status: 503 }),
      () => {
        throw new TypeError("network");
      },
      () => Response.json({ expires_at: "y" }),
    ];
    const extended = mockApi(() => answers[extended.length - 1]());
    render(<App />);
    await pass(1000);
    for (let turn = 1; turn <= 4; turn++) {
      expect(extended).toHaveLength(turn);
      expect(screen.getByText("Sign out")).toBeTruthy();
      expect(screen.queryByRole("alert")).toBeNull();
      await pass(30 * MINUTE);
    }
  });

  test("a console with no session, a break-glass token or a signed-out person extends nothing", async () => {
    const none = mockApi(() => Response.json({}), false);
    render(<App />);
    await pass(31 * MINUTE);
    expect(none).toHaveLength(0);
    cleanup();

    sessionStorage.setItem("sortyard.token", "sy_secret");
    const token = mockApi(() => Response.json({}));
    render(<App />);
    await pass(31 * MINUTE);
    expect(screen.getByText("Sign out")).toBeTruthy();
    expect(token).toHaveLength(0);
    cleanup();

    sessionStorage.clear();
    const out = mockApi(() => Response.json({}));
    render(<App />);
    await pass(1000);
    act(() => screen.getByText("Sign out").click());
    await pass(1000);
    await pass(61 * MINUTE);
    expect(out).toHaveLength(1);
  });
});
