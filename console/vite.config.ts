/// <reference types="vitest/config" />
import tailwindcss from "@tailwindcss/vite";
import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

export default defineConfig({
  plugins: [react(), tailwindcss()],
  base: "/console/",
  build: {
    outDir: process.env.SORTYARD_CONSOLE_OUT ?? "../src/sortyard/console/static",
    emptyOutDir: true,
    sourcemap: false,
    // Content-hashed outputs carry an explicit `.hash-` marker: the API gives only these an
    // immutable cache policy, so a plain asset name can never be mistaken for one.
    rollupOptions: {
      // The Web Push service worker (src/notify/sw.ts) is its own entry, emitted at the console
      // root as notify-sw.js (a fixed name the settings screen registers, served no-cache), so
      // its scope is the console's. It imports nothing, so it shares no chunk with the page.
      input: { index: "index.html", "notify-sw": "src/notify/sw.ts" },
      preserveEntrySignatures: false,
      output: {
        entryFileNames: (chunk) => (chunk.name === "notify-sw" ? "notify-sw.js" : "assets/[name].hash-[hash].js"),
        chunkFileNames: "assets/[name].hash-[hash].js",
        assetFileNames: "assets/[name].hash-[hash][extname]",
      },
    },
  },
  test: { environment: "jsdom", globals: false, css: { include: [/src\/index\.css/] } },
});
