#!/usr/bin/env python3
"""Minimal stdio MCP server exposing tsuro's desktop tools to OpenCode.

This is a thin adapter: the free OpenCode model is the brain/agent loop, and
tsuro's existing Rust CLI (via agent/tools.py) is the hands (bash, windows, ui,
see). No tsuro API key and no changes to the existing tsuro agent are needed.

Wire it into ~/.config/opencode/opencode.json:

  "mcp": {
    "servers": {
      "tsuro": {
        "type": "local",
        "command": ["/usr/bin/python3", "/home/ansh-tyagi/Documents/Tsuro/agent/mcp_server.py"],
        "timeout": 45000
      }
    }
  }

Then start OpenCode with a free model, e.g. -m opencode/deepseek-v4.1-flash-free
(or a vision-capable free model for screenshots).

Protocol: MCP JSON-RPC 2.0 over stdio, one JSON message per line.
Logs go to stderr only; stdout is reserved for protocol messages.
"""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import tools  # noqa: E402

SUPPORTED_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
PREFIX = "tsuro_"

# MCP tool name -> (tsuro dispatch name, schema fn)
_TOOL_SPECS = (
    ("tsuro_bash", "bash", lambda: tools.BASH_SCHEMA),
    ("tsuro_windows", "windows", lambda: tools.WINDOWS_SCHEMA),
    ("tsuro_ui", "ui", lambda: tools.UI_SCHEMA),
    ("tsuro_see", "see", lambda: tools.see_schema(tools._can_click())),
)


def _tools():
    out = []
    for mcp_name, _dispatch_name, schema_fn in _TOOL_SPECS:
        fn = schema_fn()["function"]
        out.append(
            {
                "name": mcp_name,
                "description": "tsuro desktop tool. " + fn["description"],
                "inputSchema": fn["parameters"],
            }
        )
    return out


def _call_tool(name, args):
    spec = {mcp_name: dispatch_name for mcp_name, dispatch_name, _ in _TOOL_SPECS}
    if name not in spec:
        return {
            "content": [
                {
                    "type": "text",
                    "text": json.dumps(
                        {
                            "ok": False,
                            "error": {
                                "code": "unknown_tool",
                                "message": f"no tsuro tool named {name!r}",
                            },
                        }
                    ),
                }
            ],
            "isError": True,
        }

    result = tools.dispatch(spec[name], args or {})
    image = result.pop("_image", None)

    content = [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}]
    if isinstance(image, dict):
        url = image.get("url") or ""
        if url.startswith("data:") and "," in url:
            header, _, b64 = url.partition(",")
            mime = header[5:].split(";")[0] or "image/png"
            content.append({"type": "image", "data": b64, "mimeType": mime})

    return {"content": content, "isError": not bool(result.get("ok"))}


def _handle(msg):
    if "id" not in msg:  # notification (initialized, cancelled, ...)
        return None
    method = msg.get("method")
    params = msg.get("params") or {}
    try:
        if method == "initialize":
            requested = params.get("protocolVersion")
            version = requested if requested in SUPPORTED_VERSIONS else SUPPORTED_VERSIONS[0]
            result = {
                "protocolVersion": version,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "tsuro", "version": "0.1.0"},
            }
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": _tools()}
        elif method == "tools/call":
            result = _call_tool(params.get("name"), params.get("arguments") or {})
        elif method == "resources/list":
            result = {"resources": []}
        elif method == "prompts/list":
            result = {"prompts": []}
        else:
            return {
                "jsonrpc": "2.0",
                "id": msg["id"],
                "error": {"code": -32601, "message": f"Method not found: {method}"},
            }
        return {"jsonrpc": "2.0", "id": msg["id"], "result": result}
    except Exception as e:  # never kill the server on a bad request
        return {
            "jsonrpc": "2.0",
            "id": msg["id"],
            "error": {"code": -32603, "message": f"internal error: {e}"},
        }


def main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as e:
            print(f"[tsuro-mcp] bad json: {e}", file=sys.stderr, flush=True)
            continue
        resp = _handle(msg)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
