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
            {"t": "assistant", "message": {"role": "assistant", "content": "hello"}},
            {"t": "tool", "tool_call_id": "c1", "content": "result"},
            {"t": "budget", "spent": 10, "limit": 5},
            {"t": "rule", "tool": "run_bash", "arg": "git *", "verb": "allow"},
        ]
        self.assertEqual(messages_from_events(events), [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "hello"},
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
