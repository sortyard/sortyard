import type { Session } from "../shell/session";

// The Settings pages, each at its own address: /console/settings/<id>. `workspace` marks a page
// about the whole workspace, which a person confined to one
// project is not offered (its address still opens, read-only).
export const SETTINGS_PAGES = [
  { id: "providers", label: "Providers", workspace: true },
  { id: "subscriptions", label: "Subscriptions", workspace: true },
  { id: "api-keys", label: "API keys", workspace: true },
  { id: "workflows", label: "Workflows", workspace: false },
  { id: "notifications", label: "Notifications", workspace: false },
  { id: "access", label: "Access", workspace: false },
  { id: "usage", label: "Usage", workspace: false },
] as const;
export type SettingsPageId = (typeof SETTINGS_PAGES)[number]["id"];

export const settingsPages = (session: Session) => SETTINGS_PAGES.filter((p) => !p.workspace || session.project_id === null);
