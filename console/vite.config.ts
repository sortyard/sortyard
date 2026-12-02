/// <reference types="vitest/config" />
import tailwindcss from "@tailwindcss/vite";
import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

// The bundle is served by the Sortyard API from src/sortyard/console/static (SY-DEC-023).
export default defineConfig({
  plugins: [react(), tailwindcss()],
  base: "/console/",
  build: {
    outDir: process.env.SORTYARD_CONSOLE_OUT ?? "../src/sortyard/console/static",
    emptyOutDir: true,
    sourcemap: false,
  },
  test: { environment: "jsdom", globals: false },
});
