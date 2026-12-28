// The fixed screens an internal link may name (`#/overview`, `#/settings`): the routes a view's Link
// may carry (spec/console-catalog.schema.json, Route). The screens only the frame opens, Inbox and
// Views, are in routes.ts.
export interface NavItem {
  id: string;
  label: string;
}
export const NAV_ITEMS: NavItem[] = [
  { id: "overview", label: "Home" },
  { id: "settings", label: "Settings" },
];
