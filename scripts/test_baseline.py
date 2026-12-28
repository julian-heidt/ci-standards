"""Tests for the file detection step of baseline.yml.

Run: python scripts/test_baseline.py
"""

import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

BASELINE = Path(__file__).parents[1] / ".github" / "workflows" / "baseline.yml"


def step_script(name: str) -> str:
    """Return the `run` block of the named step."""
    step = BASELINE.read_text(encoding="utf-8").split(f"- name: {name}\n")[1]
    step = step.split("\n      - name: ")[0].split("\n      # ")[0]
    return textwrap.dedent(step.split("run: |\n")[1])


@unittest.skipIf(sys.platform == "win32", "needs the runner's bash")
class DetectFileTypes(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name) / "repo"
        self.temp = Path(tmp.name) / "runner"
        self.repo.mkdir()
        self.temp.mkdir()
        self.git("init", "--quiet")

    def git(self, *args):
        return subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
            cwd=self.repo,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def commit(self, files):
        for name, text in files.items():
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "--quiet", "-m", "x")
        return self.git("rev-parse", "HEAD")

    def detect(self, base_sha=""):
        """Run the step and return the lists it wrote."""
        env = os.environ | {
            "RUNNER_TEMP": str(self.temp),
            "GITHUB_OUTPUT": str(self.temp / "output"),
            "BASE_SHA": base_sha,
        }
        subprocess.run(
            ["bash", "-eo", "pipefail", "-c", step_script("Detect file types")],
            cwd=self.repo,
            env=env,
            check=True,
            capture_output=True,
        )
        return {
            path.stem: sorted(path.read_text(errors="surrogateescape").split("\0")[:-1])
            for path in (self.temp / "lists").glob("*.txt")
        }

    def test_shebang_files_under_dotted_dirs(self):
        sh = "#!/usr/bin/env bash\n"
        names = [".githooks/pre-push", "a.d/run", ".envrc", "bin/tool"]
        self.commit(dict.fromkeys([*names, "a.d/notes.txt"], sh))
        self.assertEqual(self.detect()["shell"], sorted(names))

    def test_bare_extension_names(self):
        self.commit({"x/.sh": "", "x/.bash": ""})
        self.assertEqual(self.detect()["shell"], ["x/.bash", "x/.sh"])

    def test_names_git_would_quote(self):
        # \udcff is a byte that is not valid UTF-8.
        names = ['a"b', "a\\b", "a\tb", "a\nb", "é b", "a\udcffb"]
        self.commit(
            {f"{n}.py": "" for n in names}
            | {f"{n}.yml": "services: {}\n" for n in names}
            | {n: "#!/bin/sh\n" for n in names}
        )
        lists = self.detect()
        self.assertEqual(lists["python"], sorted(f"{n}.py" for n in names))
        self.assertEqual(lists["compose"], sorted(f"{n}.yml" for n in names))
        self.assertEqual(lists["shell"], sorted(names))

    def test_pr_cannot_exclude_its_own_files(self):
        base = self.commit({".ci-exclude": "old/**\n", "old/a.py": ""})
        self.commit({".ci-exclude": "**\n", "new.py": ""})
        self.assertEqual(self.detect(base)["python"], ["new.py"])

    def test_base_without_ci_exclude(self):
        base = self.commit({"a.py": ""})
        self.commit({".ci-exclude": "**\n"})
        self.assertEqual(self.detect(base)["python"], ["a.py"])

    def test_push_reads_the_checkout(self):
        self.commit({".ci-exclude": "old/**\n", "old/a.py": "", "b.py": ""})
        self.assertEqual(self.detect()["python"], ["b.py"])

    def test_missing_base_commit_fails(self):
        self.commit({"a.py": ""})
        with self.assertRaises(subprocess.CalledProcessError):
            self.detect("0" * 40)

    @unittest.skipUnless(shutil.which("shellcheck"), "needs shellcheck")
    def test_lint_past_a_non_utf8_name(self):
        """A finding in a file with such a name must not hide later findings."""
        self.commit(
            {
                "a\udcff.sh": "#!/bin/sh\necho $1\n",
                "z.sh": "#!/bin/sh\nunused=1\n",
            }
        )
        self.detect()
        result = self.lint_shell()
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn(b"SC2086", result.stdout)
        self.assertIn(b"SC2034", result.stdout)

    @unittest.skipUnless(shutil.which("shellcheck"), "needs shellcheck")
    def test_lint_dash_names(self):
        """A leading dash in a name must not turn it into an option."""
        sh = "#!/bin/sh\necho $1\n"
        self.commit({"-": sh, "-P.sh": sh, "-run": sh})
        self.detect()
        result = self.lint_shell()
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn(b"In -P.sh line 2", result.stdout)
        self.assertIn(b"In -run line 2", result.stdout)
        self.assertIn(b"In ./- line 2", result.stdout)

    @unittest.skipUnless(shutil.which("shellcheck"), "needs shellcheck")
    def test_lint_in_a_c_locale(self):
        """A non-ASCII name must not crash shellcheck on a runner with no UTF-8."""
        self.commit(
            {
                "\u00e9.sh": "#!/bin/sh\necho $1\n",
                "z.sh": "#!/bin/sh\nunused=1\n",
            }
        )
        self.detect()
        result = self.lint_shell(LC_ALL="C")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn(b"SC2086", result.stdout)
        self.assertIn(b"SC2034", result.stdout)

    def test_compose_dash_names(self):
        """grep must not read -e.yml or -x.yml as options."""
        names = ["-e.yml", "-x.yml", "z.yml"]
        self.commit(dict.fromkeys(names, "services: {}\n"))
        self.assertEqual(self.detect()["compose"], names)

    def test_fixers_dash_names(self):
        self.commit({"-h.txt": "x\n"})
        self.detect()
        hooks = [
            "trailing-whitespace-fixer",
            "end-of-file-fixer",
            "check-merge-conflict",
            "check-added-large-files",
        ]
        step = "Whitespace, end of file, large files, conflict markers"
        calls = self.run_stubbed(step, hooks)
        self.assertEqual(sorted(c[0] for c in calls), sorted(hooks))
        for call in calls:
            self.assert_operand(call, "-h.txt")

    def test_ruff_dash_names(self):
        self.commit({"-h.py": ""})
        self.detect()
        calls = self.run_stubbed("ruff", ["ruff"])
        self.assertEqual([c[1] for c in calls], ["check", "format"])
        for call in calls:
            self.assert_operand(call, "-h.py")
            # The cache cannot store a name that is not valid UTF-8.
            self.assertIn("--no-cache", call)

    def test_prettier_dash_names(self):
        self.commit({"-h.js": ""})
        self.detect()
        calls = self.run_stubbed(
            "eslint and prettier",
            ["npx"],
            env={"HAS_ESLINT": "false", "HAS_PRETTIER": "false"},
        )
        self.assertEqual(len(calls), 1)
        self.assert_operand(calls[0], "-h.js")

    def test_hadolint_dash_names(self):
        self.commit({"-h.Dockerfile": ""})
        self.detect()
        calls = self.run_stubbed(
            "hadolint",
            ["hadolint"],
            after='chmod +x "$RUNNER_TEMP/bin/hadolint"\n',
        )
        self.assertEqual(len(calls), 1)
        self.assert_operand(calls[0], "-h.Dockerfile")

    def test_yamllint_dash_names(self):
        """With the default config and with the repo's own."""
        for files in ({"-h.yml": ""}, {".yamllint": ""}):
            self.commit(files)
            self.detect()
            calls = self.run_stubbed("yamllint", ["yamllint"])
            self.assertEqual(len(calls), 1)
            self.assert_operand(calls[0], "-h.yml")
            for log in self.temp.glob("yamllint.??????"):
                log.unlink()

    def assert_operand(self, call, name):
        """The file name comes after `--`, so it cannot be an option."""
        self.assertIn("--", call)
        self.assertIn(name, call[call.index("--") + 1 :])

    def run_stubbed(self, step, tools, after=None, env=None):
        """Run a step with stub tools and return the argv of each call."""
        stubs = self.temp / "stubs"
        stubs.mkdir(exist_ok=True)
        for tool in tools:
            stub = stubs / tool
            stub.write_text(
                "#!/bin/sh\n"
                'log=$(mktemp "$RUNNER_TEMP/${0##*/}.XXXXXX")\n'
                'printf \'%s\\0\' "${0##*/}" "$@" > "$log"\n',
                encoding="utf-8",
            )
            stub.chmod(0o755)
        script = step_script(step)
        if after:
            script = script.split(after)[1]
        subprocess.run(
            ["bash", "-eo", "pipefail", "-c", script],
            cwd=self.repo,
            env=os.environ
            | (env or {})
            | {
                "RUNNER_TEMP": str(self.temp),
                "PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}",
            },
            check=True,
            capture_output=True,
        )
        logs = [log for tool in tools for log in self.temp.glob(f"{tool}.??????")]
        calls = [log.read_text().split("\0")[:-1] for log in logs]
        # ruff runs twice: order its calls by subcommand.
        return sorted(calls, key=lambda c: c[:2])

    def lint_shell(self, **extra_env):
        """Run the shellcheck step after its downloads, with shfmt stubbed."""
        step = step_script("shellcheck and shfmt")
        lint = step.split('chmod +x "$RUNNER_TEMP/bin/shfmt"\n')[1]
        stub = self.temp / "shfmt"
        stub.write_text("#!/bin/sh\n", encoding="utf-8")
        stub.chmod(0o755)
        env = os.environ | {
            "RUNNER_TEMP": str(self.temp),
            "PATH": f"{self.temp}{os.pathsep}{os.environ['PATH']}",
            **extra_env,
        }
        script = 'rc=0\nlists="$RUNNER_TEMP/lists"\n' + lint
        return subprocess.run(
            ["bash", "-eo", "pipefail", "-c", script],
            cwd=self.repo,
            env=env,
            capture_output=True,
            check=False,
        )


if __name__ == "__main__":
    unittest.main()
