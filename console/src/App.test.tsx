import { render, screen } from "@testing-library/react";
import { expect, test } from "vitest";
import { App } from "./App";

test("the placeholder frame renders", () => {
  render(<App />);
  expect(screen.getByText("Console")).toBeTruthy();
  expect(screen.getByText("read-only glass")).toBeTruthy();
});
