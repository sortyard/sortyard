/// <reference types="vitest/config" />
import tailwindcss from "@tailwindcss/vite";
import react from "@vitejs/plugin-react";
import { defineConfig, type Plugin } from "vite";

// The console renders v1.0 surfaces against its own catalog and never asks the A2UI runtime for a
// JSON-schema description of a catalog (client capabilities, a validation schema): that path
// (zod-to-json-schema and the runtime's schema generator) is the one part of the runtime it does
// not run. Those two modules are replaced by ones that throw if ever called. Likewise the runtime's
// v0.8 and v0.9 message schemas: the console accepts v1.0 only, so those versions' messages are
// rejected (z.never) rather than parsed. The v1.0 standard $defs are emptied too (only read to describe the basic catalog, which is never registered). Together this keeps ~45 KB out of the bundle (the 400 KiB
// gzip cap, DECISIONS.md).
const no = 'const no = () => { throw new Error("catalog JSON-schema export is not part of the console bundle"); };';
const STUBS: Record<string, string> = {
  "zod-to-json-schema": `${no}\nexport const zodToJsonSchema = no, parseDef = no, ignoreOverride = Symbol("ignoreOverride");`,
  "@a2ui/web_core/src/catalog/schema_generator.js": `${no}\nexport const cleanSchemaNode = no, generateValidationSchema = no, generateCatalogSchema = no;`,
};
const never = 'import { z } from "zod";\nexport const A2uiMessageSchema = z.never();';
STUBS["@a2ui/web_core/src/v0_8/schema/server-to-client.js"] = never;
STUBS["@a2ui/web_core/src/v0_9/schema/server-to-client.js"] = never;
const withoutSchemaExport: Plugin = {
  name: "sortyard-without-schema-export",
  enforce: "pre",
  resolveId(id, importer) {
    if (id === "zod-to-json-schema") return "\0stub:zod-to-json-schema";
    if (importer && /\/@a2ui\/web_core\/src\//.test(importer) && /(^|\/)schema_generator\.js$/.test(id)) {
      return "\0stub:@a2ui/web_core/src/catalog/schema_generator.js";
    }
    const old = importer && /\/@a2ui\/web_core\/src\//.test(importer) && /\/(v0_[89])\/schema\/server-to-client\.js$/.exec(id);
    if (old) return `\0stub:@a2ui/web_core/src/${old[1]}/schema/server-to-client.js`;
    return null;
  },
  load(id) {
    return id.startsWith("\0stub:") ? STUBS[id.slice(6)] : null;
  },
};

// The v0.8 and v0.9 standard $defs dictionaries are only read to describe those versions' catalogs;
// the console is v1.0 only, so they become empty objects (the child-reference options stay).
const withoutOldDefs: Plugin = {
  name: "sortyard-without-old-standard-defs",
  enforce: "pre",
  transform(code, id) {
    // The v0.8 adapter converts v0.8 messages, which the console rejects (its schema is z.never above):
    // keep the class, drop the conversion.
    if (/\/@a2ui\/web_core\/src\/processing\/adapters\/v0_8\.js$/.test(id)) {
      return `import { BaseVersionAdapter } from "./base.js";
import { A2uiMessageSchema } from "../../v0_8/schema/server-to-client.js";
export class V0Point8Adapter extends BaseVersionAdapter {
  constructor() { super(...arguments); this.version = "v0.8"; this.schema = A2uiMessageSchema; }
  getNativeActionKeys() { return ["beginRendering", "surfaceUpdate", "dataModelUpdate", "deleteSurface"]; }
  extractOperationsFromObject() { return []; }
}`;
    }
    const m = /\/@a2ui\/web_core\/src\/(v0_[89]|v1_0)\/standard_defs\.js$/.exec(id);
    if (!m) return null;
    const name = ({ v0_8: "V08_STANDARD_DEFS", v0_9: "V09_STANDARD_DEFS", v1_0: "V10_STANDARD_DEFS" } as Record<string, string>)[m[1]];
    const out = code.replace(new RegExp(`export const ${name} = \\{[\\s\\S]*?\\n\\};`), `export const ${name} = {};`);
    return out === code ? null : out;
  },
};

export default defineConfig({
  plugins: [withoutSchemaExport, withoutOldDefs, react(), tailwindcss()],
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
