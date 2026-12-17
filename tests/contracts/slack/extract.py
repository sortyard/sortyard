"""Cut the fragment of Slack's published Web API description that the Slack adapter uses.

Usage: python tests/contracts/slack/extract.py <slack_web_openapi_v2.json> <commit of the source>

Writes `fragment.json` beside this file: for each method in `OPERATIONS`, its documented
parameters, the media types it accepts and its response schemas, plus every definition they
refer to. Schemas are kept as published except that descriptions and examples are dropped.
Nothing here runs in a test; it is how the fragment is refreshed.
"""

from __future__ import annotations

import json
import pathlib
import sys
from typing import Any

# (method, path) of every Slack Web API method src/sortyard/notify/adapters/slack.py calls.
OPERATIONS = (
    ("post", "/conversations.open"),
    ("post", "/chat.postMessage"),
    ("post", "/chat.update"),
)
PROSE = ("description", "example", "examples", "summary", "externalDocs")
DEFINITIONS = "#/definitions/"


def main(source: str, commit: str) -> None:
    api = json.loads(pathlib.Path(source).read_text())
    definitions: dict[str, Any] = {}

    def strip(node: Any) -> Any:
        if isinstance(node, dict):
            ref = node.get("$ref")
            if isinstance(ref, str) and ref.startswith(DEFINITIONS):
                name = ref[len(DEFINITIONS) :]
                if name not in definitions:
                    definitions[name] = {}
                    definitions[name] = strip(api["definitions"][name])
            return {k: strip(v) for k, v in node.items() if k not in PROSE}
        if isinstance(node, list):
            return [strip(v) for v in node]
        return node

    operations: dict[str, Any] = {}
    for method, path in OPERATIONS:
        op = api["paths"][path][method]
        operations[path] = {
            "method": method,
            "operationId": op.get("operationId"),
            "consumes": op.get("consumes", []),
            "parameters": strip(op.get("parameters", [])),
            "responses": {code: strip(r.get("schema", {})) for code, r in op["responses"].items()},
        }
    out = {
        "source": "https://github.com/slackapi/slack-api-specs",
        "file": "web-api/slack_web_openapi_v2.json",
        "commit": commit,
        "swagger": api.get("swagger"),
        "operations": operations,
        "definitions": dict(sorted(definitions.items())),
    }
    target = pathlib.Path(__file__).with_name("fragment.json")
    target.write_text(json.dumps(out, indent=1, sort_keys=True) + "\n")


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
