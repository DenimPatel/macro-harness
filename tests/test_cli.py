"""The CLI surface: wiring a workspace, the API key check, and the REPL."""

import contextlib
import io
import json
import os
import tempfile
import unittest
from tests.fake_model import Collector, ScriptedModel, assistant, build_harness, call
from unittest import mock

from macroharness import __main__ as cli
from macroharness.model import ModelError
from macroharness.permissions import PolicyError
from tests.test_context import padded, conversation
from tests.fake_model import Collector, ScriptedModel, assistant, build_harness


class BuildTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = os.path.realpath(self.directory.name)

    def args(self, *extra):
        return cli.build_parser().parse_args(["--workspace", self.root] + list(extra))

    def build(self, *extra, **kwargs):
        return cli.build(self.args(*extra), model=ScriptedModel([assistant("hi")]),
                         trust_prompt=lambda _question: True, out=Collector(), **kwargs)

    def test_build_wires_the_workspace_state(self):
        harness = self.build()
        self.addCleanup(harness.close)
        state = os.path.join(self.root, ".macroharness")
        self.assertEqual(harness.root, self.root)
        self.assertTrue(os.path.exists(os.path.join(state, "policy.json")))
        self.assertTrue(os.path.exists(os.path.join(state, "mcp.json")))
        self.assertTrue(os.path.exists(os.path.join(state, ".gitignore")))
        self.assertTrue(os.path.isdir(os.path.join(state, "sessions")))
        self.assertIsNotNone(harness.registry.get("task"))
        self.assertIsNotNone(harness.registry.get("edit_file"))

    def test_build_runs_a_turn_with_the_injected_model(self):
        harness = self.build()
        self.addCleanup(harness.close)
        self.assertEqual(harness.run_user_turn("hi"), "hi")

    def test_main_runs_a_one_shot_prompt_without_the_repl(self):
        harness, model, out = build_harness(self.root, [assistant("the repo is small")])
        with mock.patch.object(cli, "build", return_value=harness):
            self.assertEqual(cli.main(["summarize", "this", "repo"]), 0)
        self.assertEqual(model.requests[0]["messages"][-1],
                         {"role": "user", "content": "summarize this repo"})
        self.assertIn("the repo is small", out.text)

    def test_missing_api_key_is_a_clear_error(self):
        os.environ.pop("MACRO_MISSING_KEY", None)
        with self.assertRaises(PolicyError) as caught:
            cli.build(self.args("--api-key-env", "MACRO_MISSING_KEY"),
                      trust_prompt=lambda _question: True, out=Collector())
        self.assertIn("MACRO_MISSING_KEY", str(caught.exception))

    def test_missing_api_key_leaves_no_new_session_file(self):
        # Issue #45: a failed build() must not leave an empty session
        # file that later hides the real previous conversation.
        os.environ.pop("MACRO_MISSING_KEY", None)
        first = self.build()
        first.run_user_turn("remember this")
        first_id = first.session.id
        first.close()
        sessions_dir = os.path.join(self.root, ".macroharness", "sessions")
        before = sorted(os.listdir(sessions_dir))
        with self.assertRaises(PolicyError):
            cli.build(self.args("--api-key-env", "MACRO_MISSING_KEY"),
                      trust_prompt=lambda _question: True, out=Collector())
        self.assertEqual(sorted(os.listdir(sessions_dir)), before)
        # And "latest" still resolves to the real previous session.
        resumed = self.build("--resume")
        self.addCleanup(resumed.close)
        self.assertEqual(resumed.session.id, first_id)

    def test_non_interactive_refuses_an_untrusted_policy(self):
        with self.assertRaises(PolicyError) as caught:
            cli.build(self.args("--non-interactive"),
                      model=ScriptedModel([assistant("hi")]), out=Collector())
        self.assertIn("not trusted", str(caught.exception))

    def test_load_mcp_config_rejects_non_object_top_level(self):
        # Issue #11: top-level non-object must raise PolicyError.
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "mcp.json")
            with open(path, "w") as handle:
                json.dump([], handle)
            with self.assertRaises(PolicyError) as caught:
                cli.load_mcp_config(path)
            self.assertIn(path, str(caught.exception))

    def test_load_mcp_config_rejects_non_object_servers(self):
        # Issue #11: {"servers": []} must raise PolicyError, not crash.
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "mcp.json")
            with open(path, "w") as handle:
                json.dump({"servers": []}, handle)
            with self.assertRaises(PolicyError) as caught:
                cli.load_mcp_config(path)
            self.assertIn(path, str(caught.exception))
            self.assertIn("servers", str(caught.exception))

    def test_load_mcp_config_accepts_valid_shape(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "mcp.json")
            with open(path, "w") as handle:
                json.dump({"servers": {}}, handle)
            self.assertEqual(cli.load_mcp_config(path), {"servers": {}})

    def test_build_rejects_bad_env_allow_policy(self):
        # Issue #11 end-to-end: bad env_allow in policy.json fails build.
        state = os.path.join(self.root, ".macroharness")
        os.makedirs(state, exist_ok=True)
        with open(os.path.join(state, "policy.json"), "w") as handle:
            json.dump({"version": 1, "rules": [],
                       "env_allow": "DEEPSEEK_API_KEY"}, handle)
        with self.assertRaises(PolicyError):
            self.build()

    def test_resume_of_an_unknown_session_is_an_error(self):
        with self.assertRaises(PolicyError):
            self.build("--resume", "no-such-session")

    def test_resume_of_a_written_session_replays_it(self):
        first = self.build()
        first.run_user_turn("remember this")
        session_id = first.session.id
        first.close()

        resumed = self.build("--resume", session_id)
        self.addCleanup(resumed.close)
        self.assertEqual(resumed.session.id, session_id)
        self.assertIn("remember this",
                      [message.get("content") for message in resumed.messages])

    def test_resume_without_an_id_takes_the_latest(self):
        first = self.build()
        first.run_user_turn("first session")
        first.close()
        resumed = self.build("--resume")
        self.addCleanup(resumed.close)
        self.assertEqual(resumed.session.id, first.session.id)


class MetaTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = os.path.realpath(self.directory.name)

    def test_meta_commands_print_something_useful(self):
        harness, _model, out = build_harness(self.root, [assistant("hi")])
        harness.run_user_turn("hi")
        for command in ("/tokens", "/session", "/rules", "/compact"):
            cli.meta(harness, command, out)
        self.assertIn("total:", out.text)
        self.assertIn(harness.session.id, out.text)
        self.assertIn("policy:", out.text)
        self.assertIn("compact:", out.text)

    def test_unknown_command_says_so(self):
        harness, _model, out = build_harness(self.root, [assistant("hi")])
        self.assertFalse(cli.meta(harness, "/nonsense", out))
        self.assertIn("unknown command", out.text)

    def test_exit_asks_the_repl_to_stop(self):
        harness, _model, out = build_harness(self.root, [assistant("hi")])
        self.assertTrue(cli.meta(harness, "/exit", out))

    def test_compact_with_failing_summarizer_keeps_repl_running(self):
        harness, _model, out = build_harness(self.root, [ModelError("boom")])
        harness.messages = padded(conversation())
        before = list(harness.messages)
        with mock.patch("builtins.input", side_effect=["/compact", "/exit"]):
            cli.repl(harness, out=out)
        self.assertIn("compact", out.text)
        self.assertEqual(harness.messages, before)

    def test_repl_runs_a_turn_then_exits(self):
        harness, _model, out = build_harness(self.root, [assistant("hello")])
        with mock.patch("builtins.input", side_effect=["hi", "/exit"]):
            cli.repl(harness, out=out)
        self.assertIn("hello", out.text)
        self.assertIn("/tokens", out.text)


class Issue19Tests(unittest.TestCase):
    """Issue #19: bad CLI values, bad workspace, and ModelError handling."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = os.path.realpath(self.directory.name)

    def test_nonpositive_max_steps_rejected_before_build(self):
        for value in ("0", "-1"):
            with self.subTest(value=value):
                stderr = io.StringIO()
                with mock.patch.object(cli, "build") as build:
                    with contextlib.redirect_stderr(stderr):
                        with self.assertRaises(SystemExit) as caught:
                            cli.main(["--workspace", self.root,
                                      "--max-steps", value, "hi"])
                self.assertNotIn(caught.exception.code, (0, None))
                self.assertIn("--max-steps", stderr.getvalue())
                self.assertIn("positive", stderr.getvalue())
                build.assert_not_called()

    def test_nonpositive_budget_rejected_before_build(self):
        for value in ("0", "-5"):
            with self.subTest(value=value):
                stderr = io.StringIO()
                with mock.patch.object(cli, "build") as build:
                    with contextlib.redirect_stderr(stderr):
                        with self.assertRaises(SystemExit) as caught:
                            cli.main(["--workspace", self.root,
                                      "--budget", value, "hi"])
                self.assertNotIn(caught.exception.code, (0, None))
                self.assertIn("--budget", stderr.getvalue())
                self.assertIn("positive", stderr.getvalue())
                build.assert_not_called()

    def test_workspace_that_is_a_file_is_a_clean_error(self):
        path = os.path.join(self.root, "a-file")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("not a directory")
        with self.assertRaises(SystemExit) as caught:
            cli.main(["--workspace", path, "hi"])
        # sys.exit(message) exits 1 at process level; the message is the code.
        self.assertNotIn(caught.exception.code, (0, None))
        self.assertIn(path, str(caught.exception.code))
        self.assertNotIn("Traceback", str(caught.exception.code))

    def test_workspace_under_a_file_cannot_be_created_cleanly(self):
        path = os.path.join(self.root, "a-file")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("not a directory")
        workspace = os.path.join(path, "subdir")
        with self.assertRaises(SystemExit) as caught:
            cli.main(["--workspace", workspace, "hi"])
        self.assertNotIn(caught.exception.code, (0, None))
        self.assertIn(workspace, str(caught.exception.code))
        self.assertNotIn("Traceback", str(caught.exception.code))

    def test_nonexistent_workspace_under_writable_parent_is_created(self):
        workspace = os.path.join(self.root, "new", "nested")
        args = cli.build_parser().parse_args(["--workspace", workspace])
        harness = cli.build(args, model=ScriptedModel([assistant("hi")]),
                            trust_prompt=lambda _q: True, out=Collector())
        self.addCleanup(harness.close)
        self.assertTrue(os.path.isdir(workspace))
        self.assertEqual(harness.root, workspace)

    def test_repl_model_error_prints_and_continues(self):
        harness, _model, out = build_harness(
            self.root, [ModelError("provider down"), assistant("back again")])
        with mock.patch("builtins.input",
                        side_effect=["hi", "again", "/exit"]):
            cli.repl(harness, out=out)
        self.assertIn("provider down", out.text)
        self.assertIn("back again", out.text)

    def test_one_shot_model_error_exits_nonzero_cleanly(self):
        harness, _model, out = build_harness(
            self.root, [ModelError("provider down")])
        with mock.patch.object(cli, "build", return_value=harness):
            with self.assertRaises(SystemExit) as caught:
                cli.main(["summarize this"])
        self.assertNotIn(caught.exception.code, (0, None))
        self.assertIn("provider down", str(caught.exception.code))
        self.assertNotIn("Traceback", str(caught.exception.code))

    def test_meta_empty_line_does_not_crash(self):
        harness, _model, out = build_harness(self.root, [assistant("hi")])
        self.assertFalse(cli.meta(harness, "", out))
        self.assertFalse(cli.meta(harness, "   ", out))


class Issue44Tests(unittest.TestCase):
    """Issue #44: repl must close the harness exactly once even when an
    exception or KeyboardInterrupt escapes the loop (orphaned MCP servers)."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = os.path.realpath(self.directory.name)

    def test_repl_closes_harness_on_unexpected_exception(self):
        harness, _model, out = build_harness(self.root, [assistant("hi")])
        with mock.patch.object(harness, "close") as close, \
                mock.patch.object(harness, "run_user_turn",
                                  side_effect=RuntimeError("boom")), \
                mock.patch("builtins.input", side_effect=["hi"]):
            with self.assertRaises(RuntimeError):
                cli.repl(harness, out=out)
        close.assert_called_once_with()

    def test_repl_closes_harness_on_keyboard_interrupt_in_meta(self):
        harness, _model, out = build_harness(self.root, [assistant("hi")])
        with mock.patch.object(harness, "close") as close, \
                mock.patch.object(harness, "compact_context",
                                  side_effect=KeyboardInterrupt), \
                mock.patch("builtins.input", side_effect=["/compact"]):
            with self.assertRaises(KeyboardInterrupt):
                cli.repl(harness, out=out)
        close.assert_called_once_with()

    def test_repl_closes_harness_exactly_once_on_exit_and_eof(self):
        for label, side_effect in (("exit", ["/exit"]),
                                   ("eof", EOFError())):
            with self.subTest(label=label):
                harness, _model, out = build_harness(
                    self.root, [assistant("hi")])
                with mock.patch.object(harness, "close") as close, \
                        mock.patch("builtins.input", side_effect=side_effect):
                    cli.repl(harness, out=out)
                close.assert_called_once_with()


class Issue47Tests(unittest.TestCase):
    """Issue #47: /help, unknown-command guidance, and the banner list."""

    ALL_COMMANDS = ("/compact", "/tokens", "/session", "/rules",
                    "/exit", "/quit", "/help")

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = os.path.realpath(self.directory.name)

    def test_help_prints_all_meta_commands_including_quit(self):
        harness, _model, out = build_harness(self.root, [assistant("hi")])
        self.assertFalse(cli.meta(harness, "/help", out))
        self.assertNotIn("unknown command", out.text)
        for command in self.ALL_COMMANDS:
            self.assertIn(command, out.text)

    def test_unknown_command_prints_valid_list(self):
        harness, _model, out = build_harness(self.root, [assistant("hi")])
        self.assertFalse(cli.meta(harness, "/nonsense", out))
        self.assertIn("unknown command /nonsense", out.text)
        for command in self.ALL_COMMANDS:
            self.assertIn(command, out.text)

    def test_banner_includes_quit_and_help(self):
        for command in self.ALL_COMMANDS:
            self.assertIn(command, cli.BANNER)


class Issue46Tests(unittest.TestCase):
    """Issue #46: atomic mcp.json/.gitignore writes, non-UTF-8 mcp.json."""

    def test_load_mcp_config_non_utf8_is_config_error_not_traceback(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "mcp.json")
            with open(path, "wb") as handle:
                handle.write(b"\xff\xfe\x00bad")
            with self.assertRaises(PolicyError) as caught:
                cli.load_mcp_config(path)
            self.assertIn(path, str(caught.exception))

    def test_load_mcp_config_creation_is_atomic_when_replace_fails(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "mcp.json")
            with mock.patch("os.replace", side_effect=OSError("crash")):
                with self.assertRaises(OSError):
                    cli.load_mcp_config(path)
            self.assertFalse(os.path.exists(path))
            leftovers = [name for name in os.listdir(directory)
                         if name.endswith(".tmp")]
            self.assertEqual(leftovers, [])

    def test_build_gitignore_write_is_atomic_when_replace_fails(self):
        with tempfile.TemporaryDirectory() as directory:
            root = os.path.realpath(directory)
            args = cli.build_parser().parse_args(["--workspace", root])
            with mock.patch("os.replace", side_effect=OSError("crash")):
                with self.assertRaises(OSError):
                    cli.build(args, model=ScriptedModel([assistant("hi")]),
                              trust_prompt=lambda _question: True,
                              out=Collector())
            state = os.path.join(root, ".macroharness")
            self.assertFalse(os.path.exists(os.path.join(state, ".gitignore")))
            leftovers = ([name for name in os.listdir(state)
                          if name.endswith(".tmp")]
                         if os.path.isdir(state) else [])
            self.assertEqual(leftovers, [])


class Issue54Tests(unittest.TestCase):
    """Issue #54: stopped one-shot turns must exit 1, not 0.

    Budget, max-steps and Ctrl-C turns used to return 0 from main(),
    indistinguishable from success for scripts and CI. Successful
    one-shot turns and REPL exit remain 0.
    """

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = os.path.realpath(self.directory.name)

    def test_one_shot_max_steps_exits_1_and_prints_stopped(self):
        replies = [
            assistant(tool_calls=[call("read_file", {"path": "x.txt"})]),
            assistant(tool_calls=[call("read_file", {"path": "x.txt"})]),
            assistant("never reached"),
        ]
        harness, _model, out = build_harness(self.root, replies, max_steps=2)
        with mock.patch.object(cli, "build", return_value=harness):
            self.assertEqual(cli.main(["hi"]), 1)
        self.assertIn("[stopped: reached 2 tool rounds]", out.text)
        self.assertTrue(harness.last_stopped)

    def test_one_shot_budget_exhausted_exits_1_and_prints_stopped(self):
        replies = [
            assistant(tool_calls=[call("read_file", {"path": "x.txt"})]),
            assistant("never reached"),
        ]
        harness, _model, out = build_harness(self.root, replies, budget=1)
        with mock.patch.object(cli, "build", return_value=harness):
            self.assertEqual(cli.main(["hi"]), 1)
        self.assertIn("[stopped: token budget reached", out.text)
        self.assertTrue(harness.last_stopped)

    def test_one_shot_no_reply_exits_1_and_prints_stopped(self):
        # loop.py's "[stopped: no reply]" fallback is defensive (every
        # normal break sets a reply), so simulate the loop at the main()
        # boundary: print the stopped message, then return it.
        harness, _model, out = build_harness(self.root, [assistant("hi")])

        def fake_turn(_prompt):
            out("[stopped: no reply]")
            return "[stopped: no reply]"

        with mock.patch.object(harness, "run_user_turn", side_effect=fake_turn), \
                mock.patch.object(cli, "build", return_value=harness):
            self.assertEqual(cli.main(["hi"]), 1)
        self.assertIn("[stopped: no reply]", out.text)

    def test_one_shot_keyboard_interrupt_exits_1_and_prints_message(self):
        harness, _model, out = build_harness(self.root, [assistant("hi")])
        with mock.patch.object(harness, "run_user_turn",
                               side_effect=KeyboardInterrupt), \
                mock.patch.object(harness, "close") as close, \
                mock.patch.object(cli, "build", return_value=harness):
            self.assertEqual(cli.main(["hi"]), 1)
        self.assertIn("[turn interrupted; the session is kept]", out.text)
        close.assert_called_once_with()

    def test_one_shot_success_exits_0(self):
        harness, _model, out = build_harness(self.root, [assistant("done")])
        with mock.patch.object(cli, "build", return_value=harness):
            self.assertEqual(cli.main(["hi"]), 0)
        self.assertIn("done", out.text)
        self.assertFalse(harness.last_stopped)

    def test_repl_stopped_turn_still_exits_0(self):
        replies = [
            assistant(tool_calls=[call("read_file", {"path": "x.txt"})]),
            assistant(tool_calls=[call("read_file", {"path": "x.txt"})]),
        ]
        harness, _model, out = build_harness(self.root, replies, max_steps=2)
        with mock.patch("builtins.input", side_effect=["hi", "/exit"]):
            cli.repl(harness, out=out)
        self.assertIn("[stopped: reached 2 tool rounds]", out.text)
        # REPL exit via main() remains 0 even after a stopped turn.
        harness2, _model2, _out2 = build_harness(
            self.root, [assistant("hi")])
        with mock.patch.object(cli, "build", return_value=harness2), \
                mock.patch("builtins.input", side_effect=["/exit"]), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main([]), 0)



class Issue50CliTests(unittest.TestCase):
    """Issue #50: main reports a bad --base-url without a traceback."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = os.path.realpath(self.directory.name)

    def _pretrust(self):
        # Trust the default policy first (via an injected model) so
        # main() reaches Model construction instead of failing trust.
        harness = cli.build(
            cli.build_parser().parse_args(["--workspace", self.root]),
            model=ScriptedModel([assistant("hi")]),
            trust_prompt=lambda _question: True, out=Collector())
        harness.close()

    def test_main_empty_base_url_exits_cleanly_without_traceback(self):
        self._pretrust()
        os.environ["MACRO_TEST_KEY"] = "test-key"
        self.addCleanup(os.environ.pop, "MACRO_TEST_KEY", None)
        with self.assertRaises(SystemExit) as caught:
            cli.main(["--workspace", self.root, "--base-url", "",
                      "--api-key-env", "MACRO_TEST_KEY",
                      "--non-interactive", "hi"])
        self.assertNotIn(caught.exception.code, (0, None))
        self.assertIn("base_url", str(caught.exception.code))
        self.assertNotIn("Traceback", str(caught.exception.code))

    def test_main_query_base_url_exits_cleanly_without_traceback(self):
        self._pretrust()
        os.environ["MACRO_TEST_KEY"] = "test-key"
        self.addCleanup(os.environ.pop, "MACRO_TEST_KEY", None)
        with self.assertRaises(SystemExit) as caught:
            cli.main(["--workspace", self.root,
                      "--base-url", "https://example.invalid/v1?x=1",
                      "--api-key-env", "MACRO_TEST_KEY",
                      "--non-interactive", "hi"])
        self.assertNotIn(caught.exception.code, (0, None))
        self.assertIn("base_url", str(caught.exception.code))
        self.assertNotIn("Traceback", str(caught.exception.code))



if __name__ == "__main__":
    unittest.main()
