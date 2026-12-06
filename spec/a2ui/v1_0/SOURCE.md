# A2UI v1.0 message schema, vendored

These files are copied unchanged from the A2UI project (a2ui-project/a2ui, formerly google/A2UI,
Apache-2.0; its licence is `LICENSE` here):

- repository: https://github.com/a2ui-project/a2ui
- source commit: `07cedd297cea06a0c0a6ce29469e222b893884c9` (main, fetched 2026-12-04)
- directory: `specification/v1_0/json/`
- files: `agent_to_renderer.json` (the agent-to-renderer message schema: createSurface,
  updateComponents and the rest) and `common_types.json`, which it refers to.

They are the same JSON as `@a2ui/web_core` 0.16.1 ships under `src/v1_0/schemas/`, the runtime
the console renders with (SY-DEC-023).

`agent_to_renderer.json` refers to the catalog as `catalog.json#/$defs/anyComponent`.
`src/sortyard/console/views.py` resolves that reference to Sortyard's own catalog,
`spec/console-catalog.schema.json`, so a saved view's components are checked against both the
A2UI envelope and the catalog. The installed API reads these schemas from the packaged bundle
`src/sortyard/console/schemas.json` (`python -m sortyard.console.views` rewrites it; the test
suite fails when it differs from these files).

To update: copy both files from a newer commit, change the commit above, and rewrite the bundle.
