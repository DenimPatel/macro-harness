"""README claims must match the code: policy snippet, events, meta commands."""

import json
import re
import sys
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


class ReadmeAnatomyTests(unittest.TestCase):
    """Anatomy line counts must stay within tolerance of ``wc -l``.

    Tolerance: +/-10% of the actual count, or +/-15 lines, whichever
    is larger (the line floor keeps tiny modules from flapping).
    """

    TOLERANCE_FRACTION = 0.10
    TOLERANCE_LINES = 15

    def anatomy_rows(self):
        text = readme_text()
        section = text[text.index("## Anatomy"):text.index("## ", text.index("## Anatomy") + 1)]
        rows = re.findall(r"^\| `([^`]+)` \| ~(\d+) \|", section, re.MULTILINE)
        self.assertTrue(rows, "README Anatomy table has no parseable rows")
        return [(name, int(claimed)) for name, claimed in rows]

    def test_anatomy_line_counts_match_wc_l_within_tolerance(self):
        package = README.parent / "macroharness"
        for name, claimed in self.anatomy_rows():
            path = package / name
            self.assertTrue(path.is_file(), "Anatomy row for missing module %s" % name)
            actual = path.read_bytes().count(b"\n")  # wc -l counts newlines
            tolerance = max(self.TOLERANCE_LINES, self.TOLERANCE_FRACTION * actual)
            self.assertLessEqual(
                abs(claimed - actual), tolerance,
                "%s: README claims ~%d lines, wc -l says %d (tolerance +/-%.0f)"
                % (name, claimed, actual, tolerance))

    def test_anatomy_table_lists_every_package_module(self):
        package = README.parent / "macroharness"
        expected = {path.name for path in package.glob("*.py")
                    if path.name != "__init__.py"}
        self.assertEqual({name for name, _ in self.anatomy_rows()}, expected)


class ReadmeTestCountTests(unittest.TestCase):
    def test_readme_test_count_matches_discovered_suite(self):
        text = readme_text()
        cover = re.search(r"(\d+) tests cover:", text)
        more = re.search(r"(\d+) more tests in `tests/test_readme\.py`", text)
        total = re.search(r"\((\d+) total\)", text)
        self.assertIsNotNone(cover, "README does not state how many tests cover the code")
        self.assertIsNotNone(more, "README does not state the test_readme.py count")
        self.assertIsNotNone(total, "README does not state the total test count")
        readme_count = unittest.TestLoader().loadTestsFromModule(
            sys.modules[__name__]).countTestCases()
        suite = unittest.TestLoader().discover(
            start_dir=str(README.parent / "tests"),
            top_level_dir=str(README.parent))
        discovered = suite.countTestCases()
        self.assertEqual(int(more.group(1)), readme_count)
        self.assertEqual(int(total.group(1)), discovered)
        self.assertEqual(int(cover.group(1)), discovered - readme_count)


if __name__ == "__main__":
    unittest.main()
