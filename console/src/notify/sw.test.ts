import { afterEach, expect, test, vi } from "vitest";
import { install, type NotificationClickLike, type PushEventLike, type ShownOptions, type WorkerScope } from "./sw";

// CASE 10 (sy-notify-webpush-v2): the service worker shows only the payload's text, one action per
// entry, makes no request, and opens the clicked action's link through clients.openWindow.

const MESSAGE = {
  text: "A Sortyard item needs your answer",
  workspace: "acme",
  actions: [
    { label: "Retry", link: "https://sortyard.example/console/notify/n-1?answer=retry" },
    { label: "Stop", link: "https://sortyard.example/console/notify/n-1?answer=stop" },
  ],
};

function worker() {
  const listeners: Record<string, (event: never) => void> = {};
  const shown: { title: string; options: ShownOptions }[] = [];
  const opened: string[] = [];
  const scope: WorkerScope = {
    location: { origin: "https://sortyard.example" },
    registration: {
      showNotification: async (title, options) => {
        shown.push({ title, options });
      },
    },
    clients: {
      openWindow: async (url) => {
        opened.push(url);
        return null;
      },
    },
    addEventListener: (type: string, listener: (event: never) => void) => {
      listeners[type] = listener;
    },
  };
  install(scope);
  const dispatch = async (type: string, event: object) => {
    const waits: Promise<unknown>[] = [];
    listeners[type]({ ...event, waitUntil: (p: Promise<unknown>) => waits.push(p) } as never);
    await Promise.all(waits);
  };
  return { shown, opened, dispatch };
}

const push = (payload: unknown): Omit<PushEventLike, "waitUntil"> => ({
  data: { json: () => JSON.parse(JSON.stringify(payload)), text: () => JSON.stringify(payload) },
});

afterEach(() => vi.unstubAllGlobals());

test("a push shows the payload's text with one action per entry and makes no request", async () => {
  const fetch = vi.fn();
  vi.stubGlobal("fetch", fetch);
  const w = worker();

  await w.dispatch("push", push({ ...MESSAGE, title: "Ship it", question: "Retry?" }));

  expect(w.shown).toHaveLength(1);
  const [{ title, options }] = w.shown;
  expect(title).toBe(MESSAGE.text);
  expect(options.actions).toEqual([
    { action: "0", title: "Retry" },
    { action: "1", title: "Stop" },
  ]);
  // Only the payload's text is shown: the workspace stays in the payload.
  expect(options).not.toHaveProperty("body");
  expect(JSON.stringify(w.shown)).not.toContain("acme");
  expect(JSON.stringify(w.shown)).not.toContain("Ship it");
  expect(JSON.stringify(w.shown)).not.toContain("Retry?");
  expect(fetch).toHaveBeenCalledTimes(0);
  expect(w.opened).toEqual([]);
});

test("a click on an action opens that action's link through clients.openWindow", async () => {
  const w = worker();
  await w.dispatch("push", push(MESSAGE));
  const close = vi.fn();
  const click = (action: string): Omit<NotificationClickLike, "waitUntil"> => ({
    action,
    notification: { data: w.shown[0].options.data, close },
  });

  await w.dispatch("notificationclick", click("1"));
  expect(w.opened).toEqual([MESSAGE.actions[1].link]);

  await w.dispatch("notificationclick", click("0"));
  expect(w.opened).toEqual([MESSAGE.actions[1].link, MESSAGE.actions[0].link]);
  expect(close).toHaveBeenCalledTimes(2);
});

test("a click naming no action opens nothing, and a non-http link is never offered", async () => {
  const w = worker();
  await w.dispatch("push", push({ ...MESSAGE, actions: [{ label: "Bad", link: "javascript:alert(1)" }] }));
  expect(w.shown[0].options.actions).toEqual([]);
  await w.dispatch("notificationclick", { action: "", notification: { data: w.shown[0].options.data, close: () => {} } });
  await w.dispatch("notificationclick", { action: "0", notification: { data: w.shown[0].options.data, close: () => {} } });
  expect(w.opened).toEqual([]);
});

test("a push with no readable payload still shows only the content-free text", async () => {
  const w = worker();
  await w.dispatch("push", { data: null });
  expect(w.shown).toEqual([{ title: MESSAGE.text, options: { data: { links: [] }, actions: [] } }]);
});

test("an origin-relative console link is resolved against the worker's origin and keeps its answer", async () => {
  const w = worker();
  await w.dispatch(
    "push",
    push({
      ...MESSAGE,
      actions: [
        { label: "Retry", link: "/notify/n-1?answer=retry" },
        { label: "Stop", link: "/notify/n-1?answer=stop" },
      ],
    }),
  );
  expect(w.shown[0].options.actions).toEqual([
    { action: "0", title: "Retry" },
    { action: "1", title: "Stop" },
  ]);
  const click = (action: string) => ({ action, notification: { data: w.shown[0].options.data, close: () => {} } });
  await w.dispatch("notificationclick", click("0"));
  await w.dispatch("notificationclick", click("1"));
  expect(w.opened).toEqual([
    "https://sortyard.example/notify/n-1?answer=retry",
    "https://sortyard.example/notify/n-1?answer=stop",
  ]);
});
