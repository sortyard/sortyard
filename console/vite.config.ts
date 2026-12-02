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
    // Content-hashed outputs carry an explicit `.hash-` marker: the API gives only these an
    // immutable cache policy, so a plain asset name can never be mistaken for one.
    rollupOptions: {
      output: {
        entryFileNames: "assets/[name].hash-[hash].js",
        chunkFileNames: "assets/[name].hash-[hash].js",
        assetFileNames: "assets/[name].hash-[hash][extname]",
      },
    },
  },
  test: { environment: "jsdom", globals: false },
});
