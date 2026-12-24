"""The model client: one HTTP POST, or one SSE stream, plus retries.

micro-harness posts once and raises on any error. That is the first thing a real
harness has to fix, because a single 429 should not end a session. Everything
here is still plain `urllib`, so the retry policy stays visible.
"""

import json
import math
import random
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime


class ModelError(Exception):
    """A failed model call. `retryable` decides whether the loop tries again."""

    def __init__(self, message, retryable=False, retry_after=None):
        super().__init__(message)
        self.retryable = retryable
        self.retry_after = retry_after


def sanitize_usage(usage):
    """Return ``usage`` if it is usable provider usage, else ``{}``.

    Issue #27: provider usage arrives unvalidated and used to crash or
    corrupt ``Accounting.add`` (``["x"]`` -> AttributeError, ``"5"`` ->
    TypeError, ``-100`` -> negative totals, ``True`` counted as 1).
    Invalid usage is treated as missing, so callers fall back to the
    token estimate and nothing invalid is ever added. A payload is
    usable only when it is a dict whose ``prompt_tokens`` is a
    non-negative ``int`` (bools excluded) and whose
    ``completion_tokens``, when present and not ``None``, is likewise
    a non-negative ``int``; a missing/``None`` completion count is 0,
    as ``Accounting`` has always treated it.
    """
    if not isinstance(usage, dict):
        return {}
    prompt = usage.get("prompt_tokens")
    if prompt is None or type(prompt) is not int or prompt < 0:
        return {}
    completion = usage.get("completion_tokens")
    if completion is not None and (type(completion) is not int or completion < 0):
        return {}
    return usage


OUTPUT_ONLY_FIELDS = ("refusal", "reasoning_content")  # issue #53: never resent

def clean_assistant_message(message, finish_reason=None):
    """Strip refusal/reasoning_content; refusal with no content becomes content (#53)."""
    if not isinstance(message, dict):
        return message
    cleaned = dict(message)
    refusal = cleaned.pop("refusal", None)
    cleaned.pop("reasoning_content", None)
    if isinstance(refusal, str) and refusal and not cleaned.get("content"):
        cleaned["content"] = refusal
    return cleaned


def _raise_if_truncated_tool_calls(finish_reason, has_tool_calls):
    """#53: length+tool_calls may be partial args; refuse, non-retryable."""
    if finish_reason == "length" and has_tool_calls:
        raise ModelError("model response truncated (finish_reason='length') with tool calls: refusing to execute possibly partial tool-call arguments (truncation)", retryable=False)


class Completion:
    """Assistant message (cleaned of output-only fields, #53) plus usage."""

    def __init__(self, message, usage=None, finish_reason=None):
        self.finish_reason = finish_reason
        self.message = clean_assistant_message(message, finish_reason)
        self.usage = sanitize_usage(usage)


MAX_RETRY_AFTER = 60.0


def _parse_retry_after(value):
    """Parse a Retry-After header (delay-seconds or HTTP-date) to seconds.

    Returns None when the value is absent or unparseable, otherwise a
    delay clamped to [0, MAX_RETRY_AFTER] so a negative or absurd header
    can never reach time.sleep.
    """
    if value is None:
        return None
    value = str(value).strip()
    if not value:
        return None
    try:
        seconds = float(value)
    except ValueError:
        try:
            when = parsedate_to_datetime(value)
        except (TypeError, ValueError):
            return None
        if when is None:
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        seconds = (when - datetime.now(timezone.utc)).total_seconds()
    if math.isnan(seconds):
        return None
    return max(0.0, min(MAX_RETRY_AFTER, seconds))


def with_retries(operation, max_retries=3, sleep=time.sleep, jitter=random.random, out=None):
    """Run `operation`, retrying only errors that mark themselves retryable."""
    for attempt in range(max_retries + 1):
        try:
            return operation()
        except ModelError as error:
            if not error.retryable or attempt == max_retries:
                raise
            delay = error.retry_after
            if delay is None:
                delay = min(2 ** attempt, 8) + jitter()
            else:
                delay = max(0.0, min(MAX_RETRY_AFTER, float(delay)))
            if out is not None:
                out("model: %s; retrying in %.1fs" % (error, delay))
            sleep(delay)
    raise AssertionError("unreachable")


def _delta_text(content):
    """Normalise a delta's ``content`` to text.

    Providers send either a string or, for structured content, a list of
    parts (``{"type": "text", "text": ...}`` dicts or plain strings). Join
    the text out of a list; anything else is a malformed payload.
    """
    if content is None or isinstance(content, str):
        return content or ""
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                text = item.get("text")
                if isinstance(text, str):
                    parts.append(text)
                elif text is not None:
                    raise ModelError(
                        "model returned non-text content part: %r" % (item,))
                # A part without text (e.g. an image) contributes no text.
            elif item is not None:
                raise ModelError(
                    "model returned non-text content part: %r" % (item,))
        return "".join(parts)
    raise ModelError("model returned non-text delta content: %r" % (content,))


def _delta_tool_calls(delta):
    """Return a delta's tool_calls, rejecting a non-list payload."""
    tool_calls = delta.get("tool_calls")
    if tool_calls is None:
        return []
    if not isinstance(tool_calls, list):
        raise ModelError(
            "model returned non-list tool_calls: %r" % (tool_calls,))
    return tool_calls


def merge_tool_call(calls, part):
    """Fold a streamed tool_call delta into the call at its index."""
    if not isinstance(part, dict):
        raise ModelError("model returned non-object tool_call: %r" % (part,))
    index = part.get("index", len(calls))
    if not isinstance(index, int) or isinstance(index, bool) or index < 0:
        raise ModelError("model returned bad tool_call index: %r" % (index,))
    while len(calls) <= index:
        calls.append({"id": "", "type": "function",
                      "function": {"name": "", "arguments": ""}})
    target = calls[index]
    if part.get("id"):
        if not isinstance(part["id"], str):
            raise ModelError("model returned non-text tool_call id: %r" % (part["id"],))
        target["id"] = part["id"]
    if part.get("type"):
        if not isinstance(part["type"], str):
            raise ModelError("model returned non-text tool_call type: %r" % (part["type"],))
        target["type"] = part["type"]
    function = part.get("function") or {}
    if not isinstance(function, dict):
        raise ModelError("model returned non-object tool_call function: %r" % (function,))
    if function.get("name"):
        if not isinstance(function["name"], str):
            raise ModelError("model returned non-text tool_call name: %r" % (function["name"],))
        # Issue #56: accumulate in a local instead of
        # ``target["function"]["name"] += ...``. The dict form copies
        # the whole accumulated string on every chunk (O(n^2) overall);
        # popping first leaves the local holding the only reference,
        # so ``+=`` can append in place (amortised linear). The stored
        # value is still a plain string, as callers expect.
        name = target["function"].pop("name")
        name += function["name"]
        target["function"]["name"] = name
    if function.get("arguments"):
        if not isinstance(function["arguments"], str):
            raise ModelError(
                "model returned non-text tool_call arguments: %r" % (function["arguments"],))
        # Issue #56: same local accumulation as for ``name`` above.
        arguments = target["function"].pop("arguments")
        arguments += function["arguments"]
        target["function"]["arguments"] = arguments


def _chunk_error_message(error):
    """Human-readable text for a chunk's top-level ``error`` value."""
    if isinstance(error, dict):
        message = error.get("message")
        if isinstance(message, str) and message:
            return message
        return json.dumps(error)[:400]
    if isinstance(error, str):
        return error
    return json.dumps(error)[:400]


def assemble_message(chunks, on_text=None):
    """Fold SSE chunks into one assistant message.

    Streaming must not change what the loop appends: the result of this function
    has to be identical to what the blocking endpoint would have returned.
    """
    message = {"role": "assistant", "content": ""}
    # Issue #56: collect content parts and join once at the end;
    # ``message["content"] += text`` per chunk is O(n^2).
    content_parts = []
    calls = []
    usage = {}
    saw_valid = False
    emitted = False
    finish_reason = None
    refusal_parts = []
    for chunk in chunks:
        if not isinstance(chunk, dict):
            continue
        if chunk.get("error"):
            raise ModelError(
                "model stream error: %s" % _chunk_error_message(chunk["error"]),
                retryable=not emitted)
        saw_valid = True
        if chunk.get("usage"):
            # Issue #27: keep the last *valid* usage; an invalid chunk
            # payload is treated as missing rather than clobbering a
            # good one or reaching Accounting.
            sanitized = sanitize_usage(chunk["usage"])
            if sanitized:
                usage = sanitized
        choices = chunk.get("choices") or []
        if not isinstance(choices, list):
            raise ModelError("model returned non-list choices: %r" % (choices,))
        # Only the first choice is the completion; later choices (when a
        # provider sends n > 1) must not corrupt its text or tool calls.
        for choice in choices[:1]:
            if not isinstance(choice, dict):
                continue
            delta = choice.get("delta") or {}
            if not isinstance(delta, dict):
                raise ModelError("model returned non-object delta: %r" % (delta,))
            finish_reason = choice.get("finish_reason") or finish_reason
            if isinstance(delta.get("refusal"), str) and delta["refusal"]:
                refusal_parts.append(delta["refusal"])
            text = _delta_text(delta.get("content"))
            if text:
                content_parts.append(text)
                emitted = True
                if on_text is not None:
                    on_text(text)
            for part in _delta_tool_calls(delta):
                merge_tool_call(calls, part)
    if not saw_valid:
        raise ModelError("model returned no valid stream chunks", retryable=True)
    message["content"] = "".join(content_parts)
    if calls:
        message["tool_calls"] = calls
    _raise_if_truncated_tool_calls(finish_reason, bool(calls))
    refusal_text = "".join(refusal_parts)
    if refusal_text and not message["content"]:
        message["content"] = refusal_text
        if on_text is not None:
            on_text(refusal_text)
    return message, usage


# Captured so _open can honour a replaced urllib.request.urlopen
# (the seam existing callers/tests patch) -- see _open.
_DEFAULT_URL_OPEN = urllib.request.urlopen


class _RedirectHandler(urllib.request.HTTPRedirectHandler):
    """Redirect policy for model POSTs (issue #55).

    The default handler turns a 301/302/303 POST into a bodyless GET
    (silently dropping the request body) and copies every header --
    including ``Authorization`` -- to the redirect target, whatever
    host that is.  It also refuses 307/308 POSTs outright, which
    ``_open`` used to surface as a non-retryable ``ModelError``.

    Here: 307/308 replay the method, body and headers; 301/302/303
    on POST are refused with ``ModelError`` rather than silently
    downgraded to a GET; ``Authorization`` is stripped when the
    host changes; and an https -> http downgrade is refused.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        old = urllib.parse.urlparse(req.full_url)
        new = urllib.parse.urlparse(newurl)
        if old.scheme == "https" and new.scheme == "http":
            raise ModelError(
                "refusing https->http redirect to %r" % (newurl,))
        if new.scheme not in ("http", "https"):
            raise ModelError(
                "refusing redirect to non-http(s) url %r" % (newurl,))
        method = req.get_method()
        if code in (301, 302, 303) and method == "POST":
            raise ModelError(
                "refusing %s redirect of POST to %r" % (code, newurl))
        if code in (307, 308):
            data = req.data
        elif code in (301, 302, 303) and method in ("GET", "HEAD"):
            data = None
        else:
            raise urllib.error.HTTPError(
                req.full_url, code, msg, headers, fp)
        cross_host = old.netloc.lower() != new.netloc.lower()
        newheaders = {
            k: v for k, v in req.headers.items()
            if not (cross_host and k.lower() == "authorization")
            and not (data is None and k.lower() in ("content-length", "content-type"))
        }
        new_req = urllib.request.Request(
            newurl, data=data, headers=newheaders,
            origin_req_host=req.origin_req_host, unverifiable=True)
        new_req.method = method if data is not None or code in (307, 308) else "GET"
        return new_req

    # Python 3.8-3.10 have no http_error_308 on HTTPRedirectHandler (added in
    # 3.11), so a 308 fell through to http_error_default and became an
    # HTTPError. Route it through the same handler as the other redirects.
    http_error_308 = urllib.request.HTTPRedirectHandler.http_error_302


class Model:
    """An OpenAI-shaped chat-completions client."""

    def __init__(self, base_url, model, api_key, timeout=120, max_retries=3,
                 stream=True, out=None):
        # Issue #50: fail fast on an empty/query base URL (a bare
        # ValueError from urllib used to escape with_retries), and strip
        # a pasted trailing /chat/completions so _request adds exactly one.
        if not isinstance(base_url, str) or not base_url.strip():
            raise ModelError("base_url must not be empty")
        cleaned = base_url.strip()
        if "?" in cleaned or "#" in cleaned:
            raise ModelError(
                "base_url must not contain a query string or fragment: %r"
                % (base_url,))
        cleaned = cleaned.rstrip("/")
        while urllib.parse.urlparse(cleaned).path.rstrip("/").endswith(
                "/chat/completions"):
            cleaned = cleaned[: -len("/chat/completions")].rstrip("/")
        if not cleaned:
            raise ModelError("base_url must not be empty")
        self.base_url = cleaned
        self.model = model
        self.api_key = api_key
        self.timeout = timeout
        self.max_retries = max_retries
        self.stream = stream
        self.out = out

    def complete(self, messages, tools, on_text=None):
        return with_retries(
            lambda: self._attempt(messages, tools, on_text),
            max_retries=self.max_retries,
            out=self.out,
        )

    def _attempt(self, messages, tools, on_text):
        if self.stream:
            return self._stream(messages, tools, on_text)
        return self._blocking(messages, tools)

    def _body(self, messages, tools, stream):
        body = {"model": self.model, "messages": messages, "stream": stream}
        if tools:
            body["tools"] = tools
        if stream:
            body["stream_options"] = {"include_usage": True}
        return json.dumps(body).encode()

    def _request(self, messages, tools, stream):
        return urllib.request.Request(
            self.base_url + "/chat/completions",
            data=self._body(messages, tools, stream),
            headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer " + self.api_key,
            },
        )

    def _open(self, messages, tools, stream):
        try:
            request = self._request(messages, tools, stream)
            # Issue #55: a per-call opener carrying _RedirectHandler
            # (307/308 replay, no credential leak, no silent GET).
            # build_opener suppresses its default redirect handler
            # when given a subclass instance.  If urlopen itself has
            # been replaced (the seam callers/tests patch), honour
            # that replacement exactly as the old code did.
            if urllib.request.urlopen is not _DEFAULT_URL_OPEN:
                return urllib.request.urlopen(request, timeout=self.timeout)
            opener = urllib.request.build_opener(_RedirectHandler())
            return opener.open(request, timeout=self.timeout)
        except urllib.error.HTTPError as error:
            body = error.read().decode("utf-8", "replace")
            retry_after = error.headers.get("Retry-After") if error.headers else None
            retry_after = _parse_retry_after(retry_after)
            retryable = error.code == 429 or error.code >= 500
            raise ModelError("HTTP %s: %s" % (error.code, body.strip()),
                             retryable=retryable, retry_after=retry_after)
        except urllib.error.URLError as error:
            raise ModelError("connection failed: %s" % error.reason, retryable=True)
        except (TimeoutError, socket.timeout):
            raise ModelError("request timed out after %ss" % self.timeout, retryable=True)

    def _blocking(self, messages, tools):
        with self._open(messages, tools, False) as response:
            try:
                payload = json.loads(response.read())
            except json.JSONDecodeError as error:
                raise ModelError("model returned invalid JSON: %s" % error)
            except (TimeoutError, OSError) as error:
                raise ModelError("failed to read model response: %s" % error,
                                 retryable=True)
        if not isinstance(payload, dict):
            raise ModelError(
                "model returned a non-object payload: %s" % json.dumps(payload)[:400])
        choices = payload.get("choices") or []
        if not isinstance(choices, list) or not choices:
            raise ModelError("model returned no choices: %s" % json.dumps(payload)[:400])
        first = choices[0]
        if not isinstance(first, dict) or not isinstance(first.get("message"), dict):
            raise ModelError(
                "model returned no message: %s" % json.dumps(payload)[:400])
        # Normalise content exactly like the streaming path does, so a
        # list of parts becomes text and a malformed scalar (e.g. int)
        # raises ModelError here instead of a TypeError in the loop.
        message = dict(first["message"])
        message["content"] = _delta_text(message.get("content"))
        finish_reason = first.get("finish_reason")
        _raise_if_truncated_tool_calls(finish_reason, bool(message.get("tool_calls")))
        return Completion(message, payload.get("usage"), finish_reason=finish_reason)

    def _stream(self, messages, tools, on_text):
        message = {"role": "assistant", "content": ""}
        # Issue #56: collect content parts and join once at the end;
        # ``message["content"] += text`` per chunk is O(n^2).
        content_parts = []
        calls = []
        usage = {}
        emitted = False
        saw_valid = False
        saw_done = False
        finish_reason = None
        refusal_parts = []
        try:
            with self._open(messages, tools, True) as response:
                for raw in response:
                    line = raw.decode("utf-8", "replace").strip()
                    if not line or not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        saw_done = True
                        break
                    try:
                        chunk = json.loads(data)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(chunk, dict):
                        continue
                    if chunk.get("error"):
                        raise ModelError(
                            "model stream error: %s"
                            % _chunk_error_message(chunk["error"]),
                            retryable=not emitted)
                    saw_valid = True
                    if chunk.get("usage"):
                        sanitized = sanitize_usage(chunk["usage"])
                        if sanitized:
                            usage = sanitized
                    choices = chunk.get("choices") or []
                    if not isinstance(choices, list):
                        raise ModelError(
                            "model returned non-list choices: %r" % (choices,))
                    # Only the first choice is the completion; later
                    # choices must not corrupt its text or tool calls.
                    for choice in choices[:1]:
                        if not isinstance(choice, dict):
                            continue
                        delta = choice.get("delta") or {}
                        if not isinstance(delta, dict):
                            raise ModelError(
                                "model returned non-object delta: %r" % (delta,))
                        finish_reason = choice.get("finish_reason") or finish_reason
                        if isinstance(delta.get("refusal"), str) and delta["refusal"]:
                            refusal_parts.append(delta["refusal"])
                        text = _delta_text(delta.get("content"))
                        if text:
                            content_parts.append(text)
                            emitted = True
                            if on_text is not None:
                                on_text(text)
                        for part in _delta_tool_calls(delta):
                            merge_tool_call(calls, part)
        except ModelError:
            raise
        except (urllib.error.URLError, TimeoutError, socket.timeout, OSError) as error:
            reason = getattr(error, "reason", error)
            # Retrying after the user has seen half an answer would duplicate it.
            raise ModelError("stream failed: %s" % reason, retryable=not emitted)
        if not saw_valid:
            # Nothing usable arrived (empty stream, or only garbage lines):
            # nothing was shown to the user, so a retry cannot duplicate it.
            raise ModelError("model returned an empty stream", retryable=True)
        if not saw_done:
            # The connection ended mid-answer; retrying after text was
            # already emitted would duplicate it.
            raise ModelError("model stream ended before [DONE]",
                             retryable=not emitted)
        message["content"] = "".join(content_parts)
        if calls:
            message["tool_calls"] = calls
        _raise_if_truncated_tool_calls(finish_reason, bool(calls))
        refusal_text = "".join(refusal_parts)
        if refusal_text and not message["content"]:
            message["content"] = refusal_text
            if on_text is not None:
                on_text(refusal_text)
        return Completion(message, usage, finish_reason=finish_reason)
