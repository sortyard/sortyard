import { useState } from "react";
import type { Session } from "../shell/session";
import { Access } from "./Access";
import { ApiKeys } from "./ApiKeys";
import { Notifications } from "./Notifications";
import { Providers } from "./Providers";
import { Subscriptions } from "./Subscriptions";
import { Usage } from "./Usage";
import { Workflows } from "./Workflows";

// Settings: fixed, hand-built screens (I96), never agent-generated views.
const PAGES = [
  { id: "providers", label: "Providers" },
  { id: "subscriptions", label: "Subscriptions" },
  { id: "api-keys", label: "API keys" },
  { id: "workflows", label: "Workflows" },
  { id: "notifications", label: "Notifications" },
  { id: "access", label: "Access" },
  { id: "usage", label: "Usage" },
] as const;
type PageId = (typeof PAGES)[number]["id"];

export function Settings({ session }: { session: Session }) {
  const [page, setPage] = useState<PageId>("providers");
  return (
    <div className="flex flex-col gap-4">
      <h1 className="text-xl font-semibold">Settings</h1>
      <nav aria-label="Settings" className="flex flex-wrap gap-1 border-b border-slate-200 dark:border-slate-700">
        {PAGES.map((p) => (
          <button
            key={p.id}
            onClick={() => setPage(p.id)}
            aria-current={page === p.id ? "page" : undefined}
            className="-mb-px border-b-2 border-transparent px-3 py-1.5 text-sm aria-[current=page]:border-slate-900 aria-[current=page]:font-medium dark:aria-[current=page]:border-slate-100"
          >
            {p.label}
          </button>
        ))}
      </nav>
      {page === "providers" && <Providers session={session} />}
      {page === "subscriptions" && <Subscriptions session={session} />}
      {page === "api-keys" && <ApiKeys session={session} />}
      {page === "workflows" && <Workflows session={session} />}
      {page === "notifications" && <Notifications session={session} />}
      {page === "access" && <Access session={session} />}
      {page === "usage" && <Usage session={session} />}
    </div>
  );
}
