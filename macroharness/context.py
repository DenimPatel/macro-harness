"""Token accounting and context compaction.

micro-harness resends the full message list every step and says so. Once you
resend everything you need two numbers (what did that cost, how close is the
context) and one operation (fold the old part away). Both live here.

Compaction's one real invariant: never split a tool_call from its results. A
naive summarizer breaks the pairing and the next request is rejected, so the
fold boundary is widened until it is safe, and compaction is skipped if no safe
boundary exists.
"""

import json

from .model import ModelError, sanitize_usage

CHARS_PER_TOKEN = 4
CONTEXT_LIMIT = 64_000
COMPACT_AT = int(CONTEXT_LIMIT * 0.75)
KEEP_RECENT = 6
SUMMARY_MAX_CHARS_PER_MESSAGE = 1500

PRICES = {"deepseek-chat": (0.27, 1.10)}  # USD per million tokens: input, output

SUMMARY_PROMPT = (
    "You are compacting an agent transcript. Write a short handover note that "
    "keeps every decision made, every file created or changed, every command "
    "whose result still matters, every error still unresolved, and the user's "
    "current request. Drop pleasantries and repeated tool output. Write notes, "
    "not prose."
)


def _content_text(content):
    """Best-effort text for a message ``content``; never raises.

    Providers may send a string, a list of parts (plain strings or
    ``{"type": "text", "text": ...}`` dicts), None, or (malformed) a
    scalar such as an int. Counting/rendering must survive all of these:
    list parts contribute their text, anything else its ``str()``.
    This is deliberately lenient, unlike ``model._delta_text`` which
    rejects malformed payloads with ``ModelError``.
    """
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, (list, tuple)):
        parts = []
        for item in content:
            if item is None:
                continue
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                text = item.get("text")
                if isinstance(text, str):
                    parts.append(text)
                elif text is not None:
                    parts.append(str(text))
                # A part without text (e.g. an image) contributes no text.
            else:
                parts.append(str(item))
        return "".join(parts)
    return str(content)


# Issue #58: estimate_tokens runs on every step and used to json.dumps every
# tool call (re-escaping an 8k-char argument each time). The length of a
# call's JSON only changes when the call dict or one of its strings changes,
# so cache it per call object. Only the plain shape is cached (exactly the
# keys id, type, function; function exactly name, arguments; all four
# strings), because then the JSON length depends on nothing else. The cache
# holds strong references to the call and its strings (so no id can be reused
# while cached) and compares the strings by identity: a replaced string is a
# miss and is recomputed, never a stale hit. A miss recomputes with the same
# json.dumps call as before, so the number is identical.
_JSON_LEN_CACHE = {}
_JSON_LEN_CACHE_MAX = 4096


def _call_strings(call):
    """(id, type, name, arguments) for a plain call, else None."""
    if type(call) is not dict or len(call) != 3:
        return None
    if "id" not in call or "type" not in call or "function" not in call:
        return None
    fn = call["function"]
    if type(fn) is not dict or len(fn) != 2:
        return None
    if "name" not in fn or "arguments" not in fn:
        return None
    parts = (call["id"], call["type"], fn["name"], fn["arguments"])
    if not all(type(part) is str for part in parts):
        return None
    return parts


def _call_json_len(call):
    parts = _call_strings(call)
    if parts is None:
        return len(json.dumps(call, default=str))
    key = id(call)
    hit = _JSON_LEN_CACHE.get(key)
    if hit is not None and hit[0] is call and hit[2] == tuple(
            map(id, parts)):
        return hit[3]
    length = len(json.dumps(call, default=str))
    if len(_JSON_LEN_CACHE) >= _JSON_LEN_CACHE_MAX:
        _JSON_LEN_CACHE.clear()
    # hit[1] keeps the strings alive, so their ids cannot be reused while
    # this entry is cached.
    _JSON_LEN_CACHE[key] = (call, parts, tuple(map(id, parts)), length)
    return length


def estimate_tokens(messages):
    """A character-count estimate, used when the provider sends no usage."""
    characters = 0
    for message in messages or []:
        if not isinstance(message, dict):
            characters += len(str(message))
            continue
        characters += len(_content_text(message.get("content")))
        calls = message.get("tool_calls")
        if calls:
            if isinstance(calls, (list, tuple)):
                for call in calls:
                    characters += _call_json_len(call)
            else:
                characters += _call_json_len(calls)
    return (characters + CHARS_PER_TOKEN - 1) // CHARS_PER_TOKEN


class Accounting:
    """Running totals for one session. Subagents share the parent's object."""

    def __init__(self, model_name=None):
        self.model_name = model_name
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.last_prompt = 0
        self.calls = 0

    @property
    def total(self):
        return self.prompt_tokens + self.completion_tokens

    def add(self, usage, request_messages, reply=None):
        self.calls += 1
        # Issue #27: validate provider usage before trusting it.
        # Non-dict, non-int, bool or negative counts are treated as
        # missing usage, so the estimate below is used and nothing
        # invalid is added. Valid provider usage still wins.
        usage = sanitize_usage(usage)
        if usage:
            self.prompt_tokens += usage["prompt_tokens"]
            self.completion_tokens += usage.get("completion_tokens") or 0
            self.last_prompt = usage["prompt_tokens"]
            return
        self.last_prompt = estimate_tokens(request_messages)
        self.prompt_tokens += self.last_prompt
        if reply is not None:
            self.completion_tokens += estimate_tokens([reply])

    def cost(self):
        price = PRICES.get(self.model_name)
        if price is None:
            return None
        return (self.prompt_tokens * price[0] + self.completion_tokens * price[1]) / 1_000_000

    def report(self):
        cost = self.cost()
        lines = [
            "calls: %d" % self.calls,
            "prompt tokens: %d (last request: %d)" % (self.prompt_tokens, self.last_prompt),
            "completion tokens: %d" % self.completion_tokens,
            "total: %d" % self.total,
        ]
        if cost is not None:
            lines.append("estimated cost: $%.4f" % cost)
        return "\n".join(lines)


def fold_boundary(messages, keep_recent=KEEP_RECENT):
    """Index to fold below: messages[1:boundary] go, messages[0] and the rest stay.

    Returns None when nothing can be folded safely — which is the correct
    failure mode, not a reason to fold a tool_call away from its results.
    """
    boundary = len(messages) - keep_recent
    if boundary <= 1:
        return None
    while boundary < len(messages) and messages[boundary].get("role") == "tool":
        boundary += 1
    if boundary >= len(messages):
        # The keep-recent window lands in a trailing tool-result run, so
        # walking forward runs off the end. Walk back to the nearest
        # earlier safe boundary instead: the assistant message issuing
        # those calls, kept whole with its results. A boundary is safe
        # when it is > 1 (something is actually folded) and the message
        # at it is not a tool result (no pair is split).
        boundary -= 1
        while boundary > 1 and messages[boundary].get("role") == "tool":
            boundary -= 1
        if boundary <= 1 or messages[boundary].get("role") == "tool":
            return None
    return boundary


def render(messages, per_message=SUMMARY_MAX_CHARS_PER_MESSAGE):
    lines = []
    for message in messages or []:
        if not isinstance(message, dict):
            text = _content_text(message)
            if len(text) > per_message:
                text = text[:per_message] + "... [truncated]"
            lines.append("?: %s" % text)
            continue
        role = message.get("role", "?")
        body = _content_text(message.get("content"))
        calls = message.get("tool_calls")
        if calls:
            if not isinstance(calls, (list, tuple)):
                calls = [calls]
            rendered = []
            for call in calls:
                if isinstance(call, dict):
                    function = call.get("function")
                    if isinstance(function, dict):
                        name = function.get("name")
                        arguments = function.get("arguments")
                    else:
                        name = None
                        arguments = function
                    rendered.append("tool_call %s(%s)" % (name, arguments))
                else:
                    rendered.append("tool_call %s(%s)" % (None, call))
            body += "\n" + "\n".join(rendered)
        # Issue #51: cap the combined body (content plus rendered tool
        # calls), not just the content. Previously a huge argument (or
        # many calls) was appended uncapped after the truncated content,
        # defeating SUMMARY_MAX_CHARS_PER_MESSAGE and letting the
        # summarizer request exceed the context limit itself.
        if len(body) > per_message:
            body = body[:per_message] + "... [truncated]"
        lines.append("%s: %s" % (role, body))
    return "\n\n".join(lines)


def compact(messages, model, accounting, budget=None):
    """Fold the old half of the context into one summary message.

    Returns (messages, event). event is None when nothing safe could be folded,
    when the summarizer fails, or when the summary is not shorter than the
    folded text; the caller should say so rather than pretending it compacted.
    """
    boundary = fold_boundary(messages)
    if boundary is None:
        return messages, None
    folded = messages[1:boundary]
    before = estimate_tokens(messages)
    request = [
        {"role": "system", "content": SUMMARY_PROMPT},
        {"role": "user", "content": render(folded)},
    ]
    # Issue #48: checking only `total >= budget` lets a call started just
    # under budget spend arbitrarily far past it -- the summarizer request
    # is the whole folded transcript. Estimate the request first and skip
    # when it would not fit; this also covers total >= budget, since the
    # estimate is positive.
    if budget is not None and accounting.total + estimate_tokens(request) > budget:
        return messages, None
    try:
        completion = model.complete(request, [])
    except ModelError:
        # Compaction is best-effort: a failed summarizer must not crash the
        # turn (auto-compact) or the REPL (/compact). Leave messages intact.
        return messages, None
    accounting.add(completion.usage, request, completion.message)
    summary = _content_text(completion.message.get("content")).strip()
    if not summary:
        return messages, None
    summary_message = {"role": "system",
                       "content": "[summary of %d earlier messages] %s"
                                  % (len(folded), summary)}
    if estimate_tokens([summary_message]) >= estimate_tokens(folded):
        # A summary no shorter than what it replaces only grows the context.
        return messages, None
    folded_indexes = list(range(1, boundary))
    new_messages = [messages[0], summary_message] + messages[boundary:]
    event = {
        "t": "compact",
        "folded": folded_indexes,
        "summary": new_messages[1]["content"],
        "tokens_before": before,
        "tokens_after": estimate_tokens(new_messages),
    }
    return new_messages, event
