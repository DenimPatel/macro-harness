"""A tiny MCP server over stdio, used by test_mcp.py.

It implements exactly the slice macro-harness speaks: initialize, tools/list and
tools/call, with one read-only `echo` tool.
"""

import json
import sys

MODE = ""

def _tool(name):
    return {
        "name": name,
        "description": "%s tool." % name,
        "inputSchema": {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        },
        "annotations": {"readOnlyHint": True},
    }

TOOLS = [{
    "name": "echo",
    "description": "Echo the given text back.",
    "inputSchema": {
        "type": "object",
        "properties": {"text": {"type": "string"}},
        "required": ["text"],
    },
    "annotations": {"readOnlyHint": True},
}]


def respond(message):
    method = message.get("method")
    if method == "initialize":
        result = {"protocolVersion": "2024-11-05", "capabilities": {"tools": {}},
                  "serverInfo": {"name": "fake", "version": "0"}}
    elif method == "tools/list":
        if MODE == "paged":
            cursor = (message.get("params") or {}).get("cursor")
            if cursor == "page2":
                result = {"tools": [_tool("t2")]}
            else:
                result = {"tools": [_tool("t1")], "nextCursor": "page2"}
        elif MODE == "badtools":
            # Issue #37: a non-dict entry before a valid tool.
            result = {"tools": ["not-a-dict", _tool("ok")]}
        elif MODE == "weirdtools":
            result = {"tools": [
                {"name": "ok2", "description": 123, "annotations": "nope",
                 "inputSchema": "nope"},
                {"description": "no name"}, 42, None]}
        elif MODE == "first":
            result = {"tools": [_tool("b__c")]}
        elif MODE == "second":
            result = {"tools": [_tool("c")]}
        else:
            result = {"tools": TOOLS}
    elif method == "tools/call":
        arguments = (message.get("params") or {}).get("arguments") or {}
        prefix = {"first": "from-first", "second": "from-second"}.get(MODE, "echo")
        result = {"content": [{"type": "text", "text": "%s: %s" % (prefix, arguments.get("text", ""))}]}
    else:
        return {"jsonrpc": "2.0", "id": message.get("id"),
                "error": {"code": -32601, "message": "no such method"}}
    return {"jsonrpc": "2.0", "id": message.get("id"), "result": result}


def main():
    global MODE
    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    MODE = mode
    if mode == "listline":
        # Non-object JSON lines before any reply (issue #12).
        sys.stdout.write("[1,2,3]\n")
        sys.stdout.write('"noise"\n')
        sys.stdout.write("42\n")
        sys.stdout.write("null\n")
        sys.stdout.flush()
    if mode == "crash":
        sys.stderr.write("fake server crashing\n")
        sys.stderr.flush()
        sys.exit(3)
    if mode == "flood":
        # >256 KiB of stderr before answering anything: fills the pipe
        # buffer many times over, so an undrained stderr deadlocks.
        line = "x" * 1023 + "\n"
        for _ in range(300):
            sys.stderr.write(line)
        sys.stderr.write("FLOOD-TAIL-MARKER\n")
        sys.stderr.flush()
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        message = json.loads(line)
        if message.get("id") is None:
            continue  # a notification needs no reply
        if mode == "pingcollision" and message.get("method") == "tools/call":
            # Issue #34: distractors before the real reply -- a notification
            # (no id), a stale reply (wrong id), and a server-initiated
            # request reusing the pending id. None is the reply.
            sys.stdout.write(json.dumps({
                "jsonrpc": "2.0", "method": "notifications/progress",
                "params": {"progress": 0}}) + "\n")
            sys.stdout.write(json.dumps({
                "jsonrpc": "2.0", "id": 999999,
                "result": {"content": [{"type": "text", "text": "stale"}]}}) + "\n")
            sys.stdout.write(json.dumps({
                "jsonrpc": "2.0", "id": message.get("id"),
                "method": "ping", "params": {}}) + "\n")
            sys.stdout.flush()
        sys.stdout.write(json.dumps(respond(message)) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
