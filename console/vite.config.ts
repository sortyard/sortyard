/// <reference types="vitest/config" />
import { readFileSync } from "node:fs";
import tailwindcss from "@tailwindcss/vite";
import react from "@vitejs/plugin-react";
import { defineConfig, type Plugin } from "vite";

// The console renders v1.0 surfaces against its own catalog and never asks the A2UI runtime for a
// JSON-schema description of a catalog (client capabilities, a validation schema): that path
// (zod-to-json-schema and the runtime's schema generator) is the one part of the runtime it does
// not run. Those two modules are replaced by ones that throw if ever called. Likewise the runtime's
// v0.8 and v0.9 message schemas: the console accepts v1.0 only, so those versions' messages are
// rejected (z.never) rather than parsed. Together this keeps ~45 KB out of the bundle (the 400 KiB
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
    // The RPC handler runs agent-function calls and renderer-function calls: the console has none
    // (no function is ever called, no outbound listener), so it keeps the class and drops the work.
    if (/\/@a2ui\/web_core\/src\/rpc\/rpc-handler\.js$/.test(id)) {
      return `import { A2uiRpcError, RpcErrorCode } from "../errors.js";
export { A2uiRpcError, RpcErrorCode };
export class RpcHandler {
  cancelSurfaceCalls() {}
  dispose() {}
  handleAgentFunctionResponse() {}
  handleCallRendererFunction() { return Promise.resolve(null); }
  callAgentFunction() { return Promise.reject(new A2uiRpcError("agent function calls are not part of the console", RpcErrorCode.NO_LISTENER)); }
}`;
    }
    const m = /\/@a2ui\/web_core\/src\/(v0_[89])\/standard_defs\.js$/.exec(id);
    if (!m) return null;
    const name = m[1] === "v0_8" ? "V08_STANDARD_DEFS" : "V09_STANDARD_DEFS";
    const out = code.replace(new RegExp(`export const ${name} = \\{[\\s\\S]*?\\n\\};`), `export const ${name} = {};`);
    return out === code ? null : out;
  },
};

// The catalog schema's prose ("description", "title", "$comment") is documentation for people; the
// console reads only its constraints, so the bundle carries the schema without it.
const prose = new Set(["description", "title", "$comment"]);
const strip = (v: unknown): unknown =>
  Array.isArray(v)
    ? v.map(strip)
    : v && typeof v === "object"
      ? Object.fromEntries(
          Object.entries(v)
            .filter(([k, x]) => !(prose.has(k) && typeof x === "string"))
            .map(([k, x]) => [k, strip(x)]),
        )
      : v;
const withoutSchemaProse: Plugin = {
  name: "sortyard-without-schema-prose",
  enforce: "pre",
  async resolveId(id, importer, options) {
    if (!id.endsWith("spec/console-catalog.schema.json") || id.startsWith("\0")) return null;
    const r = await this.resolve(id, importer, { ...options, skipSelf: true });
    return r ? `\0schema-sans-prose:${r.id}.js` : null;
  },
  load(id) {
    if (!id.startsWith("\0schema-sans-prose:")) return null;
    const schema = strip(JSON.parse(readFileSync(id.slice(19, -3), "utf8"))) as Record<string, unknown>;
    const named = Object.keys(schema).filter((k) => /^[A-Za-z_$][\w$]*$/.test(k));
    return `${named.map((k) => `export const ${k} = ${JSON.stringify(schema[k])};`).join("\n")}\nexport default ${JSON.stringify(schema)};`;
  },
};

export default defineConfig({
  plugins: [withoutSchemaExport, withoutOldDefs, withoutSchemaProse, react(), tailwindcss()],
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
