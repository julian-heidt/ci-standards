"""Fail a pull request whose tests also pass without its code.

Run from the pull request's checkout:
    python scripts/prove_tests.py --base origin/main --test-command "python -m pytest"

Each new or changed test file runs on the checkout and in a clean worktree with
the change, where it must pass, and in a clean worktree of the merge base that
gets only the test files, their conftest.py and fixtures. There at least one
test must fail. Test files are appended to the command one at a time, so it must
accept a file path, as pytest and unittest do.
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
TIMEOUT = 300  # seconds for one test file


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
    """True for Python that is neither a test file nor a conftest.py.

    A directory named test or fixtures can hold product code, so it counts.
    """
    path = PurePosixPath(path)
    return path.suffix == ".py" and not is_test(path) and path.name != "conftest.py"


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
        # pytest 9 reports a failed subtest only as SUBFAILED(...).
        r"^(?:SUB)?(FAILED|ERROR)(?:[\[(].*?[\])])? (\S.*?)(?: - (.*))?$",
        summary,
        re.MULTILINE,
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
    return list(dict.fromkeys(found))


def listed(found):
    return "\n".join(f"  {kind:<13} {name}" for kind, name in found)


def tail(output):
    return "\n".join(output.rstrip().splitlines()[-40:])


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


def ran_a_test(code, output):
    """False when a run had no test, or every one was skipped or expected to fail."""
    if code:
        return code != 5  # "no tests" for pytest, and for unittest from 3.12
    ran = re.search(r"^Ran (\d+) tests?", output, re.MULTILINE)
    if ran:  # unittest
        result = re.search(r"^OK \((.*)\)", output, re.MULTILINE)
        idle = re.findall(
            r"(?:skipped|expected failures)=(\d+)", result[1] if result else ""
        )
        return int(ran[1]) > sum(map(int, idle))
    totals = output.rstrip().rpartition("\n")[2]  # pytest
    passed = re.search(r"\d+ (passed|xpassed)", totals)
    return bool(passed) or not re.search(r"\d+ (skipped|xfailed)", totals)


def run(command, path, tree, root):
    """Run one test file in tree. Return the exit code, output and whether it ran."""
    # Imports must come from tree, also when the PR checkout is on PYTHONPATH.
    paths = [str(tree)]
    # "unittest <file>" would miss a helper beside the file. In a package the
    # import is relative, and its modules must not shadow the standard library.
    if not (tree / path).with_name("__init__.py").exists():
        paths.append(str((tree / path).parent))
    # A src that is a package is imported as src.x, for the same reason.
    if not (tree / "src" / "__init__.py").exists():
        paths.append(str(tree / "src"))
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
        timeout=TIMEOUT,
    )
    output = re.sub(r"\x1b\[[0-9;]*m", "", result.stdout)
    return result.returncode, output, ran_a_test(result.returncode, output)


def check_checkout(command, tests, root):
    """Run the tests on the PR's code. Return the files that ran a test."""
    ran, broken = [], []
    for path in tests:
        code, output, any_test = run(command, path, root, root)
        if not any_test:
            continue
        ran.append(path)
        if code:
            names = listed(problems(output)) or f"  the run exited {code}"
            broken.append((path, f"{path}\n{names}\n\n{tail(output)}"))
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


def run_clean(command, tests, root, merge_base, copies, removed=()):
    """Run tests in a new worktree of merge_base, after copying in the checkout's
    copies and deleting removed. Return {file: (code, output, whether it ran)}."""
    temp = Path(tempfile.mkdtemp(prefix="prove-tests-"))
    tree = temp / "base"
    try:
        git(root, "worktree", "add", "--quiet", "--detach", str(tree), merge_base)
        for path in removed:
            if (tree / path).is_file():
                (tree / path).unlink()
        for path in copies:
            if (root / path).is_file():  # a submodule is a directory
                (tree / path).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(root / path, tree / path)
        return {path: run(command, path, tree, root) for path in tests}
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
    removed = [path for path, status in changed.items() if status == "D"]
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
        if tests:
            found = (
                f"{', '.join(tests)} ran no tests with {command_text!r}, or skipped "
                f"them all, so nothing tests {code_files}."
            )
            todo = "make --test-command run a test that is not skipped."
        else:
            found = f"{code_files} changed with no new or changed test."
            todo = "add a test that fails without your change."
        untracked = git(root, "ls-files", "--others", "--exclude-standard", "-z")
        for path in filter(is_test, untracked.split("\0")):
            todo += f" Git does not track {path}, so run: git add {path}"
        raise Failure(found, "nothing shows that the change does anything.", todo)

    # The base has only what git knows. A test that needs more would fail there
    # for that reason, so the change itself has to pass under the same terms.
    print("Running with your change in a clean checkout.", flush=True)
    clean = run_clean(command, ran, root, merge_base, present, removed)
    dirty = {path: out for path, (code, out, any_) in clean.items() if code or not any_}
    if dirty:
        raise Failure(
            f"{', '.join(dirty)} passes in your checkout and not in a clean one with "
            "the same change, so it needs something git does not track.\n\n"
            + "\n\n".join(map(tail, dirty.values())),
            "the base branch runs in a clean checkout too, so a failure there would "
            "prove nothing.",
            "git add each file the test needs, or make the test create it.",
        )

    support = [path for path in present if is_support(path, tests)]
    print(f"Running on {base} at {merge_base[:10]}, without your change.", flush=True)
    before = run_clean(command, ran, root, merge_base, {*tests, *support})
    proof, unnamed = {}, []
    for path, (code, output, any_test) in before.items():
        if code == 0 or not any_test:
            continue
        found = problems(output)
        if "ImportError while loading conftest" in output:
            found = [("import error", f"{path} (conftest.py did not import)")]
        if found:
            proof[path] = found
        else:
            unnamed.append(
                f"{path} ended with exit {code} on {base} and named no failed "
                f"test.\n\n{tail(output)}"
            )
    if not proof and unnamed:
        raise Failure(
            "\n\n".join(unnamed),
            "a run that stops without naming a test may have stopped for a reason "
            "that has nothing to do with the change.",
            "make a test fail on the base branch with an assertion.",
        )
    if not proof:
        idle = [path for path, (_, _, any_test) in before.items() if not any_test]
        verb = "passes" if len(ran) == 1 else "pass"
        found = f"{', '.join(ran)} {verb} on {base} without your change."
        if idle:
            found = (
                f"{', '.join(idle)} ran no test on {base}: none was found, or all "
                "were skipped or expected to fail. No other test file fails there."
            )
        raise Failure(
            found,
            "this does not prove the change, because the same tests would still "
            "pass if the bug came back.",
            "make a test reproduce the bug.",
        )
    print(f"\nProved: these pass with your change and fail on {base}.")
    for path, found in proof.items():
        print(f"{path}\n{listed(found)}")
    kinds = {kind for found in proof.values() for kind, _ in found}
    if kinds == {"import error"}:
        print(
            f"Weaker proof: on {base} the tests only errored on import. A failed "
            "assertion would show that the behavior changed."
        )


def paste(text):
    """Quote text for a shell, with double quotes where those are safe."""
    return shlex.quote(text) if set('"$`') & set(text) else f'"{text}"'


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
    except subprocess.TimeoutExpired as error:
        found = (
            f"{shlex.join(map(str, error.cmd))} did not finish in {error.timeout} "
            "seconds."
        )
        why = "a run that never ends proves nothing."
        todo = "make the test end, and fail by assertion where the bug would hang."
    except (OSError, ValueError) as error:
        found = f"{type(error).__name__}: {error}"
        why = "the check could not run, so it proved nothing."
        todo = "fix what the error names."
    script = shlex.quote(Path(sys.argv[0]).as_posix())
    print(
        f"\nFAILED\nFound: {found}\nWhy it matters: {why}\nWhat to do: {todo}\n"
        f"Run again: python {script} --base {shlex.quote(args.base)} "
        f"--test-command {paste(args.test_command)}"
    )
    return 1


if __name__ == "__main__":
    # A test name the console cannot encode must not crash the report.
    sys.stdout.reconfigure(errors="replace")
    raise SystemExit(main())
