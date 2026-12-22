"""Mock chat-completions endpoint for offline loop tests.

Serves two canned turns: first a bash tool call, then a final answer —
enough to exercise the whole loop (dispatch, real bash, transcript) without
a real key. Usage: uv run python tests/mock_llm.py [port] &
"""

import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Handler(BaseHTTPRequestHandler):
    turn = 0

    def do_POST(self):
        if not self.path.endswith("/chat/completions"):
            self.send_error(404)
            return
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
        # vision probe: any request carrying an image gets a color answer
        last = (body.get("messages") or [{}])[-1].get("content")
        if isinstance(last, list) and any(
            isinstance(p, dict) and p.get("type") == "image_url" for p in last
        ):
            msg = {"role": "assistant", "content": "Red."}
        else:
            Handler.turn += 1
            if Handler.turn == 1:
                msg = {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {
                                "name": "bash",
                                "arguments": json.dumps({"command": "date"}),
                            },
                        }
                    ],
                }
            else:
                msg = {"role": "assistant", "content": "Mock final answer: the loop works end-to-end."}
        out = json.dumps({"choices": [{"index": 0, "message": msg, "finish_reason": "stop"}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8765
    print(f"mock llm on http://127.0.0.1:{port}/v1", flush=True)
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
