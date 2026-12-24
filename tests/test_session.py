"""The log is the source of truth: replay, compaction events, and resume."""

import json
import os
import tempfile
import unittest
from unittest import mock

from macroharness.session import Session, messages_from_events, slugify


class ReplayTests(unittest.TestCase):
    def test_events_replay_into_messages(self):
        events = [
            {"t": "system", "text": "sys"},
            {"t": "user", "text": "hi"},
            {"t": "assistant", "message": {"role": "assistant", "content": "hello",
             "tool_calls": [{"id": "c1", "type": "function",
                             "function": {"name": "read_file", "arguments": "{}"}}]}},
            {"t": "tool", "tool_call_id": "c1", "content": "result"},
            {"t": "budget", "spent": 10, "limit": 5},
            {"t": "rule", "tool": "run_bash", "arg": "git *", "verb": "allow"},
        ]
        self.assertEqual(messages_from_events(events), [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "hello",
             "tool_calls": [{"id": "c1", "type": "function",
                             "function": {"name": "read_file", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c1", "content": "result"},
        ])

    def test_a_compact_event_folds_the_recorded_indexes(self):
        events = [
            {"t": "system", "text": "sys"},
            {"t": "user", "text": "one"},
            {"t": "assistant", "message": {"role": "assistant", "content": "two"}},
            {"t": "user", "text": "three"},
            {"t": "compact", "folded": [1, 2], "summary": "notes"},
        ]
        self.assertEqual(messages_from_events(events), [
            {"role": "system", "content": "sys"},
            {"role": "system", "content": "notes"},
            {"role": "user", "content": "three"},
        ])

    def test_non_dict_events_are_skipped(self):
        events = [
            "oops",
            42,
            None,
            ["t", "user"],
            {"t": "user", "text": "hi"},
            {"t": "assistant", "message": {"role": "assistant", "content": "hello"}},
        ]
        self.assertEqual(messages_from_events(events), [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "hello"},
        ])

    def test_assistant_event_without_a_dict_message_is_skipped(self):
        events = [
            {"t": "user", "text": "hi"},
            {"t": "assistant"},
            {"t": "assistant", "message": "hello"},
            {"t": "assistant", "message": None},
            {"t": "assistant", "message": ["hello"]},
            {"t": "assistant", "message": {"role": "assistant", "content": "ok"}},
        ]
        self.assertEqual(messages_from_events(events), [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "ok"},
        ])

    def test_compact_event_with_a_fold_that_is_not_a_list_of_ints_is_skipped(self):
        for folded in ("0", 0, None, {"0": True}, [0, "x"], [0.0], [True]):
            events = [
                {"t": "user", "text": "one"},
                {"t": "compact", "folded": folded, "summary": "notes"},
                {"t": "user", "text": "after"},
            ]
            self.assertEqual(messages_from_events(events), [
                {"role": "user", "content": "one"},
                {"role": "user", "content": "after"},
            ], "folded=%r" % (folded,))

    def test_an_empty_fold_is_ignored(self):
        events = [
            {"t": "user", "text": "hi"},
            {"t": "compact", "folded": [], "summary": "notes"},
        ]
        self.assertEqual(messages_from_events(events),
                         [{"role": "user", "content": "hi"}])

    def test_replay_synthesizes_error_result_for_unpaired_call_before_next_user(self):
        # Crash after the assistant message was logged but before tools ran:
        # replay must insert an error result before the next user message.
        assistant = {"role": "assistant", "content": "",
                     "tool_calls": [{"id": "c1", "type": "function",
                                     "function": {"name": "read_file",
                                                  "arguments": "{}"}}]}
        events = [
            {"t": "user", "text": "hi"},
            {"t": "assistant", "message": assistant},
            {"t": "user", "text": "continue please"},
        ]
        messages = messages_from_events(events)
        self.assertEqual(messages[0], {"role": "user", "content": "hi"})
        self.assertEqual(messages[1], assistant)
        self.assertEqual(messages[2]["role"], "tool")
        self.assertEqual(messages[2]["tool_call_id"], "c1")
        self.assertIn("error", messages[2]["content"].lower())
        self.assertEqual(messages[3], {"role": "user", "content": "continue please"})
        self.assertEqual(len(messages), 4)

    def test_replay_synthesizes_unpaired_calls_at_end_of_log_in_order(self):
        # Crash at the very end of the log: no next user event exists yet,
        # but the resumed transcript must still be provider-valid.
        events = [
            {"t": "assistant", "message": {"role": "assistant", "content": "",
             "tool_calls": [
                 {"id": "c1", "type": "function",
                  "function": {"name": "read_file", "arguments": "{}"}},
                 {"id": "c2", "type": "function",
                  "function": {"name": "run_bash", "arguments": "{}"}},
             ]}},
        ]
        messages = messages_from_events(events)
        self.assertEqual([m["role"] for m in messages],
                         ["assistant", "tool", "tool"])
        self.assertEqual([m["tool_call_id"] for m in messages[1:]], ["c1", "c2"])
        for message in messages[1:]:
            self.assertIn("error", message["content"].lower())

    def test_replay_synthesizes_only_unpaired_calls_and_keeps_paired_unchanged(self):
        events = [
            {"t": "assistant", "message": {"role": "assistant", "content": "",
             "tool_calls": [
                 {"id": "c1", "type": "function",
                  "function": {"name": "read_file", "arguments": "{}"}},
                 {"id": "c2", "type": "function",
                  "function": {"name": "run_bash", "arguments": "{}"}},
             ]}},
            {"t": "tool", "tool_call_id": "c1", "content": "real result"},
            {"t": "user", "text": "next"},
        ]
        messages = messages_from_events(events)
        self.assertEqual(messages[1],
                         {"role": "tool", "tool_call_id": "c1",
                          "content": "real result"})
        self.assertEqual(messages[2]["tool_call_id"], "c2")
        self.assertIn("error", messages[2]["content"].lower())
        self.assertEqual(messages[3], {"role": "user", "content": "next"})
        self.assertEqual(len(messages), 4)

    def test_replay_does_not_double_synthesize_when_a_result_event_exists(self):
        # Write-time path already recorded an (error) result: replay must
        # keep exactly that one and synthesize nothing more.
        events = [
            {"t": "assistant", "message": {"role": "assistant", "content": "",
             "tool_calls": [{"id": "c1", "type": "function",
                             "function": {"name": "read_file",
                                          "arguments": "{}"}}]}},
            {"t": "tool", "tool_call_id": "c1",
             "content": "error: malformed tool_call"},
            {"t": "user", "text": "next"},
        ]
        self.assertEqual(messages_from_events(events), [
            events[0]["message"],
            {"role": "tool", "tool_call_id": "c1",
             "content": "error: malformed tool_call"},
            {"role": "user", "content": "next"},
        ])

    def test_replay_drops_orphan_and_duplicate_tool_results(self):
        events = [
            {"t": "user", "text": "hi"},
            {"t": "assistant", "message": {"role": "assistant", "content": "hello"}},
            {"t": "tool", "tool_call_id": "cX", "content": "orphan"},
            {"t": "assistant", "message": {"role": "assistant", "content": "",
             "tool_calls": [{"id": "c1", "type": "function",
                             "function": {"name": "read_file",
                                          "arguments": "{}"}}]}},
            {"t": "tool", "tool_call_id": "c1", "content": "real"},
            {"t": "tool", "tool_call_id": "c1", "content": "duplicate"},
            {"t": "user", "text": "after"},
        ]
        self.assertEqual(messages_from_events(events), [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "hello"},
            events[3]["message"],
            {"role": "tool", "tool_call_id": "c1", "content": "real"},
            {"role": "user", "content": "after"},
        ])


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.sessions = os.path.join(self.directory.name, "sessions")

    def test_append_then_replay(self):
        session = Session.create(self.sessions, "a first prompt")
        session.append({"t": "system", "text": "sys"})
        session.append({"t": "user", "text": "hi"})
        self.assertEqual(session.messages(), [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "hi"},
        ])
        self.assertTrue(session.id.endswith("-a-first-prompt"))

    def test_a_truncated_tail_line_is_skipped(self):
        session = Session.create(self.sessions, "x")
        session.append({"t": "user", "text": "hi"})
        with open(session.path, "a") as handle:
            handle.write('{"t": "user", "text": "trunc')
        self.assertEqual(len(session.messages()), 1)

    def test_append_after_truncated_tail_replays_next_event(self):
        session = Session.create(self.sessions, "x")
        session.append({"t": "user", "text": "hi"})
        with open(session.path, "a") as handle:
            handle.write('{"t": "user", "text": "trunc')
        session.append({"t": "user", "text": "next-turn"})
        self.assertEqual(session.events(), [
            {"t": "user", "text": "hi"},
            {"t": "user", "text": "next-turn"},
        ])
        self.assertEqual(session.messages(), [
            {"role": "user", "content": "hi"},
            {"role": "user", "content": "next-turn"},
        ])
        # A further append still lands on its own line.
        session.append({"t": "user", "text": "third"})
        self.assertEqual(session.events()[-1], {"t": "user", "text": "third"})

    def test_invalid_utf8_lines_are_skipped_and_valid_events_survive(self):
        session = Session.create(self.sessions, "x")
        session.append({"t": "user", "text": "before"})
        with open(session.path, "ab") as handle:
            handle.write(b"\xff\xfe not utf-8\n")
            handle.write(b'{"t": "user", "text": "bad \xff"}\n')
        session.append({"t": "user", "text": "after"})
        self.assertEqual(session.events(), [
            {"t": "user", "text": "before"},
            {"t": "user", "text": "after"},
        ])
        self.assertEqual(session.messages(), [
            {"role": "user", "content": "before"},
            {"role": "user", "content": "after"},
        ])

    def test_append_after_invalid_utf8_tail_replays_next_event(self):
        session = Session.create(self.sessions, "x")
        session.append({"t": "user", "text": "hi"})
        with open(session.path, "ab") as handle:
            handle.write(b"\xff truncated")
        session.append({"t": "user", "text": "next-turn"})
        self.assertEqual(session.events(), [
            {"t": "user", "text": "hi"},
            {"t": "user", "text": "next-turn"},
        ])

    def test_resume_latest_ignores_subagent_logs(self):
        Session.at(self.sessions, "20260101-000000-a").append({"t": "user", "text": "a"})
        Session.at(self.sessions, "20260202-000000-b").append({"t": "user", "text": "b"})
        Session.at(self.sessions, "20260303-000000-b.sub-1").append({"t": "user", "text": "c"})
        self.assertEqual(Session.resume(self.sessions, "latest").id, "20260202-000000-b")

    def test_resume_restores_subagent_count(self):
        parent = Session.at(self.sessions, "20260101-000000-a")
        parent.append({"t": "user", "text": "a"})
        Session.at(self.sessions, "20260101-000000-a.sub-1").append({"t": "user", "text": "first"})
        Session.at(self.sessions, "20260101-000000-a.sub-2").append({"t": "user", "text": "second"})
        Session.at(self.sessions, "20260101-000000-other.sub-9").append({"t": "user", "text": "other"})
        resumed = Session.resume(self.sessions, "20260101-000000-a")
        self.assertEqual(resumed.sub_count, 2)
        self.assertEqual(Session.resume(self.sessions, "latest").sub_count, 2)
        fresh = Session.create(self.sessions, "brand new")
        self.assertEqual(fresh.sub_count, 0)

    def test_resume_by_id(self):
        Session.at(self.sessions, "20260202-000000-b").append({"t": "user", "text": "b"})
        self.assertEqual(Session.resume(self.sessions, "20260202-000000-b").id,
                         "20260202-000000-b")

    def test_resume_of_a_missing_session_raises(self):
        os.makedirs(self.sessions, exist_ok=True)
        with self.assertRaises(FileNotFoundError):
            Session.resume(self.sessions, "nope")

    def test_resume_with_no_sessions_at_all_raises(self):
        with self.assertRaises(FileNotFoundError):
            Session.resume(self.sessions, "latest")

    def test_resume_rejects_ids_that_escape_the_sessions_directory(self):
        os.makedirs(self.sessions, exist_ok=True)
        with open(os.path.join(self.directory.name, "evil.jsonl"), "w") as handle:
            handle.write('{"t": "user", "text": "evil"}\n')
        for session_id in ("../evil", "..\\evil", "a/b", "..", "/tmp/evil",
                           "../sessions/../evil"):
            with self.assertRaises(FileNotFoundError, msg=session_id):
                Session.resume(self.sessions, session_id)

    def test_at_rejects_ids_that_escape_the_sessions_directory(self):
        for session_id in ("../evil", "..\\evil", "a/b", "..", "/tmp/evil"):
            with self.assertRaises(FileNotFoundError, msg=session_id):
                Session.at(self.sessions, session_id)

    def test_corrupt_events_in_a_log_file_still_replay(self):
        session = Session.create(self.sessions, "x")
        session.append({"t": "user", "text": "hi"})
        with open(session.path, "a") as handle:
            handle.write('"not a dict"\n')
            handle.write('{"t": "assistant"}\n')
            handle.write('{"t": "compact", "folded": "0", "summary": "notes"}\n')
        session.append({"t": "user", "text": "after"})
        self.assertEqual(session.messages(), [
            {"role": "user", "content": "hi"},
            {"role": "user", "content": "after"},
        ])

    def test_create_twice_in_the_same_second_does_not_merge_logs(self):
        # Freeze the clock at one instant: both creates see the same second
        # (and the same microsecond), so only a collision-proof name differs.
        with mock.patch("macroharness.session.time.time",
                        return_value=1767225600.0), \
             mock.patch("macroharness.session.time.strftime",
                        return_value="20260101-120000"):
            first = Session.create(self.sessions, "hello")
            second = Session.create(self.sessions, "hello")
        self.assertNotEqual(first.path, second.path)
        first.append({"t": "user", "text": "first"})
        second.append({"t": "user", "text": "second"})
        self.assertEqual(first.events(), [{"t": "user", "text": "first"}])
        self.assertEqual(second.events(), [{"t": "user", "text": "second"}])

    def test_resume_latest_picks_the_newest_same_second_session(self):
        with mock.patch("macroharness.session.time.time",
                        return_value=1767225600.0), \
             mock.patch("macroharness.session.time.strftime",
                        return_value="20260101-120000"):
            first = Session.create(self.sessions, "hello")
            second = Session.create(self.sessions, "hello")
        self.assertNotEqual(first.id, second.id)
        first.append({"t": "user", "text": "first"})
        second.append({"t": "user", "text": "second"})
        latest = Session.resume(self.sessions, "latest")
        self.assertEqual(latest.id, second.id)
        self.assertEqual(latest.events(), [{"t": "user", "text": "second"}])
        self.assertEqual(Session.resume(self.sessions, first.id).id, first.id)

    def test_resume_latest_skips_empty_newer_session(self):
        # Issue #45: a newer zero-event file (e.g. left by a failed
        # startup) must not hide the real previous conversation.
        first = Session.create(self.sessions, "hello")
        first.append({"t": "user", "text": "first"})
        second = Session.create(self.sessions, "hello")
        # second is lexicographically newer but has no events.
        self.assertGreater(second.id, first.id)
        latest = Session.resume(self.sessions, "latest")
        self.assertEqual(latest.id, first.id)
        self.assertEqual(latest.events(), [{"t": "user", "text": "first"}])

    def test_resume_latest_skips_zero_event_file_with_only_blank_lines(self):
        first = Session.create(self.sessions, "hello")
        first.append({"t": "user", "text": "first"})
        second = Session.create(self.sessions, "hello")
        with open(second.path, "w") as handle:
            handle.write("\n\n")
        latest = Session.resume(self.sessions, "latest")
        self.assertEqual(latest.id, first.id)

    def test_resume_latest_raises_when_every_session_is_empty(self):
        Session.create(self.sessions, "hello")
        Session.create(self.sessions, "hello")
        with self.assertRaises(FileNotFoundError):
            Session.resume(self.sessions, "latest")

    def test_explicit_resume_by_id_still_returns_an_empty_session(self):
        # Issue #45 criterion 4: only "latest" skips empty files; an
        # explicit id must still resolve to that (empty) session.
        empty = Session.create(self.sessions, "hello")
        resumed = Session.resume(self.sessions, empty.id)
        self.assertEqual(resumed.id, empty.id)
        self.assertEqual(resumed.events(), [])

    def test_events_are_json_lines(self):
        session = Session.create(self.sessions, "x")
        session.append({"t": "user", "text": "hi"})
        with open(session.path) as handle:
            self.assertEqual(json.loads(handle.readline()), {"t": "user", "text": "hi"})


class SlugTests(unittest.TestCase):
    def test_slugify_is_filename_safe(self):
        self.assertEqual(slugify("Fix the Flappy Bird!"), "fix-the-flappy-bird")
        self.assertEqual(slugify("!!!", limit=5), "")
        self.assertEqual(len(slugify("a" * 100)), 32)


if __name__ == "__main__":
    unittest.main()
