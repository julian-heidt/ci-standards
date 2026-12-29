"""Tests for prove_tests.py. Run: python scripts/test_prove_tests.py"""

import contextlib
import importlib.util
import io
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).with_name("prove_tests.py")
WORKFLOW = SCRIPT.parents[1] / ".github" / "workflows" / "prove-tests.yml"
PYTHON = f'"{Path(sys.executable).as_posix()}"'
UNITTEST = f"{PYTHON} -m unittest"
PYTEST = f"{PYTHON} -m pytest"

BROKEN = "def add(a, b):\n    return a - b\n"
FIXED = "def add(a, b):\n    return a + b\n"


def load():
    spec = importlib.util.spec_from_file_location("prove_tests", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def case(body, imports="import calc"):
    """Return a unittest file with one test, test_add."""
    return (
        f"import unittest\n\n{imports}\n\n\n"
        "class Add(unittest.TestCase):\n"
        "    def test_add(self):\n"
        f"        {body}\n"
    )


PROVES = case("self.assertEqual(calc.add(2, 2), 4)")
TRIVIAL = case("self.assertEqual(calc.add(2, 0), 2)")


class Repo(unittest.TestCase):
    """A repo with a bug on main and a branch for the pull request."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name) / "repo"
        self.repo.mkdir()
        self.git("init", "--quiet", "--initial-branch=main")
        self.commit({"calc.py": BROKEN, ".gitignore": "__pycache__/\n"})
        self.git("switch", "--quiet", "-c", "fix")

    def git(self, *args):
        options = ["user.name=t", "user.email=t@t", "commit.gpgsign=false"]
        return subprocess.run(
            ["git", *(a for o in options for a in ("-c", o)), *args],
            cwd=self.repo,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def write(self, files):
        for name, text in files.items():
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")

    def commit(self, files):
        self.write(files)
        self.git("add", "-A")
        self.git("commit", "--quiet", "-m", "x")

    def prove(self, command=UNITTEST, base="main", env=None):
        result = subprocess.run(
            [sys.executable, SCRIPT, "--base", base, "--test-command", command],
            cwd=self.repo,
            env=os.environ | (env or {}),
            capture_output=True,
            text=True,
            check=False,
        )
        return result.returncode, result.stdout + result.stderr

    def worktrees(self):
        return self.git("worktree", "list", "--porcelain").count("worktree ")

    def assert_explained(self, output):
        for label in ("Found:", "Why it matters:", "What to do:", "Run again:"):
            self.assertIn(label, output)
        self.assertIn("--base main --test-command", output)


class Verdicts(Repo):
    def test_fails_on_base(self):
        self.commit({"calc.py": FIXED, "tests/test_calc.py": PROVES})
        code, output = self.prove()
        self.assertEqual(code, 0, output)
        self.assertRegex(output, r"failed +test_add \(tests\.test_calc\.Add")
        self.assertNotIn("Weaker proof", output)
        self.assertEqual(self.worktrees(), 1)

    def test_source_beside_a_root_test_is_not_copied(self):
        self.commit({"calc.py": FIXED, "calc_test.py": PROVES})
        code, output = self.prove()
        self.assertEqual(code, 0, output)
        self.assertIn("calc_test.py", output)

    def test_passes_on_both(self):
        self.commit({"calc.py": FIXED, "tests/test_calc.py": TRIVIAL})
        code, output = self.prove()
        self.assertEqual(code, 1, output)
        self.assertIn("tests/test_calc.py passes on main without your change", output)
        self.assert_explained(output)
        self.assertEqual(self.worktrees(), 1)

    def test_code_without_a_test(self):
        self.commit({"calc.py": FIXED})
        code, output = self.prove()
        self.assertEqual(code, 1, output)
        self.assertIn("calc.py changed with no new or changed test", output)
        self.assert_explained(output)

    def test_untracked_test_is_pointed_out(self):
        self.commit({"calc.py": FIXED})
        self.write({"tests/test_calc.py": PROVES})
        code, output = self.prove()
        self.assertEqual(code, 1, output)
        self.assertIn("git add tests/test_calc.py", output)

    def test_no_python_change(self):
        self.commit({"README.md": "x\n"})
        code, output = self.prove()
        self.assertEqual(code, 0, output)
        self.assertIn("Nothing to prove", output)

    def test_broken_on_the_pull_request(self):
        self.commit(
            {
                "calc.py": FIXED,
                "tests/test_calc.py": case("self.assertEqual(calc.add(2, 2), 5)"),
            }
        )
        code, output = self.prove()
        self.assertEqual(code, 1, output)
        self.assertIn("tests/test_calc.py fails with your change", output)
        self.assertRegex(output, r"failed +test_add \(tests\.test_calc\.Add")
        self.assertIn("AssertionError: 4 != 5", output)
        self.assertNotIn("passes on main", output)
        self.assert_explained(output)

    def test_file_that_runs_no_test(self):
        self.commit({"calc.py": FIXED, "tests/test_calc.py": "import calc\n"})
        code, output = self.prove()
        self.assertEqual(code, 1, output)
        self.assertIn("tests/test_calc.py ran no tests", output)
        self.assertNotIn("with no new or changed test", output)
        self.assert_explained(output)

    def test_import_error_is_weaker_proof(self):
        self.commit(
            {
                "calc.py": BROKEN + "\n\ndef double(a):\n    return a * 2\n",
                "tests/test_calc.py": case(
                    "self.assertEqual(double(2), 4)", "from calc import double"
                ),
            }
        )
        code, output = self.prove()
        self.assertEqual(code, 0, output)
        self.assertIn("import error", output)
        self.assertIn("Weaker proof", output)

    def test_uncommitted_edit_counts(self):
        self.commit({"calc.py": FIXED, "tests/test_calc.py": TRIVIAL})
        self.write({"tests/test_calc.py": PROVES})
        code, output = self.prove()
        self.assertEqual(code, 0, output)
        self.assertRegex(output, r"failed +test_add")

    def test_changed_fixture_is_copied(self):
        """Without the fixture the test would error on main and look like proof."""
        read = (
            "from pathlib import Path; "
            "data = Path(__file__).with_name('fixtures') / 'n.txt'; "
            "self.assertEqual(data.read_text(), '2')"
        )
        self.commit(
            {
                "calc.py": FIXED,
                "tests/test_calc.py": case(read),
                "tests/fixtures/n.txt": "2",
            }
        )
        code, output = self.prove()
        self.assertEqual(code, 1, output)
        self.assertIn("passes on main", output)

    def test_base_run_does_not_import_the_checkout(self):
        """An editable install or PYTHONPATH must not feed the PR's code to main."""
        self.git("switch", "--quiet", "main")
        self.commit({"src/lib.py": BROKEN})
        self.git("switch", "--quiet", "-C", "fix")
        self.commit(
            {
                "src/lib.py": FIXED,
                "tests/test_lib.py": case(
                    "self.assertEqual(lib.add(2, 2), 4)", "import lib"
                ),
            }
        )
        code, output = self.prove(env={"PYTHONPATH": str(self.repo / "src")})
        self.assertEqual(code, 0, output)
        self.assertRegex(output, r"failed +test_add")

    def test_unittest_discover_is_refused(self):
        self.commit({"calc.py": FIXED, "tests/test_calc.py": PROVES})
        code, output = self.prove(f"{UNITTEST} discover -s tests")
        self.assertEqual(code, 1, output)
        self.assertIn('use "python -m unittest"', output)
        self.assertNotIn("fails with your change", output)

    def test_unknown_base(self):
        code, output = self.prove(base="nope")
        self.assertEqual(code, 1, output)
        self.assertIn("git merge-base nope HEAD", output)
        self.assertIn("Run again:", output)

    def test_code_in_a_directory_named_test_needs_a_test(self):
        self.commit({"pkg/test/client.py": FIXED})
        code, output = self.prove()
        self.assertEqual(code, 1, output)
        self.assertIn("pkg/test/client.py changed with no new or changed test", output)

    def test_run_that_names_no_failed_test_is_not_proof(self):
        dies = "import os\nimport calc\n\nif calc.add(2, 2) != 4:\n    os._exit(3)"
        self.commit(
            {
                "calc.py": FIXED,
                "tests/test_calc.py": case("self.assertTrue(True)", dies),
            }
        )
        code, output = self.prove()
        self.assertEqual(code, 1, output)
        self.assertIn("exit 3", output)
        self.assert_explained(output)

    def test_file_git_does_not_track_is_not_proof(self):
        """The base has no untracked file, so a test that needs one fails there."""
        self.commit({".gitignore": "__pycache__/\ngenerated.py\n"})
        self.write({"generated.py": "X = 1\n"})
        self.commit(
            {
                "calc.py": FIXED,
                "tests/test_calc.py": case(
                    "self.assertTrue(generated.X)", "import generated"
                ),
            }
        )
        code, output = self.prove()
        self.assertEqual(code, 1, output)
        self.assertIn("git does not track", output)
        self.assert_explained(output)
        self.assertEqual(self.worktrees(), 1)

    def test_helper_beside_a_unittest_file_imports(self):
        self.commit(
            {
                "calc.py": FIXED,
                "tests/helper.py": "TWO = 2\n",
                "tests/test_calc.py": case(
                    "self.assertEqual(calc.add(TWO, TWO), 4)",
                    "import calc\nfrom helper import TWO",
                ),
            }
        )
        code, output = self.prove()
        self.assertEqual(code, 0, output)
        self.assertRegex(output, r"failed +test_add")

    def test_src_package_does_not_shadow_the_standard_library(self):
        self.commit(
            {
                "calc.py": FIXED,
                "src/__init__.py": "",
                "src/calendar.py": "X = 1\n",
                "tests/test_calc.py": case(
                    "self.assertEqual(calc.add(2, 2), 4 * calendar.isleap(2028))",
                    "import calendar\nimport calc",
                ),
            }
        )
        code, output = self.prove()
        self.assertEqual(code, 0, output)

    def test_skipped_tests_are_not_proof(self):
        body = case("self.assertEqual(double(2), 4)", "from calc import double")
        self.commit(
            {
                "calc.py": FIXED + "\n\ndef double(a):\n    return a * 2\n",
                "tests/test_calc.py": body.replace(
                    "class Add", "@unittest.skip('no')\nclass Add"
                ),
            }
        )
        code, output = self.prove()
        self.assertEqual(code, 1, output)
        self.assertIn("skipped", output)

    def test_unreadable_command_is_explained(self):
        self.commit({"calc.py": FIXED, "tests/test_calc.py": PROVES})
        code, output = self.prove('python -m "unittest')
        self.assertEqual(code, 1, output)
        self.assertIn("Run again:", output)
        self.assertNotIn("Traceback", output)

    def test_run_again_line_is_safe_to_paste(self):
        code, output = self.prove("python -m $x", base="no$pe")
        self.assertEqual(code, 1, output)
        self.assertIn("--base 'no$pe' --test-command 'python -m $x'", output)

    def test_package_modules_do_not_shadow_the_standard_library(self):
        self.commit(
            {
                "calc.py": FIXED,
                "pkg/__init__.py": "",
                "pkg/logging.py": "X = 1\n",
                "pkg/test_calc.py": case(
                    "self.assertEqual(calc.add(2, 2), 4 + logging.NOTSET)",
                    "import logging\nimport calc",
                ),
            }
        )
        code, output = self.prove()
        self.assertEqual(code, 0, output)

    def test_expected_failure_is_not_proof(self):
        body = case("self.assertEqual(double(2), 5)", "from calc import double")
        self.commit(
            {
                "calc.py": FIXED + "\n\ndef double(a):\n    return a * 2\n",
                "tests/test_calc.py": body.replace(
                    "    def test_add",
                    "    @unittest.expectedFailure\n    def test_add",
                ),
            }
        )
        code, output = self.prove()
        self.assertEqual(code, 1, output)
        self.assertIn("nothing tests calc.py", output)

    def test_skipped_on_base_is_not_called_passing(self):
        body = case("self.assertEqual(calc.double(2), 4)")
        self.commit(
            {
                "calc.py": FIXED + "\n\ndef double(a):\n    return a * 2\n",
                "tests/test_calc.py": body.replace(
                    "class Add",
                    "@unittest.skipUnless(hasattr(calc, 'double'), 'no')\nclass Add",
                ),
            }
        )
        code, output = self.prove()
        self.assertEqual(code, 1, output)
        self.assertIn("ran no test on main", output)
        self.assertNotIn("passes on main", output)

    def test_hang_on_base_is_explained(self):
        hangs = case("self.assertEqual(calc.add(2, 2), 4)")
        # A sleep, not a loop, so a lost timeout fails this test and does not hang it.
        hangs += "\n\nimport time\n\nif calc.add(2, 2) != 4:\n    time.sleep(30)\n"
        self.commit({"calc.py": FIXED, "tests/test_calc.py": hangs})
        prove_tests = load()
        output = io.StringIO()
        with (
            contextlib.chdir(self.repo),
            contextlib.redirect_stdout(output),
            mock.patch.object(prove_tests, "TIMEOUT", 5, create=True),
        ):
            code = prove_tests.main(["--base", "main", "--test-command", UNITTEST])
        self.assertEqual(code, 1, output.getvalue())
        self.assertIn("did not finish in 5 seconds", output.getvalue())
        self.assertIn("Run again:", output.getvalue())
        self.assertEqual(self.worktrees(), 1)

    def test_run_again_quotes_the_script_path(self):
        spaced = self.repo.parent / "a b" / "prove_tests.py"
        spaced.parent.mkdir()
        spaced.write_bytes(SCRIPT.read_bytes())
        with mock.patch(f"{__name__}.SCRIPT", spaced):
            code, output = self.prove(base="nope")
        self.assertEqual(code, 1, output)
        self.assertIn("a b/prove_tests.py' --base nope", output)

    def test_worktree_removed_after_a_crash(self):
        self.commit({"calc.py": FIXED, "tests/test_calc.py": PROVES})
        prove_tests = load()
        seen = []

        def crash(source, target):
            seen.append((self.worktrees(), Path(target)))
            raise RuntimeError("disk full")

        with (
            contextlib.chdir(self.repo),
            contextlib.redirect_stdout(io.StringIO()),
            mock.patch("shutil.copy2", crash),
            self.assertRaisesRegex(RuntimeError, "disk full"),
        ):
            prove_tests.main(["--base", "main", "--test-command", UNITTEST])
        count, target = seen[0]
        self.assertEqual(count, 2)
        self.assertEqual(self.worktrees(), 1)
        self.assertFalse(target.parents[1].exists())


@unittest.skipUnless(importlib.util.find_spec("pytest"), "needs pytest")
class Pytest(Repo):
    def test_conftest_is_copied_and_the_test_is_named(self):
        self.commit(
            {
                "calc.py": FIXED,
                "conftest.py": "import pytest\n\n\n@pytest.fixture\n"
                "def two():\n    return 2\n",
                "tests/test_calc.py": "import calc\n\n\n"
                "def test_add(two):\n    assert calc.add(two, two) == 4\n",
            }
        )
        code, output = self.prove(PYTEST)
        self.assertEqual(code, 0, output)
        self.assertRegex(output, r"failed +tests/test_calc\.py::test_add")
        self.assertNotIn("Weaker proof", output)

    def test_all_skipped_is_not_proof(self):
        self.commit(
            {
                "calc.py": FIXED + "\n\ndef double(a):\n    return a * 2\n",
                "test_double.py": "import pytest\n\nfrom calc import double\n\n\n"
                "@pytest.mark.skip\ndef test_double():\n    assert double(2) == 4\n",
            }
        )
        code, output = self.prove(PYTEST)
        self.assertEqual(code, 1, output)
        self.assertIn("skipped", output)

    def test_one_file_that_cannot_import_does_not_hide_another(self):
        self.commit(
            {
                "calc.py": FIXED + "\n\ndef double(a):\n    return a * 2\n",
                "test_double.py": "from calc import double\n\n\n"
                "def test_double():\n    assert double(2) == 4\n",
                "test_add.py": "import calc\n\n\n"
                "def test_add():\n    assert calc.add(2, 2) == 4\n",
            }
        )
        code, output = self.prove(PYTEST)
        self.assertEqual(code, 0, output)
        self.assertRegex(output, r"import error +test_double\.py")
        self.assertRegex(output, r"failed +test_add\.py::test_add")
        self.assertNotIn("Weaker proof", output)


class Output(unittest.TestCase):
    """Runner output, so CI checks the parsing even without pytest installed."""

    def test_pytest_summary(self):
        output = (
            "ERROR    app:main.py:4 a log line, not a test\n"
            "=========== short test summary info ============\n"
            "FAILED tests/test_a.py::test_x - assert 1 == 2\n"
            "FAILED tests/test_a.py::test_y - ModuleNotFoundError: No module\n"
            "ERROR tests/test_a.py::test_z - ValueError: boom\n"
            "ERROR tests/test_b.py\n"
            "SUBFAILED(i=0) tests/test_c.py::T::test_s - AssertionError: 0 != 9\n"
            "SUBFAILED(i=1) tests/test_c.py::T::test_s - AssertionError: 1 != 9\n"
            "========= 2 failed, 2 errors in 0.1s ==========\n"
        )
        self.assertEqual(
            load().problems(output),
            [
                ("failed", "tests/test_a.py::test_x"),
                ("import error", "tests/test_a.py::test_y"),
                ("error", "tests/test_a.py::test_z"),
                ("import error", "tests/test_b.py"),
                ("failed", "tests/test_c.py::T::test_s"),
            ],
        )

    def test_support_files(self):
        support = load().is_support
        tests = ["pkg/tests/unit/test_a.py", "test_root.py"]
        for path in (
            "conftest.py",
            "pkg/conftest.py",
            "pkg/tests/helpers.py",
            "pkg/tests/data/a.json",
            "fixtures/a.json",
        ):
            self.assertTrue(support(path, tests), path)
        for path in ("calc.py", "config.yaml", "pkg/core.py", "other/conftest.py"):
            self.assertFalse(support(path, tests), path)


@unittest.skipIf(sys.platform == "win32", "needs the runner's bash")
class WorkflowTitle(unittest.TestCase):
    """The step of prove-tests.yml that picks the pull requests to check."""

    def proves(self, title):
        step = WORKFLOW.read_text(encoding="utf-8").split("- name: Title kind\n")[1]
        script = textwrap.dedent(step.split("run: |\n")[1].split("\n      - ")[0])
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "output"
            output.touch()
            subprocess.run(
                ["bash", "-e", "-c", script],
                env=os.environ | {"TITLE": title, "GITHUB_OUTPUT": str(output)},
                check=True,
                capture_output=True,
            )
            return output.read_text(encoding="utf-8") == "prove=true\n"

    def test_fix_and_feat_are_checked(self):
        for title in (
            "fix: x",
            "feat: x",
            "fix(hooks): x",
            "feat(api)!: x",
            "fix!: x",
            "Fix: x",
        ):
            with self.subTest(title=title):
                self.assertTrue(self.proves(title))

    def test_other_kinds_are_not(self):
        for title in (
            "chore: x",
            "refactor(fix): x",
            "test: feat: x",
            "fixture: x",
            "feature: x",
            "fix the thing",
            'x"; echo prove=true >> "$GITHUB_OUTPUT"; "',
            "$(echo fix): x",
        ):
            with self.subTest(title=title):
                self.assertFalse(self.proves(title))

    def test_repeat_step_checks_out_the_pinned_script(self):
        step = WORKFLOW.read_text(encoding="utf-8").split(
            "- name: How to repeat this on your machine\n"
        )[1]
        script = textwrap.dedent(step.split("run: |\n")[1])
        env = {"SOURCE": "https://example.test/o/r", "COMMIT": "abc123"}
        output = subprocess.run(
            ["bash", "-e", "-c", script],
            env=os.environ | env,
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        self.assertIn("git clone https://example.test/o/r .ci-standards", output)
        self.assertIn("git -C .ci-standards checkout abc123", output)


if __name__ == "__main__":
    unittest.main()
