"""Command line entry point: `python3 -m macroharness [options]`."""

import argparse
import json
import os
import sys

from . import context, mcp, permissions, session as session_mod, tools as tools_mod
from .loop import Harness
from .model import Model, ModelError
from .permissions import PolicyError
from .subagents import task_tool

DEFAULT_BASE_URL = "https://api.deepseek.com"
DEFAULT_MODEL = "deepseek-chat"
STATE_DIR = ".macroharness"
GITIGNORE = "sessions/\n"
META_COMMANDS = ("/compact", "/tokens", "/session", "/rules",
                 "/exit", "/quit", "/help")
BANNER = ("macro-harness: the loop plus the layers. "
          + " ".join(META_COMMANDS))
HELP = ("commands:\n"
        "  /compact  fold the old part of the context now\n"
        "  /tokens   calls, token totals, and how close compaction is\n"
        "  /session  session id, log path, message and subagent counts\n"
        "  /rules    the live rule list, in evaluation order\n"
        "  /exit     leave the REPL\n"
        "  /quit     leave the REPL\n"
        "  /help     show this list")


def positive_int(value):
    """argparse type: an integer > 0, else a clear usage error (exit 2)."""
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("%r is not an integer" % value)
    if number <= 0:
        raise argparse.ArgumentTypeError(
            "must be a positive integer (got %d)" % number)
    return number


def build_parser():
    parser = argparse.ArgumentParser(
        prog="macroharness",
        description="An agent harness you can still read: micro-harness plus its missing layers.")
    parser.add_argument("--workspace", default=None,
                        help="directory the agent is confined to (default: the current directory)")
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL)
    parser.add_argument("--api-key-env", default="DEEPSEEK_API_KEY")
    parser.add_argument("--max-steps", type=positive_int, default=16,
                        help="tool rounds per user turn (default: 16)")
    parser.add_argument("--budget", type=positive_int, default=None,
                        help="prompt+completion token budget for the session")
    parser.add_argument("--resume", nargs="?", const="latest", default=None,
                        metavar="SESSION", help="resume a session id, or the latest one")
    parser.add_argument("--no-stream", action="store_true",
                        help="use the blocking endpoint instead of SSE")
    parser.add_argument("--non-interactive", action="store_true",
                        help="resolve every 'ask' rule to deny instead of prompting")
    parser.add_argument("prompt", nargs="*",
                        help="one-shot prompt; when omitted, start the REPL")
    return parser


def state_paths(root):
    state = os.path.join(root, STATE_DIR)
    return state, os.path.join(state, "sessions")


def load_mcp_config(path):
    if not os.path.exists(path):
        # Issue #46: create via unique temp + os.replace, not in place.
        permissions.atomic_write(
            path, lambda handle: json.dump(mcp.default_config(), handle, indent=2))
        return mcp.default_config()
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as error:
        # Issue #46: non-UTF-8 mcp.json is a config error, not a traceback.
        raise PolicyError("cannot read %s: %s" % (path, error))
    # Issue #11: reject a non-object top level / non-object 'servers'
    # here, naming the file, instead of crashing later in load_servers.
    if not isinstance(data, dict):
        raise PolicyError("%s must contain a JSON object" % path)
    if "servers" in data and not isinstance(data["servers"], dict):
        raise PolicyError(
            "%s has invalid 'servers': must be an object" % path)
    return data


def stream_writer():
    def write(text):
        sys.stdout.write(text)
        sys.stdout.flush()
    return write


def build(args, model=None, trust_prompt=None, out=print):
    """Assemble a harness. `model` is injectable so tests can run offline."""
    root = os.path.realpath(args.workspace or os.getcwd())
    if os.path.exists(root) and not os.path.isdir(root):
        raise PolicyError(
            "error: workspace %s is not a directory" % root)
    state, sessions_dir = state_paths(root)
    try:
        os.makedirs(sessions_dir, exist_ok=True)
    except OSError as error:
        raise PolicyError(
            "error: cannot create workspace %s: %s" % (root, error))
    gitignore = os.path.join(state, ".gitignore")
    if not os.path.exists(gitignore):
        # Issue #46: write via unique temp + os.replace, not in place.
        permissions.atomic_write(gitignore, lambda handle: handle.write(GITIGNORE))

    policy_file = permissions.ensure_policy(state)
    interactive = not args.non_interactive
    # Issue #29: trust_policy reads policy.json once and returns the policy
    # parsed from those bytes; use that policy rather than re-reading the
    # file here, so the rules enforced are the rules that were trusted.
    policy = permissions.trust_policy(state, policy_file,
                                      prompt_fn=trust_prompt,
                                      interactive=interactive, out=out)

    console = permissions.Permissions(policy, policy_file, state_dir=state,
                                      interactive=interactive, out=out)

    # Issue #45: check the API key (and build the model) before creating
    # a session, so a failed startup leaves no empty session file behind
    # to hide the real previous conversation from --resume latest.
    on_text = None
    if model is None:
        api_key = os.environ.get(args.api_key_env)
        if not api_key:
            raise PolicyError("error: %s is not set (export %s=...)"
                              % (args.api_key_env, args.api_key_env))
        on_text = None if args.no_stream else stream_writer()
        model = Model(args.base_url, args.model, api_key,
                      stream=not args.no_stream, out=out)

    if args.resume:
        try:
            session = session_mod.Session.resume(sessions_dir, args.resume)
        except FileNotFoundError as error:
            raise PolicyError(str(error))
    else:
        session = session_mod.Session.create(sessions_dir)

    containment = tools_mod.Containment(root, env_allow=policy.get("env_allow") or ())
    registry = tools_mod.default_registry(containment)

    harness = Harness(
        model=model,
        registry=registry,
        permissions=console,
        session=session,
        accounting=context.Accounting(model_name=args.model),
        root=root,
        max_steps=args.max_steps,
        budget=args.budget,
        interactive=interactive,
        sessions_dir=sessions_dir,
        out=out,
        on_text=on_text,
    )
    registry.register(task_tool(harness.spawn_subagent))
    harness.mcp_servers = mcp.load_servers(
        registry, load_mcp_config(os.path.join(state, "mcp.json")), root, out=out)
    return harness


def meta(harness, line, out):
    """Handle a /command. Returns True when the REPL should exit."""
    parts = line.split()
    if not parts:
        return False
    command = parts[0]
    if command in ("/exit", "/quit"):
        return True
    if command == "/compact":
        try:
            harness.compact_context()
        except Exception as error:  # a failed fold must not kill the REPL
            out("[compact: failed (%s); continuing uncompacted]" % error)
    elif command == "/tokens":
        out(harness.accounting.report())
        out("context now: ~%d tokens (compaction at ~%d)"
            % (context.estimate_tokens(harness.messages), context.COMPACT_AT))
    elif command == "/session":
        out("session: %s" % harness.session.id)
        out("file: %s" % harness.session.path)
        out("messages: %d" % len(harness.messages))
        out("subagents: %d" % harness.sub_count)
    elif command == "/help":
        out(HELP)
    elif command == "/rules":
        out("policy: %s" % harness.permissions.path)
        for rule in harness.permissions.rules:
            out("  %-5s %-30s %s" % (rule["verb"], rule["tool"], rule["arg"]))
    else:
        out("unknown command %s" % command)
        out("valid commands: %s" % " ".join(META_COMMANDS))
    return False


def repl(harness, out=print):
    try:
        out(BANNER)
        while True:
            try:
                line = input("\nyou> ")
            except (EOFError, KeyboardInterrupt):
                out("")
                break
            line = line.strip()
            if not line:
                continue
            if line.startswith("/"):
                if meta(harness, line, out):
                    break
                continue
            try:
                harness.run_user_turn(line)
            except ModelError as error:
                out("[error: %s; continuing]" % error)
            except KeyboardInterrupt:
                out("\n[turn interrupted; the session is kept]")
    finally:
        harness.close()


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        harness = build(args)
    except PolicyError as error:
        sys.exit(str(error))
    except ModelError as error:
        # Issue #50: e.g. an empty/invalid --base-url fails fast in
        # Model.__init__; report it cleanly instead of a traceback.
        sys.exit("error: %s" % error)
    prompt = " ".join(args.prompt).strip()
    if not prompt:
        repl(harness)
        return 0
    try:
        reply = harness.run_user_turn(prompt)
    except ModelError as error:
        sys.exit("error: %s" % error)
    except KeyboardInterrupt:
        harness.out("\n[turn interrupted; the session is kept]")
        return 1  # issue #54: an interrupted one-shot turn is not success
    finally:
        harness.close()
    # Issue #54: budget / max-steps / no-reply stops exit 1 (the
    # "[stopped: ...]" message was already printed by the loop), so
    # scripts and CI can tell them apart from a successful turn.
    stopped = bool(getattr(harness, "last_stopped", False)) or (
        isinstance(reply, str) and reply.startswith("[stopped:"))
    return 1 if stopped else 0


if __name__ == "__main__":
    sys.exit(main())
