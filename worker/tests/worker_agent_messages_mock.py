"""A local stand-in for the Anthropic Messages API, for running the real Claude Code in the image.

It answers what Claude Code asks of ANTHROPIC_BASE_URL with no network: every request is
written down (its path and the model it names) in MOCK_LOG/requests.jsonl. A turn that offers
the Bash tool is answered with one Bash call (MOCK_COMMAND); the turn that carries that call's
result is answered with a short text, and the result's text is kept in MOCK_LOG/tool-result.
Any other Messages request (a side request of Claude Code's own) gets a short text. The port it
listens on is written to MOCK_LOG/port once it is ready.

Usage: worker_agent_messages_mock.py LOG_DIR COMMAND
"""

import http.server
import json
import pathlib
import sys
import threading

LOG = pathlib.Path(sys.argv[1])
COMMAND = sys.argv[2]
TOOL_ID = "toolu_01SandboxProbe"
lock = threading.Lock()


def tool_result(messages):
    for message in messages:
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if block.get("type") == "tool_result" and block.get("tool_use_id") == TOOL_ID:
                inner = block.get("content")
                if isinstance(inner, list):
                    return "".join(part.get("text", "") for part in inner)
                return str(inner)
    return None


def events(model, block, stop):
    """The stream of one message holding one content block, as the API sends it."""
    start = {"type": block["type"], **({"text": ""} if block["type"] == "text" else {})}
    if block["type"] == "tool_use":
        start.update(id=block["id"], name=block["name"], input={})
        delta = {"type": "input_json_delta", "partial_json": json.dumps(block["input"])}
    else:
        delta = {"type": "text_delta", "text": block["text"]}
    usage = {"input_tokens": 10, "output_tokens": 1}
    message = {
        "id": "msg_01Mock",
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": [],
        "stop_reason": None,
        "stop_sequence": None,
        "usage": usage,
    }
    yield "message_start", {"type": "message_start", "message": message}
    yield "content_block_start", {"type": "content_block_start", "index": 0, "content_block": start}
    yield "content_block_delta", {"type": "content_block_delta", "index": 0, "delta": delta}
    yield "content_block_stop", {"type": "content_block_stop", "index": 0}
    yield (
        "message_delta",
        {
            "type": "message_delta",
            "delta": {"stop_reason": stop, "stop_sequence": None},
            "usage": {"output_tokens": 5},
        },
    )
    yield "message_stop", {"type": "message_stop"}


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def send_json(self, status, body):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_HEAD(self):
        self.send_response(200)
        self.send_header("content-length", "0")
        self.end_headers()

    def do_GET(self):
        self.record({})
        self.send_json(
            404, {"type": "error", "error": {"type": "not_found_error", "message": "mock"}}
        )

    def record(self, body):
        entry = {"method": self.command, "path": self.path, "model": body.get("model")}
        entry["tools"] = sorted(t.get("name", "") for t in body.get("tools") or [])
        with lock, (LOG / "requests.jsonl").open("a") as log:
            log.write(json.dumps(entry) + "\n")

    def do_POST(self):
        length = int(self.headers.get("content-length") or 0)
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            body = {}
        self.record(body)
        path = self.path.split("?")[0]
        if path.endswith("/count_tokens"):
            return self.send_json(200, {"input_tokens": 10})
        if not path.endswith("/v1/messages"):
            return self.send_json(
                404, {"type": "error", "error": {"type": "not_found_error", "message": "mock"}}
            )
        model = body.get("model") or ""
        result = tool_result(body.get("messages") or [])
        tools = {t.get("name") for t in body.get("tools") or []}
        if result is not None:
            (LOG / "tool-result").write_text(result)
            block, stop = {"type": "text", "text": "The probe ran."}, "end_turn"
        elif "Bash" in tools:
            block = {
                "type": "tool_use",
                "id": TOOL_ID,
                "name": "Bash",
                "input": {"command": COMMAND, "description": "Probe the sandbox"},
            }
            stop = "tool_use"
        else:
            block, stop = {"type": "text", "text": "ok"}, "end_turn"
        if not body.get("stream"):
            content = dict(block)
            return self.send_json(
                200,
                {
                    "id": "msg_01Mock",
                    "type": "message",
                    "role": "assistant",
                    "model": model,
                    "content": [content],
                    "stop_reason": stop,
                    "stop_sequence": None,
                    "usage": {"input_tokens": 10, "output_tokens": 5},
                },
            )
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.send_header("cache-control", "no-cache")
        self.send_header("connection", "close")
        self.end_headers()
        for name, data in events(model, block, stop):
            self.wfile.write(f"event: {name}\ndata: {json.dumps(data)}\n\n".encode())
            self.wfile.flush()
        self.close_connection = True


def main():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    (LOG / "port").write_text(str(server.server_address[1]))
    server.serve_forever()


if __name__ == "__main__":
    main()
