"""Subagents: context isolation, shared budget, and no nested delegation."""

import os
import tempfile
import unittest

from macroharness import context, session as session_mod, tools as tools_mod
from macroharness.loop import Harness
from macroharness.model import ModelError
from macroharness.subagents import task_tool
from tests.fake_model import Collector, ScriptedModel, assistant, build_harness, call


class SubagentTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = os.path.realpath(self.directory.name)

    def test_task_runs_a_nested_loop_and_returns_only_its_answer(self):
        replies = [
            assistant(tool_calls=[call("task", {"prompt": "count the files"})]),
            assistant("there are 3 files"),
            assistant("done"),
        ]
        harness, model, _out = build_harness(self.root, replies)

        reply = harness.run_user_turn("delegate the counting")

        self.assertEqual(reply, "done")
        self.assertEqual([m["role"] for m in harness.messages],
                         ["system", "user", "assistant", "tool", "assistant"])
        self.assertIn("there are 3 files", harness.messages[3]["content"])
        self.assertIn("subagent:", harness.messages[3]["content"])
        # Three model calls: the parent's, the subagent's, and the parent's again.
        self.assertEqual(len(model.requests), 3)
        # The nested transcript never leaks: the parent's last request holds only
        # its own four messages, and none of the subagent's system prompt.
        final_request = model.requests[2]["messages"]
        self.assertEqual(len(final_request), 4)
        self.assertFalse(any("You are a subagent" in (message.get("content") or "")
                             for message in final_request))

    def test_the_subagent_gets_its_own_session_log(self):
        replies = [
            assistant(tool_calls=[call("task", {"prompt": "look around"})]),
            assistant("nothing to report"),
            assistant("done"),
        ]
        harness, _model, _out = build_harness(self.root, replies)
        harness.run_user_turn("delegate")

        path = os.path.join(harness.sessions_dir, harness.session.id + ".sub-1.jsonl")
        self.assertTrue(os.path.exists(path))
        with open(path) as handle:
            kinds = [line.split('"t": "')[1].split('"')[0] for line in handle]
        self.assertEqual(kinds[0], "system")
        self.assertIn("user", kinds)
        self.assertIn("assistant", kinds)

    def test_depth_two_is_refused(self):
        # Integration through the shared registry: the subagent's own `task`
        # call must be refused, not routed back through the parent's spawner.
        replies = [
            assistant(tool_calls=[call("task", {"prompt": "level1"})]),
            assistant(tool_calls=[call("task", {"prompt": "level2"})]),
            assistant("subagent-answer"),
            assistant("done"),
        ]
        harness, _model, _out = build_harness(self.root, replies)

        reply = harness.run_user_turn("delegate")

        self.assertEqual(reply, "done")
        self.assertEqual(harness.sub_count, 1)
        sub_path = os.path.join(harness.sessions_dir,
                                harness.session.id + ".sub-1.jsonl")
        self.assertTrue(os.path.exists(sub_path))
        with open(sub_path) as handle:
            sub_log = handle.read()
        self.assertIn("error: subagents cannot spawn subagents", sub_log)
        nested_path = os.path.join(harness.sessions_dir,
                                   harness.session.id + ".sub-2.jsonl")
        self.assertFalse(os.path.exists(nested_path))
        # The parent's task still worked: its result carries the subagent answer.
        self.assertIn("subagent-answer", harness.messages[3]["content"])

    def test_parent_task_still_works_after_nested_refusal(self):
        replies = [
            assistant(tool_calls=[call("task", {"prompt": "level1"})]),
            assistant(tool_calls=[call("task", {"prompt": "level2"})]),
            assistant("first-answer"),
            assistant(tool_calls=[call("task", {"prompt": "level1-again"})]),
            assistant("second-answer"),
            assistant("done"),
        ]
        harness, _model, _out = build_harness(self.root, replies)

        reply = harness.run_user_turn("delegate")

        self.assertEqual(reply, "done")
        # Two legitimate top-level spawns; the nested attempt spawned nothing.
        self.assertEqual(harness.sub_count, 2)
        self.assertIn("first-answer", harness.messages[3]["content"])
        self.assertIn("second-answer", harness.messages[5]["content"])
        for number in (1, 2):
            path = os.path.join(harness.sessions_dir,
                                "%s.sub-%d.jsonl" % (harness.session.id, number))
            self.assertTrue(os.path.exists(path))
        self.assertFalse(os.path.exists(os.path.join(
            harness.sessions_dir, harness.session.id + ".sub-3.jsonl")))
        with open(os.path.join(harness.sessions_dir,
                               harness.session.id + ".sub-1.jsonl")) as handle:
            self.assertIn("error: subagents cannot spawn subagents", handle.read())

    def test_subagent_tokens_count_against_the_parent(self):
        replies = [
            assistant(tool_calls=[call("task", {"prompt": "look around"})],
                      usage={"prompt_tokens": 20, "completion_tokens": 5}),
            assistant("nothing to report",
                      usage={"prompt_tokens": 30, "completion_tokens": 10}),
            assistant("done", usage={"prompt_tokens": 50, "completion_tokens": 5}),
        ]
        harness, _model, _out = build_harness(self.root, replies)
        harness.run_user_turn("delegate")
        self.assertEqual(harness.accounting.prompt_tokens, 100)
        self.assertEqual(harness.accounting.completion_tokens, 20)
        self.assertEqual(harness.accounting.calls, 3)

    def test_subagent_that_runs_out_of_steps_says_so(self):
        replies = [
            assistant(tool_calls=[call("task", {"prompt": "loop"})]),
            assistant(tool_calls=[call("run_bash", {"command": "true"})]),
        ]
        harness, _model, _out = build_harness(self.root, replies, max_steps=1)

        harness.run_user_turn("delegate")

        self.assertIn("reached 1 tool rounds", harness.messages[3]["content"])

    def test_empty_prompt_is_a_clean_error_without_side_effects(self):
        harness, _model, _out = build_harness(self.root, [])
        for prompt in ("", "   \n", None, 123):
            with self.subTest(prompt=repr(prompt)):
                before = sorted(os.listdir(harness.sessions_dir))
                result = harness.spawn_subagent(prompt)
                self.assertTrue(result.startswith("error:"), result)
                self.assertIn("prompt", result)
                self.assertEqual(harness.sub_count, 0)
                self.assertEqual(sorted(os.listdir(harness.sessions_dir)), before)
                self.assertFalse(os.path.exists(os.path.join(
                    harness.sessions_dir, harness.session.id + ".sub-1.jsonl")))

    def test_task_tool_with_empty_prompt_returns_error_result(self):
        replies = [
            assistant(tool_calls=[call("task", {"prompt": ""})]),
            assistant("done"),
        ]
        harness, _model, _out = build_harness(self.root, replies)
        reply = harness.run_user_turn("delegate")
        self.assertEqual(reply, "done")
        content = harness.messages[3]["content"]
        self.assertTrue(content.startswith("error:"), content)
        self.assertIn("prompt", content)
        self.assertEqual(harness.sub_count, 0)
        self.assertFalse(os.path.exists(os.path.join(
            harness.sessions_dir, harness.session.id + ".sub-1.jsonl")))

    def test_resumed_session_new_subagent_gets_a_distinct_log(self):
        replies = [
            assistant(tool_calls=[call("task", {"prompt": "first task"})]),
            assistant("first-answer"),
            assistant("done1"),
        ]
        harness, _model, _out = build_harness(self.root, replies)
        harness.run_user_turn("delegate first")
        session_id = harness.session.id
        sessions_dir = harness.sessions_dir
        first_path = os.path.join(sessions_dir, session_id + ".sub-1.jsonl")
        self.assertTrue(os.path.exists(first_path))

        # Resume the same parent session in a fresh harness (as --resume does).
        replies2 = [
            assistant(tool_calls=[call("task", {"prompt": "second task"})]),
            assistant("second-answer"),
            assistant("done2"),
        ]
        resumed_session = session_mod.Session.resume(sessions_dir, session_id)
        registry = tools_mod.default_registry(tools_mod.Containment(self.root))
        resumed = Harness(
            model=ScriptedModel(replies2), registry=registry,
            permissions=harness.permissions, session=resumed_session,
            accounting=context.Accounting(model_name="scripted"), root=self.root,
            sessions_dir=sessions_dir, out=Collector(), on_text=None)
        registry.register(task_tool(resumed.spawn_subagent))

        reply = resumed.run_user_turn("delegate second")
        self.assertEqual(reply, "done2")
        second_path = os.path.join(sessions_dir, session_id + ".sub-2.jsonl")
        self.assertTrue(os.path.exists(second_path), os.listdir(sessions_dir))
        with open(first_path) as handle:
            first_log = handle.read()
        with open(second_path) as handle:
            second_log = handle.read()
        self.assertIn("first task", first_log)
        self.assertNotIn("second task", first_log)
        self.assertIn("second task", second_log)
        self.assertNotIn("first task", second_log)
        self.assertEqual(resumed.sub_count, 2)

    def test_spawn_with_unwritable_sessions_dir_returns_error_and_keeps_numbering(self):
        # Issue #49: Session.at/Harness construction failing (sessions_dir
        # under a regular file) must return an error string, not raise,
        # and must not consume a subagent number.
        harness, _model, _out = build_harness(
            self.root, [assistant("sub-answer")])
        blocker = os.path.join(self.root, "blocker")
        with open(blocker, "w") as handle:
            handle.write("not a directory")
        original_sessions_dir = harness.sessions_dir
        harness.sessions_dir = os.path.join(blocker, "sessions")
        try:
            result = harness.spawn_subagent("go")
        finally:
            harness.sessions_dir = original_sessions_dir
        self.assertTrue(result.startswith("error:"), result)
        self.assertIn("subagent failed", result)
        self.assertEqual(harness.sub_count, 0)
        # A subsequent successful spawn uses the next number with no gap.
        result = harness.spawn_subagent("go again")
        self.assertIn("sub-answer", result)
        self.assertEqual(harness.sub_count, 1)
        self.assertTrue(os.path.exists(os.path.join(
            harness.sessions_dir, harness.session.id + ".sub-1.jsonl")))
        self.assertFalse(os.path.exists(os.path.join(
            harness.sessions_dir, harness.session.id + ".sub-2.jsonl")))

    def test_spawn_with_failing_model_returns_error_and_keeps_numbering(self):
        # Issue #49: a direct spawn whose nested run raises (ModelError)
        # returns an error string and does not count as a successful spawn.
        replies = [ModelError("boom"), assistant("second-answer")]
        harness, _model, _out = build_harness(self.root, replies)
        result = harness.spawn_subagent("first-task")
        self.assertTrue(result.startswith("error:"), result)
        self.assertIn("subagent failed", result)
        self.assertIn("boom", result)
        self.assertEqual(harness.sub_count, 0)
        result = harness.spawn_subagent("second-task")
        self.assertIn("second-answer", result)
        self.assertEqual(harness.sub_count, 1)
        path = os.path.join(harness.sessions_dir,
                            harness.session.id + ".sub-1.jsonl")
        self.assertTrue(os.path.exists(path))
        self.assertFalse(os.path.exists(os.path.join(
            harness.sessions_dir, harness.session.id + ".sub-2.jsonl")))
        with open(path) as handle:
            log = handle.read()
        self.assertIn("second-task", log)

    def test_task_tool_returns_error_when_spawn_raises(self):
        # Issue #49: the task tool must surface a raising spawner as an
        # error result, not propagate the exception.
        def boom(_prompt):
            raise ModelError("boom")

        result = task_tool(boom).func(prompt="go")
        self.assertTrue(result.startswith("error:"), result)
        self.assertIn("subagent failed", result)
        self.assertIn("boom", result)


if __name__ == "__main__":
    unittest.main()
