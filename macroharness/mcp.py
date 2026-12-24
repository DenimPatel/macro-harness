"""A minimal MCP client: stdio JSON-RPC, tools/list and tools/call only.

micro-harness hardcodes its tools. MCP is what happens when you stop doing that.
This is the smallest useful slice of the protocol: start a server, ask what it
can do, and register those tools in the same registry the built-ins live in, so
they flow through the same permission pipeline with no special casing.

Not implemented, on purpose: resources, prompts, sampling, notifications other
than id-matched replies, and reconnection after a crash.
"""

import json
import os
import queue
import subprocess
import threading
import time

from .permissions import PolicyError
from .tools import Tool, normalize_parameters, sanitize_tool_name

PROTOCOL_VERSION = "2024-11-05"
DESCRIPTION_LIMIT = 400
STDERR_TAIL_LIMIT = 8 * 1024
POLL_INTERVAL = 0.05


class McpError(Exception):
    pass


def default_config():
    return {"servers": {}}


class McpServer:
    """One stdio server. Requests are synchronous and id-matched."""

    def __init__(self, name, spec, root, timeout=20):
        self.name = name
        self.spec = spec
        self.root = root
        self.timeout = timeout
        self.process = None
        self._inbox = queue.Queue()
        self._next_id = 0
        self._lock = threading.Lock()
        self._stderr_tail = ""
        self._stdout_eof = threading.Event()
        self._stdout_thread = None
        self._stderr_thread = None

    def start(self):
        if self.process is not None and self.process.poll() is None:  # Issue #40: second start() leaked the first child
            raise McpError("%s: already running" % self.name)
        if self.process is not None: self.close(); self._stdout_eof.clear()
        command = [self.spec["command"]] + list(self.spec.get("args") or [])
        env = dict(os.environ)
        env.update(self.spec.get("env") or {})
        self.process = subprocess.Popen(
            command, cwd=self.root, env=env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            # Issue #30: decode tolerantly. Strict decoding raised
            # UnicodeDecodeError (a ValueError) in _read_stdout on one
            # non-UTF-8 byte, killing the reader and surfacing as a
            # misleading EOF. With "replace" the bad line becomes
            # U+FFFD-laden text, fails JSON parsing, and is skipped
            # like any other non-JSON line; valid replies still parse.
            text=True, bufsize=1, encoding="utf-8", errors="replace",
        )
        self._stdout_thread = threading.Thread(target=self._read_stdout, daemon=True)
        self._stdout_thread.start()
        self._stderr_thread = threading.Thread(target=self._drain_stderr, daemon=True)
        self._stderr_thread.start()
        try:
            self._request("initialize", {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "macro-harness", "version": "0.1.0"},
            })
            self._notify("notifications/initialized", {})
            # Issue #12: follow tools/list pagination until no nextCursor.
            tools = []
            cursor = None
            seen_cursors = set()
            while True:
                params = {} if cursor is None else {"cursor": cursor}
                result = self._request("tools/list", params) or {}
                if not isinstance(result, dict):
                    break
                tools.extend(result.get("tools") or [])
                cursor = result.get("nextCursor")
                if not cursor or cursor in seen_cursors:
                    break
                seen_cursors.add(cursor)
            return tools
        except BaseException: self.close(); raise  # Issue #40

    def _read_stdout(self):
        try:
            for line in self.process.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    message = json.loads(line)
                except json.JSONDecodeError:
                    continue
                # Issue #12: non-object lines (e.g. [1,2,3]) are not
                # JSON-RPC messages; ignore them instead of crashing.
                if not isinstance(message, dict):
                    continue
                self._inbox.put(message)
        except (OSError, ValueError):
            pass
        finally:
            self._stdout_eof.set()

    def _drain_stderr(self):
        # Keep draining even though nobody reads this: an undrained pipe
        # fills (64 KiB) and a logging server then blocks forever.
        # os.read (not the text wrapper's read) returns whatever is
        # available instead of blocking to fill a buffer, so the tail
        # stays current even for output without newlines.
        try:
            fd = self.process.stderr.fileno()
            while True:
                chunk = os.read(fd, 4096)
                if not chunk:
                    break
                tail = self._stderr_tail.encode("utf-8", "replace") + chunk
                if len(tail) > STDERR_TAIL_LIMIT:
                    tail = tail[-STDERR_TAIL_LIMIT:]
                self._stderr_tail = tail.decode("utf-8", "replace")
        except (OSError, ValueError):
            pass

    def _gone_message(self, context):
        tail = self._stderr_tail.strip()
        detail = ("; stderr: %s" % tail[-500:]) if tail else ""
        if self.process is not None and self.process.poll() is not None:
            return "%s: server exited (exit %s) %s%s" % (
                self.name, self.process.returncode, context, detail)
        return "%s: server closed stdout (EOF) %s%s" % (self.name, context, detail)

    def _server_gone(self):
        if self.process is None:
            return False
        return self._stdout_eof.is_set() or self.process.poll() is not None

    def _send(self, payload):
        try:
            self.process.stdin.write(json.dumps(payload) + "\n")
            self.process.stdin.flush()
        except (BrokenPipeError, OSError, ValueError) as error:
            raise McpError(self._gone_message("while sending request")) from error

    def _request(self, method, params):
        with self._lock:
            self._next_id += 1
            request_id = self._next_id
            self._send({"jsonrpc": "2.0", "id": request_id,
                        "method": method, "params": params})
            deadline = time.monotonic() + self.timeout
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise McpError("%s: timed out waiting for %s" % (self.name, method))
                try:
                    message = self._inbox.get(timeout=min(remaining, POLL_INTERVAL))
                except queue.Empty:
                    if not self._server_gone():
                        continue
                    # The server is gone; give the reader a brief chance
                    # to deliver a reply it buffered before exiting.
                    self._stdout_eof.wait(timeout=0.2)
                    while True:
                        try:
                            message = self._inbox.get_nowait()
                        except queue.Empty:
                            raise McpError(self._gone_message(
                                "while waiting for %s" % method))
                        if not isinstance(message, dict):
                            continue
                        if message.get("id") == request_id and "method" not in message:
                            break
                    else:
                        continue
                if not isinstance(message, dict):
                    continue  # non-object line; not a JSON-RPC message
                if "method" in message:
                    # Issue #34: a server-initiated request (it carries a
                    # method) is not a reply, even when its id collides
                    # with the pending request id. Skip it and keep
                    # waiting for the real reply.
                    continue
                if message.get("id") != request_id:
                    continue  # a notification or a stale reply
                if message.get("error"):
                    raise McpError("%s: %s" % (self.name, message["error"]))
                return message.get("result")

    def _notify(self, method, params):
        self._send({"jsonrpc": "2.0", "method": method, "params": params})

    def call(self, tool_name, arguments):
        result = self._request("tools/call",
                               {"name": tool_name, "arguments": arguments})
        # Issue #33: a result need not be an object. A string result is
        # returned as-is; any other non-object (list, number, ...) is
        # JSON-encoded; None (no result) stays empty, as before.
        if isinstance(result, str):
            return result
        if result is None:
            return ""
        if not isinstance(result, dict):
            return json.dumps(result)
        parts = []
        content = result.get("content")
        if isinstance(content, dict):
            content = [content]
        elif not isinstance(content, list):
            content = []
        for block in content:
            # Issue #33: non-object content blocks are skipped, not fatal.
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text":
                value = block.get("text") or ""
                parts.append(value if isinstance(value, str)
                             else json.dumps(value))
            else:
                parts.append(json.dumps(block))
        # Issue #33: structuredContent-only results must not be dropped.
        if result.get("structuredContent") is not None:
            parts.append(json.dumps(result["structuredContent"]))
        text = "\n".join(parts)
        if result.get("isError"):
            return "error: %s" % text
        return text

    def close(self):
        if self.process is None:
            return
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.process.kill()
                try:
                    self.process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    pass
        for stream in (self.process.stdin, self.process.stdout, self.process.stderr):
            try:
                if stream is not None and not stream.closed:
                    stream.close()
            except OSError:
                pass
        for thread in (self._stdout_thread, self._stderr_thread):
            if thread is not None and thread.is_alive():
                thread.join(timeout=1)


def _as_tool(server, spec):
    # Issue #37: a malformed tool spec must not crash load_servers (which
    # used to leak the started server process). Raise ValueError here;
    # the caller skips the tool and carries on with the rest.
    if not isinstance(spec, dict):
        raise ValueError("tool spec must be an object, got %r" % (spec,))
    tool_name = spec.get("name")
    if not isinstance(tool_name, str) or not tool_name:
        raise ValueError("tool spec has no valid 'name': %r" % (spec,))
    # Issue #52: the namespaced name must be a valid OpenAI function
    # name; the closure below still calls the server with the
    # original tool_name, so the sanitised name stays callable.
    name = sanitize_tool_name("%s__%s" % (server.name, tool_name))
    annotations = spec.get("annotations")
    if not isinstance(annotations, dict):
        annotations = {}
    read_only = bool(annotations.get("readOnlyHint"))
    description = spec.get("description")
    if not isinstance(description, str):
        description = ""
    # Issue #52: normalise inputSchema to a plain object schema
    # (type forced to "object", properties a dict, $schema dropped,
    # required a list of strings); non-dict schemas get the default.
    parameters = normalize_parameters(spec.get("inputSchema"))

    def call(**arguments):
        return server.call(tool_name, arguments)

    return Tool(
        name,
        description[:DESCRIPTION_LIMIT],
        parameters,
        call,
        read_only=read_only,
    )


def load_servers(registry, config, root, out=print, attempts=2, timeout=None):
    """Start every configured server and register its tools. Fail soft."""
    # Issue #11: the top-level shape is a startup error (PolicyError);
    # a single bad server spec below stays fail-soft.
    if config is None:
        config = {}
    if not isinstance(config, dict):
        raise PolicyError(
            "mcp config must be an object, got %s" % type(config).__name__)
    servers = config.get("servers", {})
    if not isinstance(servers, dict):
        raise PolicyError(
            "mcp config 'servers' must be an object, got %s"
            % type(servers).__name__)
    # Issue #57: start servers concurrently (one thread each, retries
    # included), so N dead servers cost ~one timeout instead of N.
    # Registration below stays sequential in config order, so tool
    # registration order and collision behaviour are unchanged.
    entries = []  # (name, spec) in config order; spec None = bad spec
    for name, spec in servers.items():
        entries.append((name, spec if isinstance(spec, dict) else None))
    results = {}
    started = []  # every server that started, for cleanup on failure
    started_lock = threading.Lock()

    def _start_one(name, spec):
        last_error = None
        for attempt in range(1, attempts + 1):
            kwargs = {} if timeout is None else {"timeout": timeout}
            server = McpServer(name, spec, root, **kwargs)
            try:
                tools = server.start()
            except BaseException as error:
                server.close()
                if not isinstance(error, Exception):
                    results[name] = (None, None, error)
                    return
                last_error = error
                continue
            with started_lock:
                started.append(server)
            results[name] = (server, tools, None)
            return
        results[name] = (None, None, last_error)

    threads = {}
    for name, spec in entries:
        if spec is None:
            continue
        thread = threading.Thread(target=_start_one, args=(name, spec),
                                  daemon=True)
        thread.start()
        threads[name] = thread
    opened = []
    try:
        for name, spec in entries:
            if spec is None:
                out("mcp: %s unavailable: server spec must be an object, "
                    "got %r" % (name, servers[name]))
                continue
            threads[name].join()
            server, tools, error = results[name]
            if error is not None and not isinstance(error, Exception):
                raise error
            if tools is None:
                if error is not None:
                    out("mcp: %s unavailable: %s" % (name, error))
                continue
            # Issue #37: registration is fail-soft per tool. A malformed
            # spec is skipped (the server stays up for its valid tools),
            # and a namespaced name collision keeps the first tool
            # registered instead of silently overwriting it
            # (tools.Registry.register overwrites by design, so the
            # check lives here).
            registered = 0
            try:
                for spec_tool in tools:
                    try:
                        tool = _as_tool(server, spec_tool)
                    except Exception as error:
                        out("mcp: %s unavailable: skipping malformed "
                            "tool %r: %s" % (name, spec_tool, error))
                        continue
                    if registry.get(tool.name) is not None:
                        out("mcp: %s: tool name collision: %s already "
                            "registered; skipping %s from %s"
                            % (name, tool.name, tool.name, name))
                        continue
                    registry.register(tool)
                    registered += 1
            except BaseException as error:
                # Never leak a started server on an unexpected failure.
                server.close()
                if not isinstance(error, Exception):
                    raise
                out("mcp: %s unavailable: %s" % (name, error))
                continue
            opened.append(server)
            out("mcp: %s -> %d tool(s)" % (name, registered))
    except BaseException:
        # Issue #57/#40: no leaked processes on failure. Wait for any
        # in-flight starts, then close everything that started.
        for thread in threads.values():
            thread.join()
        for server in started:
            server.close()
        raise
    for thread in threads.values():
        thread.join()
    return opened
