"""Accounting, fold boundaries, and compaction replay."""

import json
import time
import unittest

from macroharness import context, session as session_mod
from macroharness.model import ModelError
from tests.fake_model import ScriptedModel, assistant


def conversation():
    return [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "one"},
        {"role": "assistant", "content": "two"},
        {"role": "user", "content": "three"},
        {"role": "assistant", "content": "four"},
        {"role": "user", "content": "five"},
        {"role": "assistant", "content": "six"},
        {"role": "user", "content": "seven"},
        {"role": "assistant", "content": "eight"},
    ]


def conversation_with_a_tool_pair():
    return [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "build it"},
        {"role": "assistant", "content": "",
         "tool_calls": [{"id": "c1", "type": "function",
                         "function": {"name": "run_bash", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "exit 0"},
        {"role": "tool", "tool_call_id": "c2", "content": "exit 0"},
        {"role": "assistant", "content": "five"},
        {"role": "user", "content": "six"},
        {"role": "assistant", "content": "seven"},
        {"role": "user", "content": "eight"},
        {"role": "assistant", "content": "nine"},
    ]


def conversation_with_trailing_tool_run():
    """Keep-recent window (last 6) lands inside a trailing tool-result run."""
    return [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "one"},
        {"role": "user", "content": "two"},
        {"role": "user", "content": "three"},
        {"role": "assistant", "content": "",
         "tool_calls": [{"id": "c1", "type": "function",
                         "function": {"name": "run_bash", "arguments": "{}"}}]},
        *[{"role": "tool", "tool_call_id": "c%d" % i, "content": "exit 0"}
          for i in range(1, 9)],
    ]


def padded(messages, size=400):
    """Long messages, so compaction visibly reduces the token count."""
    return [dict(message, content=(message.get("content") or "") + "x" * size)
            for message in messages]


class EstimateTests(unittest.TestCase):
    def test_chars_to_tokens(self):
        self.assertEqual(context.estimate_tokens([{"role": "user", "content": "a" * 800}]), 200)

    def test_tool_call_arguments_count(self):
        with_call = [{"role": "assistant", "content": "",
                      "tool_calls": [{"function": {"arguments": "x" * 40}}]}]
        self.assertGreater(context.estimate_tokens(with_call), 0)

    def test_list_content_counts_like_the_joined_string(self):
        # Issue #23: list content must not collapse to its element count.
        listed = [{"role": "assistant", "content": ["x" * 100, "y" * 100]}]
        joined = [{"role": "assistant", "content": "x" * 100 + "y" * 100}]
        self.assertEqual(context.estimate_tokens(listed),
                         context.estimate_tokens(joined))
        self.assertEqual(context.estimate_tokens(listed), 50)

    def test_dict_part_content_counts_its_text(self):
        listed = [{"role": "assistant",
                   "content": [{"type": "text", "text": "x" * 100}]}]
        self.assertEqual(context.estimate_tokens(listed), 25)

    def test_non_string_content_does_not_raise(self):
        # Issue #23: str/list/None/int (and other scalars) must not raise.
        for content in (None, 123, 0, 12.5, True, ["Hel", "lo"], [{"text": "hi"}]):
            with self.subTest(content=content):
                self.assertIsInstance(
                    context.estimate_tokens(
                        [{"role": "assistant", "content": content}]), int)
        self.assertEqual(
            context.estimate_tokens([{"role": "assistant", "content": None}]), 0)
        self.assertGreater(
            context.estimate_tokens([{"role": "assistant", "content": 123}]), 0)

    def test_non_dict_tool_calls_do_not_raise(self):
        for calls in ("nope", 123, ["nope"], [123], [{"function": "nope"}]):
            with self.subTest(tool_calls=calls):
                self.assertIsInstance(
                    context.estimate_tokens(
                        [{"role": "assistant", "content": "hi",
                          "tool_calls": calls}]), int)

    def _old_estimate(self, messages):
        # The pre-#58 formula: json.dumps every tool call on every call.
        characters = 0
        for message in messages or []:
            if not isinstance(message, dict):
                characters += len(str(message))
                continue
            characters += len(context._content_text(message.get("content")))
            calls = message.get("tool_calls")
            if calls:
                if isinstance(calls, (list, tuple)):
                    for call in calls:
                        characters += len(json.dumps(call, default=str))
                else:
                    characters += len(json.dumps(calls, default=str))
        return (characters + context.CHARS_PER_TOKEN - 1) // context.CHARS_PER_TOKEN

    def test_estimate_matches_the_json_dumps_formula(self):
        # Issue #58: the cached estimate must be the same number as before.
        cases = [
            [{"role": "user", "content": "hi"}],
            [{"role": "assistant", "content": None, "tool_calls": [
                {"id": "c1", "type": "function",
                 "function": {"name": "run_bash",
                              "arguments": '{"command": "ls"}'}}]}],
            [{"role": "assistant", "tool_calls": [
                {"id": "c2", "type": "function",
                 "function": {"name": "x", "arguments": {"a": 1}}}]}],
            [{"role": "assistant", "tool_calls": [
                {"id": "c3", "type": "function",
                 "function": {"name": "x", "arguments": "\u00e9" * 50}}]}],
            [{"role": "assistant", "tool_calls": [
                {"id": "c4", "type": "function",
                 "function": {"name": "x", "arguments": "a\nb\t\"c\\d"}}]}],
            [{"role": "assistant", "tool_calls": "notalist"}],
            [{"role": "assistant", "tool_calls": [
                {"id": "c5", "type": "function",
                 "function": {"name": "x", "arguments": "a" * 8000}}]}],
        ]
        for messages in cases:
            with self.subTest(messages=messages):
                self.assertEqual(context.estimate_tokens(messages),
                                 self._old_estimate(messages))

    def test_estimate_recounts_after_a_call_is_mutated(self):
        # Issue #58: the cache must not return a stale count after a change.
        messages = [{"role": "assistant", "tool_calls": [
            {"id": "c1", "type": "function",
             "function": {"name": "x", "arguments": "a" * 10}}]}]
        context.estimate_tokens(messages)
        call = messages[0]["tool_calls"][0]
        call["id"] = "2" * 500
        self.assertEqual(context.estimate_tokens(messages),
                         self._old_estimate(messages))
        call["type"] = "function" * 100
        self.assertEqual(context.estimate_tokens(messages),
                         self._old_estimate(messages))
        call["function"]["name"] = "y" * 100
        self.assertEqual(context.estimate_tokens(messages),
                         self._old_estimate(messages))
        call["function"]["arguments"] = "b" * 20000
        self.assertEqual(context.estimate_tokens(messages),
                         self._old_estimate(messages))

    def test_estimate_is_fast_for_many_large_tool_calls(self):
        # Issue #58: a repeated estimate (the per-step case) must not
        # re-serialise every tool call.
        messages = [{"role": "assistant", "content": "x", "tool_calls": [
            {"id": "c%d" % i, "type": "function",
             "function": {"name": "run_bash",
                          "arguments": '{"command": "echo %s"}' % ("y" * 8000)}}]}
            for i in range(500)]
        context.estimate_tokens(messages)  # warm the cache
        started = time.perf_counter()
        context.estimate_tokens(messages)
        elapsed = time.perf_counter() - started
        self.assertLess(elapsed, 0.005)


class RenderTests(unittest.TestCase):
    def test_render_joins_list_content(self):
        # Issue #23: render must show the joined text, not the repr.
        rendered = context.render(
            [{"role": "assistant", "content": ["Hel", "lo"]}])
        self.assertEqual(rendered, "assistant: Hello")

    def test_render_handles_int_and_none_content(self):
        self.assertEqual(
            context.render([{"role": "assistant", "content": 123}]),
            "assistant: 123")
        self.assertEqual(
            context.render([{"role": "assistant", "content": None}]),
            "assistant: ")

    def test_render_handles_non_dict_tool_calls(self):
        # Issue #23: a non-list tool_calls, non-dict entries, or a
        # non-dict "function" must not raise AttributeError.
        for calls in ("nope", 123, ["nope", 123, None],
                      [{"function": "nope"}], [{"function": None}]):
            with self.subTest(tool_calls=calls):
                rendered = context.render(
                    [{"role": "assistant", "content": "hi",
                      "tool_calls": calls}])
                self.assertIn("assistant: hi", rendered)

    def test_render_truncates_long_list_content(self):
        rendered = context.render(
            [{"role": "assistant", "content": ["x" * 2000]}])
        self.assertIn("... [truncated]", rendered)
        self.assertNotIn("x" * 2000, rendered)

    def test_render_caps_huge_string_argument(self):
        # Issue #51: a huge tool_call argument must not defeat the
        # per-message cap (previously appended uncapped after the
        # truncated content).
        rendered = context.render(
            [{"role": "assistant", "content": "hi",
              "tool_calls": [{"function": {"name": "foo",
                                           "arguments": "x" * 100000}}]}])
        bound = (len("assistant: ") + context.SUMMARY_MAX_CHARS_PER_MESSAGE
                 + len("... [truncated]"))
        self.assertLessEqual(len(rendered), bound)
        self.assertIn("... [truncated]", rendered)
        self.assertIn("tool_call foo(", rendered)
        self.assertNotIn("x" * 2000, rendered)

    def test_render_caps_huge_dict_argument(self):
        # Issue #51: dict-form arguments are capped too.
        rendered = context.render(
            [{"role": "assistant", "content": "hi",
              "tool_calls": [{"function": {"name": "foo",
                                           "arguments": {"payload": "y" * 100000}}}]}])
        bound = (len("assistant: ") + context.SUMMARY_MAX_CHARS_PER_MESSAGE
                 + len("... [truncated]"))
        self.assertLessEqual(len(rendered), bound)
        self.assertIn("... [truncated]", rendered)
        self.assertNotIn("y" * 2000, rendered)

    def test_render_caps_many_tool_calls(self):
        # Issue #51: many calls together are capped per message, not
        # merely per call.
        calls = [{"function": {"name": "foo", "arguments": "z" * 500}}
                 for _ in range(100)]
        rendered = context.render(
            [{"role": "assistant", "content": "hi", "tool_calls": calls}])
        bound = (len("assistant: ") + context.SUMMARY_MAX_CHARS_PER_MESSAGE
                 + len("... [truncated]"))
        self.assertLessEqual(len(rendered), bound)
        self.assertIn("... [truncated]", rendered)
        self.assertNotIn("z" * 2000, rendered)

    def test_render_caps_content_and_arguments_together(self):
        # Issue #51: content plus tool calls share one per-message cap;
        # a custom per_message is honoured for the combined output.
        rendered = context.render(
            [{"role": "assistant", "content": "a" * 5000,
              "tool_calls": [{"function": {"name": "foo",
                                           "arguments": "x" * 100000}}]}])
        bound = (len("assistant: ") + context.SUMMARY_MAX_CHARS_PER_MESSAGE
                 + len("... [truncated]"))
        self.assertLessEqual(len(rendered), bound)
        rendered = context.render(
            [{"role": "assistant", "content": "hi",
              "tool_calls": [{"function": {"name": "foo",
                                           "arguments": "x" * 100000}}]}],
            per_message=100)
        self.assertLessEqual(
            len(rendered), len("assistant: ") + 100 + len("... [truncated]"))
        self.assertIn("... [truncated]", rendered)


class FoldBoundaryTests(unittest.TestCase):
    def test_short_conversations_are_not_folded(self):
        self.assertIsNone(context.fold_boundary(conversation()[:6]))

    def test_boundary_keeps_the_recent_messages(self):
        self.assertEqual(context.fold_boundary(conversation()), 3)

    def test_boundary_never_splits_a_tool_pair(self):
        boundary = context.fold_boundary(conversation_with_a_tool_pair())
        self.assertEqual(boundary, 5)
        folded = conversation_with_a_tool_pair()[1:boundary]
        self.assertIn("tool_calls", folded[1])
        self.assertEqual([m["role"] for m in folded], ["user", "assistant", "tool", "tool"])

    def test_boundary_falls_back_before_a_trailing_tool_run(self):
        # len 13, keep_recent 6 -> naive boundary 7 is a tool result and
        # walking forward runs off the end. Nearest earlier safe boundary
        # is 4: the assistant issuing the calls, kept whole with its results.
        messages = conversation_with_trailing_tool_run()
        boundary = context.fold_boundary(messages)
        self.assertEqual(boundary, 4)
        self.assertEqual(messages[boundary]["role"], "assistant")
        self.assertIn("tool_calls", messages[boundary])
        self.assertEqual([m["role"] for m in messages[boundary:]],
                         ["assistant"] + ["tool"] * 8)
        self.assertEqual([m["role"] for m in messages[1:boundary]],
                         ["user", "user", "user"])

    def test_boundary_fallback_never_splits_a_tool_pair(self):
        messages = conversation_with_trailing_tool_run()
        for keep_recent in (1, 2, 3, 6, 8):
            boundary = context.fold_boundary(messages, keep_recent=keep_recent)
            self.assertIsNotNone(boundary)
            self.assertGreater(boundary, 1)
            self.assertLess(boundary, len(messages))
            self.assertNotEqual(messages[boundary]["role"], "tool")
            folded = messages[1:boundary]
            kept = messages[boundary:]
            # No tool_call is folded away from its results, and no result
            # is kept without its call.
            self.assertFalse(any("tool_calls" in m for m in folded))
            self.assertFalse(any(m["role"] == "tool" for m in folded))
            self.assertIn("tool_calls", kept[0])

    def test_genuinely_unfoldable_trailing_tool_run_returns_none(self):
        # Only the system message precedes the tool pair: the sole earlier
        # candidate (boundary 1) would fold nothing, and every other
        # boundary splits the pair, so there is nothing safe to fold.
        messages = [
            {"role": "system", "content": "sys"},
            {"role": "assistant", "content": "",
             "tool_calls": [{"id": "c1", "type": "function",
                             "function": {"name": "run_bash", "arguments": "{}"}}]},
            *[{"role": "tool", "tool_call_id": "c%d" % i, "content": "exit 0"}
              for i in range(1, 9)],
        ]
        self.assertIsNone(context.fold_boundary(messages))


class CompactTests(unittest.TestCase):
    def test_compaction_folds_the_old_part(self):
        messages = padded(conversation())
        model = ScriptedModel([assistant("handover notes")])
        accounting = context.Accounting()

        new_messages, event = context.compact(messages, model, accounting)

        self.assertEqual(event["folded"], [1, 2])
        self.assertEqual(new_messages[0], messages[0])
        self.assertIn("handover notes", new_messages[1]["content"])
        self.assertEqual(new_messages[2:], messages[3:])
        self.assertLess(event["tokens_after"], event["tokens_before"])
        self.assertEqual(accounting.calls, 1)

    def test_compaction_is_skipped_when_there_is_nothing_safe_to_fold(self):
        messages = conversation()[:4]
        new_messages, event = context.compact(
            messages, ScriptedModel([]), context.Accounting())
        self.assertIsNone(event)
        self.assertEqual(new_messages, messages)

    def test_compaction_is_skipped_when_the_budget_is_gone(self):
        accounting = context.Accounting()
        accounting.prompt_tokens = 100
        messages, event = context.compact(
            conversation(), ScriptedModel([]), accounting, budget=10)
        self.assertIsNone(event)
        self.assertEqual(messages, conversation())

    def test_compaction_skipped_when_estimated_request_would_exceed_budget(self):
        # Issue #48: total 99/100 passes the old `total >= budget` guard,
        # but the summarizer request (the whole folded transcript) would
        # spend far past the budget. Estimate it first and skip without
        # calling the model at all.
        messages = padded(conversation())
        model = ScriptedModel(
            [assistant("handover notes",
                       usage={"prompt_tokens": 10000, "completion_tokens": 0})])
        accounting = context.Accounting()
        accounting.prompt_tokens = 99

        new_messages, event = context.compact(
            messages, model, accounting, budget=100)

        self.assertIsNone(event)
        self.assertEqual(new_messages, messages)
        self.assertEqual(model.requests, [])
        self.assertEqual(accounting.calls, 0)
        self.assertEqual(accounting.total, 99)

    def test_compaction_folds_when_estimated_request_fits_budget(self):
        # Issue #48: the estimate must not over-block. When
        # total + estimate == budget (not >), compaction still folds.
        messages = padded(conversation())
        folded = messages[1:context.fold_boundary(messages)]
        request = [
            {"role": "system", "content": context.SUMMARY_PROMPT},
            {"role": "user", "content": context.render(folded)},
        ]
        budget = context.estimate_tokens(request)
        model = ScriptedModel([assistant("handover notes")])
        accounting = context.Accounting()

        new_messages, event = context.compact(
            messages, model, accounting, budget=budget)

        self.assertIsNotNone(event)
        self.assertEqual(event["folded"], [1, 2])
        self.assertEqual(len(model.requests), 1)

    def test_replaying_a_compaction_reproduces_the_live_list(self):
        messages = padded(conversation())
        model = ScriptedModel([assistant("handover notes")])
        new_messages, event = context.compact(messages, model, context.Accounting())

        events = [{"t": "system", "text": messages[0]["content"]}]
        for message in messages[1:]:
            if message["role"] == "assistant":
                events.append({"t": "assistant", "message": message})
            elif message["role"] == "tool":
                events.append({"t": "tool", "tool_call_id": message["tool_call_id"],
                               "content": message["content"]})
            else:
                events.append({"t": "user", "text": message["content"]})
        events.append(event)

        self.assertEqual(session_mod.messages_from_events(events), new_messages)

    def test_compaction_rejected_when_summary_not_shorter_than_folded(self):
        messages = padded(conversation())
        huge = "x" * 10000
        new_messages, event = context.compact(
            messages, ScriptedModel([assistant(huge)]), context.Accounting())
        self.assertIsNone(event)
        self.assertEqual(new_messages, messages)

    def test_compaction_summarizer_failure_leaves_messages_unchanged(self):
        messages = padded(conversation())
        new_messages, event = context.compact(
            messages, ScriptedModel([ModelError("boom")]), context.Accounting())
        self.assertIsNone(event)
        self.assertEqual(new_messages, messages)

    def test_compaction_folds_before_a_trailing_tool_run(self):
        messages = padded(conversation_with_trailing_tool_run())
        new_messages, event = context.compact(
            messages, ScriptedModel([assistant("handover notes")]), context.Accounting())
        self.assertIsNotNone(event)
        self.assertEqual(event["folded"], [1, 2, 3])
        self.assertEqual(new_messages[0], messages[0])
        self.assertIn("handover notes", new_messages[1]["content"])
        self.assertEqual(new_messages[2:], messages[4:])
        self.assertIn("tool_calls", new_messages[2])
        self.assertLess(event["tokens_after"], event["tokens_before"])

    def test_compaction_handles_list_summary_content(self):
        # Issue #23: a summarizer returning list content must not crash
        # compaction on .strip().
        messages = padded(conversation())
        model = ScriptedModel([assistant(["handover", " notes"])])
        new_messages, event = context.compact(
            messages, model, context.Accounting())
        self.assertIsNotNone(event)
        self.assertIn("handover notes", new_messages[1]["content"])

    def test_compaction_keeps_a_tool_pair_whole(self):
        messages = conversation_with_a_tool_pair()
        new_messages, event = context.compact(
            messages, ScriptedModel([assistant("notes")]), context.Accounting())
        kept_roles = [m["role"] for m in new_messages]
        self.assertEqual(kept_roles, ["system", "system", "assistant", "user",
                                      "assistant", "user", "assistant"])


class AccountingTests(unittest.TestCase):
    def test_provider_usage_wins_over_the_estimate(self):
        accounting = context.Accounting("deepseek-chat")
        accounting.add({"prompt_tokens": 100, "completion_tokens": 20},
                       [{"role": "user", "content": "ignored"}])
        self.assertEqual((accounting.prompt_tokens, accounting.completion_tokens), (100, 20))

    def test_estimates_are_used_when_usage_is_missing(self):
        accounting = context.Accounting()
        accounting.add({}, [{"role": "user", "content": "a" * 40}], assistant("b" * 40))
        self.assertEqual(accounting.prompt_tokens, 10)
        self.assertEqual(accounting.completion_tokens, 10)

    def test_non_dict_usage_falls_back_to_the_estimate(self):
        # Issue #27: ["x"] / "str" / 42 used to raise AttributeError in
        # Accounting.add (usage.get on a non-dict). Treat as missing.
        for usage in (["x"], "str", 42, 5.5, True):
            with self.subTest(usage=usage):
                accounting = context.Accounting()
                accounting.add(usage, [{"role": "user", "content": "a" * 40}],
                               assistant("b" * 40))
                self.assertEqual(
                    (accounting.prompt_tokens, accounting.completion_tokens),
                    (10, 10))
                self.assertEqual(accounting.last_prompt, 10)

    def test_non_int_prompt_tokens_fall_back_to_the_estimate(self):
        # Issue #27: "5" used to raise TypeError, True counted as 1,
        # 5.5 corrupted the totals. Non-int / bool prompt_tokens is
        # treated as missing usage, so the estimate is used instead.
        for usage in ({"prompt_tokens": "5"}, {"prompt_tokens": 5.5},
                      {"prompt_tokens": 5.0}, {"prompt_tokens": True},
                      {"prompt_tokens": False}):
            with self.subTest(usage=usage):
                accounting = context.Accounting()
                accounting.add(usage, [{"role": "user", "content": "a" * 40}],
                               assistant("b" * 40))
                self.assertEqual(
                    (accounting.prompt_tokens, accounting.completion_tokens),
                    (10, 10))
                self.assertEqual(accounting.last_prompt, 10)

    def test_negative_prompt_tokens_fall_back_to_the_estimate(self):
        # Issue #27: -100 used to drive the total negative.
        accounting = context.Accounting()
        accounting.add({"prompt_tokens": -100, "completion_tokens": 2},
                       [{"role": "user", "content": "a" * 40}],
                       assistant("b" * 40))
        self.assertEqual(
            (accounting.prompt_tokens, accounting.completion_tokens), (10, 10))
        self.assertEqual(accounting.total, 20)

    def test_invalid_completion_tokens_fall_back_to_the_estimate(self):
        # Issue #27: an invalid completion_tokens invalidates the whole
        # usage payload; nothing invalid is added and the estimate wins.
        for usage in ({"prompt_tokens": 100, "completion_tokens": "20"},
                      {"prompt_tokens": 100, "completion_tokens": -1},
                      {"prompt_tokens": 100, "completion_tokens": True},
                      {"prompt_tokens": 100, "completion_tokens": 2.5}):
            with self.subTest(usage=usage):
                accounting = context.Accounting()
                accounting.add(usage, [{"role": "user", "content": "a" * 40}],
                               assistant("b" * 40))
                self.assertEqual(
                    (accounting.prompt_tokens, accounting.completion_tokens),
                    (10, 10))

    def test_zero_and_missing_completion_tokens_are_valid_usage(self):
        # Backward compat: 0 is a valid count (not missing), and a
        # missing completion_tokens counts as 0, as before.
        accounting = context.Accounting()
        accounting.add({"prompt_tokens": 0, "completion_tokens": 0},
                       [{"role": "user", "content": "a" * 40}],
                       assistant("b" * 40))
        self.assertEqual(
            (accounting.prompt_tokens, accounting.completion_tokens), (0, 0))
        self.assertEqual(accounting.last_prompt, 0)
        accounting = context.Accounting()
        accounting.add({"prompt_tokens": 100},
                       [{"role": "user", "content": "a" * 40}],
                       assistant("b" * 40))
        self.assertEqual(
            (accounting.prompt_tokens, accounting.completion_tokens), (100, 0))

    def test_cost_is_reported_for_known_models_only(self):
        accounting = context.Accounting("deepseek-chat")
        accounting.prompt_tokens, accounting.completion_tokens = 1_000_000, 1_000_000
        self.assertAlmostEqual(accounting.cost(), 1.37)
        self.assertIsNone(context.Accounting("mystery").cost())

    def test_report_mentions_the_totals(self):
        accounting = context.Accounting("deepseek-chat")
        accounting.add({"prompt_tokens": 10, "completion_tokens": 5}, [])
        report = accounting.report()
        self.assertIn("total: 15", report)
        self.assertIn("estimated cost", report)


if __name__ == "__main__":
    unittest.main()
