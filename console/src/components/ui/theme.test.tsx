// The dark theme is a class on <html> (shell/Shell.tsx); what a screen is drawn
// with has to carry the dark half of the palette itself. The Card and the Badge
// were copied in (SY-DEC-023) with only the light look, so a dark shell drew
// white cards with dark text — the mix the owner reported as unreadable. jsdom
// applies no stylesheet, so this pins the classes the dark variant needs.
import { cleanup, render } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { Badge } from "./badge";
import { Card, CardContent } from "./card";

afterEach(cleanup);

describe("content primitives in the dark theme", () => {
  it("the card surface and its content carry dark variants", () => {
    const { container } = render(
      <Card>
        <CardContent>body</CardContent>
      </Card>,
    );
    const card = container.firstElementChild;
    expect(card?.className).toContain("dark:bg-slate-800");
    expect(card?.className).toContain("dark:text-slate-100");
    expect(card?.className).toContain("dark:border-slate-700");
    expect(card?.firstElementChild?.className).toContain("dark:text-slate-300");
  });

  it("every badge variant carries a dark variant", () => {
    for (const variant of ["default", "secondary", "outline"] as const) {
      const { container } = render(<Badge variant={variant}>x</Badge>);
      expect(container.firstElementChild?.className).toContain("dark:");
      cleanup();
    }
  });
});
