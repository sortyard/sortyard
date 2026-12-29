import { canRead, getToken, type Session } from "../shell/session";

// The Settings pages, each at its own address (shell/routes.ts). `workspace` marks a page
// about the whole workspace, which a person confined to one
// project is not offered (its address still opens, read-only). `person` marks a page whose reads the
// API answers only for a person's own cookie session (session_required), never for an API token.
export const SETTINGS_PAGES = [
  { id: "providers", label: "Providers", workspace: true },
  { id: "subscriptions", label: "Subscriptions", workspace: true },
  { id: "api-keys", label: "API keys", workspace: true },
  { id: "workflows", label: "Workflows", workspace: false },
  { id: "notifications", label: "Notifications", workspace: false, person: true },
  { id: "access", label: "Access", workspace: false },
  { id: "usage", label: "Usage", workspace: false },
  { id: "me", label: "Me", workspace: false },
] as const;
export type SettingsPageId = (typeof SETTINGS_PAGES)[number]["id"];

/** The pages offered to this person. Me reads nothing, so every role has it. */
export const settingsPages = (session: Session) =>
  SETTINGS_PAGES.filter(
    (p) => p.id === "me" || (canRead(session) && (!p.workspace || session.project_id === null) && (!("person" in p) || getToken() === null)),
  );
