"""The tool registry, the built-in tools, and workspace containment.

micro-harness ships three tools and hardcodes them. macro-harness keeps the same
three (plus structured editing) but hangs them off a registry, because MCP tools
and subagents both need to add to the same list and flow through the same
permission pipeline.
"""

import hashlib
import json
import os
import re
import signal
import subprocess
import threading
import time

from .permissions import PolicyError, env_allow_entry_problem, validate_env_allow

MAX_TOOL_OUTPUT = 8000
# Issue #24: bound memory before the downstream truncate() in loop.py.
# _run_bash keeps at most this many bytes per stream (head + tail);
# _read_file returns at most this many bytes.
MAX_BASH_STREAM_BYTES = 1024 * 1024
MAX_READ_FILE_BYTES = 1024 * 1024
_STREAM_CHUNK_BYTES = 65536
ENV_ALLOW = ("PATH", "HOME", "LANG", "LC_ALL", "TERM", "TMPDIR")


def truncate(text, limit=MAX_TOOL_OUTPUT):
    """Keep the head and tail; one unbounded `cat` can end a session."""
    if len(text) <= limit:
        return text
    half = limit // 2
    return "%s\n... [%d characters truncated] ...\n%s" % (
        text[:half], len(text) - limit, text[-half:],
    )


def decode_args(raw):
    """Model-authored arguments arrive as a JSON string. Failures are data."""
    try:
        arguments = json.loads(raw or "{}")
    except json.JSONDecodeError as error:
        return None, "invalid JSON arguments: %s" % error
    if not isinstance(arguments, dict):
        return None, "arguments must be a JSON object"
    return arguments, None


_TOOL_NAME_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
_INVALID_TOOL_NAME_CHARS_RE = re.compile(r"[^a-zA-Z0-9_-]")


def sanitize_tool_name(name):
    """Valid OpenAI name (Issue #52): invalid chars -> ``_``; >64 chars
    keep a prefix plus a short hash of the original (deterministic)."""
    if not isinstance(name, str):
        name = str(name)
    if _TOOL_NAME_RE.match(name):
        return name
    sanitized = _INVALID_TOOL_NAME_CHARS_RE.sub("_", name) or "tool"
    if len(sanitized) > 64:
        suffix = "_" + hashlib.sha256(name.encode("utf-8")).hexdigest()[:8]
        sanitized = sanitized[:64 - len(suffix)] + suffix
    return sanitized


sanitise_tool_name = sanitize_tool_name


def normalize_parameters(parameters):
    """Plain object schema (Issue #52): type="object", properties a
    dict, $schema dropped, required a list of strings if present."""
    if not isinstance(parameters, dict):
        return {"type": "object", "properties": {}}
    result = dict(parameters)
    result.pop("$schema", None)
    result["type"] = "object"
    if not isinstance(result.get("properties"), dict):
        result["properties"] = {}
    if "required" in result:
        required = result["required"]
        result["required"] = ([r for r in required if isinstance(r, str)]
                              if isinstance(required, list) else [])
    return result


normalise_parameters = normalize_parameters


class Tool:
    def __init__(self, name, description, parameters, func, read_only=False):
        # Issue #52: sanitise here so the registry key (and therefore
        # the name the model calls) is always a valid OpenAI function
        # name, and normalise parameters so .parameters/.schema() are
        # always a plain object schema. Valid built-ins are unchanged.
        self.name = sanitize_tool_name(name)
        self.description = description
        self.parameters = normalize_parameters(parameters)
        self.func = func
        self.read_only = read_only

    def schema(self):
        return {
            "type": "function",
            "function": {
                "name": sanitize_tool_name(self.name),
                "description": self.description,
                "parameters": normalize_parameters(self.parameters),
            },
        }


class Registry:
    """One place to add a tool: a schema, a function, and whether it writes."""

    def __init__(self):
        self._tools = {}

    def register(self, tool):
        self._tools[tool.name] = tool
        return tool

    def get(self, name):
        return self._tools.get(name)

    def schemas(self):
        return [tool.schema() for tool in self._tools.values()]

    def names(self):
        return list(self._tools)


class Containment:
    """A workspace jail. Containment, not isolation: see README.

    Every path is resolved with realpath before use, so `..` and symlinks are
    both refused. This check runs *after* the policy, so no rule can authorize
    escaping the workspace root.
    """

    def __init__(self, root, timeout=60, env_allow=()):
        self.root = os.path.realpath(root)
        self.timeout = timeout
        # Issue #11: a bare string would otherwise be iterated per
        # character, and non-strings crash env() with a TypeError.
        if env_allow is None:
            env_allow = ()
        if isinstance(env_allow, (str, bytes)):
            raise PolicyError(
                "env_allow must be a list of strings, not a single string")
        try:
            env_allow = tuple(env_allow)
        except TypeError:
            raise PolicyError("env_allow must be a list of strings")
        for item in env_allow:
            if not isinstance(item, str):
                raise PolicyError(
                    "env_allow entries must be strings, got %r" % (item,))
        # Issue #25: defense in depth -- Containment is constructed
        # directly in tests/embeddings too, so it refuses the same
        # empty / "=" / whitespace / loader entries load_policy does.
        validate_env_allow(env_allow)
        self.env_allow = env_allow

    def resolve(self, path):
        candidate = os.path.realpath(os.path.join(self.root, str(path or "")))
        if candidate == self.root or candidate.startswith(self.root + os.sep):
            return candidate, None
        return None, "error: path escapes the workspace: %s" % path

    def env(self):
        env = {key: os.environ[key] for key in ENV_ALLOW if key in os.environ}
        for key in self.env_allow:
            # Issue #25: never hand a loader (or malformed) name to a
            # child, even if env_allow was mutated after construction.
            if not isinstance(key, str) or env_allow_entry_problem(key):
                continue
            if key in os.environ:
                env[key] = os.environ[key]
        return env


def _read_file(containment, path=None, offset=0, limit=None):
    full, error = containment.resolve(path)
    if error:
        return error
    # Issue #32: bad argument types / values are tool results, not crashes.
    # offset=None keeps the old "or 0" behaviour; a negative offset clamps
    # to 0. limit=None/0 means "no limit" (existing behaviour); a negative
    # limit is an error instead of silently reading one line.
    if offset is None:
        offset = 0
    if isinstance(offset, bool) or not isinstance(offset, int):
        return "error: offset must be an integer, got %r" % (offset,)
    start = max(offset, 0)
    if limit is not None and (isinstance(limit, bool)
                              or not isinstance(limit, int)):
        return "error: limit must be an integer, got %r" % (limit,)
    if limit in (None, 0):
        want = None
    elif limit < 0:
        return "error: limit must not be negative, got %d" % limit
    else:
        want = limit
    parts = []
    total = 0
    skipped = 0
    taken = 0
    truncated = False
    # Issue #24: stream line by line instead of readlines(). Skipped lines
    # are not stored, reading stops once `limit` lines are taken, and the
    # returned text is capped at MAX_READ_FILE_BYTES.
    if os.path.isdir(full):
        return "error: %s is a directory" % path
    try:
        with open(full, "r", encoding="utf-8", errors="replace") as handle:
            while True:
                line = handle.readline()
                if not line:
                    break
                if skipped < start:
                    skipped += 1
                    continue
                encoded = line.encode("utf-8", "replace")
                if total + len(encoded) > MAX_READ_FILE_BYTES:
                    remaining = MAX_READ_FILE_BYTES - total
                    if remaining > 0:
                        parts.append(encoded[:remaining].decode(
                            "utf-8", "replace"))
                    truncated = True
                    break
                parts.append(line)
                total += len(encoded)
                taken += 1
                if want is not None and taken >= want:
                    break
    except OSError as exc:
        return "error: cannot read %s: %s" % (path, exc)
    if not parts and not truncated and start:
        return "error: offset %d is past the end of %s" % (start, path)
    result = "".join(parts)
    if truncated:
        result += ("\n... [bytes truncated: output exceeds %d byte cap] ...\n"
                   % MAX_READ_FILE_BYTES)
    return result


def _write_file(containment, path=None, content=None):
    full, error = containment.resolve(path)
    if error:
        return error
    # Issue #32: None / non-str content (including a missing argument,
    # which now defaults to None) is an error string, not a TypeError.
    if not isinstance(content, str):
        return "error: content must be a string, got %r" % (content,)
    if os.path.isdir(full):
        return "error: %s is a directory" % path
    try:
        parent = os.path.dirname(full)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(full, "w", encoding="utf-8") as handle:
            handle.write(content)
    except OSError as exc:
        return "error: cannot write %s: %s" % (path, exc)
    return "wrote %d bytes to %s" % (len(content.encode()), path)


def _edit_file(containment, path=None, old_string=None, new_string=None,
               replace_all=False):
    full, error = containment.resolve(path)
    if error:
        return error
    # Issue #32: non-str old/new (including missing arguments, which now
    # default to None) are error strings, not TypeErrors from count/replace.
    if not isinstance(old_string, str):
        return "error: old_string must be a string, got %r" % (old_string,)
    if not isinstance(new_string, str):
        return "error: new_string must be a string, got %r" % (new_string,)
    if not old_string:
        return "error: old_string must not be empty"
    if os.path.isdir(full):
        return "error: %s is a directory" % path
    try:
        with open(full, "r", encoding="utf-8") as handle:
            text = handle.read()
    except OSError as exc:
        return "error: cannot read %s: %s" % (path, exc)
    occurrences = text.count(old_string)
    if occurrences == 0:
        return "error: old_string not found in %s" % path
    if occurrences > 1 and not replace_all:
        return ("error: old_string appears %d times in %s; include more context "
                "or pass replace_all=true" % (occurrences, path))
    try:
        with open(full, "w", encoding="utf-8") as handle:
            handle.write(text.replace(old_string, new_string))
    except OSError as exc:
        return "error: cannot write %s: %s" % (path, exc)
    return "replaced %d occurrence(s) in %s" % (occurrences if replace_all else 1, path)


class _CappedBuffer:
    """Keep only the first and last halves of a stream, up to `cap` bytes.

    Bytes beyond the cap are counted and discarded as they arrive, so a
    command emitting unbounded output never buffers it all in memory.
    """

    def __init__(self, cap=MAX_BASH_STREAM_BYTES):
        self.cap = cap
        self.head = bytearray()
        self.tail = bytearray()
        self.total = 0

    def add(self, chunk):
        if not chunk:
            return
        self.total += len(chunk)
        half = self.cap // 2
        if len(self.head) < half:
            take = min(half - len(self.head), len(chunk))
            self.head.extend(chunk[:take])
            chunk = chunk[take:]
        if chunk:
            self.tail.extend(chunk)
            excess = len(self.tail) - (self.cap - half)
            if excess > 0:
                del self.tail[:excess]

    @property
    def truncated(self):
        return self.total > self.cap

    def text(self):
        if not self.truncated:
            return bytes(self.head + self.tail).decode("utf-8", "replace")
        marker = "\n... [%d bytes truncated] ...\n" % (self.total - self.cap)
        return (bytes(self.head).decode("utf-8", "replace") + marker
                + bytes(self.tail).decode("utf-8", "replace"))


def _drain_stream(stream, buffer):
    try:
        while True:
            chunk = stream.read1(_STREAM_CHUNK_BYTES)
            if not chunk:
                break
            buffer.add(chunk)
    except (OSError, ValueError):
        pass


def _cleanup_bash_process(process, threads):
    """Kill group, reap, close pipes, join drains (issue #41)."""
    if os.name != "nt":
        try:
            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                os.killpg(process.pid, signal.SIGKILL)  # leader already gone
            except (ProcessLookupError, PermissionError, OSError):
                pass
    else:
        try: process.kill()
        except (ProcessLookupError, PermissionError, OSError): pass
    interrupted = None
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired: pass
    except BaseException as error:  # second interrupt: defer, don't abort
        interrupted = error
    for stream in (process.stdout, process.stderr):
        try: stream.close()
        except (OSError, ValueError): pass
    for thread in threads:
        try:
            thread.join(timeout=5)
        except RuntimeError: pass  # never started
        except BaseException as error:
            if interrupted is None: interrupted = error
    if interrupted is not None: raise interrupted


def _run_bash(containment, command):
    kwargs = {"start_new_session": True} if os.name != "nt" else {}
    process = subprocess.Popen(command, shell=True, cwd=containment.root,
        env=containment.env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kwargs)
    # Issue #24: drain pipes into capped buffers, not communicate().
    stdout_buffer = _CappedBuffer()
    stderr_buffer = _CappedBuffer()
    threads = [threading.Thread(target=_drain_stream, args=(stream, buf),
                 daemon=True) for stream, buf in
               ((process.stdout, stdout_buffer), (process.stderr, stderr_buffer))]
    try:
        for thread in threads: thread.start()
        # Bounded by timeout: bg child inheriting pipes can outlive leader.
        deadline = time.monotonic() + containment.timeout
        timed_out = False
        try:
            process.wait(timeout=max(deadline - time.monotonic(), 0))
        except subprocess.TimeoutExpired:
            timed_out = True
        if not timed_out:
            for thread in threads:
                thread.join(timeout=max(deadline - time.monotonic(), 0))
                if thread.is_alive():
                    timed_out = True
                    break
        if timed_out:
            _cleanup_bash_process(process, threads)
            return "error: command timed out after %ds" % containment.timeout
    except BaseException:
        # Issue #41: interrupt must not leak leader/children/pipes/threads.
        try:
            _cleanup_bash_process(process, threads)
        except BaseException: pass
        raise
    for stream in (process.stdout, process.stderr):
        try: stream.close()
        except (OSError, ValueError): pass
    return "exit %d\nstdout:\n%s\nstderr:\n%s" % (process.returncode, stdout_buffer.text(), stderr_buffer.text())


def default_registry(containment):
    registry = Registry()
    registry.register(Tool(
        "read_file",
        "Read a text file from the workspace and return its contents.",
        {"type": "object", "properties": {
            "path": {"type": "string"},
            "offset": {"type": "integer", "description": "first line to return (0-based)"},
            "limit": {"type": "integer", "description": "how many lines to return"},
        }, "required": ["path"]},
        lambda **kwargs: _read_file(containment, **kwargs),
        read_only=True,
    ))
    registry.register(Tool(
        "write_file",
        "Write text to a file in the workspace, replacing it.",
        {"type": "object", "properties": {
            "path": {"type": "string"},
            "content": {"type": "string"},
        }, "required": ["path", "content"]},
        lambda **kwargs: _write_file(containment, **kwargs),
    ))
    registry.register(Tool(
        "edit_file",
        "Replace an exact string in a file. Fails unless the match is unique.",
        {"type": "object", "properties": {
            "path": {"type": "string"},
            "old_string": {"type": "string"},
            "new_string": {"type": "string"},
            "replace_all": {"type": "boolean"},
        }, "required": ["path", "old_string", "new_string"]},
        lambda **kwargs: _edit_file(containment, **kwargs),
    ))
    registry.register(Tool(
        "run_bash",
        "Run a shell command in the workspace and return exit code, stdout and stderr.",
        {"type": "object", "properties": {"command": {"type": "string"}},
         "required": ["command"]},
        lambda **kwargs: _run_bash(containment, **kwargs),
    ))
    return registry
