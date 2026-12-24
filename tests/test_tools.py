"""Containment and the built-in tools."""

import gc
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import warnings
from unittest import mock

from macroharness import tools
from macroharness.permissions import PolicyError


class ToolTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = os.path.realpath(self.directory.name)
        self.containment = tools.Containment(self.root, timeout=10)
        self.registry = tools.default_registry(self.containment)

    def call(self, name, **kwargs):
        return self.registry.get(name).func(**kwargs)

    def test_write_then_read_roundtrip(self):
        self.assertEqual(self.call("write_file", path="a.txt", content="hello"),
                         "wrote 5 bytes to a.txt")
        self.assertEqual(self.call("read_file", path="a.txt"), "hello")

    def test_relative_escape_is_refused(self):
        self.assertIn("escapes the workspace",
                      self.call("read_file", path="../secret.txt"))

    def test_absolute_escape_is_refused(self):
        self.assertIn("escapes the workspace",
                      self.call("write_file", path="/tmp/macro-escaped.txt", content="x"))

    def test_symlink_escape_is_refused(self):
        handle, outside = tempfile.mkstemp()
        os.close(handle)
        self.addCleanup(os.unlink, outside)
        os.symlink(outside, os.path.join(self.root, "link.txt"))
        self.assertIn("escapes the workspace", self.call("read_file", path="link.txt"))

    def test_write_creates_parent_directories(self):
        self.call("write_file", path="deep/nested/a.txt", content="x")
        self.assertTrue(os.path.exists(os.path.join(self.root, "deep/nested/a.txt")))

    def test_read_offset_and_limit(self):
        self.call("write_file", path="lines.txt", content="one\ntwo\nthree\n")
        self.assertEqual(self.call("read_file", path="lines.txt", offset=1, limit=1), "two\n")

    def test_read_past_the_end_is_an_error(self):
        self.call("write_file", path="lines.txt", content="one\n")
        self.assertIn("past the end", self.call("read_file", path="lines.txt", offset=9))

    def test_edit_requires_a_unique_match(self):
        self.call("write_file", path="a.txt", content="x\nx\n")
        self.assertIn("appears 2 times",
                      self.call("edit_file", path="a.txt", old_string="x", new_string="y"))
        self.assertEqual(
            self.call("edit_file", path="a.txt", old_string="x", new_string="y", replace_all=True),
            "replaced 2 occurrence(s) in a.txt")

    def test_edit_reports_a_missing_match(self):
        self.call("write_file", path="a.txt", content="hello")
        self.assertIn("not found",
                      self.call("edit_file", path="a.txt", old_string="nope", new_string="y"))

    def test_edit_refuses_an_empty_old_string(self):
        self.call("write_file", path="a.txt", content="hello")
        self.assertIn("must not be empty",
                      self.call("edit_file", path="a.txt", old_string="", new_string="y"))

    # Issue #32: common bad calls return "error:" strings, never raise.
    def test_read_missing_file_returns_error(self):
        result = self.call("read_file", path="nope.txt")
        self.assertTrue(result.startswith("error:"), result)
        self.assertIn("nope.txt", result)

    def test_read_directory_returns_error(self):
        os.mkdir(os.path.join(self.root, "adir"))
        result = self.call("read_file", path="adir")
        self.assertTrue(result.startswith("error:"), result)
        self.assertIn("directory", result)

    def test_read_non_int_offset_returns_error(self):
        self.call("write_file", path="a.txt", content="one\ntwo\n")
        for bad in ("x", 1.5, [1], True):
            with self.subTest(offset=bad):
                result = self.call("read_file", path="a.txt", offset=bad)
                self.assertTrue(result.startswith("error:"), result)
                self.assertIn("offset", result)

    def test_read_non_int_limit_returns_error(self):
        self.call("write_file", path="a.txt", content="one\ntwo\n")
        for bad in ("x", 1.5, [1], True):
            with self.subTest(limit=bad):
                result = self.call("read_file", path="a.txt", limit=bad)
                self.assertTrue(result.startswith("error:"), result)
                self.assertIn("limit", result)

    def test_read_negative_limit_returns_error(self):
        self.call("write_file", path="a.txt", content="one\ntwo\n")
        result = self.call("read_file", path="a.txt", limit=-1)
        self.assertTrue(result.startswith("error:"), result)
        self.assertIn("limit", result)

    def test_read_negative_offset_clamps_to_zero(self):
        self.call("write_file", path="a.txt", content="one\ntwo\n")
        self.assertEqual(self.call("read_file", path="a.txt", offset=-5),
                         "one\ntwo\n")

    def test_write_none_or_non_str_content_returns_error(self):
        for bad in (None, 123, b"bytes", ["x"]):
            with self.subTest(content=bad):
                result = self.call("write_file", path="b.txt", content=bad)
                self.assertTrue(result.startswith("error:"), result)
                self.assertIn("content", result)
        self.assertFalse(os.path.exists(os.path.join(self.root, "b.txt")))

    def test_write_missing_content_returns_error(self):
        result = self.call("write_file", path="b.txt")
        self.assertTrue(result.startswith("error:"), result)
        self.assertIn("content", result)

    def test_write_to_directory_returns_error(self):
        os.mkdir(os.path.join(self.root, "adir"))
        result = self.call("write_file", path="adir", content="x")
        self.assertTrue(result.startswith("error:"), result)
        self.assertIn("directory", result)

    def test_edit_missing_file_returns_error(self):
        result = self.call("edit_file", path="nope.txt",
                           old_string="a", new_string="b")
        self.assertTrue(result.startswith("error:"), result)
        self.assertIn("nope.txt", result)

    def test_edit_non_str_old_or_new_returns_error(self):
        self.call("write_file", path="a.txt", content="hello")
        for kwargs in ({"old_string": 123, "new_string": "y"},
                       {"old_string": None, "new_string": "y"},
                       {"old_string": "hello", "new_string": None},
                       {"old_string": "hello", "new_string": 42}):
            with self.subTest(kwargs=kwargs):
                result = self.call("edit_file", path="a.txt", **kwargs)
                self.assertTrue(result.startswith("error:"), result)
        # The file is untouched by the rejected edits.
        self.assertEqual(self.call("read_file", path="a.txt"), "hello")

    def test_bash_runs_in_the_workspace(self):
        self.assertIn(self.root, self.call("run_bash", command="pwd"))

    def test_bash_env_is_scrubbed(self):
        os.environ["MACRO_TEST_SECRET"] = "leaked"
        self.addCleanup(os.environ.pop, "MACRO_TEST_SECRET", None)
        self.assertNotIn("leaked", self.call("run_bash", command="echo $MACRO_TEST_SECRET"))

    def test_containment_rejects_bad_env_allow_entries(self):
        # Issue #25: Containment is the second gate (defense in depth);
        # it must refuse the same entries load_policy refuses.
        for bad in ("", "A=B", "A B", "A\nB", "LD_PRELOAD",
                    "LD_LIBRARY_PATH", "DYLD_INSERT_LIBRARIES",
                    "PYTHONPATH", "PYTHONSTARTUP", "NODE_OPTIONS"):
            with self.subTest(entry=bad):
                with self.assertRaises(PolicyError) as caught:
                    tools.Containment(self.root, env_allow=[bad])
                self.assertIn("env_allow", str(caught.exception))
                self.assertIn(repr(bad), str(caught.exception))

    def test_containment_env_never_passes_loader_variables(self):
        # Issue #25: even if env_allow is mutated after construction,
        # env() must not hand a loader variable to a child process.
        containment = tools.Containment(self.root, env_allow=["MY_TOKEN"])
        containment.env_allow = ("LD_PRELOAD", "PYTHONPATH", "MY_TOKEN")
        with mock.patch.dict(os.environ, {"LD_PRELOAD": "/tmp/evil.so",
                                          "PYTHONPATH": "/tmp/evil",
                                          "MY_TOKEN": "ok"}, clear=False):
            env = containment.env()
        self.assertNotIn("LD_PRELOAD", env)
        self.assertNotIn("PYTHONPATH", env)
        self.assertEqual(env.get("MY_TOKEN"), "ok")

    def test_bash_non_utf8_output_is_replaced_not_raised(self):
        command = (
            "%s -c \"import sys; "
            "sys.stdout.buffer.write(b'ok\\xff\\xfe\\n'); "
            "sys.stderr.buffer.write(b'err\\xff\\n')\"" % sys.executable
        )
        result = self.call("run_bash", command=command)
        self.assertIn("exit 0", result)
        self.assertIn("ok", result)
        self.assertIn("err", result)
        self.assertIn("\ufffd", result)


    def test_bash_large_output_is_capped_per_stream(self):
        command = (
            "%s -c \"import sys; "
            "sys.stdout.write('A' * 2000000 + 'B' * 3000000); "
            "sys.stderr.write('E' * 2000000)\"" % sys.executable
        )
        result = self.call("run_bash", command=command)
        self.assertIn("exit 0", result)
        # At most ~1 MiB kept per stream (plus markers), not the full 7 MB.
        self.assertLess(len(result), 2_200_000)
        self.assertGreaterEqual(result.count("bytes truncated"), 2)
        self.assertIn("A", result)
        self.assertIn("B", result)  # tail of stdout is preserved

    def test_read_file_without_limit_is_byte_capped(self):
        with open(os.path.join(self.root, "big.txt"), "w") as handle:
            handle.write(("x" * 99 + "\n") * 30000)  # ~3 MB
        result = self.call("read_file", path="big.txt")
        self.assertLessEqual(len(result), 1_048_576 + 200)
        self.assertIn("bytes truncated", result)
        self.assertTrue(result.startswith("x"))

    def test_read_file_limit_is_byte_capped(self):
        with open(os.path.join(self.root, "big.txt"), "w") as handle:
            handle.write(("y" * 99 + "\n") * 30000)  # ~3 MB
        result = self.call("read_file", path="big.txt", limit=1000000)
        self.assertLessEqual(len(result), 1_048_576 + 200)
        self.assertIn("bytes truncated", result)

    def test_read_file_limit_stops_reading_early(self):
        with open(os.path.join(self.root, "many.txt"), "w") as handle:
            handle.write("".join("line%d\n" % i for i in range(10000)))
        real_open = open
        counter = {"lines": 0}

        class CountingReader:
            def __init__(self, wrapped):
                self._wrapped = wrapped

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return self._wrapped.__exit__(*exc)

            def __iter__(self):
                for line in self._wrapped:
                    counter["lines"] += 1
                    yield line

            def readline(self, *args):
                line = self._wrapped.readline(*args)
                if line:
                    counter["lines"] += 1
                return line

            def readlines(self, *args):
                lines = self._wrapped.readlines(*args)
                counter["lines"] += len(lines)
                return lines

            def read(self, *args):
                data = self._wrapped.read(*args)
                counter["lines"] += data.count("\n")
                return data

        def counting_open(*args, **kwargs):
            return CountingReader(real_open(*args, **kwargs))

        with mock.patch("builtins.open", counting_open):
            result = self.call("read_file", path="many.txt", offset=10, limit=2)
        self.assertEqual(result, "line10\nline11\n")
        self.assertLessEqual(counter["lines"], 20)


    @unittest.skipIf(os.name == "nt", "background shell job syntax is POSIX-only")
    def test_bash_background_child_holding_pipe_times_out(self):
        # Regression: leader exits at once but a background child inherits
        # stdout/stderr and holds the pipes open. The overall wait must
        # still be bounded by the timeout (as communicate(timeout=...) was),
        # the process group must be killed, and the timeout error returned.
        containment = tools.Containment(self.root, timeout=1)
        registry = tools.default_registry(containment)
        started = time.monotonic()
        result = registry.get("run_bash").func(
            command="(sleep 5) & echo $! > bg.pid; echo done")
        elapsed = time.monotonic() - started
        self.assertIn("timed out", result)
        self.assertLess(elapsed, 3.0)
        with open(os.path.join(self.root, "bg.pid")) as handle:
            child_pid = int(handle.read().strip())
        for _ in range(20):
            try:
                os.kill(child_pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.1)
        else:
            self.fail("background child %d survived the timeout kill" % child_pid)

    def test_bash_timeout_kills_the_process(self):
        containment = tools.Containment(self.root, timeout=1)
        registry = tools.default_registry(containment)
        result = registry.get("run_bash").func(
            command='%s -c "import time; time.sleep(10)"' % sys.executable)
        self.assertIn("timed out", result)

    @unittest.skipIf(os.name == "nt", "POSIX process groups / shell job syntax")
    def test_bash_keyboard_interrupt_kills_process_group(self):
        # Issue #41: SIGINT during `sleep 30 & wait` must kill the whole
        # process group (leader + background child), propagate as
        # KeyboardInterrupt promptly, and leave no drain threads behind.
        containment = tools.Containment(self.root, timeout=10)
        registry = tools.default_registry(containment)
        before_threads = set(threading.enumerate())
        timer = threading.Timer(0.5, os.kill,
                                args=(os.getpid(), signal.SIGINT))
        started = time.monotonic()
        timer.start()
        try:
            with self.assertRaises(KeyboardInterrupt):
                registry.get("run_bash").func(
                    command="sleep 30 & echo $! > bg.pid; wait")
        finally:
            timer.cancel()
            timer.join(timeout=2)
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 5.0)
        with open(os.path.join(self.root, "bg.pid")) as handle:
            child_pid = int(handle.read().strip())
        alive = True
        for _ in range(20):
            try:
                os.kill(child_pid, 0)
            except ProcessLookupError:
                alive = False
                break
            time.sleep(0.1)
        if alive:  # do not leak the child into the test environment
            try:
                os.kill(child_pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        self.assertFalse(alive,
                         "background child %d survived KeyboardInterrupt" % child_pid)
        extra = [thread for thread in threading.enumerate()
                 if thread not in before_threads and thread.is_alive()]
        self.assertEqual(extra, [])

    @unittest.skipIf(os.name == "nt", "POSIX process groups / shell job syntax")
    def test_bash_keyboard_interrupt_closes_pipes_and_joins_threads(self):
        # Issue #41 (deterministic variant): a KeyboardInterrupt raised
        # from process.wait must still close both pipes and join the
        # drain threads, so no ResourceWarning / leaked threads remain.
        containment = tools.Containment(self.root, timeout=10)
        registry = tools.default_registry(containment)
        real_popen = subprocess.Popen
        captured = {}

        def capturing_popen(*args, **kwargs):
            proc = real_popen(*args, **kwargs)
            captured["process"] = proc
            real_wait = proc.wait
            calls = {"count": 0}

            def flaky_wait(timeout=None):
                calls["count"] += 1
                if calls["count"] == 1:
                    time.sleep(0.5)  # let the shell write bg.pid
                    raise KeyboardInterrupt
                return real_wait(timeout=timeout)

            proc.wait = flaky_wait
            return proc

        before_threads = set(threading.enumerate())
        with mock.patch.object(tools.subprocess, "Popen", capturing_popen):
            with self.assertRaises(KeyboardInterrupt):
                registry.get("run_bash").func(
                    command="sleep 30 & echo $! > bg.pid; wait")
        proc = captured["process"]
        # Clean up any leaked background child before asserting, so a
        # red run does not leave a stray `sleep 30` behind.
        leaked_pid = None
        pid_path = os.path.join(self.root, "bg.pid")
        if os.path.exists(pid_path):
            with open(pid_path) as handle:
                text = handle.read().strip()
            if text:
                leaked_pid = int(text)
                try:
                    os.kill(leaked_pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        self.assertTrue(proc.stdout.closed)
        self.assertTrue(proc.stderr.closed)
        self.assertIsNotNone(proc.poll())
        extra = [thread for thread in threading.enumerate()
                 if thread not in before_threads and thread.is_alive()]
        self.assertEqual(extra, [])
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            del proc
            captured.clear()
            gc.collect()
        resource_warnings = [w for w in caught
                             if issubclass(w.category, ResourceWarning)]
        self.assertEqual(resource_warnings, [])


class DecodeTests(unittest.TestCase):
    def test_valid_object(self):
        self.assertEqual(tools.decode_args('{"a": 1}'), ({"a": 1}, None))

    def test_empty_string_is_an_empty_object(self):
        self.assertEqual(tools.decode_args(""), ({}, None))

    def test_invalid_json(self):
        self.assertIsNotNone(tools.decode_args("{")[1])

    def test_non_object(self):
        self.assertIsNotNone(tools.decode_args("[1, 2]")[1])


class TruncateTests(unittest.TestCase):
    def test_short_text_is_untouched(self):
        self.assertEqual(tools.truncate("abc", 10), "abc")

    def test_long_text_keeps_head_and_tail(self):
        result = tools.truncate("a" * 100 + "b" * 100, 40)
        self.assertIn("characters truncated", result)
        self.assertTrue(result.startswith("a" * 20))
        self.assertTrue(result.endswith("b" * 20))


class SchemaTests(unittest.TestCase):
    def test_every_tool_exposes_an_openai_schema(self):
        registry = tools.default_registry(tools.Containment("/tmp"))
        names = registry.names()
        self.assertEqual(names, ["read_file", "write_file", "edit_file", "run_bash"])
        for schema in registry.schemas():
            self.assertEqual(schema["type"], "function")
            self.assertIn("name", schema["function"])
            self.assertEqual(schema["function"]["parameters"]["type"], "object")

    def test_read_only_tools_are_flagged(self):
        registry = tools.default_registry(tools.Containment("/tmp"))
        self.assertTrue(registry.get("read_file").read_only)
        self.assertFalse(registry.get("run_bash").read_only)

    def test_tool_name_with_spaces_dots_and_slashes_is_sanitised(self):
        # Issue #52 criterion 1: names must match ^[a-zA-Z0-9_-]{1,64}$.
        import re
        pattern = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
        for raw, expected in [
            ("my server__do thing", "my_server__do_thing"),
            ("srv__tool.with.dots", "srv__tool_with_dots"),
            ("srv__a/b", "srv__a_b"),
        ]:
            tool = tools.Tool(raw, "d", {"type": "object", "properties": {}},
                              lambda **kwargs: "ok")
            self.assertEqual(tool.name, expected)
            self.assertTrue(pattern.match(tool.schema()["function"]["name"]))
            self.assertEqual(tool.func(), "ok")

    def test_long_tool_name_is_truncated_with_deterministic_hash(self):
        # Issue #52 criterion 1: >64 chars -> <=64, deterministic,
        # prefix + short hash of the original so long names that
        # share a prefix cannot collide.
        import re
        pattern = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
        long_a = "a" * 70 + "b"
        long_b = "a" * 70 + "c"
        name_a = tools.sanitize_tool_name(long_a)
        name_b = tools.sanitize_tool_name(long_b)
        self.assertLessEqual(len(name_a), 64)
        self.assertTrue(pattern.match(name_a))
        self.assertTrue(pattern.match(name_b))
        self.assertEqual(name_a, tools.sanitize_tool_name(long_a))
        self.assertNotEqual(name_a, name_b)
        self.assertTrue(name_a.startswith("a" * 20))
        tool = tools.Tool(long_a, "d", {"type": "object", "properties": {}},
                          lambda **kwargs: "ok")
        self.assertEqual(tool.name, name_a)

    def test_tool_parameters_are_normalised_to_plain_object_schema(self):
        # Issue #52 criterion 2: type forced to "object", properties
        # a dict, $schema dropped, required a list of strings.
        tool = tools.Tool(
            "srv__tool", "d",
            {"$schema": "http://json-schema.org/draft-07/schema#",
             "type": ["object", "null"], "properties": "nope",
             "required": "text"},
            lambda **kwargs: "ok")
        params = tool.schema()["function"]["parameters"]
        self.assertEqual(params["type"], "object")
        self.assertEqual(params["properties"], {})
        self.assertNotIn("$schema", params)
        self.assertEqual(params["required"], [])
        tool2 = tools.Tool(
            "srv__tool2", "d",
            {"type": ["object", "null"],
             "properties": {"text": {"type": "string"}},
             "required": ["text", 42, None]},
            lambda **kwargs: "ok")
        params2 = tool2.schema()["function"]["parameters"]
        self.assertEqual(params2["type"], "object")
        self.assertEqual(params2["properties"], {"text": {"type": "string"}})
        self.assertEqual(params2["required"], ["text"])
        self.assertEqual(tools.normalize_parameters(None),
                         {"type": "object", "properties": {}})
        self.assertEqual(tools.normalize_parameters("nope"),
                         {"type": "object", "properties": {}})

    def test_builtin_tool_schemas_are_byte_identical(self):
        # Issue #52 criterion 4: valid built-ins pass through unchanged.
        import json
        registry = tools.default_registry(tools.Containment("/tmp"))
        expected = [
            {"type": "function", "function": {"name": "read_file", "description": "Read a text file from the workspace and return its contents.", "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "offset": {"type": "integer", "description": "first line to return (0-based)"}, "limit": {"type": "integer", "description": "how many lines to return"}}, "required": ["path"]}}},
            {"type": "function", "function": {"name": "write_file", "description": "Write text to a file in the workspace, replacing it.", "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}}, "required": ["path", "content"]}}},
            {"type": "function", "function": {"name": "edit_file", "description": "Replace an exact string in a file. Fails unless the match is unique.", "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "old_string": {"type": "string"}, "new_string": {"type": "string"}, "replace_all": {"type": "boolean"}}, "required": ["path", "old_string", "new_string"]}}},
            {"type": "function", "function": {"name": "run_bash", "description": "Run a shell command in the workspace and return exit code, stdout and stderr.", "parameters": {"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]}}},
        ]
        self.assertEqual(registry.schemas(), expected)
        self.assertEqual([json.dumps(s) for s in registry.schemas()],
                         [json.dumps(s) for s in expected])


if __name__ == "__main__":
    unittest.main()
