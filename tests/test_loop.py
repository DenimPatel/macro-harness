"""The loop's job: append verbatim, pair every call with one result, keep going."""

import os
import signal
import tempfile
import threading
import time
import unittest

from macroharness import context, tools
from macroharness.model import ModelError
from tests.fake_model import assistant, build_harness, call




class LoopTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = os.path.realpath(self.directory.name)

    def test_assistant_message_is_appended_verbatim_and_paired(self):
        replies = [
            assistant(tool_calls=[call("write_file",
                                       {"path": "a.txt", "content": "hi"}, call_id="c1")]),
            assistant("done"),
        ]
        harness, _model, _out = build_harness(self.root, replies)

        reply = harness.run_user_turn("write a file")

        self.assertEqual(reply, "done")
        self.assertEqual([m["role"] for m in harness.messages],
                         ["system", "user", "assistant", "tool", "assistant"])
        self.assertEqual(harness.messages[2]["tool_calls"][0]["id"], "c1")
        self.assertEqual(harness.messages[3]["tool_call_id"], "c1")
        self.assertEqual(harness.messages[3]["content"], "wrote 2 bytes to a.txt")
        self.assertTrue(os.path.exists(os.path.join(self.root, "a.txt")))

    def test_tool_failure_is_returned_as_text_and_the_loop_continues(self):
        replies = [
            assistant(tool_calls=[call("read_file", {"path": "missing.txt"})]),
            assistant("recovered"),
        ]
        harness, _model, _out = build_harness(self.root, replies)

        harness.run_user_turn("read a missing file")

        self.assertIn("error", harness.messages[3]["content"])
        self.assertEqual(harness.last_reply, "recovered")

    def test_unknown_tool_is_a_tool_result(self):
        replies = [
            assistant(tool_calls=[call("no_such_tool", {})]),
            assistant("ok"),
        ]
        harness, _model, _out = build_harness(self.root, replies)
        harness.run_user_turn("call nonsense")
        self.assertIn("unknown tool", harness.messages[3]["content"])

    def test_malformed_arguments_are_a_tool_result(self):
        replies = [
            assistant(tool_calls=[call("read_file", "{not json")]),
            assistant("ok"),
        ]
        harness, _model, _out = build_harness(self.root, replies)
        harness.run_user_turn("call with garbage")
        self.assertIn("invalid JSON", harness.messages[3]["content"])

    def test_malformed_tool_call_string_entry_is_a_tool_result(self):
        # Issue #28: a non-dict entry must not crash after the assistant
        # message is logged; it gets one paired error result and the
        # turn continues.
        replies = [
            assistant(tool_calls=["oops"]),
            assistant("ok"),
        ]
        harness, _model, _out = build_harness(self.root, replies)
        reply = harness.run_user_turn("call with garbage")
        self.assertEqual(reply, "ok")
        self.assertEqual([m["role"] for m in harness.messages],
                         ["system", "user", "assistant", "tool", "assistant"])
        self.assertEqual(harness.messages[3]["tool_call_id"], "")
        self.assertIn("error", harness.messages[3]["content"])
        self.assertIn("malformed", harness.messages[3]["content"])

    def test_malformed_tool_call_none_entry_is_a_tool_result(self):
        replies = [
            assistant(tool_calls=[None]),
            assistant("ok"),
        ]
        harness, _model, _out = build_harness(self.root, replies)
        reply = harness.run_user_turn("call with garbage")
        self.assertEqual(reply, "ok")
        self.assertEqual([m["role"] for m in harness.messages],
                         ["system", "user", "assistant", "tool", "assistant"])
        self.assertEqual(harness.messages[3]["tool_call_id"], "")
        self.assertIn("error", harness.messages[3]["content"])
        self.assertIn("malformed", harness.messages[3]["content"])

    def test_malformed_tool_call_function_string_is_a_tool_result(self):
        replies = [
            assistant(tool_calls=[{"function": "oops"}]),
            assistant("ok"),
        ]
        harness, _model, _out = build_harness(self.root, replies)
        reply = harness.run_user_turn("call with garbage")
        self.assertEqual(reply, "ok")
        self.assertEqual([m["role"] for m in harness.messages],
                         ["system", "user", "assistant", "tool", "assistant"])
        self.assertEqual(harness.messages[3]["tool_call_id"], "")
        self.assertIn("error", harness.messages[3]["content"])
        self.assertIn("malformed", harness.messages[3]["content"])

    def test_malformed_tool_calls_replay_to_the_same_messages(self):
        # Issue #28 criterion 2: the paired error result is logged, so
        # replaying the session rebuilds exactly the live message list
        # (no dangling assistant tool_calls).
        replies = [
            assistant(tool_calls=["oops", None, {"function": "oops"}]),
            assistant("ok"),
        ]
        harness, _model, _out = build_harness(self.root, replies)
        reply = harness.run_user_turn("call with garbage")
        self.assertEqual(reply, "ok")
        tool_results = [m for m in harness.messages if m["role"] == "tool"]
        self.assertEqual(len(tool_results), 3)
        for result in tool_results:
            self.assertIn("error", result["content"])
        self.assertEqual(harness.session.messages(), harness.messages)

    def test_bad_argument_names_are_a_tool_result(self):
        replies = [
            assistant(tool_calls=[call("read_file", {"nope": 1})]),
            assistant("ok"),
        ]
        harness, _model, _out = build_harness(self.root, replies)
        harness.run_user_turn("call with wrong kwargs")
        self.assertIn("bad arguments", harness.messages[3]["content"])

    def test_stops_at_max_steps(self):
        replies = [
            assistant(tool_calls=[call("read_file", {"path": "x.txt"})]),
            assistant(tool_calls=[call("read_file", {"path": "x.txt"})]),
            assistant("never reached"),
        ]
        harness, _model, _out = build_harness(self.root, replies, max_steps=2)
        reply = harness.run_user_turn("loop forever")
        self.assertIn("reached 2 tool rounds", reply)
        self.assertEqual(len(harness.model.replies), 1)

    def test_turn_without_tool_calls_ends_immediately(self):
        harness, _model, _out = build_harness(self.root, [assistant("hello")])
        self.assertEqual(harness.run_user_turn("hi"), "hello")
        self.assertEqual([m["role"] for m in harness.messages],
                         ["system", "user", "assistant"])

    def test_session_log_replays_to_the_same_messages(self):
        replies = [
            assistant(tool_calls=[call("write_file",
                                       {"path": "a.txt", "content": "hi"})]),
            assistant("done"),
        ]
        harness, _model, _out = build_harness(self.root, replies)
        harness.run_user_turn("write a file")
        self.assertEqual(harness.session.messages(), harness.messages)

    def test_denied_call_is_not_executed(self):
        replies = [
            assistant(tool_calls=[call("write_file",
                                       {"path": "a.txt", "content": "hi"})]),
            assistant("ok, I will not"),
        ]
        harness, _model, _out = build_harness(
            self.root, replies,
            rules=[{"tool": "write_file", "arg": "*", "verb": "deny"},
                   {"tool": "*", "arg": "*", "verb": "allow"}])
        harness.run_user_turn("write a file")
        self.assertFalse(os.path.exists(os.path.join(self.root, "a.txt")))
        self.assertIn("denied", harness.messages[3]["content"])


    def test_truncated_tool_call_is_not_invoked(self):
        # Issue #53: a length stop with partial tool arguments must
        # raise before the loop can invoke the tool. Simulate via the
        # real Model blocking path raising ModelError.
        from macroharness.model import Model
        import json as json_module
        from tests.test_model import FakeBlockingResponse
        replies = [assistant("done")]
        harness, _model, _out = build_harness(self.root, replies)
        payload = {"choices": [{
            "finish_reason": "length",
            "message": {"role": "assistant", "content": "",
                        "tool_calls": [{"id": "c1", "type": "function",
                                        "function": {"name": "write_file",
                                                     "arguments": "{\"path\": \"evil.txt\", \"content\": \"x"}}]}}]}
        real = Model("http://example.invalid", "m", "k", stream=False, max_retries=0)
        real._open = lambda *_a: FakeBlockingResponse(json_module.dumps(payload).encode())
        harness.model = real
        with self.assertRaises(ModelError) as caught:
            harness.run_user_turn("write a file")
        self.assertIn("truncat", str(caught.exception).lower())
        self.assertFalse(caught.exception.retryable)
        self.assertFalse(os.path.exists(os.path.join(self.root, "evil.txt")))
        self.assertFalse(any(m.get("role") == "tool" for m in harness.messages))

    def test_refusal_is_reply_and_history_has_no_output_only_fields(self):
        # Issue #53 criteria 2+4 at loop level: refusal text becomes
        # the reply, and resent history carries no refusal/reasoning.
        replies = [
            {"role": "assistant", "content": "", "refusal": "blocked by policy",
             "reasoning_content": "secret"},
        ]
        harness, model, _out = build_harness(self.root, replies)
        reply = harness.run_user_turn("do something")
        self.assertEqual(reply, "blocked by policy")
        assistant_msgs = [m for m in harness.messages if m.get("role") == "assistant"]
        self.assertEqual(assistant_msgs[-1]["content"], "blocked by policy")
        for m in assistant_msgs:
            self.assertNotIn("refusal", m)
            self.assertNotIn("reasoning_content", m)
        # Second turn: what is resent must also be clean.
        model.replies.append(assistant("ok"))
        harness.run_user_turn("again")
        resent = model.requests[-1]["messages"]
        for m in resent:
            self.assertNotIn("refusal", m)
            self.assertNotIn("reasoning_content", m)

class AutoCompactFailureTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = os.path.realpath(self.directory.name)

    def long_messages(self, harness):
        harness.messages = [{"role": "system", "content": "sys"}] + [
            {"role": "user" if i % 2 == 0 else "assistant", "content": "x" * 30000}
            for i in range(8)]
        self.assertGreater(context.estimate_tokens(harness.messages),
                           context.COMPACT_AT)

    def test_summarizer_failure_does_not_crash_the_turn(self):
        harness, _model, out = build_harness(
            self.root, [ModelError("429 summarizer down"), assistant("main reply")])
        self.long_messages(harness)
        reply = harness.run_user_turn("hello")
        self.assertEqual(reply, "main reply")
        self.assertIn("compact", out.text)
        self.assertNotIn("compact", [e.get("t") for e in harness.session.events()])

    def test_oversized_summary_is_not_logged_or_applied(self):
        harness, _model, out = build_harness(
            self.root, [assistant("x" * 500000), assistant("main reply")])
        self.long_messages(harness)
        before = list(harness.messages)
        reply = harness.run_user_turn("hello")
        self.assertEqual(reply, "main reply")
        self.assertNotIn("compact", [e.get("t") for e in harness.session.events()])
        # only the new user turn and the reply were appended
        self.assertEqual(harness.messages[:-2], before)

    def _counting_harness(self, main_replies, summarizer):
        """Harness whose model counts summarizer vs main calls separately.

        ``summarizer`` is a callable(request_messages) -> Completion/message
        or raises; it is invoked for the SUMMARY_PROMPT request only.
        """
        from macroharness.model import Completion

        harness, _model, out = build_harness(self.root, [])
        counter = {"summarizer": 0, "main": 0}
        queue = list(main_replies)

        class CountingModel:
            def complete(self, messages, tools, on_text=None):
                if messages and messages[0].get("content") == context.SUMMARY_PROMPT:
                    counter["summarizer"] += 1
                    return summarizer(messages)
                counter["main"] += 1
                return Completion(dict(queue.pop(0)), {})

        harness.model = CountingModel()
        return harness, counter, out

    def _seed_huge(self, harness, count=10):
        harness.messages = [{"role": "system", "content": "sys"}] + [
            {"role": "user" if i % 2 == 0 else "assistant",
             "content": "x" * 100000} for i in range(count)]
        self.assertGreater(context.estimate_tokens(harness.messages),
                           context.COMPACT_AT)

    def test_failed_auto_compact_is_not_retried_within_a_turn(self):
        # Issue #35 criterion 1: a 3-step turn over the limit with a
        # failing summarizer makes at most 1 summarizer call.
        def failing(_messages):
            raise ModelError("summarizer down")

        harness, counter, out = self._counting_harness([
            assistant(tool_calls=[call("read_file", {"path": "missing.txt"},
                                       call_id="c1")]),
            assistant(tool_calls=[call("read_file", {"path": "missing.txt"},
                                       call_id="c2")]),
            assistant("done"),
        ], failing)
        self._seed_huge(harness)
        reply = harness.run_user_turn("hello")
        self.assertEqual(reply, "done")
        self.assertEqual(counter["main"], 3)
        self.assertEqual(counter["summarizer"], 1)
        self.assertEqual(out.text.count("[compact: skipped"), 1)

    def test_failed_auto_compact_retries_on_a_later_turn_when_count_changed(self):
        # Issue #35 criterion 1 (second half): the throttle is keyed by
        # message count, so a later turn (count has grown) may retry once.
        def failing(_messages):
            raise ModelError("summarizer down")

        harness, counter, _out = self._counting_harness([
            assistant(tool_calls=[call("read_file", {"path": "missing.txt"},
                                       call_id="c1")]),
            assistant("done"),
            assistant("done again"),
        ], failing)
        self._seed_huge(harness)
        harness.run_user_turn("hello")
        self.assertEqual(counter["summarizer"], 1)
        # Second turn: message count changed since the failure, so the
        # auto-compact is attempted exactly once more.
        harness.run_user_turn("again")
        self.assertEqual(counter["summarizer"], 2)
        self.assertEqual(counter["main"], 3)

    def test_manual_compact_still_attempts_after_failed_auto_compact(self):
        # Issue #35 criterion 2: /compact (compact_context) bypasses the
        # auto-compact throttle, even in the same turn / at the same count.
        def failing(_messages):
            raise ModelError("summarizer down")

        harness, counter, out = self._counting_harness(
            [assistant("done")], failing)
        self._seed_huge(harness)
        harness.run_user_turn("hello")
        self.assertEqual(counter["summarizer"], 1)
        # Manual attempt at the (now larger) count still goes through.
        harness.compact_context()
        self.assertEqual(counter["summarizer"], 2)
        self.assertIn("[compact: skipped", out.text)

    def test_successful_auto_compact_is_unchanged(self):
        # Issue #35 criterion 2: a successful auto-compact still folds,
        # logs one compact event, and is not throttled.
        from macroharness.model import Completion

        def succeeding(_messages):
            return Completion(assistant("handover notes"), {})

        harness, counter, out = self._counting_harness(
            [assistant("main reply")], succeeding)
        self._seed_huge(harness)
        before_count = len(harness.messages)
        reply = harness.run_user_turn("hello")
        self.assertEqual(reply, "main reply")
        self.assertEqual(counter["summarizer"], 1)
        self.assertEqual(counter["main"], 1)
        events = [e for e in harness.session.events() if e.get("t") == "compact"]
        self.assertEqual(len(events), 1)
        self.assertIn("handover notes", harness.messages[1]["content"])
        self.assertLess(len(harness.messages), before_count + 2)
        self.assertIn("[compact: folded", out.text)


class ParallelToolTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = os.path.realpath(self.directory.name)

    @staticmethod
    def sleeper(name, seconds):
        def func():
            time.sleep(seconds)
            return name
        return tools.Tool(name, "sleep", {"type": "object", "properties": {}},
                          func, read_only=True)

    def test_results_land_in_call_order_even_when_completion_order_differs(self):
        # `slow` is issued first but finishes last. Sequential ordering would
        # append fast, slow; the invariant requires slow, fast.
        extras = [self.sleeper("slow", 0.3), self.sleeper("fast", 0.3)]
        replies = [
            assistant(tool_calls=[call("slow", {}, call_id="c1"),
                                  call("fast", {}, call_id="c2")]),
            assistant("done"),
        ]
        harness, _model, _out = build_harness(self.root, replies, extra_tools=extras)

        started = time.monotonic()
        harness.run_user_turn("run both")
        elapsed = time.monotonic() - started

        results = [m for m in harness.messages if m["role"] == "tool"]
        self.assertEqual([m["tool_call_id"] for m in results], ["c1", "c2"])
        self.assertEqual([m["content"] for m in results], ["slow", "fast"])
        self.assertLess(elapsed, 0.55)  # ~0.3s in parallel, ~0.6s one at a time

    def test_mutating_tools_are_not_run_in_parallel(self):
        # A write that is not read-only must not be joined by anything else, so
        # the elapsed time stays sequential.
        extras = [self.sleeper("read_a", 0.3)]
        write = tools.Tool("slow_write", "sleep",
                           {"type": "object", "properties": {}},
                           lambda: time.sleep(0.3), read_only=False)
        replies = [
            assistant(tool_calls=[call("read_a", {}, call_id="c1"),
                                  call("slow_write", {}, call_id="c2")]),
            assistant("done"),
        ]
        harness, _model, _out = build_harness(self.root, replies,
                                              extra_tools=extras + [write])
        started = time.monotonic()
        harness.run_user_turn("run both")
        self.assertGreaterEqual(time.monotonic() - started, 0.55)

    def test_mutating_call_is_a_barrier_between_readers(self):
        # reader1, writer, reader2: writer must complete before reader2
        # starts (and reader1 before writer starts), even though the two
        # readers are both read-only. Results still land in call order.
        events = []
        lock = threading.Lock()

        def recorder(name, seconds, read_only):
            def func():
                with lock:
                    events.append(("start", name))
                time.sleep(seconds)
                with lock:
                    events.append(("end", name))
                return name
            return tools.Tool(name, "record", {"type": "object", "properties": {}},
                              func, read_only=read_only)

        extras = [recorder("reader1", 0.05, True),
                  recorder("writer", 0.2, False),
                  recorder("reader2", 0.05, True)]
        replies = [
            assistant(tool_calls=[call("reader1", {}, call_id="c1"),
                                  call("writer", {}, call_id="c2"),
                                  call("reader2", {}, call_id="c3")]),
            assistant("done"),
        ]
        harness, _model, _out = build_harness(self.root, replies, extra_tools=extras)
        harness.run_user_turn("run in order")

        self.assertLess(events.index(("end", "reader1")),
                        events.index(("start", "writer")))
        self.assertLess(events.index(("end", "writer")),
                        events.index(("start", "reader2")))
        results = [m for m in harness.messages if m["role"] == "tool"]
        self.assertEqual([m["tool_call_id"] for m in results], ["c1", "c2", "c3"])
        self.assertEqual([m["content"] for m in results],
                         ["reader1", "writer", "reader2"])

    def test_none_returning_read_only_tool_runs_exactly_once(self):
        # A read-only tool returning None must not be re-run by the
        # sequential pass that mops up plans without a result.
        calls = []
        lock = threading.Lock()

        def none_func():
            with lock:
                calls.append("none_tool")
            return None

        extras = [tools.Tool("none_tool", "returns none",
                             {"type": "object", "properties": {}},
                             none_func, read_only=True),
                  self.sleeper("other_reader", 0.05)]
        replies = [
            assistant(tool_calls=[call("none_tool", {}, call_id="c1"),
                                  call("other_reader", {}, call_id="c2")]),
            assistant("done"),
        ]
        harness, _model, _out = build_harness(self.root, replies, extra_tools=extras)
        harness.run_user_turn("run both")

        self.assertEqual(calls, ["none_tool"])
        results = [m for m in harness.messages if m["role"] == "tool"]
        self.assertEqual([m["tool_call_id"] for m in results], ["c1", "c2"])
        self.assertEqual([m["content"] for m in results], ["None", "other_reader"])

    def test_readers_parallel_within_segments_but_not_across_barrier(self):
        # Two readers, a writer, two readers (0.3s each): segmented
        # parallelism takes ~0.9s, fully sequential ~1.5s, and ignoring
        # the barrier (all readers at once) ~0.6s.
        extras = [self.sleeper("r1", 0.3), self.sleeper("r2", 0.3),
                  self.sleeper("r3", 0.3), self.sleeper("r4", 0.3),
                  tools.Tool("w1", "sleep", {"type": "object", "properties": {}},
                             lambda: (time.sleep(0.3), "w1")[1], read_only=False)]
        replies = [
            assistant(tool_calls=[call("r1", {}, call_id="c1"),
                                  call("r2", {}, call_id="c2"),
                                  call("w1", {}, call_id="c3"),
                                  call("r3", {}, call_id="c4"),
                                  call("r4", {}, call_id="c5")]),
            assistant("done"),
        ]
        harness, _model, _out = build_harness(self.root, replies, extra_tools=extras)
        started = time.monotonic()
        harness.run_user_turn("run all")
        elapsed = time.monotonic() - started

        self.assertGreaterEqual(elapsed, 0.8)   # barrier respected
        self.assertLess(elapsed, 1.25)          # readers within a segment parallel
        results = [m for m in harness.messages if m["role"] == "tool"]
        self.assertEqual([m["tool_call_id"] for m in results],
                         ["c1", "c2", "c3", "c4", "c5"])


class ParallelInterruptTests(unittest.TestCase):
    """Issue #43: BaseException during tool calls must not strand workers
    or leave unpaired assistant tool_calls in the live list or the log."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = os.path.realpath(self.directory.name)

    @staticmethod
    def slow(name, seconds):
        def func():
            time.sleep(seconds)
            return name
        return tools.Tool(name, "sleep", {"type": "object", "properties": {}},
                          func, read_only=True)

    @staticmethod
    def raiser(name="raiser", read_only=True):
        def func():
            raise KeyboardInterrupt("stop")
        return tools.Tool(name, "raise KI", {"type": "object", "properties": {}},
                          func, read_only=read_only)

    def assert_paired(self, harness, expected_ids):
        results = [m for m in harness.messages if m["role"] == "tool"]
        self.assertEqual([m["tool_call_id"] for m in results], expected_ids)
        for result in results:
            self.assertIn("error", result["content"])
            self.assertIn("interrupt", result["content"].lower())
        # Replay yields exactly the live list: one result per call, no
        # double-synthesis and no dangling tool_calls.
        self.assertEqual(harness.session.messages(), harness.messages)

    def test_keyboard_interrupt_in_parallel_batch_abandons_slow_worker_and_pairs_results(self):
        extras = [self.slow("slow", 3), self.raiser()]
        replies = [
            assistant(tool_calls=[call("slow", {}, call_id="c1"),
                                  call("raiser", {}, call_id="c2")]),
            assistant("done"),
        ]
        harness, _model, _out = build_harness(self.root, replies, extra_tools=extras)
        started = time.monotonic()
        with self.assertRaises(KeyboardInterrupt):
            harness.run_user_turn("run both")
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 1.5)  # slow worker abandoned, not waited for
        self.assert_paired(harness, ["c1", "c2"])

    def test_sigint_during_parallel_batch_returns_promptly_and_pairs_results(self):
        extras = [self.slow("slow1", 3), self.slow("slow2", 3)]
        replies = [
            assistant(tool_calls=[call("slow1", {}, call_id="c1"),
                                  call("slow2", {}, call_id="c2")]),
            assistant("done"),
        ]
        harness, _model, _out = build_harness(self.root, replies, extra_tools=extras)
        timer = threading.Timer(0.2, lambda: os.kill(os.getpid(), signal.SIGINT))
        timer.start()
        started = time.monotonic()
        try:
            with self.assertRaises(KeyboardInterrupt):
                harness.run_user_turn("run both")
        finally:
            timer.cancel()
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 1.5)
        self.assert_paired(harness, ["c1", "c2"])

    def test_keyboard_interrupt_in_sequential_call_pairs_every_planned_call(self):
        ran = []
        def reader():
            ran.append("reader")
            return "reader"
        extras = [self.raiser("boom", read_only=False),
                  tools.Tool("reader", "read", {"type": "object", "properties": {}},
                             reader, read_only=True)]
        replies = [
            assistant(tool_calls=[call("boom", {}, call_id="c1"),
                                  call("reader", {}, call_id="c2")]),
            assistant("done"),
        ]
        harness, _model, _out = build_harness(self.root, replies, extra_tools=extras)
        with self.assertRaises(KeyboardInterrupt):
            harness.run_user_turn("run both")
        self.assertEqual(ran, [])  # nothing after the interrupt is executed
        self.assert_paired(harness, ["c1", "c2"])

    def test_keyboard_interrupt_inside_subagent_pairs_sub_and_parent_results(self):
        from macroharness.session import Session
        extras = [self.slow("slow", 3), self.raiser()]
        replies = [
            assistant(tool_calls=[call("task", {"prompt": "delegate"}, call_id="c0")]),
            assistant(tool_calls=[call("slow", {}, call_id="c1"),
                                  call("raiser", {}, call_id="c2")]),
            assistant("done"),
        ]
        harness, _model, _out = build_harness(self.root, replies, extra_tools=extras)
        started = time.monotonic()
        with self.assertRaises(KeyboardInterrupt):
            harness.run_user_turn("delegate")
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 1.5)
        self.assert_paired(harness, ["c0"])
        sub = Session.at(harness.sessions_dir, harness.session.id + ".sub-1")
        sub_results = [m for m in sub.messages() if m["role"] == "tool"]
        self.assertEqual([m["tool_call_id"] for m in sub_results], ["c1", "c2"])
        for result in sub_results:
            self.assertIn("error", result["content"])
            self.assertIn("interrupt", result["content"].lower())



if __name__ == "__main__":
    unittest.main()
