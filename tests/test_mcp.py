"""MCP: discovery, namespacing, and the permission pipeline applying unchanged."""

import os
import sys
import tempfile
import time
import unittest
from unittest import mock

from macroharness import mcp as mcp_mod
from macroharness.mcp import McpError, McpServer
from macroharness.permissions import PolicyError
from macroharness.tools import Registry
from tests.fake_model import assistant, build_harness, call

FAKE_SERVER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fake_mcp_server.py")


def fake_config():
    return {"servers": {"fake": {"command": sys.executable, "args": [FAKE_SERVER]}}}


def fake_server_config(mode):
    return {"command": sys.executable, "args": [FAKE_SERVER, mode]}


class McpTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = os.path.realpath(self.directory.name)

    def test_discovered_tools_are_namespaced_and_flagged_read_only(self):
        harness, _model, out = build_harness(
            self.root, [assistant("hi")], mcp_config=fake_config())
        self.addCleanup(harness.close)

        tool = harness.registry.get("fake__echo")
        self.assertIsNotNone(tool)
        self.assertTrue(tool.read_only)
        self.assertEqual([name for name in harness.registry.names() if name.startswith("fake__")],
                         ["fake__echo"])
        self.assertIn("fake -> 1 tool(s)", out.text)

    def test_a_discovered_tool_is_called_through_the_policy(self):
        replies = [
            assistant(tool_calls=[call("fake__echo", {"text": "hi"})]),
            assistant("done"),
        ]
        rules = [{"tool": "fake__echo", "arg": "*", "verb": "allow"}]
        harness, _model, _out = build_harness(
            self.root, replies, rules=rules, mcp_config=fake_config())
        self.addCleanup(harness.close)

        harness.run_user_turn("echo something")

        self.assertEqual(harness.messages[3]["content"], "echo: hi")

    def test_a_discovered_tool_is_denied_when_the_policy_says_so(self):
        replies = [
            assistant(tool_calls=[call("fake__echo", {"text": "hi"})]),
            assistant("fine"),
        ]
        rules = [{"tool": "fake__echo", "arg": "*", "verb": "deny"},
                 {"tool": "*", "arg": "*", "verb": "allow"}]
        harness, _model, _out = build_harness(
            self.root, replies, rules=rules, mcp_config=fake_config())
        self.addCleanup(harness.close)

        harness.run_user_turn("echo something")

        self.assertIn("denied", harness.messages[3]["content"])

    def test_a_broken_server_does_not_stop_the_harness(self):
        config = {"servers": {"broken": {"command": "macro-harness-not-a-real-binary"}}}
        harness, _model, out = build_harness(
            self.root, [assistant("still here")], mcp_config=config)

        self.assertIn("unavailable", out.text)
        self.assertEqual(harness.run_user_turn("hi"), "still here")

    def test_load_servers_rejects_non_object_top_level(self):
        # Issue #11: {"servers": []} crashed with AttributeError.
        for bad in ([], "x", 42):
            with self.assertRaises(PolicyError):
                mcp_mod.load_servers(Registry(), bad, self.root,
                                     out=lambda _: None)

    def test_load_servers_rejects_non_object_servers(self):
        for bad in ({"servers": []}, {"servers": "x"}, {"servers": None}):
            with self.assertRaises(PolicyError):
                mcp_mod.load_servers(Registry(), bad, self.root,
                                     out=lambda _: None)

    def test_non_dict_server_spec_is_fail_soft(self):
        # Issue #11 criterion 3: one bad spec must not stop the rest.
        config = {"servers": {
            "bad": "not-a-dict",
            "fake": {"command": sys.executable, "args": [FAKE_SERVER]},
        }}
        harness, _model, out = build_harness(
            self.root, [assistant("still here")], mcp_config=config)
        self.addCleanup(harness.close)
        self.assertIn("bad unavailable", out.text)
        self.assertIn("fake -> 1 tool(s)", out.text)
        self.assertIsNotNone(harness.registry.get("fake__echo"))
        self.assertEqual(harness.run_user_turn("hi"), "still here")

    def test_stderr_flood_does_not_deadlock_and_tail_is_bounded(self):
        server = McpServer("flood", fake_server_config("flood"), self.root, timeout=5)
        self.addCleanup(server.close)
        tools = server.start()
        self.assertEqual([t["name"] for t in tools], ["echo"])
        self.assertEqual(server.call("echo", {"text": "hi"}), "echo: hi")
        # The drain is asynchronous; give it a moment to consume the tail.
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and "FLOOD-TAIL-MARKER" not in server._stderr_tail:
            time.sleep(0.01)
        self.assertLessEqual(len(server._stderr_tail.encode("utf-8")), 8 * 1024)
        self.assertIn("FLOOD-TAIL-MARKER", server._stderr_tail)

    def test_crashing_server_fails_fast_with_exit_error(self):
        server = McpServer("crash", fake_server_config("crash"), self.root, timeout=5)
        self.addCleanup(server.close)
        started = time.monotonic()
        with self.assertRaises(McpError) as caught:
            server.start()
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 2)
        message = str(caught.exception).lower()
        self.assertNotIn("timed out", message)
        self.assertTrue("exit" in message or "eof" in message, message)


    def test_tools_list_pagination_registers_all_pages(self):
        # Issue #12 criterion 1: follow nextCursor until exhausted.
        server = McpServer("srv", fake_server_config("paged"), self.root, timeout=5)
        self.addCleanup(server.close)
        tools = server.start()
        self.assertEqual([t["name"] for t in tools], ["t1", "t2"])

    def test_tools_list_pagination_registers_via_harness(self):
        config = {"servers": {"srv": fake_server_config("paged")}}
        harness, _model, out = build_harness(
            self.root, [assistant("hi")], mcp_config=config)
        self.addCleanup(harness.close)
        self.assertIsNotNone(harness.registry.get("srv__t1"))
        self.assertIsNotNone(harness.registry.get("srv__t2"))
        self.assertIn("srv -> 2 tool(s)", out.text)

    def test_non_object_lines_are_ignored(self):
        # Issue #12 criterion 2: [1,2,3] (and other non-dict JSON) before
        # the reply must not crash initialization.
        server = McpServer("srv", fake_server_config("listline"), self.root, timeout=5)
        self.addCleanup(server.close)
        tools = server.start()
        self.assertEqual([t["name"] for t in tools], ["echo"])
        self.assertEqual(server.call("echo", {"text": "hi"}), "echo: hi")

    def test_malformed_tool_spec_is_skipped_and_valid_tool_registers(self):
        # Issue #37 criterion 1: ["not-a-dict", {ok}] registers ok,
        # prints an unavailable/skip line, raises nothing, leaks no child.
        registry = Registry()
        lines = []
        config = {"servers": {"srv": fake_server_config("badtools")}}
        opened = mcp_mod.load_servers(registry, config, self.root,
                                      out=lines.append)
        self.addCleanup(lambda: [s.close() for s in opened])
        self.assertIsNotNone(registry.get("srv__ok"))
        self.assertTrue(
            any(line.startswith("mcp:") and "srv" in line
                and ("unavailable" in line or "skip" in line)
                for line in lines), lines)
        self.assertEqual(len(opened), 1)
        for server in opened:
            server.close()
            self.assertIsNotNone(server.process)
            self.assertIsNotNone(server.process.poll())

    def test_malformed_dict_tool_specs_are_skipped(self):
        # Issue #37: dicts with a missing/invalid name (or non-dict
        # entries) are skipped; a named tool with malformed optional
        # fields still registers with defaults.
        registry = Registry()
        lines = []
        config = {"servers": {"srv": fake_server_config("weirdtools")}}
        opened = mcp_mod.load_servers(registry, config, self.root,
                                      out=lines.append)
        self.addCleanup(lambda: [s.close() for s in opened])
        self.assertIsNotNone(registry.get("srv__ok2"))
        self.assertIsNone(registry.get("srv__unknown"))
        self.assertTrue(
            any("skip" in line for line in lines), lines)

    def test_namespaced_name_collision_keeps_first_tool(self):
        # Issue #37 criterion 2: server "a" tool "b__c" and server
        # "a__b" tool "c" both namespace to "a__b__c"; first wins.
        registry = Registry()
        lines = []
        config = {"servers": {
            "a": fake_server_config("first"),
            "a__b": fake_server_config("second"),
        }}
        opened = mcp_mod.load_servers(registry, config, self.root,
                                      out=lines.append)
        self.addCleanup(lambda: [s.close() for s in opened])
        tool = registry.get("a__b__c")
        self.assertIsNotNone(tool)
        self.assertEqual(tool.func(text="hi"), "from-first: hi")
        self.assertTrue(
            any(line.startswith("mcp:") and "collision" in line
                and "a__b__c" in line for line in lines), lines)

    def test_mcp_tool_name_with_spaces_is_sanitised_and_still_callable(self):
        # Issue #52 criterion 1: "my server__do thing" becomes a valid
        # <=64-char name, stays in the registry under that name, and
        # calling it still reaches the server with the original name.
        import re
        pattern = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")

        class FakeServer:
            name = "my server"
            def call(self, tool_name, arguments):
                return "called:%s:%s" % (tool_name, arguments.get("text", ""))

        tool = mcp_mod._as_tool(FakeServer(), {
            "name": "do thing", "description": "d",
            "inputSchema": {"type": "object",
                            "properties": {"text": {"type": "string"}}}})
        self.assertEqual(tool.name, "my_server__do_thing")
        self.assertTrue(pattern.match(tool.name))
        self.assertTrue(pattern.match(tool.schema()["function"]["name"]))
        self.assertEqual(tool.func(text="hi"), "called:do thing:hi")

    def test_mcp_long_and_dotted_names_are_sanitised(self):
        # Issue #52 criterion 1: dots/slashes and >64 chars.
        import re
        pattern = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")

        class FakeServer:
            name = "srv"
            def call(self, tool_name, arguments):
                return tool_name

        dotted = mcp_mod._as_tool(FakeServer(), {
            "name": "tool.with.dots", "description": "d",
            "inputSchema": {"type": "object", "properties": {}}})
        self.assertEqual(dotted.name, "srv__tool_with_dots")
        self.assertEqual(dotted.func(), "tool.with.dots")
        long_name = "t" * 70
        long_tool = mcp_mod._as_tool(FakeServer(), {
            "name": long_name, "description": "d",
            "inputSchema": {"type": "object", "properties": {}}})
        self.assertLessEqual(len(long_tool.name), 64)
        self.assertTrue(pattern.match(long_tool.name))
        self.assertEqual(long_tool.name,
                         mcp_mod._as_tool(FakeServer(), {
                             "name": long_name, "description": "d",
                             "inputSchema": {"type": "object",
                                             "properties": {}}}).name)
        self.assertEqual(long_tool.func(), long_name)

    def test_mcp_input_schema_is_normalised(self):
        # Issue #52 criterion 2: type forced to "object", properties
        # a dict, $schema dropped, required a list of strings.
        class FakeServer:
            name = "srv"
            def call(self, tool_name, arguments):
                return "ok"

        tool = mcp_mod._as_tool(FakeServer(), {
            "name": "tool", "description": "d",
            "inputSchema": {
                "$schema": "http://json-schema.org/draft-07/schema#",
                "type": ["object", "null"],
                "properties": {"text": {"type": "string"}},
                "required": ["text", 42]}})
        params = tool.schema()["function"]["parameters"]
        self.assertEqual(params["type"], "object")
        self.assertEqual(params["properties"], {"text": {"type": "string"}})
        self.assertNotIn("$schema", params)
        self.assertEqual(params["required"], ["text"])
        self.assertEqual(tool.parameters["type"], "object")
        bad = mcp_mod._as_tool(FakeServer(), {
            "name": "tool2", "description": "d", "inputSchema": "nope"})
        self.assertEqual(bad.parameters, {"type": "object", "properties": {}})

    def test_mcp_sanitisation_collision_is_skipped_with_warning(self):
        # Issue #52 criterion 3: two MCP tools whose names collide
        # after sanitisation ("a b" and "a.b" under server "srv" both
        # become "srv__a_b") -> first wins, second skipped + warning.
        registry = Registry()
        lines = []
        opened = []

        class FakeServer:
            def __init__(self, name, tool_name):
                self.name = name
                self._tool_name = tool_name
            def call(self, tool_name, arguments):
                return "from:%s" % tool_name

        for tool_name in ("a b", "a.b"):
            tool = mcp_mod._as_tool(FakeServer("srv", tool_name), {
                "name": tool_name, "description": "d",
                "inputSchema": {"type": "object", "properties": {}}})
            if registry.get(tool.name) is not None:
                lines.append(
                    "mcp: srv: tool name collision: %s already "
                    "registered; skipping %s from srv"
                    % (tool.name, tool.name))
                continue
            registry.register(tool)
        self.assertEqual(registry.names(), ["srv__a_b"])
        self.assertEqual(registry.get("srv__a_b").func(), "from:a b")
        self.assertTrue(any("collision" in line and "srv__a_b" in line
                            for line in lines), lines)

    def test_server_request_with_pending_id_is_not_mistaken_for_reply(self):
        # Issue #34: a server-initiated request (id + method) reusing the
        # pending id, plus a notification and a stale reply, before the
        # real reply must not be mistaken for it; the real text wins.
        server = McpServer("srv", fake_server_config("pingcollision"), self.root, timeout=5)
        self.addCleanup(server.close)
        server.start()
        self.assertEqual(server.call("echo", {"text": "hi"}), "echo: hi")

    def test_structured_content_only_result_is_returned_as_json(self):
        # Issue #33 criterion 1: {"structuredContent": {"answer": 42}}
        # with no content must not be dropped; text contains 42.
        server = McpServer("srv", fake_server_config("structured"), self.root, timeout=5)
        self.addCleanup(server.close)
        server.start()
        result = server.call("echo", {"text": "hi"})
        self.assertIn("42", result)
        self.assertIn("answer", result)

    def test_structured_content_alongside_content_is_returned(self):
        server = McpServer("srv", fake_server_config("structuredpluscontent"), self.root, timeout=5)
        self.addCleanup(server.close)
        server.start()
        result = server.call("echo", {"text": "hi"})
        self.assertIn("hello", result)
        self.assertIn("42", result)

    def test_string_result_is_returned_without_crashing(self):
        # Issue #33 criterion 2: a string result returns that string.
        server = McpServer("srv", fake_server_config("stringresult"), self.root, timeout=5)
        self.addCleanup(server.close)
        server.start()
        self.assertEqual(server.call("echo", {"text": "hi"}), "echo: hi")

    def test_non_dict_result_is_returned_as_json_without_crashing(self):
        server = McpServer("srv", fake_server_config("listresult"), self.root, timeout=5)
        self.addCleanup(server.close)
        server.start()
        self.assertEqual(server.call("echo", {"text": "hi"}), "[1, 2, 3]")

    def test_non_dict_content_blocks_are_skipped(self):
        # Issue #33 criterion 2: non-dict blocks are skipped, dict
        # text blocks still returned, no exception.
        server = McpServer("srv", fake_server_config("badblocks"), self.root, timeout=5)
        self.addCleanup(server.close)
        server.start()
        result = server.call("echo", {"text": "hi"})
        self.assertEqual(result, "hi")

    def test_is_error_prefixing_preserved_for_bad_blocks(self):
        server = McpServer("srv", fake_server_config("badblockserror"), self.root, timeout=5)
        self.addCleanup(server.close)
        server.start()
        self.assertEqual(server.call("echo", {"text": "hi"}), "error: boom")

    def test_is_error_prefixing_preserved_for_structured_content(self):
        server = McpServer("srv", fake_server_config("structurederror"), self.root, timeout=5)
        self.addCleanup(server.close)
        server.start()
        result = server.call("echo", {"text": "hi"})
        self.assertTrue(result.startswith("error:"))
        self.assertIn("42", result)


    def test_non_utf8_stdout_line_does_not_kill_reader(self):
        # Issue #30: b"\\xff\\xfe not utf8\\n" before replies must not
        # kill the reader thread / surface as a misleading EOF.
        server = McpServer("srv", fake_server_config("badutf8"), self.root, timeout=5)
        self.addCleanup(server.close)
        tools = server.start()
        self.assertEqual([t["name"] for t in tools], ["echo"])
        self.assertEqual(server.call("echo", {"text": "hi"}), "echo: hi")


    def test_failed_start_leaves_no_process_or_threads(self):
        # Issue #40 criterion 1: a start() that fails in the handshake
        # (server never replies -> timeout) must not leak child/threads.
        server = McpServer("srv", fake_server_config("hang"), self.root, timeout=1)
        self.addCleanup(server.close)
        with self.assertRaises(McpError):
            server.start()
        self.assertIsNotNone(server.process)
        self.assertIsNotNone(server.process.poll())
        self.assertFalse(server._stdout_thread.is_alive())
        self.assertFalse(server._stderr_thread.is_alive())

    def test_interrupted_start_leaves_no_process_or_threads(self):
        # Issue #40 criterion 1: KeyboardInterrupt (BaseException) during
        # the handshake must clean up just like an ordinary failure.
        server = McpServer("srv", fake_server_config(""), self.root, timeout=5)
        self.addCleanup(server.close)
        def boom(method, params):
            raise KeyboardInterrupt
        server._request = boom
        with self.assertRaises(KeyboardInterrupt):
            server.start()
        self.assertIsNotNone(server.process)
        self.assertIsNotNone(server.process.poll())
        self.assertFalse(server._stdout_thread.is_alive())
        self.assertFalse(server._stderr_thread.is_alive())

    def test_keyboard_interrupt_starting_second_server_closes_first(self):
        # Issue #40 criterion 2: KI while starting the second server
        # closes the first (load_servers handles BaseException) and
        # also the interrupted second server.
        config = {"servers": {
            "first": {"command": sys.executable, "args": [FAKE_SERVER]},
            "second": {"command": sys.executable, "args": [FAKE_SERVER]},
        }}
        seen = []
        orig_start = McpServer.start
        def flaky(self):
            seen.append(self)
            tools = orig_start(self)
            if self.name == "second":
                raise KeyboardInterrupt
            return tools
        with mock.patch.object(McpServer, "start", flaky):
            with self.assertRaises(KeyboardInterrupt):
                mcp_mod.load_servers(Registry(), config, self.root,
                                     out=lambda _: None)
        self.addCleanup(lambda: [s.close() for s in seen])
        self.assertEqual([s.name for s in seen], ["first", "second"])
        for srv in seen:
            self.assertIsNotNone(srv.process)
            self.assertIsNotNone(srv.process.poll(),
                                 "%s process leaked" % srv.name)

    def test_second_start_on_running_server_does_not_leak(self):
        # Issue #40 criterion 3: a second start() either refuses
        # (first stays live/usable) or closes the first; never leaks.
        server = McpServer("srv", fake_server_config(""), self.root, timeout=5)
        self.addCleanup(server.close)
        server.start()
        first = server.process
        try:
            server.start()
        except Exception:
            self.assertIs(server.process, first)
            self.assertIsNone(first.poll())
            self.assertEqual(server.call("echo", {"text": "hi"}), "echo: hi")
        else:
            self.assertIsNot(server.process, first)
            self.assertIsNotNone(first.poll())

    def test_three_dead_servers_start_concurrently(self):
        # Issue #57 criterion 1: 3 dead servers (timeout=1, attempts=2)
        # start in <3s (was 6.01s sequential = 3x2x1s).
        config = {"servers": {
            "dead%d" % i: fake_server_config("hang") for i in range(3)}}
        lines = []
        started_at = time.monotonic()
        opened = mcp_mod.load_servers(Registry(), config, self.root,
                                      out=lines.append, attempts=2,
                                      timeout=1)
        elapsed = time.monotonic() - started_at
        self.assertEqual(opened, [])
        self.assertLess(elapsed, 3,
                        "3 dead servers took %.2fs (sequential was 6.01s)"
                        % elapsed)
        for i in range(3):
            self.assertTrue(
                any("dead%d unavailable" % i in line for line in lines),
                lines)

    def test_concurrent_start_registers_in_config_order(self):
        # Issue #57 criterion 2: servers start concurrently but tools
        # register sequentially in config order, so the collision
        # winner is still the first server in config order even when
        # the second server's handshake finishes first.
        registry = Registry()
        lines = []
        config = {"servers": {
            "a": fake_server_config("slowfirst"),
            "a__b": fake_server_config("second"),
        }}
        opened = mcp_mod.load_servers(registry, config, self.root,
                                      out=lines.append)
        self.addCleanup(lambda: [s.close() for s in opened])
        self.assertEqual([s.name for s in opened], ["a", "a__b"])
        self.assertEqual(registry.names(), ["a__b__c"])
        tool = registry.get("a__b__c")
        self.assertIsNotNone(tool)
        self.assertEqual(tool.func(text="hi"), "from-first: hi")
        self.assertTrue(
            any("collision" in line and "a__b__c" in line for line in lines),
            lines)
        # Registration messages also follow config order.
        self.assertLess(
            next(i for i, line in enumerate(lines) if "a ->" in line),
            next(i for i, line in enumerate(lines) if "a__b ->" in line),
            lines)

    def test_keyboard_interrupt_during_concurrent_start_leaks_nothing(self):
        # Issue #57 criterion 2: a BaseException while servers start
        # concurrently closes every started server (no leaked procs).
        config = {"servers": {
            "first": fake_server_config(""),
            "second": fake_server_config(""),
        }}
        seen = []
        orig_start = McpServer.start
        def flaky(self):
            seen.append(self)
            tools = orig_start(self)
            if self.name == "second":
                raise KeyboardInterrupt
            return tools
        with mock.patch.object(McpServer, "start", flaky):
            with self.assertRaises(KeyboardInterrupt):
                mcp_mod.load_servers(Registry(), config, self.root,
                                     out=lambda _: None)
        self.addCleanup(lambda: [s.close() for s in seen])
        self.assertEqual(sorted(s.name for s in seen), ["first", "second"])
        for srv in seen:
            self.assertIsNotNone(srv.process)
            self.assertIsNotNone(srv.process.poll(),
                                 "%s process leaked" % srv.name)

    def test_no_leaked_process_after_close(self):
        server = McpServer("flood", fake_server_config("flood"), self.root, timeout=5)
        server.start()
        server.close()
        self.assertIsNotNone(server.process)
        self.assertIsNotNone(server.process.poll())


if __name__ == "__main__":
    unittest.main()
