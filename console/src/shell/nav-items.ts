// Navigation entries; later items add views and fixed screens here.
export interface NavItem {
  id: string;
  label: string;
}
export const NAV_ITEMS: NavItem[] = [
  { id: "overview", label: "Overview" },
  { id: "settings", label: "Settings" },
];
