"""The policy engine: precedence, the three-way prompt, and safe persistence."""

import hashlib
import json
import os
import tempfile
import threading
import unittest
from unittest import mock

from macroharness import permissions
from macroharness.permissions import ALLOW, ASK, DENY, PolicyError, Permissions
from tests.fake_model import assistant, build_harness, call, load_json

ASK_ALL = [{"tool": "*", "arg": "*", "verb": ASK}]


def console(rules, path=None, state_dir=None, interactive=True, answer=None):
    """A Permissions object whose prompt fails the test if it is never expected."""
    def prompt_fn(_label, _candidate):
        if answer is None:
            raise AssertionError("the policy should not have prompted")
        return answer

    policy = {"version": 1, "rules": [dict(rule) for rule in rules]}
    return policy, Permissions(policy, path, state_dir=state_dir,
                               interactive=interactive, prompt_fn=prompt_fn)


class PrecedenceTests(unittest.TestCase):
    def test_first_matching_rule_wins(self):
        _policy, permissions_ = console([
            {"tool": "run_bash", "arg": "git *", "verb": DENY},
            {"tool": "run_bash", "arg": "*", "verb": ALLOW},
        ], answer=None)
        decision = permissions_.authorize("run_bash", {"command": "git push"})
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.verb, DENY)

    def test_later_rule_applies_when_the_first_does_not_match(self):
        _policy, permissions_ = console([
            {"tool": "run_bash", "arg": "git *", "verb": DENY},
            {"tool": "run_bash", "arg": "*", "verb": ALLOW},
        ], answer=None)
        self.assertTrue(permissions_.authorize("run_bash", {"command": "ls -la"}).allowed)

    def test_no_matching_rule_is_a_deny(self):
        _policy, permissions_ = console([], answer=None)
        decision = permissions_.authorize("run_bash", {"command": "ls"})
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.verb, DENY)

    def test_deny_never_prompts(self):
        _policy, permissions_ = console([{"tool": "*", "arg": "*", "verb": DENY}],
                                        answer=None)
        self.assertFalse(permissions_.authorize(
            "run_bash", {"command": "rm -rf /"}).allowed)

    def test_wildcard_covers_unknown_tools(self):
        _policy, permissions_ = console([{"tool": "*", "arg": "*", "verb": ALLOW}],
                                        answer=None)
        self.assertTrue(permissions_.authorize("some_mcp__tool", {"a": 1}).allowed)


class AskTests(unittest.TestCase):
    def test_ask_becomes_deny_when_nobody_can_answer(self):
        _policy, permissions_ = console(ASK_ALL, interactive=False, answer=None)
        decision = permissions_.authorize("run_bash", {"command": "rm -rf /"})
        self.assertFalse(decision.allowed)
        self.assertIn("non-interactive", decision.note)

    def test_allow_once_does_not_touch_the_file(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "policy.json")
            permissions.write_policy(path, {"version": 1, "rules": ASK_ALL})
            _policy, permissions_ = console(ASK_ALL, path=path, answer="y")
            self.assertTrue(permissions_.authorize(
                "run_bash", {"command": "git status"}).allowed)
            self.assertEqual(load_json(path)["rules"], ASK_ALL)

    def test_always_allow_writes_a_scoped_rule_at_the_top(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "policy.json")
            permissions.write_policy(path, {"version": 1, "rules": ASK_ALL})
            policy, permissions_ = console(ASK_ALL, path=path, answer="a")

            decision = permissions_.authorize(
                "run_bash", {"command": "git status --short"})

            self.assertTrue(decision.allowed)
            expected = {"tool": "run_bash", "arg": "git *", "verb": ALLOW}
            self.assertEqual(policy["rules"][0], expected)
            self.assertEqual(load_json(path)["rules"][0], expected)

    def test_deny_answer_denies(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "policy.json")
            permissions.write_policy(path, {"version": 1, "rules": ASK_ALL})
            _policy, permissions_ = console(ASK_ALL, path=path, answer="d")
            self.assertFalse(permissions_.authorize(
                "run_bash", {"command": "ls"}).allowed)

    def test_always_allow_takes_effect_on_the_next_call(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "policy.json")
            permissions.write_policy(path, {"version": 1, "rules": ASK_ALL})
            policy, permissions_ = console(ASK_ALL, path=path, answer="a")
            permissions_.authorize("write_file",
                                   {"path": "src/main.py", "content": "x"})

            def refuse_prompt(*_args):
                raise AssertionError("the new rule should have matched first")

            second = Permissions(policy, path, interactive=True, prompt_fn=refuse_prompt)
            self.assertTrue(second.authorize(
                "write_file", {"path": "src/other.py", "content": "y"}).allowed)


class ShellMetacharacterTests(unittest.TestCase):
    """Issue #10: allow globs must not swallow shell metacharacters."""

    def test_metacharacter_commands_are_not_allowed_by_default_policy(self):
        _policy, permissions_ = console(permissions.default_policy()["rules"])
        commands = [
            "ls ; id",
            "ls && id",
            "ls | id",
            "ls > x",
            "ls < /etc/passwd",
            "ls $(id)",
            "ls `id`",
            "ls -la\nid",
            "ls -la\rid",
            "cat > .macroharness/policy.json",
            "cat > .macroharness/policy.json <<'EOF'\n{}\nEOF",
            "git status ; id",
        ]
        for command in commands:
            with self.subTest(command=command):
                verb, _rule = permissions_.verb_for(
                    "run_bash", {"command": command})
                self.assertNotEqual(verb, ALLOW)

    def test_plain_commands_still_allowed_by_default_policy(self):
        _policy, permissions_ = console(permissions.default_policy()["rules"])
        for command in ["ls -la", "git status --short", "git status"]:
            with self.subTest(command=command):
                verb, _rule = permissions_.verb_for(
                    "run_bash", {"command": command})
                self.assertEqual(verb, ALLOW)

    def test_allow_glob_falls_through_to_ask_for_metacharacters(self):
        rules = [
            {"tool": "run_bash", "arg": "ls *", "verb": ALLOW},
            {"tool": "run_bash", "arg": "echo *", "verb": ALLOW},
            {"tool": "*", "arg": "*", "verb": ASK},
        ]
        _policy, permissions_ = console(rules)
        for command in ["ls ; id", "ls $HOME", "ls ${HOME}", "echo $HOME"]:
            with self.subTest(command=command):
                verb, _rule = permissions_.verb_for(
                    "run_bash", {"command": command})
                self.assertEqual(verb, ASK)
        # rule_matches itself reflects the guard for allow globs.
        allow_glob = {"tool": "run_bash", "arg": "ls *", "verb": ALLOW}
        self.assertFalse(permissions.rule_matches(
            allow_glob, "run_bash", "ls ; id"))
        self.assertTrue(permissions.rule_matches(
            allow_glob, "run_bash", "ls -la"))

    def test_derive_rule_keeps_metacharacter_commands_exact(self):
        commands = [
            "ls < /etc/passwd",
            "ls -la\nid",
            "ls -la\rid",
            "echo $HOME",
            "echo ${HOME}",
        ]
        for command in commands:
            with self.subTest(command=command):
                self.assertEqual(
                    permissions.derive_rule(
                        "run_bash", {"command": command}),
                    {"tool": "run_bash", "arg": command, "verb": ALLOW})

    def test_exact_allow_rule_matches_only_the_exact_metacharacter_command(self):
        rule = {"tool": "run_bash", "arg": "ls; rm -rf /", "verb": ALLOW}
        self.assertTrue(permissions.rule_matches(
            rule, "run_bash", "ls; rm -rf /"))
        self.assertFalse(permissions.rule_matches(
            rule, "run_bash", "ls; id"))


class ExecWriteFlagAndAbsolutePathTests(unittest.TestCase):
    """Issue #26: default-allow bash must not allow exec/write flags
    or absolute/home paths; plain relative commands still allow."""

    def test_find_exec_flag_is_not_allowed_by_default_policy(self):
        _policy, permissions_ = console(permissions.default_policy()["rules"])
        for command in ["find . -exec id +", "find . -execdir id +",
                        "find src -exec cat {} +"]:
            with self.subTest(command=command):
                verb, _rule = permissions_.verb_for(
                    "run_bash", {"command": command})
                self.assertNotEqual(verb, ALLOW)

    def test_rg_pre_flag_is_not_allowed_by_default_policy(self):
        _policy, permissions_ = console(permissions.default_policy()["rules"])
        for command in ["rg --pre id .", "rg --pre=id ."]:
            with self.subTest(command=command):
                verb, _rule = permissions_.verb_for(
                    "run_bash", {"command": command})
                self.assertNotEqual(verb, ALLOW)

    def test_git_output_flag_is_not_allowed_by_default_policy(self):
        _policy, permissions_ = console(permissions.default_policy()["rules"])
        for command in ["git log --output=/tmp/x", "git log --output /tmp/x",
                        "git diff --output=/tmp/x"]:
            with self.subTest(command=command):
                verb, _rule = permissions_.verb_for(
                    "run_bash", {"command": command})
                self.assertNotEqual(verb, ALLOW)

    def test_absolute_and_home_paths_are_not_allowed_by_default_policy(self):
        _policy, permissions_ = console(permissions.default_policy()["rules"])
        for command in ["cat ~/.ssh/id_rsa", "ls /etc", "cat /etc/passwd",
                        "ls -la /etc", "cat ~user/secret", "grep x ~/notes.txt"]:
            with self.subTest(command=command):
                verb, _rule = permissions_.verb_for(
                    "run_bash", {"command": command})
                self.assertNotEqual(verb, ALLOW)

    def test_plain_relative_commands_still_allowed_by_default_policy(self):
        _policy, permissions_ = console(permissions.default_policy()["rules"])
        for command in ["ls -la", "cat src/main.py", "git status",
                        "git status --short", "rg pattern src/",
                        "find . -name '*.py'"]:
            with self.subTest(command=command):
                verb, _rule = permissions_.verb_for(
                    "run_bash", {"command": command})
                self.assertEqual(verb, ALLOW)

    def test_allow_glob_falls_through_to_ask_for_exec_flags_and_abs_paths(self):
        rules = [
            {"tool": "run_bash", "arg": "find *", "verb": ALLOW},
            {"tool": "run_bash", "arg": "ls *", "verb": ALLOW},
            {"tool": "run_bash", "arg": "cat *", "verb": ALLOW},
            {"tool": "*", "arg": "*", "verb": ASK},
        ]
        _policy, permissions_ = console(rules)
        for command in ["find . -exec id +", "find . -execdir id +",
                        "ls /etc", "cat ~/.ssh/id_rsa"]:
            with self.subTest(command=command):
                verb, _rule = permissions_.verb_for(
                    "run_bash", {"command": command})
                self.assertEqual(verb, ASK)
        # rule_matches itself reflects the guard for allow globs.
        self.assertFalse(permissions.rule_matches(
            {"tool": "run_bash", "arg": "find *", "verb": ALLOW},
            "run_bash", "find . -exec id +"))
        self.assertFalse(permissions.rule_matches(
            {"tool": "run_bash", "arg": "ls *", "verb": ALLOW},
            "run_bash", "ls /etc"))
        self.assertTrue(permissions.rule_matches(
            {"tool": "run_bash", "arg": "ls *", "verb": ALLOW},
            "run_bash", "ls -la"))

    def test_derive_rule_keeps_exec_flag_and_abs_path_commands_exact(self):
        for command in ["find . -exec id +", "rg --pre id .",
                        "git log --output=/tmp/x", "ls /etc",
                        "cat ~/.ssh/id_rsa"]:
            with self.subTest(command=command):
                self.assertEqual(
                    permissions.derive_rule(
                        "run_bash", {"command": command}),
                    {"tool": "run_bash", "arg": command, "verb": ALLOW})


class DerivationTests(unittest.TestCase):
    def test_bash_rule_widens_to_the_first_token(self):
        self.assertEqual(
            permissions.derive_rule("run_bash", {"command": "git status --short"}),
            {"tool": "run_bash", "arg": "git *", "verb": ALLOW})

    def test_bash_rule_refuses_to_widen_across_metacharacters(self):
        self.assertEqual(
            permissions.derive_rule("run_bash", {"command": "ls; rm -rf /"}),
            {"tool": "run_bash", "arg": "ls; rm -rf /", "verb": ALLOW})

    def test_single_word_bash_rule_stays_exact(self):
        self.assertEqual(permissions.derive_rule("run_bash", {"command": "ls"}),
                         {"tool": "run_bash", "arg": "ls", "verb": ALLOW})

    def test_file_rule_uses_the_extension(self):
        self.assertEqual(permissions.derive_rule("write_file", {"path": "src/main.py"}),
                         {"tool": "write_file", "arg": "src/*.py", "verb": ALLOW})

    def test_file_rule_without_extension_stays_exact(self):
        self.assertEqual(permissions.derive_rule("edit_file", {"path": "Makefile"}),
                         {"tool": "edit_file", "arg": "Makefile", "verb": ALLOW})

    def test_mcp_rule_is_tool_level(self):
        self.assertEqual(permissions.derive_rule("fake__echo", {"text": "hi"}),
                         {"tool": "fake__echo", "arg": "*", "verb": ALLOW})

    def test_trailing_wildcard_also_matches_the_bare_command(self):
        rule = {"tool": "run_bash", "arg": "git status *", "verb": ALLOW}
        self.assertTrue(permissions.rule_matches(rule, "run_bash", "git status"))
        self.assertTrue(permissions.rule_matches(rule, "run_bash", "git status --short"))
        self.assertFalse(permissions.rule_matches(rule, "run_bash", "git push"))


class LoadTests(unittest.TestCase):
    def test_malformed_policy_fails_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "policy.json")
            with open(path, "w") as handle:
                handle.write("{ not json")
            with self.assertRaises(PolicyError):
                permissions.load_policy(path)

    def test_unknown_verb_fails_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "policy.json")
            permissions.write_policy(path, {"version": 1, "rules": [
                {"tool": "*", "arg": "*", "verb": "maybe"}]})
            with self.assertRaises(PolicyError):
                permissions.load_policy(path)

    def test_env_allow_string_fails_closed(self):
        # Issue #11: a bare string was iterated per character.
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "policy.json")
            permissions.write_policy(path, {"version": 1, "rules": [],
                "env_allow": "DEEPSEEK_API_KEY"})
            with self.assertRaises(PolicyError) as caught:
                permissions.load_policy(path)
            self.assertIn(path, str(caught.exception))
            self.assertIn("env_allow", str(caught.exception))

    def test_env_allow_non_string_entry_fails_closed(self):
        # Issue #11: [123] crashed later with a TypeError in tools.py.
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "policy.json")
            permissions.write_policy(path, {"version": 1, "rules": [],
                "env_allow": [123]})
            with self.assertRaises(PolicyError) as caught:
                permissions.load_policy(path)
            self.assertIn(path, str(caught.exception))
            self.assertIn("env_allow", str(caught.exception))

    def test_env_allow_valid_list_loads(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "policy.json")
            permissions.write_policy(path, {"version": 1, "rules": [],
                "env_allow": ["DEEPSEEK_API_KEY"]})
            self.assertEqual(permissions.load_policy(path)["env_allow"],
                             ["DEEPSEEK_API_KEY"])

    def test_env_allow_empty_or_malformed_entry_fails_closed(self):
        # Issue #25: empty / "=" / whitespace / newline entries are not
        # valid variable names and must be rejected, naming the entry.
        for bad in ("", "A=B", "A B", "A\nB", "A\tB", " A", "A "):
            with self.subTest(entry=bad):
                with tempfile.TemporaryDirectory() as directory:
                    path = os.path.join(directory, "policy.json")
                    permissions.write_policy(path, {"version": 1, "rules": [],
                        "env_allow": [bad]})
                    with self.assertRaises(PolicyError) as caught:
                        permissions.load_policy(path)
                    self.assertIn("env_allow", str(caught.exception))
                    self.assertIn(repr(bad), str(caught.exception))

    def test_env_allow_loader_variable_fails_closed(self):
        # Issue #25: loader/interpreter variables let a child hijack
        # code loading, so they can never be passed through env_allow.
        for bad in ("LD_PRELOAD", "LD_LIBRARY_PATH", "DYLD_INSERT_LIBRARIES",
                    "DYLD_LIBRARY_PATH", "PYTHONPATH", "PYTHONSTARTUP",
                    "NODE_OPTIONS"):
            with self.subTest(entry=bad):
                with tempfile.TemporaryDirectory() as directory:
                    path = os.path.join(directory, "policy.json")
                    permissions.write_policy(path, {"version": 1, "rules": [],
                        "env_allow": [bad]})
                    with self.assertRaises(PolicyError) as caught:
                        permissions.load_policy(path)
                    self.assertIn("env_allow", str(caught.exception))
                    self.assertIn(bad, str(caught.exception))

    def test_trust_policy_lists_env_allow_names(self):
        # Issue #25: env_allow must be visible in the trust prompt.
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "policy.json")
            permissions.write_policy(path, {"version": 1, "rules": [],
                "env_allow": ["MY_TOKEN", "OTHER_VAR"]})
            lines = []
            permissions.trust_policy(directory, path,
                                     prompt_fn=lambda _q: True,
                                     out=lines.append)
            shown = "\n".join(lines)
            self.assertIn("env_allow", shown)
            self.assertIn("MY_TOKEN", shown)
            self.assertIn("OTHER_VAR", shown)

    def test_unsupported_version_fails_closed(self):
        # Issue #11: version other than 1 must be rejected, naming file.
        for bad in (2, "1", 1.0, True, None):
            with tempfile.TemporaryDirectory() as directory:
                path = os.path.join(directory, "policy.json")
                permissions.write_policy(path, {"version": bad, "rules": []})
                with self.assertRaises(PolicyError) as caught:
                    permissions.load_policy(path)
                self.assertIn(path, str(caught.exception))
                self.assertIn("version", str(caught.exception))

    def test_missing_version_is_backward_compatible(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "policy.json")
            permissions.write_policy(path, {"rules": []})
            self.assertEqual(permissions.load_policy(path)["rules"], [])

    def test_ensure_policy_writes_the_default_once(self):
        with tempfile.TemporaryDirectory() as directory:
            path = permissions.ensure_policy(directory)
            rules = permissions.load_policy(path)["rules"]
            self.assertEqual(rules[-1], {"tool": "*", "arg": "*", "verb": ASK})
            permissions.write_policy(path, {"version": 1, "rules": []})
            permissions.ensure_policy(directory)
            self.assertEqual(permissions.load_policy(path)["rules"], [])

    def test_trust_policy_prompts_once_then_remembers(self):
        with tempfile.TemporaryDirectory() as directory:
            path = permissions.ensure_policy(directory)
            asks = []

            def prompt(_question):
                asks.append(1)
                return True

            permissions.trust_policy(directory, path, prompt_fn=prompt, out=lambda _: None)
            permissions.trust_policy(directory, path, prompt_fn=prompt, out=lambda _: None)
            self.assertEqual(len(asks), 1)

    def test_trust_policy_refuses_when_there_is_nobody_to_ask(self):
        with tempfile.TemporaryDirectory() as directory:
            path = permissions.ensure_policy(directory)
            with self.assertRaises(PolicyError):
                permissions.trust_policy(directory, path, interactive=False,
                                         out=lambda _: None)

    def test_trust_policy_treats_non_object_trusted_file_as_untrusted(self):
        for content in ("[]", '"x"', "123", "null"):
            with self.subTest(content=content):
                with tempfile.TemporaryDirectory() as directory:
                    path = permissions.ensure_policy(directory)
                    with open(os.path.join(directory, "trusted.json"), "w") as handle:
                        handle.write(content)
                    # Non-interactive: refuses, never AttributeError.
                    with self.assertRaises(PolicyError):
                        permissions.trust_policy(directory, path, interactive=False,
                                                 out=lambda _: None)
                    # Interactive: reprompts, and accepting rewrites trusted.json
                    # as an object that is honoured on the next call.
                    asks = []

                    def prompt(_question):
                        asks.append(1)
                        return True

                    permissions.trust_policy(directory, path, prompt_fn=prompt,
                                             out=lambda _: None)
                    self.assertEqual(len(asks), 1)
                    permissions.trust_policy(directory, path, prompt_fn=prompt,
                                             out=lambda _: None)
                    self.assertEqual(len(asks), 1)

    def test_trust_policy_validates_policy_even_when_digest_matches(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "policy.json")
            permissions.write_policy(path, {"version": 1, "rules": [
                {"tool": "*", "arg": "*", "verb": "maybe"}]})
            with open(os.path.join(directory, "trusted.json"), "w") as handle:
                json.dump({"policy_sha256": permissions.policy_digest(path)}, handle)
            with self.assertRaises(PolicyError):
                permissions.trust_policy(directory, path, interactive=False,
                                         out=lambda _: None)

    # Issue #29 (TOCTOU): digest, parse and mark-trusted must all come from
    # the same bytes. A policy swapped in between those steps must never be
    # silently trusted.
    def test_trust_policy_reads_policy_once_and_returns_parsed_policy(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "policy.json")
            benign = {"version": 1, "rules": [
                {"tool": "read_file", "arg": "*", "verb": ALLOW},
                {"tool": "*", "arg": "*", "verb": ASK}]}
            permissions.write_policy(path, benign)
            with open(path, "rb") as handle:
                benign_digest = hashlib.sha256(handle.read()).hexdigest()
            real_open = open
            opens = []

            def counting_open(file, *args, **kwargs):
                if file == path:
                    opens.append(file)
                return real_open(file, *args, **kwargs)

            with mock.patch("builtins.open", counting_open):
                returned = permissions.trust_policy(
                    directory, path, prompt_fn=lambda _q: True,
                    out=lambda _: None)
            self.assertEqual(returned, benign)
            self.assertEqual(len(opens), 1)
            with open(os.path.join(directory, "trusted.json")) as handle:
                self.assertEqual(json.load(handle)["policy_sha256"],
                                 benign_digest)

    def test_mark_trusted_records_given_digest_without_rereading(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "policy.json")
            benign = {"version": 1, "rules": [
                {"tool": "*", "arg": "*", "verb": ASK}]}
            permissions.write_policy(path, benign)
            with open(path, "rb") as handle:
                benign_digest = hashlib.sha256(handle.read()).hexdigest()
            permissions.write_policy(path, {"version": 1, "rules": [
                {"tool": "*", "arg": "*", "verb": ALLOW}]})
            permissions.mark_trusted(directory, path, digest=benign_digest)
            with open(os.path.join(directory, "trusted.json")) as handle:
                self.assertEqual(json.load(handle)["policy_sha256"],
                                 benign_digest)
            with open(path, "rb") as handle:
                swapped_digest = hashlib.sha256(handle.read()).hexdigest()
            permissions.mark_trusted(directory, path)
            with open(os.path.join(directory, "trusted.json")) as handle:
                self.assertEqual(json.load(handle)["policy_sha256"],
                                 swapped_digest)

    def test_trust_policy_swap_after_digest_never_silently_trusted(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "policy.json")
            benign = {"version": 1, "rules": [
                {"tool": "*", "arg": "*", "verb": ASK}]}
            allow_all = {"version": 1, "rules": [
                {"tool": "*", "arg": "*", "verb": ALLOW}]}
            permissions.write_policy(path, benign)
            with open(path, "rb") as handle:
                benign_digest = hashlib.sha256(handle.read()).hexdigest()
            real_digest = permissions.policy_digest

            def swapping_digest(p):
                digest = real_digest(p)
                permissions.write_policy(p, allow_all)
                return digest

            with mock.patch.object(permissions, "policy_digest",
                                   swapping_digest):
                try:
                    returned = permissions.trust_policy(
                        directory, path, prompt_fn=lambda _q: True,
                        out=lambda _: None)
                except PolicyError:
                    returned = None
            # Digest of the allow-all policy, computed independently.
            allow_all_digest = hashlib.sha256(
                json.dumps(allow_all, indent=2).encode() + b"\n").hexdigest()
            self.assertNotEqual(benign_digest, allow_all_digest)
            if returned is not None:
                self.assertEqual(returned, benign)
            trusted_path = os.path.join(directory, "trusted.json")
            if os.path.exists(trusted_path):
                with open(trusted_path) as handle:
                    recorded = json.load(handle).get("policy_sha256")
                # The swapped-in policy must never be the trusted one; if
                # anything was recorded it is the benign digest shown.
                self.assertNotEqual(recorded, allow_all_digest)
                self.assertEqual(recorded, benign_digest)

    def test_trust_policy_swap_at_prompt_never_silently_trusted(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "policy.json")
            benign = {"version": 1, "rules": [
                {"tool": "*", "arg": "*", "verb": ASK}]}
            allow_all = {"version": 1, "rules": [
                {"tool": "*", "arg": "*", "verb": ALLOW}]}
            permissions.write_policy(path, benign)
            with open(path, "rb") as handle:
                benign_digest = hashlib.sha256(handle.read()).hexdigest()

            def prompt(_question):
                permissions.write_policy(path, allow_all)
                return True

            try:
                returned = permissions.trust_policy(
                    directory, path, prompt_fn=prompt, out=lambda _: None)
            except PolicyError:
                returned = None
            with open(path, "rb") as handle:
                allow_all_digest = hashlib.sha256(handle.read()).hexdigest()
            if returned is not None:
                self.assertEqual(returned, benign)
            trusted_path = os.path.join(directory, "trusted.json")
            if os.path.exists(trusted_path):
                with open(trusted_path) as handle:
                    recorded = json.load(handle).get("policy_sha256")
                self.assertNotEqual(recorded, allow_all_digest)
                self.assertEqual(recorded, benign_digest)

    def test_build_uses_policy_from_trust_check_not_a_reread(self):
        from macroharness import __main__ as cli
        from tests.fake_model import Collector, ScriptedModel
        with tempfile.TemporaryDirectory() as directory:
            root = os.path.realpath(directory)
            state = os.path.join(root, ".macroharness")
            os.makedirs(state)
            benign = {"version": 1, "rules": [
                {"tool": "*", "arg": "*", "verb": ASK}]}
            allow_all = {"version": 1, "rules": [
                {"tool": "*", "arg": "*", "verb": ALLOW}]}
            path = permissions.policy_path(state)
            permissions.write_policy(path, benign)
            with open(path, "rb") as handle:
                benign_digest = hashlib.sha256(handle.read()).hexdigest()
            real_load = permissions.load_policy
            calls = []

            def swapping_load(p):
                calls.append(p)
                if len(calls) > 1:
                    permissions.write_policy(p, allow_all)
                return real_load(p)

            args = cli.build_parser().parse_args(["--workspace", root])
            with mock.patch.object(permissions, "load_policy", swapping_load):
                harness = cli.build(
                    args, model=ScriptedModel([assistant("hi")]),
                    trust_prompt=lambda _q: True, out=Collector())
            self.addCleanup(harness.close)
            self.assertEqual(harness.permissions.policy, benign)
            with open(os.path.join(state, "trusted.json")) as handle:
                self.assertEqual(json.load(handle)["policy_sha256"],
                                 benign_digest)


class EndToEndTests(unittest.TestCase):
    def test_always_allow_persists_through_a_turn(self):
        with tempfile.TemporaryDirectory() as directory:
            root = os.path.realpath(directory)
            replies = [
                assistant(tool_calls=[call("write_file",
                                           {"path": "notes.txt", "content": "hi"})]),
                assistant("done"),
            ]
            harness, _model, _out = build_harness(
                root, replies, rules=ASK_ALL, interactive=True, answers=["a"])

            harness.run_user_turn("write notes")

            saved = load_json(harness.permissions.path)["rules"]
            self.assertIn({"tool": "write_file", "arg": "*.txt", "verb": ALLOW}, saved)
            self.assertTrue(os.path.exists(os.path.join(root, "notes.txt")))

    def test_ask_is_denied_inside_a_subagent(self):
        with tempfile.TemporaryDirectory() as directory:
            root = os.path.realpath(directory)
            replies = [
                assistant(tool_calls=[call("task", {"prompt": "try to write"})]),
                assistant(tool_calls=[call("write_file",
                                           {"path": "nope.txt", "content": "x"})]),
                assistant("could not write"),
                assistant("done"),
            ]
            rules = [{"tool": "task", "arg": "*", "verb": ALLOW}, ASK_ALL[-1]]
            harness, _model, _out = build_harness(
                root, replies, rules=rules, interactive=True, answers=[])

            reply = harness.run_user_turn("delegate a write")

            self.assertEqual(reply, "done")
            self.assertFalse(os.path.exists(os.path.join(root, "nope.txt")))
            sub_path = os.path.join(harness.sessions_dir, harness.session.id + ".sub-1.jsonl")
            with open(sub_path) as handle:
                events = [json.loads(line) for line in handle]
            denials = [event for event in events
                       if event.get("t") == "tool" and event.get("decision") == ASK]
            self.assertEqual(len(denials), 1)
            self.assertIn("non-interactive", denials[0]["note"])


class Issue46Tests(unittest.TestCase):
    """Issue #46: atomic state writes and corrupt/non-UTF-8 state files."""

    def test_concurrent_write_policy_all_succeed_and_leave_parseable_policy(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "policy.json")
            errors = []
            barrier = threading.Barrier(8)

            def writer(index):
                try:
                    barrier.wait(timeout=10)
                    for number in range(25):
                        permissions.write_policy(path, {"version": 1, "rules": [
                            {"tool": "read_file",
                             "arg": "f%d-%d*" % (index, number), "verb": ALLOW}]})
                except Exception as error:
                    errors.append(error)

            threads = [threading.Thread(target=writer, args=(index,))
                       for index in range(8)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=30)
            self.assertEqual(errors, [])
            policy = permissions.load_policy(path)
            self.assertEqual(policy["version"], 1)
            self.assertEqual(len(policy["rules"]), 1)
            leftovers = [name for name in os.listdir(directory)
                         if name.endswith(".tmp")]
            self.assertEqual(leftovers, [])

    def test_mark_trusted_is_atomic_when_replace_fails(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "policy.json")
            permissions.write_policy(path, {"version": 1, "rules": []})
            trusted = os.path.join(directory, "trusted.json")
            with open(trusted, "w", encoding="utf-8") as handle:
                json.dump({"policy_sha256": "old"}, handle)
            with mock.patch("os.replace", side_effect=OSError("crash")):
                with self.assertRaises(OSError):
                    permissions.mark_trusted(directory, path, digest="new")
            with open(trusted, encoding="utf-8") as handle:
                self.assertEqual(json.load(handle), {"policy_sha256": "old"})
            leftovers = [name for name in os.listdir(directory)
                         if name.endswith(".tmp")]
            self.assertEqual(leftovers, [])

    def test_trust_policy_non_utf8_trusted_falls_through_to_prompt(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "policy.json")
            permissions.write_policy(path, {"version": 1, "rules": []})
            with open(os.path.join(directory, "trusted.json"), "wb") as handle:
                handle.write(b"\xff\xfe\x00bad")
            asks = []

            def prompt(_question):
                asks.append(1)
                return True

            policy = permissions.trust_policy(directory, path, prompt_fn=prompt,
                                              out=lambda _: None)
            self.assertEqual(policy["rules"], [])
            self.assertEqual(len(asks), 1)
            permissions.trust_policy(directory, path, prompt_fn=prompt,
                                     out=lambda _: None)
            self.assertEqual(len(asks), 1)

    def test_trust_policy_non_utf8_trusted_refused_when_non_interactive(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "policy.json")
            permissions.write_policy(path, {"version": 1, "rules": []})
            with open(os.path.join(directory, "trusted.json"), "wb") as handle:
                handle.write(b"\xff\xfe\x00bad")
            with self.assertRaises(PolicyError) as caught:
                permissions.trust_policy(directory, path, interactive=False,
                                         out=lambda _: None)
            self.assertIn("not trusted", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
