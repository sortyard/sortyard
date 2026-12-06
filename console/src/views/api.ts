// listViews and getView: the two reads the console makes about views (src/sortyard/api/views.py).
import { apiGet } from "../shell/session";

export interface Binding {
  path: string;
  operation: string;
  params?: Record<string, string | number>;
  refresh_seconds?: number;
}
export interface ViewSpec {
  route: string;
  a2ui: unknown[];
  bindings?: Binding[];
}
export interface ConsoleView {
  id: string;
  title: string;
  spec: ViewSpec;
  builtin?: boolean;
}

const views = (ws: string) => `/v1/workspaces/${encodeURIComponent(ws)}/views`;

export async function listViews(workspaceId: string): Promise<ConsoleView[]> {
  return (await apiGet<{ items: ConsoleView[] }>(views(workspaceId))).items;
}

export const getView = (workspaceId: string, viewId: string): Promise<ConsoleView> =>
  apiGet<ConsoleView>(`${views(workspaceId)}/${encodeURIComponent(viewId)}`);
