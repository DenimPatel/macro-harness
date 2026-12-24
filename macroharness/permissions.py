"""The permission policy: an ordered rule list in a JSON file, plus the prompt.

micro-harness's whole safety story is one y/n prompt. Here that prompt becomes a
small rule engine: rules are data, they live in the workspace, the user can read
them, and "always allow" writes a new one that is shown before it is saved.

Rule shape: {"tool": glob, "arg": glob, "verb": allow|ask|deny}. First match
wins, in file order. A rule of the form "cmd *" also matches the bare "cmd".
No matching rule denies: the shipped default ends with an explicit ask-all rule
so the fallback is visible in the file rather than hidden in code.
"""

import fnmatch
import hashlib
import json
import os
import tempfile

ALLOW, ASK, DENY = "allow", "ask", "deny"
VERBS = (ALLOW, ASK, DENY)
FILE_TOOLS = ("read_file", "write_file", "edit_file")
SHELL_METACHARACTERS = (";", "&", "|", ">", "<", "`", "$(", "$", "\n", "\r")

# Issue #26: documented denylist of exec/write flags. These turn an
# otherwise read-only-looking command into execution or file writing
# (``find . -exec id +``, ``rg --pre id .``, ``git log --output=/tmp/x``).
# An allow glob for run_bash must not match a command carrying one of
# these flags; such a command falls through to ask/deny instead. This is
# defense-in-depth, not a sandbox: it is a denylist, so novel flags or
# spellings can still slip past, and containment in tools.py is the
# actual boundary.
EXEC_WRITE_FLAGS = ("-exec", "-execdir", "--pre", "--output")

DEFAULT_RULES = [
    {"tool": "read_file", "arg": "*", "verb": ALLOW},
    {"tool": "run_bash", "arg": "ls *", "verb": ALLOW},
    {"tool": "run_bash", "arg": "cat *", "verb": ALLOW},
    {"tool": "run_bash", "arg": "rg *", "verb": ALLOW},
    {"tool": "run_bash", "arg": "grep *", "verb": ALLOW},
    {"tool": "run_bash", "arg": "find *", "verb": ALLOW},
    {"tool": "run_bash", "arg": "head *", "verb": ALLOW},
    {"tool": "run_bash", "arg": "tail *", "verb": ALLOW},
    {"tool": "run_bash", "arg": "wc *", "verb": ALLOW},
    {"tool": "run_bash", "arg": "git status *", "verb": ALLOW},
    {"tool": "run_bash", "arg": "git diff *", "verb": ALLOW},
    {"tool": "run_bash", "arg": "git log *", "verb": ALLOW},
    {"tool": "write_file", "arg": "*.env", "verb": DENY},
    {"tool": "write_file", "arg": "*.pem", "verb": DENY},
    {"tool": "*", "arg": "*", "verb": ASK},
]


class PolicyError(Exception):
    pass

# Issue #25: variables that steer the dynamic loader / interpreter startup.
# Passing one through to a child (``LD_PRELOAD=/tmp/evil.so``) hijacks code
# loading in that child, so env_allow may never name one. ``DYLD_*`` is a
# family (DYLD_INSERT_LIBRARIES, DYLD_LIBRARY_PATH, ...); ``LD_*`` is the
# same family on Linux/glibc (LD_PRELOAD, LD_LIBRARY_PATH, LD_DEBUG, ...).
ENV_LOADER_VARIABLES = frozenset((
    "LD_PRELOAD", "LD_LIBRARY_PATH", "PYTHONPATH", "PYTHONSTARTUP",
    "NODE_OPTIONS",
))
ENV_LOADER_PREFIXES = ("LD_", "DYLD_")


def is_loader_variable(name):
    """True for loader/interpreter variables env_allow must never pass."""
    if not isinstance(name, str):
        return False
    upper = name.upper()
    return upper in ENV_LOADER_VARIABLES or upper.startswith(ENV_LOADER_PREFIXES)


def env_allow_entry_problem(item):
    """Why an env_allow entry is unacceptable, or None if it is fine."""
    if (not item or "=" in item or "\x00" in item
            or any(char.isspace() for char in item)):
        return ("must be a non-empty variable name without '=', "
                "whitespace or newlines")
    if is_loader_variable(item):
        return "loader/interpreter variables cannot be passed to children"
    return None


def validate_env_allow(env_allow, source="env_allow"):
    """Reject bad env_allow entries with a PolicyError naming the entry."""
    for item in env_allow:
        if not isinstance(item, str):
            raise PolicyError(
                "%s has invalid 'env_allow' entry %r: must be a string"
                % (source, item))
        problem = env_allow_entry_problem(item)
        if problem:
            # Name the entry both raw and repr'd: raw keeps a plain
            # ``assertIn(entry, ...)`` true, repr keeps whitespace /
            # newline entries readable (and unambiguous) in the message.
            raise PolicyError(
                "%s has invalid 'env_allow' entry %s (%r): %s"
                % (source, item, item, problem))
    return tuple(env_allow)



class Decision:
    """The outcome of one authorization, kept so the log can explain itself."""

    def __init__(self, allowed, verb, rule=None, note=""):
        self.allowed = allowed
        self.verb = verb
        self.rule = rule
        self.note = note

    def __repr__(self):
        return "Decision(%s, %s)" % ("allow" if self.allowed else "deny", self.note)


def describe(rule):
    if rule is None:
        return "(no matching rule)"
    return '%s "%s" -> %s' % (rule.get("tool"), rule.get("arg"), rule.get("verb"))


def policy_path(state_dir):
    return os.path.join(state_dir, "policy.json")


def default_policy():
    return {"version": 1, "rules": [dict(rule) for rule in DEFAULT_RULES]}


def atomic_write(path, write):
    """Write via a unique temp file in the same directory, then os.replace.

    Issue #46: a shared ``<path>.tmp`` name lets concurrent writers replace
    or remove each other's temp file, and truncating the destination in
    place leaves empty/corrupt state after a crash. ``tempfile.mkstemp``
    gives each writer its own temp file; the destination is only touched
    by the atomic replace. On failure the temp file is removed and the
    destination is left as it was.
    """
    directory = os.path.dirname(os.path.abspath(path))
    fd, temporary = tempfile.mkstemp(
        dir=directory, prefix=os.path.basename(path) + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            write(handle)
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def write_policy(path, policy):
    """Atomic, so a crash mid-write cannot leave an unparseable policy."""
    def write(handle):
        json.dump(policy, handle, indent=2)
        handle.write("\n")
    atomic_write(path, write)


def ensure_policy(state_dir):
    path = policy_path(state_dir)
    if not os.path.exists(path):
        write_policy(path, default_policy())
    return path


def _read_policy_bytes(path):
    with open(path, "rb") as handle:
        return handle.read()


def _parse_policy(data, path):
    """Validate a decoded policy object. Strict on shape (see load_policy)."""
    if not isinstance(data, dict):
        raise PolicyError("%s must contain a JSON object" % path)
    # Issue #11: a present version must be exactly int 1 (bool/float/str
    # rejected); a missing version is treated as 1 for backward compat.
    if "version" in data and (type(data["version"]) is not int
                              or data["version"] != 1):
        raise PolicyError("%s has unsupported version %r, expected 1"
                          % (path, data["version"]))
    if "env_allow" in data:
        env_allow = data["env_allow"]
        if (not isinstance(env_allow, list)
                or not all(isinstance(item, str) for item in env_allow)):
            raise PolicyError(
                "%s has invalid 'env_allow': must be a list of strings" % path)
        # Issue #25: empty / "=" / whitespace / loader entries are
        # rejected here, at load time, naming the offending entry.
        validate_env_allow(env_allow, source=path)
    rules = data.get("rules")
    if not isinstance(rules, list):
        raise PolicyError("%s must have a 'rules' list" % path)
    for index, rule in enumerate(rules):
        if not isinstance(rule, dict):
            raise PolicyError("rule %d must be an object" % index)
        if rule.get("verb") not in VERBS:
            raise PolicyError("rule %d has verb %r, expected one of %s"
                              % (index, rule.get("verb"), ", ".join(VERBS)))
        for key in ("tool", "arg"):
            if not isinstance(rule.get(key), str):
                raise PolicyError("rule %d needs a string %r" % (index, key))
    return data


def _policy_from_bytes(raw, path):
    """Parse and validate policy bytes already read from ``path``."""
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError) as error:
        raise PolicyError("cannot read %s: %s" % (path, error))
    return _parse_policy(data, path)


def load_policy(path):
    """Strict on shape: a policy we cannot parse is a policy we do not run."""
    try:
        raw = _read_policy_bytes(path)
    except OSError as error:
        raise PolicyError("cannot read %s: %s" % (path, error))
    return _policy_from_bytes(raw, path)


def load_policy_with_digest(path):
    """Read ``path`` once; return ``(policy, digest)`` from those same bytes.

    Issue #29: digesting, parsing and trusting must not be three separate
    reads of policy.json, or a swapped file can be shown under one digest
    and trusted under another.
    """
    try:
        raw = _read_policy_bytes(path)
    except OSError as error:
        raise PolicyError("cannot read %s: %s" % (path, error))
    return _policy_from_bytes(raw, path), hashlib.sha256(raw).hexdigest()


def policy_digest(path):
    return hashlib.sha256(_read_policy_bytes(path)).hexdigest()


def mark_trusted(state_dir, path, digest=None, **kwargs):
    """Record ``path`` as trusted in ``state_dir/trusted.json``.

    Issue #29: when ``digest`` is given it is recorded verbatim and the
    policy file is not re-read, so the digest trusted is the digest of the
    bytes that were parsed and shown to the user. Without a digest the
    current file is read once (backward-compatible behaviour, used after
    this process has just written the policy itself). ``policy_sha256``
    and ``sha256`` are accepted as aliases for ``digest``; bytes are
    hashed to their hex digest.
    """
    if digest is None:
        for alias in ("policy_sha256", "sha256"):
            if alias in kwargs:
                digest = kwargs.pop(alias)
                break
    if kwargs:
        raise TypeError("mark_trusted() got unexpected keyword argument(s): %s"
                        % ", ".join(sorted(kwargs)))
    if digest is None:
        digest = policy_digest(path)
    elif isinstance(digest, (bytes, bytearray)):
        digest = hashlib.sha256(bytes(digest)).hexdigest()
    atomic_write(os.path.join(state_dir, "trusted.json"),
                 lambda handle: json.dump({"policy_sha256": digest}, handle))


def _default_trust_prompt(question):
    try:
        answer = input("%s [y/N] " % question)
    except EOFError:
        return False
    return answer.strip().lower() in ("y", "yes")


def trust_policy(state_dir, path, prompt_fn=None, interactive=True, out=print):
    """Trust on first use.

    The policy file lives inside the workspace, so a cloned repository could
    ship a permissive one. Printing every rule once, before it is used, is the
    mitigation: silent trust is the thing to avoid, not trust itself.

    Returns the parsed policy, parsed from the same single read whose
    digest is compared with (and, on acceptance, recorded in) trusted.json,
    so callers must use the returned policy rather than re-reading the file.
    """
    # Issue #29: read the policy bytes once. The digest compared with
    # trusted.json, the policy validated below, the rules shown at the
    # prompt and the digest recorded by mark_trusted all come from these
    # same bytes, so a policy swapped in between cannot be silently
    # trusted under the digest of the policy the user saw.
    try:
        raw = _read_policy_bytes(path)
    except OSError as error:
        raise PolicyError("cannot read %s: %s" % (path, error))
    digest = hashlib.sha256(raw).hexdigest()
    trusted_file = os.path.join(state_dir, "trusted.json")
    trusted = {}
    if os.path.exists(trusted_file):
        try:
            with open(trusted_file, "r", encoding="utf-8") as handle:
                trusted = json.load(handle)
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            # Issue #46: non-UTF-8 trusted.json is corrupt trust state,
            # not a crash: fall through to the prompt/refusal below.
            trusted = {}
    if not isinstance(trusted, dict):
        # A trusted.json that is valid JSON but not an object (``[]``, ``"x"``,
        # ``123``, ``null`` ...) is untrusted, not an error: fall through to
        # the prompt / refusal below instead of crashing on ``.get``.
        trusted = {}
    # Validate the policy before honouring a remembered digest: a matching
    # trusted entry must never let a malformed policy through unchecked.
    policy = _policy_from_bytes(raw, path)
    rules = policy["rules"]
    if trusted.get("policy_sha256") == digest:
        return policy
    out("policy: %s defines %d rule(s):" % (path, len(rules)))
    for rule in rules:
        out("  %-5s %-30s %s" % (rule["verb"], rule["tool"], rule["arg"]))
    # Issue #25: env_allow widens what run_bash children inherit, so it
    # must be visible in the trust prompt, not just the rules.
    env_allow = policy.get("env_allow") or []
    if env_allow:
        out("  env_allow: %s" % ", ".join(env_allow))
    if not interactive:
        raise PolicyError("policy is not trusted and there is nobody to ask; "
                          "run once interactively to accept it")
    if not (prompt_fn or _default_trust_prompt)("trust this policy?"):
        raise PolicyError("policy not trusted")
    mark_trusted(state_dir, path, digest=digest)
    return policy


def primary_arg(tool, arguments):
    """The one argument a rule matches on. Rules should not need arg positions."""
    if tool == "run_bash":
        return str(arguments.get("command") or "")
    if tool in FILE_TOOLS:
        return str(arguments.get("path") or "")
    return json.dumps(arguments, sort_keys=True)


def _has_shell_metacharacters(command):
    return any(token in command for token in SHELL_METACHARACTERS)


def _has_exec_write_flag(command):
    """True if any token is a denylisted exec/write flag (issue #26).

    Handles both the bare form (``--output /tmp/x``, ``-exec id``) and
    the ``--flag=value`` form (``--output=/tmp/x``, ``--pre=id``).
    """
    for token in command.split():
        stripped = token.strip("\"'")
        for flag in EXEC_WRITE_FLAGS:
            if stripped == flag or stripped.startswith(flag + "="):
                return True
    return False


def _has_absolute_or_home_argument(command):
    """True if any token (command or argument) starts with / or ~.

    Also catches ``--flag=/abs`` / ``--flag=~/x`` spellings. Issue #26:
    an allow glob for run_bash must not match ``ls /etc`` or
    ``cat ~/.ssh/id_rsa`` -- those fall through to ask/deny.
    """
    for token in command.split():
        stripped = token.lstrip("\"'")
        value = stripped
        if stripped.startswith("-") and "=" in stripped:
            value = stripped.split("=", 1)[1].lstrip("\"'")
        if value.startswith("/") or value.startswith("~"):
            return True
    return False


def _blocked_for_allow_glob(command):
    """Commands an allow glob must not swallow (issues #10 and #26)."""
    return (_has_shell_metacharacters(command)
            or _has_exec_write_flag(command)
            or _has_absolute_or_home_argument(command))


def rule_matches(rule, tool, argument):
    if not fnmatch.fnmatchcase(tool, rule["tool"]):
        return False
    pattern = rule["arg"]
    # An exact pattern matches only itself, metacharacters included: this is
    # what derive_rule produces for a command it refuses to widen.
    if argument == pattern:
        return True
    # Issue #10: a glob allow for run_bash must not swallow a command that
    # carries shell metacharacters (``ls ; id``, ``cat > policy.json``,
    # a heredoc, ``$VAR`` ...). Such a command falls through to the next
    # rule (typically ask-all) instead of being silently allowed. Ask and
    # deny globs are unaffected, so they still catch these commands.
    # Issue #26: the same guard covers the EXEC_WRITE_FLAGS denylist
    # (``-exec``/``-execdir``/``--pre``/``--output``) and arguments
    # starting with ``/`` or ``~`` (``ls /etc``, ``cat ~/.ssh/id_rsa``).
    if (tool == "run_bash" and rule.get("verb") == ALLOW
            and any(char in pattern for char in "*?[")
            and _blocked_for_allow_glob(argument)):
        return False
    if fnmatch.fnmatchcase(argument, pattern):
        return True
    # "git status *" should also cover a bare "git status".
    if pattern.endswith(" *") and argument == pattern[:-2]:
        return True
    return False


def derive_rule(tool, arguments):
    """Turn an "always allow" answer into the narrowest useful rule.

    Kept deliberately obvious, because the prompt prints exactly this rule
    before the user agrees to it.
    """
    if tool == "run_bash":
        command = str(arguments.get("command") or "").strip()
        if (not command or _blocked_for_allow_glob(command)
                or " " not in command):
            pattern = command
        else:
            pattern = command.split()[0] + " *"
        return {"tool": tool, "arg": pattern, "verb": ALLOW}
    if tool in FILE_TOOLS:
        path = os.path.normpath(str(arguments.get("path") or ""))
        parent, name = os.path.split(path)
        extension = os.path.splitext(name)[1]
        if extension:
            pattern = os.path.join(parent, "*" + extension) if parent else "*" + extension
        else:
            pattern = path
        return {"tool": tool, "arg": pattern or "*", "verb": ALLOW}
    return {"tool": tool, "arg": "*", "verb": ALLOW}


def default_prompt(label, candidate):
    """y = once, a = write a rule (shown), d = deny. EOF is a denial."""
    while True:
        try:
            answer = input("approve %s?\n  [y] allow once   [a] always allow (%s)   [d] deny > "
                           % (label, describe(candidate)))
        except EOFError:
            return "d"
        answer = answer.strip().lower()
        if answer in ("y", "yes"):
            return "y"
        if answer in ("a", "always"):
            return "a"
        if answer in ("", "d", "n", "no"):
            return "d"


class Permissions:
    """Authorize one tool call, prompting when the policy says ask."""

    def __init__(self, policy, path, state_dir=None, interactive=True,
                 prompt_fn=None, out=print):
        self.policy = policy
        self.path = path
        self.state_dir = state_dir
        self.interactive = interactive
        self.prompt_fn = prompt_fn or default_prompt
        self.out = out

    @property
    def rules(self):
        return self.policy["rules"]

    def verb_for(self, tool, arguments):
        argument = primary_arg(tool, arguments)
        for rule in self.rules:
            if rule_matches(rule, tool, argument):
                return rule["verb"], rule
        return DENY, None

    def authorize(self, tool, arguments):
        verb, rule = self.verb_for(tool, arguments)
        if verb == ALLOW:
            return Decision(True, ALLOW, rule, "matched %s" % describe(rule))
        if verb == DENY:
            return Decision(False, DENY, rule, "denied by %s" % describe(rule))
        if not self.interactive:
            return Decision(False, ASK, rule,
                            "non-interactive: ask treated as deny")
        candidate = derive_rule(tool, arguments)
        answer = self.prompt_fn("%s %s" % (tool, primary_arg(tool, arguments)), candidate)
        if answer == "a":
            self.rules.insert(0, candidate)
            write_policy(self.path, self.policy)
            if self.state_dir:
                mark_trusted(self.state_dir, self.path)
            return Decision(True, ASK, candidate, "always allowed: wrote %s" % describe(candidate))
        if answer == "y":
            return Decision(True, ASK, rule, "allowed once by the user")
        return Decision(False, ASK, rule, "denied by the user")
