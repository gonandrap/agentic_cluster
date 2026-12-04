"""A minimal stdio MCP server for the step 6 hook probe: one tool, `ping`, returning `pong`.

Config for `claude --mcp-config`: {"mcpServers": {"probe": {"command": "/usr/bin/python3",
"args": ["-I", "<this file>"]}}}. Newline-delimited JSON-RPC 2.0 on stdin/stdout.
"""

import json
import sys

TOOL = {"name": "ping", "description": "Returns pong. Probe tool.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}}


def reply(mid, result):
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid, "result": result}) + "\n")
    sys.stdout.flush()


for line in sys.stdin:
    try:
        msg = json.loads(line)
    except ValueError:
        continue
    method, mid = msg.get("method"), msg.get("id")
    if mid is None:
        continue  # notifications
    if method == "initialize":
        reply(mid, {"protocolVersion": msg.get("params", {}).get("protocolVersion", "2025-06-18"),
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "probe", "version": "0.0.1"}})
    elif method == "tools/list":
        reply(mid, {"tools": [TOOL]})
    elif method == "tools/call":
        reply(mid, {"content": [{"type": "text", "text": "pong"}]})
    else:
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid,
                                     "error": {"code": -32601, "message": "not found"}}) + "\n")
        sys.stdout.flush()
