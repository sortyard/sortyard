// The Overview screen: an A2UI surface built here from the session and rendered by Surfaces
// against Sortyard's own catalog, so the shipped bundle renders A2UI (SY-DEC-023).
import { useMemo } from "react";
import { CATALOG_ID } from "../catalog/registry";
import { Surfaces } from "../catalog/Surfaces";
import type { Session } from "./session";

export function overviewMessages(session: Session): unknown[] {
  return [
    { version: "1.0", createSurface: { surfaceId: "overview", catalogId: CATALOG_ID } },
    {
      version: "1.0",
      updateComponents: {
        surfaceId: "overview",
        components: [
          { id: "root", component: "Column", children: ["title", "stats"] },
          { id: "title", component: "Heading", text: "Overview", level: 1 },
          { id: "stats", component: "Row", children: ["workspace", "role"] },
          { id: "workspace", component: "Card", child: "workspacestat" },
          { id: "workspacestat", component: "Stat", label: "Workspace", value: { "@path": "/workspace" } },
          { id: "role", component: "Card", child: "rolebadge" },
          { id: "rolebadge", component: "Badge", text: { "@path": "/role" }, tone: "info" },
        ],
      },
    },
    {
      version: "1.0",
      updateDataModel: { surfaceId: "overview", path: "/", value: { workspace: session.workspace_id, role: session.role } },
    },
  ];
}

export function Overview({ session }: { session: Session }) {
  const messages = useMemo(() => overviewMessages(session), [session]);
  return <Surfaces messages={messages} />;
}
