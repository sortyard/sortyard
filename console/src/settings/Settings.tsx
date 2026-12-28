import { Access } from "./Access";
import { ApiKeys } from "./ApiKeys";
import { Me, type MeProps } from "./Me";
import { Notifications } from "./Notifications";
import { settingsPages, type SettingsPageId } from "./pages";
import { Providers } from "./Providers";
import { Subscriptions } from "./Subscriptions";
import { Usage } from "./Usage";
import { Workflows } from "./Workflows";

// Settings: fixed, hand-built screens (I96), never agent-generated views. The address names the
// page; the shell opens another through onPage. A page not offered to this person still opens at
// its address, where it says what they may do.
export function Settings({ page, onPage, ...me }: MeProps & { page: SettingsPageId; onPage: (id: SettingsPageId) => void }) {
  const { session } = me;
  const pages = settingsPages(session);
  return (
    <div className="flex flex-col gap-4">
      <h1 className="text-xl font-semibold">Settings</h1>
      <nav aria-label="Settings" className="flex flex-wrap gap-1 border-b border-slate-200 dark:border-slate-700">
        {pages.map((p) => (
          <button
            key={p.id}
            onClick={() => onPage(p.id)}
            aria-current={page === p.id ? "page" : undefined}
            className="-mb-px min-h-11 min-w-11 border-b-2 border-transparent px-3 py-1.5 text-sm aria-[current=page]:border-slate-900 aria-[current=page]:font-medium dark:aria-[current=page]:border-slate-100"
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
      {page === "me" && (
        <section aria-label="Me" className="flex max-w-md flex-col gap-2">
          <h2 className="text-lg font-semibold">Me</h2>
          <Me {...me} />
        </section>
      )}
    </div>
  );
}
