"""Tests for check_title.py. Run: python scripts/test_check_title.py"""

import os
import subprocess
import sys
import unittest
from pathlib import Path

SCRIPT = Path(__file__).with_name("check_title.py")

REJECTED_TITLE = "Remove CODEOWNERS"
REJECTED_OUTPUT = """\
PR title: "Remove CODEOWNERS"
It does not start with a kind of change.
Start it with one of fix, feat, refactor, docs, chore, for example "chore: Remove CODEOWNERS".
Change it with: gh pr edit <number> --title "chore: ..."
"""


def run_check(title=None):
    """Run the script with PR_TITLE set to title, or unset when title is None."""
    env = {k: v for k, v in os.environ.items() if k != "PR_TITLE"}
    if title is not None:
        env["PR_TITLE"] = title
    return subprocess.run(
        [sys.executable, str(SCRIPT)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


class AcceptedTitles(unittest.TestCase):
    def test_each_kind(self):
        for kind in ("fix", "feat", "refactor", "docs", "chore"):
            with self.subTest(kind=kind):
                result = run_check(f"{kind}: Remove CODEOWNERS")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stderr, "")

    def test_scope(self):
        result = run_check("fix(hooks): Stop the hook loop")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_breaking_mark(self):
        for title in ("feat!: Drop Python 3.9", "feat(api)!: Drop Python 3.9"):
            with self.subTest(title=title):
                result = run_check(title)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_several_spaces_after_colon(self):
        result = run_check("docs:  Explain the gate")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_shell_text_in_title_is_not_run(self):
        title = "fix: $(whoami) \"quoted\" 'single' `id`"
        result = run_check(title)
        self.assertEqual(result.returncode, 0, result.stderr)


class RejectedTitles(unittest.TestCase):
    def test_missing_colon(self):
        result = run_check("fix Remove CODEOWNERS")
        self.assertEqual(result.returncode, 1)
        self.assertIn('PR title: "fix Remove CODEOWNERS"', result.stderr)

    def test_missing_space_after_colon(self):
        result = run_check("fix:Remove CODEOWNERS")
        self.assertEqual(result.returncode, 1)

    def test_unknown_kind_prints_exact_message(self):
        result = run_check(REJECTED_TITLE)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stderr, REJECTED_OUTPUT)

    def test_other_kinds_and_case_are_rejected(self):
        for title in ("build: x", "ci: x", "Fix: x", "fixes: x", "fix(): x"):
            with self.subTest(title=title):
                self.assertEqual(run_check(title).returncode, 1)

    def test_empty_title(self):
        for title in ("", "   "):
            with self.subTest(title=title):
                result = run_check(title)
                self.assertEqual(result.returncode, 1)
                self.assertIn("was not passed in", result.stderr)

    def test_missing_variable(self):
        result = run_check(None)
        self.assertEqual(result.returncode, 1)
        self.assertIn("was not passed in", result.stderr)

    def test_shell_text_in_rejected_title_is_printed_literally(self):
        result = run_check('Run $(whoami) "x"')
        self.assertEqual(result.returncode, 1)
        self.assertIn('PR title: "Run $(whoami) "x""', result.stderr)
        self.assertIn('for example "chore: Run $(whoami) "x"".', result.stderr)


if __name__ == "__main__":
    unittest.main()
