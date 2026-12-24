"""README claims must match the code: policy snippet, events, meta commands."""

import json
import re
import unittest
from pathlib import Path

from macroharness.permissions import default_policy

README = Path(__file__).resolve().parent.parent / "README.md"


def readme_text():
    return README.read_text(encoding="utf-8")


def policy_snippet():
    match = re.search(r"```json\n(.*?)```", readme_text(), re.DOTALL)
    if match is None:
        raise AssertionError("README has no ```json policy snippet")
    return match.group(1)


class ReadmePolicyTests(unittest.TestCase):
    def test_readme_policy_snippet_equals_default_policy(self):
        self.assertEqual(json.loads(policy_snippet()), default_policy())

    def test_readme_policy_snippet_is_exactly_json_dumps_of_default(self):
        self.assertEqual(policy_snippet().strip(),
                         json.dumps(default_policy(), indent=2))


class ReadmeSessionEventTests(unittest.TestCase):
    def test_session_event_list_matches_emitted_types_without_rule(self):
        text = readme_text()
        start = text.index("Session events are typed:")
        chunk = text[start:text.index("\n\n", start)]
        self.assertNotIn("`rule`", chunk)
        for kind in ("system", "user", "assistant", "tool", "compact", "budget"):
            self.assertIn("`%s`" % kind, chunk)


class ReadmeMetaCommandTests(unittest.TestCase):
    def test_quit_is_documented_in_meta_commands_table(self):
        text = readme_text()
        section = text[text.index("## Meta commands"):text.index("## Tests")]
        self.assertIn("/quit", section)
        self.assertIn("/exit", section)

    def test_env_allow_is_documented(self):
        self.assertIn("env_allow", readme_text())


if __name__ == "__main__":
    unittest.main()
