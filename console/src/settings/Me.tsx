import { Badge } from "../components/ui/badge";
import type { Session } from "../shell/session";

const BUTTON = "min-h-11 min-w-11 rounded border border-slate-300 px-3 py-1 text-left dark:border-slate-600";

export interface MeProps {
  session: Session;
  theme: "light" | "dark";
  onTheme: () => void;
  onSignOut: () => void;
}

/** Who is signed in, and what is theirs alone: the theme and signing out. In the top bar's Me menu
 * and on Settings > Me. */
export function Me({ session, theme, onTheme, onSignOut }: MeProps) {
  return (
    <>
      <div>
        Role: <Badge>{session.role}</Badge>
      </div>
      <div>
        Workspace: <span data-testid="workspace" className="break-all">{session.workspace_id}</span>
      </div>
      <button onClick={onTheme} className={BUTTON}>
        {theme === "dark" ? "Light theme" : "Dark theme"}
      </button>
      <button onClick={onSignOut} className={BUTTON}>
        Sign out
      </button>
    </>
  );
}
