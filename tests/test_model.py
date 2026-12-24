"""Retries and streaming: the two layers that sit inside the model client."""

import io
import json
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from unittest import mock
import urllib.request

from macroharness import model as model_mod
from macroharness.model import Model, ModelError, with_retries


class FakeResponse:
    """Enough of an HTTP response for the streaming path."""

    def __init__(self, lines):
        self._lines = lines

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def __iter__(self):
        return iter([(line + "\n").encode() for line in self._lines])


class FakeBlockingResponse:
    """Enough of an HTTP response for the blocking path."""

    def __init__(self, payload):
        self._payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self):
        return self._payload


class RetryTests(unittest.TestCase):
    def test_retryable_errors_are_retried(self):
        attempts = []

        def operation():
            attempts.append(1)
            if len(attempts) < 3:
                raise ModelError("boom", retryable=True)
            return "ok"

        result = with_retries(operation, max_retries=3,
                              sleep=lambda _delay: None, jitter=lambda: 0)
        self.assertEqual(result, "ok")
        self.assertEqual(len(attempts), 3)

    def test_non_retryable_errors_raise_immediately(self):
        attempts = []

        def operation():
            attempts.append(1)
            raise ModelError("bad request", retryable=False)

        with self.assertRaises(ModelError):
            with_retries(operation, sleep=lambda _delay: None)
        self.assertEqual(len(attempts), 1)

    def test_retries_stop_at_the_limit(self):
        attempts = []

        def operation():
            attempts.append(1)
            raise ModelError("boom", retryable=True)

        with self.assertRaises(ModelError):
            with_retries(operation, max_retries=2,
                         sleep=lambda _delay: None, jitter=lambda: 0)
        self.assertEqual(len(attempts), 3)

    def test_retry_after_is_honoured_over_the_backoff(self):
        slept = []
        calls = []

        def operation():
            calls.append(1)
            if len(calls) == 1:
                raise ModelError("slow down", retryable=True, retry_after=7)
            return "ok"

        with_retries(operation, sleep=slept.append, jitter=lambda: 0)
        self.assertEqual(slept, [7])

    def _retry_after_from_header(self, value):
        """Drive Model._open with a 429 carrying the given Retry-After."""
        import urllib.error
        from email.message import Message
        headers = Message()
        headers["Retry-After"] = value
        error = urllib.error.HTTPError(
            "http://example.invalid/chat/completions", 429, "slow down",
            headers, io.BytesIO(b"slow down"))
        client = Model("http://example.invalid", "m", "k", stream=False)
        with mock.patch.object(model_mod.urllib.request, "urlopen", side_effect=error):
            with self.assertRaises(ModelError) as caught:
                client._open([], [], False)
        return caught.exception.retry_after

    def test_retry_after_http_date_is_parsed(self):
        when = datetime.now(timezone.utc) + timedelta(seconds=30)
        retry_after = self._retry_after_from_header(format_datetime(when))
        self.assertIsNotNone(retry_after)
        self.assertGreaterEqual(retry_after, 0)
        self.assertLessEqual(retry_after, 60)
        self.assertAlmostEqual(retry_after, 30, delta=5)

    def test_retry_after_negative_clamps_to_zero(self):
        self.assertEqual(self._retry_after_from_header("-5"), 0.0)

    def test_retry_after_above_sixty_clamps_to_sixty(self):
        self.assertEqual(self._retry_after_from_header("999999"), 60.0)

    def test_blocking_read_timeout_becomes_retryable_model_error(self):
        class TimingOutResponse:
            def __enter__(self):
                return self
            def __exit__(self, *_args):
                return False
            def read(self):
                raise TimeoutError("timed out")
        client = Model("http://example.invalid", "m", "k", stream=False, max_retries=0)
        client._open = lambda *_args: TimingOutResponse()
        with self.assertRaises(ModelError) as caught:
            client.complete([{"role": "user", "content": "x"}], [])
        self.assertTrue(caught.exception.retryable)

    def test_blocking_read_oserror_becomes_retryable_model_error(self):
        class BrokenResponse:
            def __enter__(self):
                return self
            def __exit__(self, *_args):
                return False
            def read(self):
                raise OSError("connection reset")
        client = Model("http://example.invalid", "m", "k", stream=False, max_retries=0)
        client._open = lambda *_args: BrokenResponse()
        with self.assertRaises(ModelError) as caught:
            client.complete([{"role": "user", "content": "x"}], [])
        self.assertTrue(caught.exception.retryable)

    def test_backoff_grows(self):
        slept = []

        def operation():
            raise ModelError("boom", retryable=True)

        with self.assertRaises(ModelError):
            with_retries(operation, max_retries=3,
                         sleep=slept.append, jitter=lambda: 0)
        self.assertEqual(slept, [1, 2, 4])


class AssembleTests(unittest.TestCase):
    def test_text_deltas_accumulate(self):
        chunks = [{"choices": [{"delta": {"content": "Hel"}}]},
                  {"choices": [{"delta": {"content": "lo"}}]}]
        message, usage = model_mod.assemble_message(chunks)
        self.assertEqual(message["content"], "Hello")
        self.assertNotIn("tool_calls", message)
        self.assertEqual(usage, {})

    def test_a_tool_call_split_across_chunks_survives(self):
        chunks = [
            {"choices": [{"delta": {"tool_calls": [
                {"index": 0, "id": "c1", "type": "function",
                 "function": {"name": "run_bash", "arguments": ""}}]}}]},
            {"choices": [{"delta": {"tool_calls": [
                {"index": 0, "function": {"arguments": '{"comm'}}]}}]},
            {"choices": [{"delta": {"tool_calls": [
                {"index": 0, "function": {"arguments": 'and": "ls"}'}}]}}]},
        ]
        message, _usage = model_mod.assemble_message(chunks)
        call = message["tool_calls"][0]
        self.assertEqual(call["id"], "c1")
        self.assertEqual(call["type"], "function")
        self.assertEqual(call["function"]["name"], "run_bash")
        self.assertEqual(call["function"]["arguments"], '{"command": "ls"}')

    def test_two_tool_calls_are_kept_apart_by_index(self):
        chunks = [{"choices": [{"delta": {"tool_calls": [
            {"index": 0, "id": "a", "function": {"name": "read_file", "arguments": "{}"}},
            {"index": 1, "id": "b", "function": {"name": "read_file", "arguments": "{}"}},
        ]}}]}]
        message, _usage = model_mod.assemble_message(chunks)
        self.assertEqual([call["id"] for call in message["tool_calls"]], ["a", "b"])

    def test_usage_chunks_are_captured(self):
        _message, usage = model_mod.assemble_message(
            [{"choices": [], "usage": {"prompt_tokens": 5, "completion_tokens": 2}}])
        self.assertEqual(usage["prompt_tokens"], 5)

    def test_invalid_usage_chunks_are_treated_as_missing(self):
        # Issue #27: non-dict / non-int / bool / negative usage in a
        # chunk must not propagate to Accounting; it becomes {}.
        for usage in (["x"], "str", {"prompt_tokens": "5"},
                      {"prompt_tokens": -1}, {"prompt_tokens": True},
                      {"prompt_tokens": 5.5},
                      {"prompt_tokens": 100, "completion_tokens": "20"}):
            with self.subTest(usage=usage):
                _message, captured = model_mod.assemble_message(
                    [{"choices": [], "usage": usage}])
                self.assertEqual(captured, {})

    def test_completion_invalid_usage_becomes_empty(self):
        # Issue #27: Completion is the blocking path's usage carrier,
        # so it must sanitise the same way assemble_message does.
        for usage in (["x"], "str", {"prompt_tokens": "5"},
                      {"prompt_tokens": -1}, {"prompt_tokens": True}):
            with self.subTest(usage=usage):
                completion = model_mod.Completion(
                    {"role": "assistant", "content": ""}, usage)
                self.assertEqual(completion.usage, {})

    def test_non_dict_chunks_are_skipped(self):
        chunks = [["not", "a", "dict"], "nope", 42, None,
                  {"choices": [{"delta": {"content": "ok"}}]}]
        message, _usage = model_mod.assemble_message(chunks)
        self.assertEqual(message["content"], "ok")

    def test_content_list_is_joined_into_text(self):
        chunks = [{"choices": [{"delta": {"content": ["Hel", "lo"]}}]},
                  {"choices": [{"delta": {"content": [
                      {"type": "text", "text": "!"}, {"type": "text", "text": "?"}]}}]}]
        message, _usage = model_mod.assemble_message(chunks)
        self.assertEqual(message["content"], "Hello!?")

    def test_non_list_tool_calls_raises_model_error(self):
        chunks = [{"choices": [{"delta": {"tool_calls": {"index": 0}}}]}]
        with self.assertRaises(ModelError):
            model_mod.assemble_message(chunks)

    def test_no_valid_chunks_raises_model_error(self):
        with self.assertRaises(ModelError):
            model_mod.assemble_message([])
        with self.assertRaises(ModelError):
            model_mod.assemble_message([["garbage"], "garbage"])

    def test_error_chunk_raises_model_error(self):
        # Issue #36: a top-level error chunk must not be swallowed as
        # an empty completion.
        with self.assertRaises(ModelError) as caught:
            model_mod.assemble_message([{"error": {"message": "boom"}}])
        self.assertIn("boom", str(caught.exception))
        # Nothing was emitted yet, so the call may be retried.
        self.assertTrue(caught.exception.retryable)

    def test_error_chunk_after_text_raises_non_retryable_model_error(self):
        chunks = [{"choices": [{"delta": {"content": "hi"}}]},
                  {"error": {"message": "boom"}}]
        with self.assertRaises(ModelError) as caught:
            model_mod.assemble_message(chunks)
        self.assertIn("boom", str(caught.exception))
        # Text was already emitted; retrying would duplicate it.
        self.assertFalse(caught.exception.retryable)

    def test_only_first_choice_is_used(self):
        # Issue #36: a second choice must not corrupt the first one's
        # text or tool call.
        chunks = [{"choices": [
            {"delta": {"content": "A1", "tool_calls": [
                {"index": 0, "id": "a", "type": "function",
                 "function": {"name": "read_file", "arguments": "{}"}}]}},
            {"delta": {"content": "B2", "tool_calls": [
                {"index": 0, "id": "b", "type": "function",
                 "function": {"name": "read_file", "arguments": "{}"}}]}},
        ]}]
        message, _usage = model_mod.assemble_message(chunks)
        self.assertEqual(message["content"], "A1")
        self.assertEqual(len(message["tool_calls"]), 1)
        call = message["tool_calls"][0]
        self.assertEqual(call["id"], "a")
        self.assertEqual(call["function"]["name"], "read_file")
        self.assertEqual(call["function"]["arguments"], "{}")

    def test_on_text_sees_every_delta(self):
        seen = []
        model_mod.assemble_message(
            [{"choices": [{"delta": {"content": "a"}}]},
             {"choices": [{"delta": {"content": "b"}}]}],
            on_text=seen.append)
        self.assertEqual(seen, ["a", "b"])


class StreamTests(unittest.TestCase):
    def test_the_streaming_path_returns_the_blocking_shape(self):
        client = Model("http://example.invalid", "m", "k", stream=True)
        client._open = lambda *_args: FakeResponse([
            'data: {"choices":[{"delta":{"content":"hi"}}]}',
            'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"c1",'
            '"type":"function","function":{"name":"run_bash","arguments":"{}"}}]}}]}',
            'data: {"choices":[],"usage":{"prompt_tokens":9,"completion_tokens":1}}',
            "data: [DONE]",
        ])
        completion = client.complete([{"role": "user", "content": "x"}], [])
        self.assertEqual(completion.message["role"], "assistant")
        self.assertEqual(completion.message["content"], "hi")
        self.assertEqual(completion.message["tool_calls"][0]["id"], "c1")
        self.assertEqual(completion.usage["prompt_tokens"], 9)

    def test_invalid_json_lines_are_skipped(self):
        client = Model("http://example.invalid", "m", "k", stream=True)
        client._open = lambda *_args: FakeResponse([
            "data: not json at all",
            'data: {"choices":[{"delta":{"content":"ok"}}]}',
            "data: [DONE]",
        ])
        completion = client.complete([{"role": "user", "content": "x"}], [])
        self.assertEqual(completion.message["content"], "ok")


    def _stream_client(self, lines):
        client = Model("http://example.invalid", "m", "k", stream=True, max_retries=0)
        client._open = lambda *_args: FakeResponse(lines)
        return client

    def test_non_dict_json_chunk_is_skipped_in_stream(self):
        client = self._stream_client([
            "data: [1, 2, 3]",
            'data: "just a string"',
            'data: {"choices":[{"delta":{"content":"ok"}}]}',
            "data: [DONE]",
        ])
        completion = client.complete([{"role": "user", "content": "x"}], [])
        self.assertEqual(completion.message["content"], "ok")

    def test_stream_invalid_usage_is_treated_as_missing(self):
        # Issue #27: the streaming client must not hand invalid usage
        # (list / string-valued counts) to Accounting.
        for usage_line in ('data: {"choices":[],"usage":["x"]}',
                           'data: {"choices":[],"usage":"str"}',
                           'data: {"choices":[],"usage":{"prompt_tokens":"5"}}',
                           'data: {"choices":[],"usage":{"prompt_tokens":-1}}'):
            with self.subTest(usage_line=usage_line):
                client = self._stream_client([
                    'data: {"choices":[{"delta":{"content":"ok"}}]}',
                    usage_line,
                    "data: [DONE]",
                ])
                completion = client.complete([{"role": "user", "content": "x"}], [])
                self.assertEqual(completion.message["content"], "ok")
                self.assertEqual(completion.usage, {})

    def test_stream_content_list_is_joined_into_text(self):
        client = self._stream_client([
            'data: {"choices":[{"delta":{"content":[{"type":"text","text":"hi"}]}}]}',
            "data: [DONE]",
        ])
        completion = client.complete([{"role": "user", "content": "x"}], [])
        self.assertEqual(completion.message["content"], "hi")

    def test_stream_non_list_tool_calls_raises_model_error(self):
        client = self._stream_client([
            'data: {"choices":[{"delta":{"tool_calls":"nope"}}]}',
            "data: [DONE]",
        ])
        with self.assertRaises(ModelError):
            client.complete([{"role": "user", "content": "x"}], [])

    def test_garbage_only_stream_raises_retryable_model_error(self):
        client = self._stream_client([
            "data: not json at all",
            "this is not even sse",
            "data: [DONE]",
        ])
        with self.assertRaises(ModelError) as caught:
            client.complete([{"role": "user", "content": "x"}], [])
        self.assertTrue(caught.exception.retryable)

    def test_empty_stream_raises_retryable_model_error(self):
        client = self._stream_client([])
        with self.assertRaises(ModelError) as caught:
            client.complete([{"role": "user", "content": "x"}], [])
        self.assertTrue(caught.exception.retryable)

    def test_done_only_stream_raises_retryable_model_error(self):
        client = self._stream_client(["data: [DONE]"])
        with self.assertRaises(ModelError) as caught:
            client.complete([{"role": "user", "content": "x"}], [])
        self.assertTrue(caught.exception.retryable)

    def test_error_chunk_raises_retryable_model_error(self):
        # Issue #36: an SSE error chunk must raise, not return an
        # empty completion. Nothing emitted yet, so it is retryable.
        client = self._stream_client([
            'data: {"error":{"message":"boom"}}',
            "data: [DONE]",
        ])
        with self.assertRaises(ModelError) as caught:
            client.complete([{"role": "user", "content": "x"}], [])
        self.assertIn("boom", str(caught.exception))
        self.assertTrue(caught.exception.retryable)

    def test_error_chunk_after_text_raises_non_retryable_model_error(self):
        client = self._stream_client([
            'data: {"choices":[{"delta":{"content":"hi"}}]}',
            'data: {"error":{"message":"boom"}}',
            "data: [DONE]",
        ])
        with self.assertRaises(ModelError) as caught:
            client.complete([{"role": "user", "content": "x"}], [])
        self.assertIn("boom", str(caught.exception))
        # Text was already emitted, so retrying would duplicate it.
        self.assertFalse(caught.exception.retryable)

    def test_only_first_choice_is_used_in_stream(self):
        # Issue #36: a second choice must not corrupt the first one's
        # text or tool call.
        client = self._stream_client([
            'data: {"choices":['
            '{"delta":{"content":"A1","tool_calls":[{"index":0,"id":"a",'
            '"type":"function","function":{"name":"read_file",'
            '"arguments":"{}"}}]}},'
            '{"delta":{"content":"B2","tool_calls":[{"index":0,"id":"b",'
            '"type":"function","function":{"name":"read_file",'
            '"arguments":"{}"}}]}}]}',
            "data: [DONE]",
        ])
        completion = client.complete([{"role": "user", "content": "x"}], [])
        self.assertEqual(completion.message["content"], "A1")
        self.assertEqual(len(completion.message["tool_calls"]), 1)
        call = completion.message["tool_calls"][0]
        self.assertEqual(call["id"], "a")
        self.assertEqual(call["function"]["name"], "read_file")
        self.assertEqual(call["function"]["arguments"], "{}")

    def test_truncated_stream_without_done_raises_model_error(self):
        client = self._stream_client([
            'data: {"choices":[{"delta":{"content":"partial"}}]}',
        ])
        with self.assertRaises(ModelError) as caught:
            client.complete([{"role": "user", "content": "x"}], [])
        # Text was already emitted, so retrying would duplicate it.
        self.assertFalse(caught.exception.retryable)


class BlockingTests(unittest.TestCase):
    def _blocking_client(self, payload):
        import json as json_module
        client = Model("http://example.invalid", "m", "k", stream=False, max_retries=0)
        client._open = lambda *_args: FakeBlockingResponse(
            json_module.dumps(payload).encode())
        return client

    def test_blocking_without_message_raises_model_error(self):
        client = self._blocking_client({"choices": [{"finish_reason": "stop"}]})
        with self.assertRaises(ModelError):
            client.complete([{"role": "user", "content": "x"}], [])

    def test_blocking_non_dict_payload_raises_model_error(self):
        client = self._blocking_client([1, 2, 3])
        with self.assertRaises(ModelError):
            client.complete([{"role": "user", "content": "x"}], [])

    def test_blocking_non_dict_choice_raises_model_error(self):
        client = self._blocking_client({"choices": ["nope"]})
        with self.assertRaises(ModelError):
            client.complete([{"role": "user", "content": "x"}], [])

    def test_blocking_list_content_is_joined_into_text(self):
        # Issue #23: the blocking path must normalise list content the
        # same way _delta_text does, or the loop crashes concatenating.
        client = self._blocking_client(
            {"choices": [{"message": {"role": "assistant",
                                      "content": ["Hel", "lo"]}}]})
        completion = client.complete([{"role": "user", "content": "x"}], [])
        self.assertEqual(completion.message["content"], "Hello")

    def test_blocking_dict_part_content_is_joined_into_text(self):
        client = self._blocking_client(
            {"choices": [{"message": {"role": "assistant", "content": [
                {"type": "text", "text": "hi"},
                {"type": "text", "text": "!"}]}}]})
        completion = client.complete([{"role": "user", "content": "x"}], [])
        self.assertEqual(completion.message["content"], "hi!")

    def test_blocking_int_content_raises_model_error_not_type_error(self):
        # Issue #23: content=123 must surface as ModelError (which the
        # REPL/one-shot paths already handle), never a bare TypeError.
        client = self._blocking_client(
            {"choices": [{"message": {"role": "assistant", "content": 123}}]})
        with self.assertRaises(ModelError):
            client.complete([{"role": "user", "content": "x"}], [])

    def test_blocking_none_content_becomes_empty_text(self):
        client = self._blocking_client(
            {"choices": [{"message": {"role": "assistant", "content": None}}]})
        completion = client.complete([{"role": "user", "content": "x"}], [])
        self.assertEqual(completion.message["content"], "")

    def test_blocking_invalid_usage_is_treated_as_missing(self):
        # Issue #27: blocking payload usage goes through Completion;
        # invalid shapes become {} instead of reaching Accounting.
        for usage in (["x"], "str", {"prompt_tokens": "5"},
                      {"prompt_tokens": -1}, {"prompt_tokens": True},
                      {"prompt_tokens": 100, "completion_tokens": "20"}):
            with self.subTest(usage=usage):
                client = self._blocking_client(
                    {"choices": [{"message": {"role": "assistant",
                                              "content": "hi"}}],
                     "usage": usage})
                completion = client.complete([{"role": "user", "content": "x"}], [])
                self.assertEqual(completion.usage, {})

    def test_blocking_string_content_is_kept_verbatim(self):
        client = self._blocking_client(
            {"choices": [{"message": {"role": "assistant", "content": "hi",
                                      "tool_calls": [{"id": "c1"}]}}]})
        completion = client.complete([{"role": "user", "content": "x"}], [])
        self.assertEqual(completion.message["content"], "hi")
        self.assertEqual(completion.message["tool_calls"], [{"id": "c1"}])


class FinishReasonTests(unittest.TestCase):
    """Issue #53: finish_reason handling and output-only fields."""

    def _blocking_client(self, payload):
        import json as json_module
        client = Model("http://example.invalid", "m", "k", stream=False, max_retries=0)
        client._open = lambda *_args: FakeBlockingResponse(
            json_module.dumps(payload).encode())
        return client

    def _stream_client(self, lines):
        client = Model("http://example.invalid", "m", "k", stream=True, max_retries=0)
        client._open = lambda *_args: FakeResponse(lines)
        return client

    def test_blocking_length_with_tool_calls_raises_truncation(self):
        client = self._blocking_client({"choices": [{
            "finish_reason": "length",
            "message": {"role": "assistant", "content": "",
                        "tool_calls": [{"id": "c1", "type": "function",
                                        "function": {"name": "run_bash",
                                                     "arguments": "{\"command\": \"ls"}}]}}]})
        with self.assertRaises(ModelError) as caught:
            client.complete([{"role": "user", "content": "x"}], [])
        self.assertIn("truncat", str(caught.exception).lower())
        self.assertFalse(caught.exception.retryable)

    def test_streaming_length_with_tool_calls_raises_truncation(self):
        client = self._stream_client([
            'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"c1",'
            '"type":"function","function":{"name":"run_bash",'
            '"arguments":"{partial"}}]},"finish_reason":null}]}',
            'data: {"choices":[{"delta":{},"finish_reason":"length"}]}',
            "data: [DONE]",
        ])
        with self.assertRaises(ModelError) as caught:
            client.complete([{"role": "user", "content": "x"}], [])
        self.assertIn("truncat", str(caught.exception).lower())
        self.assertFalse(caught.exception.retryable)

    def test_assemble_length_with_tool_calls_raises_truncation(self):
        chunks = [{"choices": [{"delta": {"tool_calls": [
            {"index": 0, "id": "c1", "type": "function",
             "function": {"name": "run_bash", "arguments": "{\"command\": \"ls"}}]},
            "finish_reason": "length"}]}]
        with self.assertRaises(ModelError) as caught:
            model_mod.assemble_message(chunks)
        self.assertIn("truncat", str(caught.exception).lower())
        self.assertFalse(caught.exception.retryable)

    def test_blocking_plain_text_length_returned_as_is(self):
        client = self._blocking_client({"choices": [{
            "finish_reason": "length",
            "message": {"role": "assistant", "content": "partial answer"}}]})
        completion = client.complete([{"role": "user", "content": "x"}], [])
        self.assertEqual(completion.message["content"], "partial answer")
        self.assertNotIn("tool_calls", completion.message)

    def test_streaming_plain_text_length_returned_as_is(self):
        client = self._stream_client([
            'data: {"choices":[{"delta":{"content":"partial"},"finish_reason":null}]}',
            'data: {"choices":[{"delta":{},"finish_reason":"length"}]}',
            "data: [DONE]",
        ])
        completion = client.complete([{"role": "user", "content": "x"}], [])
        self.assertEqual(completion.message["content"], "partial")

    def test_blocking_content_filter_refusal_surfaces_as_reply(self):
        client = self._blocking_client({"choices": [{
            "finish_reason": "content_filter",
            "message": {"role": "assistant", "content": "",
                        "refusal": "blocked by policy"}}]})
        completion = client.complete([{"role": "user", "content": "x"}], [])
        self.assertEqual(completion.message["content"], "blocked by policy")
        self.assertNotIn("refusal", completion.message)

    def test_streaming_content_filter_refusal_surfaces_as_reply(self):
        client = self._stream_client([
            'data: {"choices":[{"delta":{"refusal":"blocked by policy"},'
            '"finish_reason":null}]}',
            'data: {"choices":[{"delta":{},"finish_reason":"content_filter"}]}',
            "data: [DONE]",
        ])
        completion = client.complete([{"role": "user", "content": "x"}], [])
        self.assertEqual(completion.message["content"], "blocked by policy")
        self.assertNotIn("refusal", completion.message)

    def test_blocking_normal_stop_strips_output_only_fields(self):
        client = self._blocking_client({"choices": [{
            "finish_reason": "stop",
            "message": {"role": "assistant", "content": "hi",
                        "refusal": "unused", "reasoning_content": "secret"}}]})
        completion = client.complete([{"role": "user", "content": "x"}], [])
        self.assertEqual(completion.message["content"], "hi")
        self.assertNotIn("refusal", completion.message)
        self.assertNotIn("reasoning_content", completion.message)

    def test_streaming_normal_tool_calls_unchanged_and_stripped(self):
        client = self._stream_client([
            'data: {"choices":[{"delta":{"content":"hi","reasoning_content":"secret",'
            '"tool_calls":[{"index":0,"id":"c1","type":"function",'
            '"function":{"name":"read_file","arguments":"{}"}}]},'
            '"finish_reason":null}]}',
            'data: {"choices":[{"delta":{},"finish_reason":"tool_calls"}]}',
            "data: [DONE]",
        ])
        completion = client.complete([{"role": "user", "content": "x"}], [])
        self.assertEqual(completion.message["content"], "hi")
        self.assertEqual(completion.message["tool_calls"][0]["function"]["name"], "read_file")
        self.assertNotIn("refusal", completion.message)
        self.assertNotIn("reasoning_content", completion.message)

    def test_completion_strips_output_only_and_surfaces_refusal(self):
        completion = model_mod.Completion(
            {"role": "assistant", "content": "", "refusal": "nope",
             "reasoning_content": "secret"}, {})
        self.assertEqual(completion.message["content"], "nope")
        self.assertNotIn("refusal", completion.message)
        self.assertNotIn("reasoning_content", completion.message)



class BodyTests(unittest.TestCase):
    def test_tools_and_stream_options_are_only_sent_when_relevant(self):
        import json as json_module
        client = Model("http://example.invalid", "m", "k", stream=False)
        body = json_module.loads(client._body([{"role": "user", "content": "x"}], [], False))
        self.assertNotIn("tools", body)
        self.assertNotIn("stream_options", body)
        self.assertFalse(body["stream"])

        streaming = json_module.loads(
            client._body([{"role": "user", "content": "x"}], [{"type": "function"}], True))
        self.assertIn("tools", streaming)
        self.assertEqual(streaming["stream_options"], {"include_usage": True})


def _best_time(fn, reps):
    """Minimum wall time over `reps` runs (min is robust to hiccups)."""
    best = None
    for _ in range(reps):
        start = time.perf_counter()
        fn()
        elapsed = time.perf_counter() - start
        if best is None or elapsed < best:
            best = elapsed
    return best


class LinearScalingTests(unittest.TestCase):
    """Issue #56: streaming assembly must be linear, not O(n^2).

    `message["content"] += text` (and the tool-call equivalent) copies
    the accumulated string on every chunk. 8000 chunks must therefore
    take <10x the time of 1000 chunks (it took ~50x before the fix),
    and the assembled result must stay byte-identical.
    """

    def test_assemble_content_scaling_is_linear(self):
        chunk_text = "x" * 100

        def make_chunks(n):
            return [{"choices": [{"delta": {"content": chunk_text}}]}
                    for _ in range(n)]

        small, large = make_chunks(1000), make_chunks(8000)
        # Correctness first: same final message, same on_text order.
        seen = []
        message, _usage = model_mod.assemble_message(large, on_text=seen.append)
        self.assertEqual(message["content"], chunk_text * 8000)
        self.assertEqual(seen, [chunk_text] * 8000)

        model_mod.assemble_message(small)  # warm up
        t_small = _best_time(lambda: model_mod.assemble_message(small), 5)
        t_large = _best_time(lambda: model_mod.assemble_message(large), 3)
        self.assertLess(
            t_large / t_small, 10.0,
            "content assembly is super-linear: 1000 chunks %.4fs, "
            "8000 chunks %.4fs" % (t_small, t_large))

    def test_assemble_tool_arguments_scaling_is_linear(self):
        chunk_text = "y" * 100

        def make_chunks(n):
            chunks = [{"choices": [{"delta": {"tool_calls": [
                {"index": 0, "id": "c1", "type": "function",
                 "function": {"name": "run_bash", "arguments": ""}}]}}]}]
            chunks += [{"choices": [{"delta": {"tool_calls": [
                {"index": 0, "function": {"arguments": chunk_text}}]}}]}
                for _ in range(n)]
            return chunks

        small, large = make_chunks(1000), make_chunks(8000)
        message, _usage = model_mod.assemble_message(large)
        self.assertEqual(message["tool_calls"][0]["function"]["arguments"],
                         chunk_text * 8000)
        self.assertEqual(message["tool_calls"][0]["function"]["name"], "run_bash")

        model_mod.assemble_message(small)  # warm up
        t_small = _best_time(lambda: model_mod.assemble_message(small), 5)
        t_large = _best_time(lambda: model_mod.assemble_message(large), 3)
        self.assertLess(
            t_large / t_small, 10.0,
            "tool-call assembly is super-linear: 1000 chunks %.4fs, "
            "8000 chunks %.4fs" % (t_small, t_large))

    def test_stream_content_scaling_is_linear(self):
        chunk_text = "z" * 100

        def make_lines(n):
            lines = ['data: {"choices":[{"delta":{"content":"%s"}}]}' % chunk_text
                     for _ in range(n)]
            lines.append("data: [DONE]")
            return lines

        def run(lines):
            client = Model("http://example.invalid", "m", "k", stream=True)
            client._open = lambda *_args: FakeResponse(lines)
            return client.complete([], [])

        small, large = make_lines(1000), make_lines(8000)
        completion = run(large)
        self.assertEqual(completion.message["content"], chunk_text * 8000)

        run(small)  # warm up
        t_small = _best_time(lambda: run(small), 5)
        t_large = _best_time(lambda: run(large), 3)
        self.assertLess(
            t_large / t_small, 10.0,
            "streamed content assembly is super-linear: 1000 chunks "
            "%.4fs, 8000 chunks %.4fs" % (t_small, t_large))


class Issue50Tests(unittest.TestCase):
    """Issue #50: base_url normalisation and fail-fast validation."""

    def _full_url(self, base_url):
        client = Model(base_url, "m", "k", stream=False)
        return client._request([], [], False).full_url

    def test_pasted_chat_completions_suffix_yields_exactly_one(self):
        for base_url in (
                "https://api.openai.com/v1/chat/completions",
                "https://api.openai.com/v1/chat/completions/",
                "https://api.openai.com/v1/chat/completions/chat/completions"):
            with self.subTest(base_url=base_url):
                self.assertEqual(
                    self._full_url(base_url),
                    "https://api.openai.com/v1/chat/completions")

    def test_trailing_slash_v1_yields_exactly_one(self):
        self.assertEqual(self._full_url("https://api.openai.com/v1/"),
                         "https://api.openai.com/v1/chat/completions")
        self.assertEqual(self._full_url("https://api.openai.com/v1"),
                         "https://api.openai.com/v1/chat/completions")

    def test_empty_base_url_fails_fast_with_model_error(self):
        for base_url in ("", "   ", None):
            with self.subTest(base_url=base_url):
                with self.assertRaises(ModelError):
                    Model(base_url, "m", "k")

    def test_query_string_base_url_rejected_with_model_error(self):
        for base_url in ("https://api.openai.com/v1?api_key=secret",
                         "https://api.openai.com/v1/chat/completions?x=1",
                         "https://api.openai.com/v1#fragment"):
            with self.subTest(base_url=base_url):
                with self.assertRaises(ModelError):
                    Model(base_url, "m", "k")

    def test_default_deepseek_url_unchanged(self):
        from macroharness.__main__ import DEFAULT_BASE_URL
        self.assertEqual(DEFAULT_BASE_URL, "https://api.deepseek.com")
        client = Model(DEFAULT_BASE_URL, "m", "k", stream=False)
        self.assertEqual(client.base_url, "https://api.deepseek.com")
        self.assertEqual(client._request([], [], False).full_url,
                         "https://api.deepseek.com/chat/completions")



class RedirectTests(unittest.TestCase):
    """Issue #55: redirect handling in Model._open (local servers)."""

    def _start_server(self, handler):
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        return server

    def _handler(self, seen, routes):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                seen.append({
                    "path": self.path,
                    "method": self.command,
                    "authorization": self.headers.get("Authorization"),
                    "content_type": self.headers.get("Content-Type"),
                    "body": body,
                })
                action = routes.get(self.path)
                if action is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                kind, value = action
                if kind == "redirect":
                    code, location = value
                    self.send_response(code)
                    self.send_header("Location", location)
                    self.end_headers()
                    return
                payload = json.dumps(value).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        return Handler

    def _ok_payload(self):
        return {"choices": [{"message": {"role": "assistant",
                                          "content": "hi"},
                              "finish_reason": "stop"}],
                "usage": {}}

    def _client(self, base_url):
        return Model(base_url, "m", "SECRET", stream=False, max_retries=0)

    def _complete(self, client):
        return client.complete([{"role": "user", "content": "x"}], [])

    def test_307_same_host_replays_post_body_and_headers(self):
        seen = []
        server = self._start_server(self._handler(seen, {
            "/chat/completions": ("redirect", (307, "/target")),
            "/target": ("ok", self._ok_payload()),
        }))
        base = "http://127.0.0.1:%d" % server.server_address[1]
        completion = self._complete(self._client(base))
        self.assertEqual(completion.message["content"], "hi")
        self.assertEqual([r["path"] for r in seen],
                         ["/chat/completions", "/target"])
        self.assertEqual(seen[1]["method"], "POST")
        self.assertEqual(seen[1]["body"], seen[0]["body"])
        self.assertIn(b'"content": "x"', seen[1]["body"])
        self.assertEqual(seen[1]["authorization"], "Bearer SECRET")
        self.assertEqual(seen[1]["content_type"], "application/json")

    def test_308_same_host_replays_post_body_and_headers(self):
        seen = []
        server = self._start_server(self._handler(seen, {
            "/chat/completions": ("redirect", (308, "/target")),
            "/target": ("ok", self._ok_payload()),
        }))
        base = "http://127.0.0.1:%d" % server.server_address[1]
        completion = self._complete(self._client(base))
        self.assertEqual(completion.message["content"], "hi")
        self.assertEqual(seen[1]["method"], "POST")
        self.assertEqual(seen[1]["body"], seen[0]["body"])
        self.assertEqual(seen[1]["authorization"], "Bearer SECRET")

    def test_307_cross_host_strips_authorization(self):
        target_seen = []
        target = self._start_server(self._handler(target_seen, {
            "/target": ("ok", self._ok_payload()),
        }))
        target_url = "http://127.0.0.1:%d/target" % target.server_address[1]
        seen = []
        server = self._start_server(self._handler(seen, {
            "/chat/completions": ("redirect", (307, target_url)),
        }))
        base = "http://127.0.0.1:%d" % server.server_address[1]
        completion = self._complete(self._client(base))
        self.assertEqual(completion.message["content"], "hi")
        self.assertEqual(len(target_seen), 1)
        self.assertIsNone(target_seen[0]["authorization"])
        self.assertEqual(target_seen[0]["method"], "POST")
        self.assertEqual(target_seen[0]["body"], seen[0]["body"])

    def test_301_302_303_post_redirects_raise_model_error(self):
        for code in (301, 302, 303):
            with self.subTest(code=code):
                seen = []
                server = self._start_server(self._handler(seen, {
                    "/chat/completions": ("redirect", (code, "/target")),
                    "/target": ("ok", self._ok_payload()),
                }))
                base = "http://127.0.0.1:%d" % server.server_address[1]
                with self.assertRaises(ModelError) as caught:
                    self._complete(self._client(base))
                self.assertIn(str(code), str(caught.exception))
                # No silent bodyless GET reached the target.
                self.assertEqual([r["path"] for r in seen],
                                 ["/chat/completions"])

    def test_https_to_http_downgrade_refused_with_model_error(self):
        handler = model_mod._RedirectHandler()
        req = urllib.request.Request(
            "https://api.example.com/chat/completions",
            data=b"{}", headers={"Authorization": "Bearer SECRET"})
        with self.assertRaises(ModelError):
            handler.redirect_request(
                req, io.BytesIO(b""), 307, "Temporary Redirect", {},
                "http://api.example.com/chat/completions")

    def test_direct_non_redirect_request_unchanged(self):
        seen = []
        server = self._start_server(self._handler(seen, {
            "/chat/completions": ("ok", self._ok_payload()),
        }))
        base = "http://127.0.0.1:%d" % server.server_address[1]
        completion = self._complete(self._client(base))
        self.assertEqual(completion.message["content"], "hi")
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0]["method"], "POST")
        self.assertEqual(seen[0]["authorization"], "Bearer SECRET")
        self.assertIn(b'"content": "x"', seen[0]["body"])



if __name__ == "__main__":
    unittest.main()
