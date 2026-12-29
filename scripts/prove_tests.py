"""Fail a pull request whose tests also pass without its code.

Run from the pull request's checkout:
    python scripts/prove_tests.py --base origin/main --test-command "python -m pytest"

Each new or changed test file runs on the checkout, where it must pass, and in a
temporary worktree of the merge base that gets only the test files, their
conftest.py and fixtures. There at least one test must fail. Test files are
appended to the command one at a time, so it must accept a file path, as pytest
and unittest do.
"""

import argparse
import fnmatch
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path, PurePosixPath

TEST_NAMES = ("test_*.py", "*_test.py")
TEST_DIRS = {"test", "tests"}
FIXTURE_DIRS = {"fixtures", "testdata", "test_data"}
IMPORT_ERRORS = ("ImportError", "ModuleNotFoundError")
KINDS = {"FAIL": "failed", "FAILED": "failed", "ERROR": "error"}


class Failure(Exception):
    def __init__(self, found, why, todo):
        super().__init__(found)
        self.found, self.why, self.todo = found, why, todo


def git(root, *args):
    return subprocess.run(
        ["git", *args],
        cwd=root,
        check=True,
        capture_output=True,
        encoding="utf-8",
        errors="surrogateescape",
    ).stdout


def is_test(path):
    name = PurePosixPath(path).name
    return any(fnmatch.fnmatchcase(name, pattern) for pattern in TEST_NAMES)


def is_code(path):
    """True for Python that is not a test or something only tests use."""
    path = PurePosixPath(path)
    return (
        path.suffix == ".py"
        and not is_test(path)
        and path.name != "conftest.py"
        and not (TEST_DIRS | FIXTURE_DIRS) & set(path.parts[:-1])
    )


def is_support(path, tests):
    """True for a conftest.py, fixture or helper that one of the test files uses.

    A file beside a test at the root is often the code under test, so being a
    neighbor is not enough.
    """
    path = PurePosixPath(path)
    for beside in (PurePosixPath(test).parent for test in tests):
        if path.name == "conftest.py" and beside.is_relative_to(path.parent):
            return True
        if any(path.is_relative_to(beside / name) for name in FIXTURE_DIRS):
            return True
        for top in (beside, *beside.parents):
            if top.name in TEST_DIRS and path.is_relative_to(top):
                return True
    return False


def problems(output):
    """Return (kind, name) for each test a pytest or unittest run reports."""
    found = []
    # pytest. Only its summary, because captured log lines also start with ERROR.
    summary = output.partition(" short test summary info ")[2]
    for word, name, why in re.findall(
        r"^(FAILED|ERROR) (.+?)(?: - (.*))?$", summary, re.MULTILINE
    ):
        not_collected = word == "ERROR" and "::" not in name
        imported = not_collected or why.startswith(IMPORT_ERRORS)
        found.append(("import error" if imported else KINDS[word], name))
    # unittest
    for block in re.split(r"^={70}\n", output, flags=re.MULTILINE)[1:]:
        header = re.match(r"(FAIL|ERROR): (.+)", block)
        if header:
            word, name = header.groups()
            body = block.split("\nRan ")[0]
            raised = re.findall(r"^([\w.]*(?:Error|Exception))\b", body, re.MULTILINE)
            imported = "unittest.loader._FailedTest" in name or (
                raised and raised[-1] in IMPORT_ERRORS
            )
            found.append(("import error" if imported else KINDS[word], name))
    return found


def listed(found):
    return "\n".join(f"  {kind:<13} {name}" for kind, name in found)


def split_command(text):
    # shlex reads a backslash as an escape, which would break a Windows path.
    words = shlex.split(text.replace("\\", "/") if os.name == "nt" else text)
    found = words and shutil.which(words[0])
    if not found:
        raise Failure(
            f"the test command {text!r} does not start with a program.",
            "no test can run.",
            'pass a command such as "python -m pytest" to --test-command.',
        )
    # The full path, because Windows looks beside the running python before
    # PATH, and a path such as .venv/bin/python is not in the base worktree.
    words[0] = os.path.abspath(found)
    if {"unittest", "discover"} <= set(words):
        raise Failure(
            f"the test command {text!r} uses unittest discover.",
            "each changed test file is appended to the command, and discover "
            "cannot take a file.",
            'use "python -m unittest".',
        )
    return words


def run(command, path, tree, root):
    """Run one test file in tree. Return the exit code, output and whether it ran."""
    # Imports must come from tree, also when the PR checkout is installed in
    # editable mode or is on PYTHONPATH.
    paths = [str(tree), str(tree / "src")]
    for entry in filter(None, os.environ.get("PYTHONPATH", "").split(os.pathsep)):
        full = Path(entry).resolve()
        inside = full.is_relative_to(root)
        paths.append(str(tree / full.relative_to(root)) if inside else entry)
    options = []
    if any(Path(word).stem in ("pytest", "py.test") for word in command):
        options = ["-rfE"]
    result = subprocess.run(
        [*command, path, *options],
        cwd=tree,
        env=os.environ
        | {
            "PYTHONPATH": os.pathsep.join(paths),
            "PYTHONIOENCODING": "utf-8",
            # pytest cuts the reason off its summary lines at this width.
            "COLUMNS": "500",
        },
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    output = re.sub(r"\x1b\[[0-9;]*m", "", result.stdout)
    # Exit 5 is "no tests" for pytest, and for unittest from Python 3.12.
    ran_none = re.search(r"^Ran 0 tests", output, re.MULTILINE)
    empty = result.returncode == 5 or (result.returncode == 0 and ran_none)
    return result.returncode, output, not empty


def check_checkout(command, tests, root):
    """Run the tests on the PR's code. Return the files that ran a test."""
    ran, broken = [], []
    for path in tests:
        code, output, any_test = run(command, path, root, root)
        if not any_test:
            continue
        ran.append(path)
        if code:
            tail = "\n".join(output.rstrip().splitlines()[-40:])
            names = listed(problems(output)) or f"  the run exited {code}"
            broken.append((path, f"{path}\n{names}\n\n{tail}"))
    if broken:
        files = ", ".join(path for path, _ in broken)
        details = "\n\n".join(text for _, text in broken)
        verb = "fails" if len(broken) == 1 else "fail"
        raise Failure(
            f"{files} {verb} with your change.\n\n{details}\n",
            "a test has to pass with the change before it can prove anything.",
            "fix the code or the test.",
        )
    return ran


def run_on_base(command, tests, copies, root, merge_base):
    """Run the tests on the merge base. Return {file: tests that failed there}."""
    temp = Path(tempfile.mkdtemp(prefix="prove-tests-"))
    tree = temp / "base"
    try:
        git(root, "worktree", "add", "--quiet", "--detach", str(tree), merge_base)
        for path in copies:
            (tree / path).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(root / path, tree / path)
        proof = {}
        for path in tests:
            code, output, any_test = run(command, path, tree, root)
            if code == 0 or not any_test:
                continue
            found = problems(output)
            if "ImportError while loading conftest" in output:
                found = [("import error", f"{path} (conftest.py did not import)")]
            proof[path] = found or [(f"exit {code}", f"{path} (no test named)")]
        return proof
    finally:
        subprocess.run(
            ["git", "worktree", "remove", "--force", str(tree)],
            cwd=root,
            capture_output=True,
            check=False,
        )
        shutil.rmtree(temp, ignore_errors=True)


def prove(base, command_text):
    root = Path(git(".", "rev-parse", "--show-toplevel").strip()).resolve()
    merge_base = git(root, "merge-base", base, "HEAD").strip()
    # Compared with the working tree, so an edit counts before it is committed.
    fields = git(
        root, "diff", "--name-status", "--no-renames", "-z", merge_base, "--"
    ).split("\0")
    changed = dict(zip(fields[1::2], fields[0::2]))
    present = [path for path, status in changed.items() if status != "D"]
    tests = sorted(filter(is_test, present))
    code_files = ", ".join(sorted(filter(is_code, changed)))

    ran = []
    if tests:
        command = split_command(command_text)
        print(f"Running with your change: {', '.join(tests)}", flush=True)
        ran = check_checkout(command, tests, root)
    if not ran:
        if not code_files:
            print(f"Nothing to prove: no Python code or test to run against {base}.")
            return
        found = f"{code_files} changed with no new or changed test."
        todo = "add a test that fails without your change."
        if tests:
            found = f"{', '.join(tests)} ran no tests with {command_text!r}. {found}"
            todo = f"{todo} Check that --test-command can find it."
        untracked = git(root, "ls-files", "--others", "--exclude-standard", "-z")
        for path in filter(is_test, untracked.split("\0")):
            todo += f" Git does not track {path}, so run: git add {path}"
        raise Failure(found, "nothing shows that the change does anything.", todo)

    support = [path for path in present if is_support(path, tests)]
    print(f"Running on {base} at {merge_base[:10]}, without your change.", flush=True)
    proof = run_on_base(command, ran, {*tests, *support}, root, merge_base)
    if not proof:
        verb = "passes" if len(ran) == 1 else "pass"
        raise Failure(
            f"{', '.join(ran)} {verb} on {base} without your change.",
            "this does not prove the change, because the same tests would still "
            "pass if the bug came back.",
            "make a test reproduce the bug.",
        )
    print(f"\nProved: these pass with your change and fail on {base}.")
    for path, found in proof.items():
        print(f"{path}\n{listed(found)}")
    kinds = {kind for found in proof.values() for kind, _ in found}
    if not kinds & {"failed", "error"}:
        reason = "only errored on import" if "import error" in kinds else "named none"
        print(
            f"Weaker proof: on {base} the tests {reason}. A failed assertion would "
            "show that the behavior changed."
        )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base", required=True, help="ref the change merges into")
    parser.add_argument("--test-command", required=True, help="runs one test file")
    args = parser.parse_args(argv)
    try:
        prove(args.base, args.test_command)
        return 0
    except Failure as failure:
        found, why, todo = failure.found, failure.why, failure.todo
    except subprocess.CalledProcessError as error:
        words = shlex.join(map(str, error.cmd))
        found = f"{words} failed: {error.stderr.strip() or error.returncode}"
        why = "without git's answer the code before and after cannot be compared."
        todo = (
            "fix the git error. If the base ref is missing, fetch it with full "
            "history (fetch-depth: 0 in CI)."
        )
    quoted = args.test_command
    quoted = shlex.quote(quoted) if '"' in quoted else f'"{quoted}"'
    script = Path(sys.argv[0]).as_posix()
    print(
        f"\nFAILED\nFound: {found}\nWhy it matters: {why}\nWhat to do: {todo}\n"
        f"Run again: python {script} --base {args.base} --test-command {quoted}"
    )
    return 1


if __name__ == "__main__":
    # A test name the console cannot encode must not crash the report.
    sys.stdout.reconfigure(errors="replace")
    raise SystemExit(main())
