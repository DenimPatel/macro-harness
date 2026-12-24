"""The session log: an append-only JSONL file, and the replay that reads it.

The log is the source of truth. The model's message list is *derived* by
replaying events, which is what makes --resume and compaction agree: resuming
does not restore a snapshot, it re-runs the same fold the live session ran.
"""

import json
import os
import time


def slugify(text, limit=32):
    """Turn a first prompt into something usable in a filename."""
    kept = []
    for character in text.lower():
        if character.isalnum():
            kept.append(character)
        elif kept and kept[-1] != "-":
            kept.append("-")
    return "".join(kept).strip("-")[:limit]


def _validate_session_id(sessions_dir, session_id):
    """Reject ids that would escape the sessions directory.

    A session id is a plain file stem (see Session.create / slugify), so any
    path separator, parent reference or absolute path is not a session that
    lives in ``sessions_dir`` -- report it exactly like a missing one.
    """
    if (not isinstance(session_id, str) or not session_id
            or "/" in session_id or "\\" in session_id
            or ".." in session_id or os.path.isabs(session_id)):
        raise FileNotFoundError(
            "no session %r in %s" % (session_id, sessions_dir))


def _count_subagents(sessions_dir, session_id):
    """How many ``<session_id>.sub-N.jsonl`` logs already exist on disk.

    Resume must continue numbering after them, otherwise a new subagent
    reuses ``.sub-1`` and appends into the previous subagent's log.
    """
    prefix = session_id + ".sub-"
    count = 0
    try:
        entries = os.listdir(sessions_dir)
    except OSError:
        return 0
    for entry in entries:
        if not entry.startswith(prefix) or not entry.endswith(".jsonl"):
            continue
        suffix = entry[len(prefix):-len(".jsonl")]
        if suffix.isdigit():
            count = max(count, int(suffix))
    return count


class Session:
    """One append-only JSONL file. Writing is the only mutation."""

    def __init__(self, path):
        self.path = path
        self.id = os.path.splitext(os.path.basename(path))[0]
        self.sub_count = 0

    @classmethod
    def create(cls, sessions_dir, label=""):
        os.makedirs(sessions_dir, exist_ok=True)
        suffix = slugify(label) or "session"
        now = time.time()
        seconds = time.strftime("%Y%m%d-%H%M%S", time.localtime(now))
        microsecond = int(round((now - int(now)) * 1000000)) % 1000000
        # The historical stamp had one-second resolution, so two creates in
        # the same second with the same label named the same file and merged
        # their logs. Add a fixed-width fractional part (still sortable, so
        # resume("latest") by name still picks the newest log) and claim the
        # name exclusively ("x"); on collision bump the fraction by one
        # microsecond and retry. The slug stays last, as before.
        attempt = 0
        while True:
            carry, fraction = divmod(microsecond + attempt, 1000000)
            if carry:
                seconds = time.strftime("%Y%m%d-%H%M%S",
                                        time.localtime(now + carry))
            stamp = "%s.%06d" % (seconds, fraction)
            path = os.path.join(sessions_dir, "%s-%s.jsonl" % (stamp, suffix))
            try:
                with open(path, "x", encoding="utf-8"):
                    pass
            except FileExistsError:
                attempt += 1
                continue
            return cls(path)

    @classmethod
    def at(cls, sessions_dir, name):
        _validate_session_id(sessions_dir, name)
        return cls(os.path.join(sessions_dir, name + ".jsonl"))

    @classmethod
    def resume(cls, sessions_dir, session_id):
        """session_id is a file stem, or 'latest' for the newest log."""
        if session_id in (None, "latest"):
            candidates = sorted(
                entry for entry in os.listdir(sessions_dir)
                if entry.endswith(".jsonl") and ".sub-" not in entry
            ) if os.path.isdir(sessions_dir) else []
            # Issue #45: skip zero-event files (e.g. left by a failed
            # startup or a crash right after creation) so an empty
            # newer log does not hide the real previous conversation.
            # Explicit resume by id below is unaffected.
            for entry in reversed(candidates):
                session = cls(os.path.join(sessions_dir, entry))
                if session.events():
                    session.sub_count = _count_subagents(
                        sessions_dir, session.id)
                    return session
            raise FileNotFoundError("no sessions in %s" % sessions_dir)
        _validate_session_id(sessions_dir, session_id)
        path = os.path.join(sessions_dir, session_id + ".jsonl")
        if not os.path.exists(path):
            raise FileNotFoundError("no session %r in %s" % (session_id, sessions_dir))
        session = cls(path)
        session.sub_count = _count_subagents(sessions_dir, session.id)
        return session

    def append(self, event):
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        # A crash can leave a partial final line with no newline; writing
        # straight after it would glue the new event onto the fragment and
        # lose it on replay, so separate any unterminated tail first.
        prefix = ""
        try:
            if os.path.getsize(self.path) > 0:
                with open(self.path, "rb") as handle:
                    handle.seek(-1, os.SEEK_END)
                    prefix = "" if handle.read(1) == b"\n" else "\n"
        except OSError:
            pass
        with open(self.path, "a", encoding="utf-8") as handle:
            handle.write(prefix + json.dumps(event, ensure_ascii=False) + "\n")

    def events(self):
        events = []
        if not os.path.exists(self.path):
            return events
        with open(self.path, "rb") as handle:
            for raw_line in handle:
                try:
                    line = raw_line.decode("utf-8").strip()
                except UnicodeDecodeError:
                    continue  # corrupt bytes: skip the line, keep replaying
                if not line:
                    continue
                try:
                    events.append(json.loads(line))
                except json.JSONDecodeError:
                    continue  # a truncated tail line is not worth dying over
        return events

    def messages(self):
        return messages_from_events(self.events())


def messages_from_events(events):
    """Rebuild the model's message list from the log.

    A compact event records which live indexes were folded and what replaced
    them, so replaying the log in order reproduces the list the process held.
    Replay also repairs tool-call pairing (issue #39): the assistant message
    is logged before its tools run, so a crash in between leaves calls with
    no result event. A call still awaiting a result when the next message
    arrives -- or the log ends -- gets one synthesized error result, in call
    order; a result for a call that already has one (or none) is dropped.
    """
    messages = []
    pending = []  # tool_call ids awaiting a result event, in call order
    def call_ids(message):
        calls = message.get("tool_calls") or []
        if not isinstance(calls, list):
            calls = [calls]
        return [c.get("id") if isinstance(c, dict) and isinstance(c.get("id"), str) else ""
                for c in calls]
    def flush_pending():
        messages.extend({"role": "tool", "tool_call_id": c,
                         "content": "error: tool call interrupted before "
                                    "a result was recorded (session replay)"}
                        for c in pending)
        pending.clear()
    for event in events:
        if not isinstance(event, dict):
            continue  # a corrupt log line must not stop the replay
        kind = event.get("t")
        if kind in ("system", "user"):
            flush_pending()
            messages.append({"role": kind, "content": event.get("text", "")})
        elif kind == "assistant":
            message = event.get("message")
            if not isinstance(message, dict):
                continue
            flush_pending()
            messages.append(message)
            pending.extend(call_ids(message))
        elif kind == "tool":
            call_id = event.get("tool_call_id", "")
            if call_id not in pending:
                continue  # orphan or duplicate result: drop it, do not crash
            pending.remove(call_id)
            messages.append({"role": "tool", "tool_call_id": call_id,
                             "content": event.get("content", "")})
        elif kind == "compact":
            folded_value = event.get("folded")
            if (not isinstance(folded_value, list) or not all(
                    isinstance(i, int) and not isinstance(i, bool) for i in folded_value)):
                continue
            folded = set(folded_value)
            if not folded:
                continue
            messages = [m for i, m in enumerate(messages) if i not in folded]
            messages.insert(min(min(folded), len(messages)),
                            {"role": "system", "content": event.get("summary", "")})
            # Folded indexes refer to the un-repaired list: apply the fold
            # before any repair flush; folded-away calls leave pending.
            surviving = {i for m in messages if isinstance(m, dict) for i in call_ids(m)}
            pending[:] = [c for c in pending if c in surviving]
    flush_pending()
    return messages
