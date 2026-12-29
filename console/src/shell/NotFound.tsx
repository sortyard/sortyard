import type { ReactNode } from "react";
import { cn } from "../lib";
import { lastPage } from "./session";
import { screenPath } from "./routes";
import { Mark } from "./Unavailable";

/** A link to an address of the console, opened in place unless the person asks for a new tab. */
export function PageLink({ path, onOpen, children, current = false, className }: {
  path: string;
  onOpen: (path: string) => void;
  children: ReactNode;
  /** The link is to the page open now. */
  current?: boolean;
  className?: string;
}) {
  return (
    <a
      href={path}
      aria-current={current ? "page" : undefined}
      onClick={(e) => {
        if (e.metaKey || e.ctrlKey || e.shiftKey) return;
        e.preventDefault();
        onOpen(path);
      }}
      className={cn("inline-flex min-h-11 min-w-11 items-center underline", className)}
    >
      {children}
    </a>
  );
}

/** An address that names nothing: a screen of its own, without the frame, that reads nothing. It
 * leads to Home and to the last page this tab showed. */
export function NotFound({ onOpen, viewsUnread }: {
  onOpen: (path: string) => void;
  /** The role may not list the saved views, so the address may still be one of theirs: it says so. */
  viewsUnread: boolean;
}) {
  const last = lastPage();
  const home = screenPath("overview");
  return (
    <main className="flex min-h-dvh items-center justify-center bg-slate-50 p-6 text-slate-900 dark:bg-slate-900 dark:text-slate-100">
      <div role="status" className="flex flex-col items-start gap-2">
        <Mark />
        <h1 className="text-xl font-semibold">There is no page at this address.</h1>
        {viewsUnread && <p>If it is a saved view, your role does not open it.</p>}
        <PageLink path={home} onOpen={onOpen}>Go to Home</PageLink>
        {last !== null && last !== home && last !== "/console/" && (
          <PageLink path={last} onOpen={onOpen}>Go to the last page you visited</PageLink>
        )}
      </div>
    </main>
  );
}
