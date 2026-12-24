"""The loop: micro-harness's while-loop with the layers attached.

The two invariants micro states in comments are enforced here, and they are the
reason parallel tool execution is safe:

  1. append the assistant message verbatim, tool_calls and all;
  2. every tool_call gets exactly one matching role:"tool" result, in order.

Parallelism happens *inside* step 2. Results always land in call order, so the
message list looks the same whether the calls ran one at a time or four at once.
"""

import concurrent.futures
import os
import time

from . import context
from .model import clean_assistant_message
from .permissions import Permissions
from .session import Session
from .subagents import subagent_registry
from .tools import decode_args, truncate

MAX_PARALLEL_TOOLS = 4
SUBAGENT_MAX_STEPS = 8

SUBAGENT_SYSTEM_PROMPT = (
    "You are a subagent handling one self-contained task.\n"
    "You have read_file, write_file, edit_file and run_bash.\n"
    "You cannot delegate: a task call is refused.\n"
    "You cannot ask the user anything: any call that would need approval is denied.\n"
    "Read before you write, run what you write, and finish by reporting what you "
    "did and what you verified, in a few lines."
)

MAIN_SYSTEM_PROMPT = (
    "You are a coding agent working in the current directory.\n"
    "Your tools are read_file, write_file, edit_file, run_bash and task.\n"
    "Prefer small steps: read before you write, run what you write.\n"
    "Use run_bash for listing files, searching and running things.\n"
    "Some calls need the user's approval; the policy file decides which.\n"
    "When a tool fails, read the error and try a different approach.\n"
    "When you are done, say briefly what you did and what you verified.\n"
)


class Harness:
    def __init__(self, model, registry, permissions, session, accounting, root,
                 system_prompt=MAIN_SYSTEM_PROMPT, max_steps=16, budget=None,
                 interactive=True, sessions_dir=None, out=print, on_text=None,
                 depth=0):
        self.model = model
        self.registry = registry
        self.permissions = permissions
        self.session = session
        self.accounting = accounting
        self.root = root
        self.system_prompt = system_prompt
        self.max_steps = max_steps
        self.budget = budget
        self.interactive = interactive
        self.sessions_dir = sessions_dir or os.path.join(root, ".macroharness", "sessions")
        self.out = out
        self.on_text = on_text
        self.depth = depth
        self.mcp_servers = []
        self.sub_count = getattr(session, "sub_count", 0) or 0
        self.last_reply = ""
        self.last_steps = 0
        self.last_turn_tokens = 0
        # Issue #54: True when the last turn ended via a "[stopped: ...]"
        # path (budget, max-steps, or the no-reply fallback), so callers
        # such as the one-shot CLI can exit nonzero. Reset every turn.
        self.last_stopped = False
        # Auto-compact throttle (issue #35): message count at the last
        # failed auto-compact, and whether it already failed this turn.
        # A failed fold is not retried on later steps of the same turn
        # (the count grows every tool step, so count alone would retry
        # every step); it is retried on a later turn once the count has
        # changed since the failure. Manual /compact bypasses this.
        self._auto_compact_failed_at = None
        self._auto_compact_failed_this_turn = False

        self.messages = session.messages()
        if not self.messages:
            # The system prompt is logged like everything else, so a resumed
            # session rebuilds byte-identically and fold indexes stay valid.
            self.messages = [{"role": "system", "content": system_prompt}]
            session.append({"t": "system", "text": system_prompt})

    # --- one user turn ------------------------------------------------------

    def run_user_turn(self, user_text):
        """micro's outer loop body, plus budget, accounting and compaction."""
        start_tokens = self.accounting.total
        self.last_stopped = False
        self._auto_compact_failed_this_turn = False
        if (self._auto_compact_failed_at is not None
                and len(self.messages) != self._auto_compact_failed_at):
            self._auto_compact_failed_at = None
        self.messages.append({"role": "user", "content": user_text})
        self.session.append({"t": "user", "text": user_text})
        reply = None
        printed = False
        step = 0

        for step in range(1, self.max_steps + 1):
            if self._budget_reached():
                self.session.append({"t": "budget", "spent": self.accounting.total,
                                     "limit": self.budget})
                reply = "[stopped: token budget reached (%d/%d)]" % (
                    self.accounting.total, self.budget)
                break
            if (context.estimate_tokens(self.messages) > context.COMPACT_AT
                    and not self._auto_compact_failed_this_turn
                    and len(self.messages) != self._auto_compact_failed_at):
                self.compact_context()

            completion = self.model.complete(
                self.messages, self.registry.schemas(), on_text=self.on_text)
            message = clean_assistant_message(completion.message, getattr(completion, "finish_reason", None))  # issue #53
            self.accounting.add(completion.usage, self.messages, message)

            # Invariant 1: append the assistant message verbatim.
            self.messages.append(message)
            self.session.append({"t": "assistant", "message": message})

            if not message.get("tool_calls"):
                reply = message.get("content") or ""
                if self.on_text is None:
                    self.out("\n" + reply)
                else:
                    self.out("")
                printed = True
                break
            if self.on_text is not None and message.get("content"):
                self.out("")  # end the streamed line before the tool summary
            self._run_tool_calls(message["tool_calls"])
        else:
            reply = "[stopped: reached %d tool rounds]" % self.max_steps

        if reply is None:
            reply = "[stopped: no reply]"
        # Issue #54: every "[stopped: ...]" ending (budget, max-steps,
        # no-reply fallback) marks the turn stopped; a normal reply,
        # even an empty one, does not.
        self.last_stopped = reply.startswith("[stopped:")
        if not printed:
            self.out(reply)
        self.last_reply = reply
        self.last_steps = step
        self.last_turn_tokens = self.accounting.total - start_tokens
        return reply

    def _budget_reached(self):
        return self.budget is not None and self.accounting.total >= self.budget

    # --- tool calls ---------------------------------------------------------

    def _run_tool_calls(self, calls):
        # Authorize everything first, serially and in order: a prompt is a
        # conversation with a human, and humans do not run four at a time.
        # A malformed entry is a tool result, not a crash: the assistant
        # message is already logged verbatim, so every entry still needs
        # exactly one paired result or the pair dangles (issue #28).
        if not isinstance(calls, list):
            calls = [calls]
        plans = []
        for call in calls:
            name = ""
            arguments = None
            error = None
            call_id = ""
            if not isinstance(call, dict):
                error = "malformed tool_call: %r" % (call,)
            else:
                raw_id = call.get("id")
                call_id = raw_id if isinstance(raw_id, str) else ""
                function = call.get("function")
                if function is None:
                    function = {}
                if not isinstance(function, dict):
                    error = "malformed tool_call function: %r" % (function,)
                else:
                    raw_name = function.get("name")
                    if raw_name is None:
                        name = ""
                    elif isinstance(raw_name, str):
                        name = raw_name
                    else:
                        error = "malformed tool_call name: %r" % (raw_name,)
                    raw_arguments = function.get("arguments")
                    if isinstance(raw_arguments, dict):
                        arguments = raw_arguments
                    elif raw_arguments is None or isinstance(raw_arguments, str):
                        arguments, decode_error = decode_args(raw_arguments)
                        if error is None:
                            error = decode_error
                    elif error is None:
                        error = ("malformed tool_call arguments: %r"
                                 % (raw_arguments,))
            plans.append({"call": call, "call_id": call_id, "name": name,
                          "arguments": arguments,
                          "error": error, "tool": self.registry.get(name),
                          "decision": None, "result": None, "ms": None,
                          "done": False})

        def append_results(interrupt=None):
            # Invariant 2: exactly one result per call, appended in call
            # order. On interrupt, every not-yet-done plan gets an error
            # result instead of its real one, so the live list and the
            # session log are paired before the exception propagates
            # (issue #43). Replay (issue #5) only repairs calls with no
            # result event, so these are never double-synthesized.
            for plan in plans:
                interrupted = interrupt is not None and not plan["done"]
                if interrupted:
                    content = truncate(
                        "error: interrupted (%s: %s)"
                        % (type(interrupt).__name__, interrupt))
                    plan["result"] = content
                    plan["done"] = True
                else:
                    content = truncate(str(plan["result"]))
                call_id = plan["call_id"]
                self.messages.append({"role": "tool", "tool_call_id": call_id,
                                      "content": content})
                self.session.append({
                    "t": "tool", "tool_call_id": call_id, "name": plan["name"],
                    "content": content, "ms": plan["ms"],
                    "decision": plan["decision"].verb if plan["decision"] else "error",
                    "note": plan["decision"].note if plan["decision"] else plan["error"],
                })
                summary = "interrupted" if interrupted else self._summary(plan)
                self.out("  %s: %s" % (plan["name"], summary))

        try:
            for plan in plans:
                if plan["error"] or plan["tool"] is None:
                    continue
                plan["decision"] = self.permissions.authorize(plan["name"], plan["arguments"])
        except BaseException as error:
            append_results(error)
            raise

        def runnable(plan):
            return (not plan["error"] and plan["tool"] is not None
                    and plan["decision"] is not None
                    and plan["decision"].allowed)

        def invoke(plan):
            plan["result"] = self._invoke(plan)
            plan["done"] = True

        def flush(segment):
            if not segment:
                return
            if len(segment) == 1:
                invoke(segment[0])
                return
            pool = concurrent.futures.ThreadPoolExecutor(
                max_workers=min(MAX_PARALLEL_TOOLS, len(segment)))
            futures = {}
            try:
                futures = {pool.submit(self._invoke, plan): plan
                           for plan in segment}
                for future in concurrent.futures.as_completed(futures):
                    plan = futures[future]
                    plan["result"] = future.result()
                    plan["done"] = True
            finally:
                # Issue #43: never block on shutdown (the `with` form's
                # shutdown(wait=True) waits for the slowest worker). Cancel
                # what has not started, abandon what is running; both exist
                # in Python 3.8, unlike cancel_futures (3.9+).
                for future in futures:
                    future.cancel()
                pool.shutdown(wait=False)

        # Execute in call order, in segments separated by mutating calls:
        # consecutive runnable read-only calls run in parallel, but a
        # runnable mutating call is a barrier -- every call before it
        # finishes before it starts, and nothing after it starts until
        # it finishes. Non-runnable calls (errors, unknown, denied) run
        # no tool, so they are not barriers. Completion is tracked with
        # "done", not "result is None": a tool may legitimately return
        # None, and must still be invoked exactly once.

        segment = []
        try:
            for plan in plans:
                if runnable(plan) and plan["tool"].read_only:
                    segment.append(plan)
                elif runnable(plan):  # mutating barrier
                    flush(segment)
                    segment = []
                    invoke(plan)
                else:
                    invoke(plan)
            flush(segment)
            for plan in plans:
                if not plan["done"]:
                    invoke(plan)
        except BaseException as error:
            # KeyboardInterrupt/SystemExit from a tool (sequential or via
            # future.result()) or delivered to this thread while waiting
            # on the pool: pair every planned call, then propagate.
            append_results(error)
            raise
        append_results()

    def _invoke(self, plan):
        if plan["error"]:
            return "error: %s" % plan["error"]
        if plan["tool"] is None:
            return "error: unknown tool %r" % plan["name"]
        if not plan["decision"].allowed:
            return "user denied this call (%s)" % plan["decision"].note
        started = time.monotonic()
        try:
            result = plan["tool"].func(**plan["arguments"])
        except TypeError as error:
            result = "error: bad arguments for %s: %s" % (plan["name"], error)
        except Exception as error:  # a bad call is a tool result, not a crash
            result = "error: %s: %s" % (type(error).__name__, error)
        plan["ms"] = int((time.monotonic() - started) * 1000)
        return result

    @staticmethod
    def _summary(plan):
        if plan["error"]:
            return "error: %s" % plan["error"]
        if plan["tool"] is None:
            return "unknown tool"
        if not plan["decision"].allowed:
            return "denied (%s)" % plan["decision"].note
        duration = "" if plan["ms"] is None else " in %dms" % plan["ms"]
        return "ok%s" % duration

    # --- compaction ---------------------------------------------------------

    def compact_context(self):
        before = context.estimate_tokens(self.messages)
        try:
            messages, event = context.compact(
                self.messages, self.model, self.accounting, budget=self.budget)
        except Exception as error:  # compaction must never crash the turn
            self.out("[compact: failed (%s); continuing uncompacted]" % error)
            self._auto_compact_failed_at = len(self.messages)
            self._auto_compact_failed_this_turn = True
            return None
        if event is None:
            self.out("[compact: skipped (nothing safe to fold, summarizer "
                     "failed, or summary not shorter than the folded text)]")
            self._auto_compact_failed_at = len(self.messages)
            self._auto_compact_failed_this_turn = True
            return None
        self._auto_compact_failed_at = None
        self._auto_compact_failed_this_turn = False
        self.messages = messages
        self.session.append(event)
        self.out("[compact: folded %d messages, ~%d -> ~%d tokens]"
                 % (len(event["folded"]), before, event["tokens_after"]))
        return event

    # --- subagents ----------------------------------------------------------

    def spawn_subagent(self, prompt):
        """One nested loop with a fresh message list. Depth is capped at 1."""
        if not isinstance(prompt, str) or not prompt.strip():
            return "error: prompt must be a non-empty string"
        if self.depth >= 1:
            return "error: subagents cannot spawn subagents"
        try:
            sub_session = Session.at(self.sessions_dir, "%s.sub-%d" % (self.session.id, self.sub_count + 1))
            # Same rules, but nobody is there to answer a prompt, so ask is a deny.
            sub_permissions = Permissions(
                self.permissions.policy, self.permissions.path,
                state_dir=self.permissions.state_dir, interactive=False,
                out=self.permissions.out)
            # Bound at depth 1: this spawner always refuses, so a `task` call
            # from inside the subagent gets the depth error and spawns nothing.
            def sub_spawn(_prompt):
                return "error: subagents cannot spawn subagents"
            # The subagent must not share the parent registry: its `task` tool
            # closes over this (depth-0) spawner, so a nested `task` call would
            # spawn a sub-subagent. Give it a copy whose `task` is bound to the
            # depth-1 spawner, which refuses; all other tools stay shared.
            sub_registry = subagent_registry(self.registry, sub_spawn)
            sub = Harness(
                model=self.model,
                registry=sub_registry,
                permissions=sub_permissions,
                session=sub_session,
                accounting=self.accounting,  # shared: a subagent cannot outspend the parent
                root=self.root,
                system_prompt=SUBAGENT_SYSTEM_PROMPT,
                max_steps=min(self.max_steps, SUBAGENT_MAX_STEPS),
                budget=self.budget,
                interactive=False,  # nobody to ask, so ask resolves to deny
                sessions_dir=self.sessions_dir,
                out=lambda _line: None,
                on_text=None,
                depth=self.depth + 1,
            )
            self.out("[subagent] %s" % prompt.strip().splitlines()[0][:100])
            reply = sub.run_user_turn(prompt)
        except Exception as error:  # #49: failure is a result, not a crash; no number consumed
            return "error: subagent failed: %s: %s" % (type(error).__name__, error)
        self.sub_count += 1
        self.out("[subagent] done: %d step(s), %d token(s)"
                 % (sub.last_steps, sub.last_turn_tokens))
        return "%s\n\n(subagent: %d steps, %d tokens)" % (reply, sub.last_steps, sub.last_turn_tokens)

    # --- meta ---------------------------------------------------------------

    def close(self):
        for server in self.mcp_servers:
            try:
                server.close()
            except Exception:
                pass
