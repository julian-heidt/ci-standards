"""Tests for check_title.py. Run: python scripts/test_check_title.py"""

import importlib.util
import os
import re
import subprocess
import sys
import unittest
from pathlib import Path

SCRIPT = Path(__file__).with_name("check_title.py")

REJECTED_TITLE = "Remove CODEOWNERS"
REJECTED_OUTPUT = """\
PR title: "Remove CODEOWNERS"
It does not start with a kind of change.
Start it with one of fix, feat, refactor, docs, chore, for example "fix: Remove CODEOWNERS".
Change it with: gh pr edit <number> --title "chore: ..."
Then push again, because a new title alone does not rerun this check. An empty commit is enough: git commit --allow-empty -m "chore: rerun checks"
"""


WORKFLOW = SCRIPT.parent.parent / ".github" / "workflows" / "baseline.yml"
STEP = "      - name: PR title names the kind of change"
RUN_INDENT = " " * 10
MESSAGE = re.compile(
    r"""^\s*(echo|printf) (["'])(?P<fmt>.*)\2(?: "\$PR_TITLE")? >&2$"""
)


def inline_step():
    """Read the inline step's run block from baseline.yml.

    Returns (pattern, messages before the pattern, messages after it). Each
    message is (command, format string) as written in the bash.
    """
    lines = WORKFLOW.read_text(encoding="utf-8").splitlines()
    run = lines.index("        run: |", lines.index(STEP))
    body = []
    for line in lines[run + 1 :]:
        if line.strip() and not line.startswith(RUN_INDENT):
            break
        body.append(line[len(RUN_INDENT) :])
    pattern = None
    empty, rejected = [], []
    for line in body:
        found = re.match(r"pattern='(.*)'$", line.strip())
        if found:
            pattern = found.group(1)
            continue
        found = MESSAGE.match(line)
        if found:
            message = (found.group(1), found.group("fmt"))
            (rejected if pattern is not None else empty).append(message)
    return pattern, empty, rejected


def render(message, title):
    """The text the bash message prints for a title, as the script should print it."""
    command, fmt = message
    if command == "printf":
        return fmt.replace("%s", title).replace("\\n", "\n")
    return fmt + "\n"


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
        for title in (
            "build: x",
            "ci: x",
            "Fix: x",
            "fixes: x",
            "fix(): x",
            "my fix: x",
        ):
            with self.subTest(title=title):
                self.assertEqual(run_check(title).returncode, 1)

    def test_non_breaking_space_only_title(self):
        result = run_check("\u00a0")
        self.assertEqual(result.returncode, 1)
        self.assertIn("does not start with a kind of change", result.stderr)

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
        self.assertIn('for example "fix: Run $(whoami) "x"".', result.stderr)


class InlineCopyMatchesScript(unittest.TestCase):
    """The step in baseline.yml repeats the rule. It must agree with check_title.py."""

    @classmethod
    def setUpClass(cls):
        # Loaded here, not at import time, so a missing check_title.py fails these
        # tests by name instead of crashing the whole file.
        spec = importlib.util.spec_from_file_location("check_title", SCRIPT)
        cls.check_title = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.check_title)

    def test_pattern_matches(self):
        pattern, _, _ = inline_step()
        script = self.check_title.PATTERN.pattern
        self.assertTrue(
            pattern.startswith("^"), f"inline pattern lost its anchor: {pattern}"
        )
        self.assertTrue(
            script.startswith("^"), f"script pattern lost its anchor: {script}"
        )
        inline = pattern[1:].replace("[^[:space:]]", r"\S")
        self.assertEqual(inline, script[1:].replace("(?:", "("))

    def test_empty_title_message_matches(self):
        _, empty, _ = inline_step()
        expected = "".join(render(m, "") for m in empty)
        self.assertEqual(run_check("").stderr, expected)

    def test_rejected_title_messages_match(self):
        _, _, rejected = inline_step()
        for title in (REJECTED_TITLE, 'Run $(whoami) "x"', "\u00a0"):
            with self.subTest(title=title):
                expected = "".join(render(m, title) for m in rejected)
                self.assertEqual(run_check(title).stderr, expected)


if __name__ == "__main__":
    unittest.main()
