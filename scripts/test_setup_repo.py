"""Tests for setup-repo.py. Run: python scripts/test_setup_repo.py"""

import contextlib
import importlib.util
import io
import os
import subprocess
import unittest
from pathlib import Path
from unittest import mock

_spec = importlib.util.spec_from_file_location(
    "setup_repo", Path(__file__).with_name("setup-repo.py")
)
setup_repo = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(setup_repo)

FILTERED = """\
name: CI
on:
  push:
    branches: [main]
  pull_request:
    paths:
      - "backend/**"
jobs:
  build:
    runs-on: ubuntu-latest
    strategy:
      matrix:
        part: [backend, frontend]
    steps:
      - uses: actions/checkout@v7
      - run: make ${{ matrix.part }}
"""

UNFILTERED = """\
name: CI
on:
  push:
    paths: ["src/**"]
  pull_request:
    types: [opened, synchronize]
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - run: |
          echo "paths:"
          echo "on:"
"""


class PullRequestFilters(unittest.TestCase):
    def test_paths_on_pull_request(self):
        self.assertEqual(setup_repo.pull_request_filters(FILTERED), ["paths"])

    def test_paths_ignore(self):
        text = "on:\n  pull_request:\n    paths-ignore:\n      - '**.md'\njobs: {}\n"
        self.assertEqual(setup_repo.pull_request_filters(text), ["paths-ignore"])

    def test_paths_only_on_push_is_not_a_filter(self):
        self.assertEqual(setup_repo.pull_request_filters(UNFILTERED), [])

    def test_on_as_scalar_and_lists(self):
        for header in (
            "on: pull_request",
            "on: [push, pull_request]",
            "on:\n  - push\n  - pull_request",
        ):
            with self.subTest(header=header):
                self.assertEqual(
                    setup_repo.pull_request_filters(header + "\njobs: {}\n"), []
                )

    def test_quoted_and_boolean_on_key(self):
        body = "  pull_request:\n    paths: ['a/**']\n"
        for key in ('"on"', "'on'", "true", "True"):
            with self.subTest(key=key):
                self.assertEqual(
                    setup_repo.pull_request_filters(f"{key}:\n{body}"), ["paths"]
                )

    def test_flow_style(self):
        self.assertEqual(
            setup_repo.pull_request_filters("on:\n  pull_request: { paths: ['a'] }\n"),
            ["paths"],
        )
        self.assertEqual(
            setup_repo.pull_request_filters(
                "on: { pull_request: { paths-ignore: ['a'] } }\n"
            ),
            ["paths-ignore"],
        )

    def test_comments_and_block_scalars_are_ignored(self):
        text = "on:\n  pull_request:  # paths: are not used\n    types: [opened]\njobs:\n  a:\n    steps:\n      - run: |\n          paths:\n"
        self.assertEqual(setup_repo.pull_request_filters(text), [])

    def test_no_trigger(self):
        self.assertEqual(setup_repo.pull_request_filters("name: x\njobs: {}\n"), [])


class ProtectionPayload(unittest.TestCase):
    def test_requires_one_review_from_any_reviewer(self):
        reviews = setup_repo.protection_payload(["a"])["required_pull_request_reviews"]
        self.assertIs(reviews["require_code_owner_reviews"], False)
        self.assertEqual(reviews["required_approving_review_count"], 1)
        self.assertIs(reviews["dismiss_stale_reviews"], True)


EXISTING = {
    "required_status_checks": {
        "contexts": ["baseline / gate", "tests", "lint"],
        "checks": [
            {"context": "baseline / gate", "app_id": 15368},
            {"context": "tests", "app_id": 15368},
            {"context": "lint", "app_id": None},
        ],
    }
}
MERGED = [
    {"context": "baseline / gate", "app_id": 15368},
    {"context": "tests", "app_id": 15368},
    {"context": "lint", "app_id": -1},
    {"context": "ai-review / review"},
]


class KeepRequiredChecks(unittest.TestCase):
    def run_main(self, protection, *extra):
        """Run main() against a fake API. Returns (PUT and PATCH calls, output, exit code)."""
        writes = []

        def fake_api(method, path, body=None):
            if method != "GET":
                writes.append((method, path, body))
                return 200, {}, ""
            if path.endswith("/protection"):
                return protection
            repo = {"default_branch": "main", "permissions": {"admin": True}}
            return 200, repo, ""

        out = io.StringIO()
        code = 0
        done = subprocess.CompletedProcess([], 0, "", "")
        with (
            mock.patch.object(setup_repo, "gh_api", fake_api),
            mock.patch.object(setup_repo, "gh", return_value=done),
            mock.patch.object(setup_repo, "read_env_value", return_value="x"),
            mock.patch("sys.argv", ["setup-repo.py", "--repo", "o/r", *extra]),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(out),
        ):
            try:
                setup_repo.main()
            except SystemExit as exit_:
                code = exit_.code
        return writes, out.getvalue(), code

    def put_checks(self, writes):
        return writes[0][2]["required_status_checks"]["checks"]

    def test_rerun_keeps_existing_checks_and_app_ids(self):
        writes, _, code = self.run_main((200, EXISTING, ""))
        self.assertEqual(code, 0)
        self.assertEqual(writes[0][0], "PUT")
        self.assertEqual(self.put_checks(writes), MERGED)
        self.assertNotIn("contexts", writes[0][2]["required_status_checks"])

    def test_require_check_adds_without_duplicates(self):
        with mock.patch.object(
            setup_repo, "check_path_filters", return_value=([], [], "")
        ):
            writes, _, _ = self.run_main(
                (200, EXISTING, ""),
                *("--require-check", "tests", "--require-check", "e2e"),
                *("--require-check", "e2e"),
            )
        self.assertEqual(self.put_checks(writes), [*MERGED, {"context": "e2e"}])

    def test_contexts_only_response_is_kept(self):
        data = {"required_status_checks": {"contexts": ["tests"]}}
        writes, _, _ = self.run_main((200, data, ""))
        self.assertEqual(
            [c["context"] for c in self.put_checks(writes)],
            ["tests", *setup_repo.REQUIRED_CHECKS],
        )

    def test_unprotected_branch_gets_the_defaults(self):
        writes, _, code = self.run_main((404, None, "Branch not protected"))
        self.assertEqual(code, 0)
        self.assertEqual(
            self.put_checks(writes),
            [{"context": c} for c in setup_repo.REQUIRED_CHECKS],
        )

    def test_unreadable_protection_writes_nothing(self):
        for protection in (
            (500, None, "boom"),
            (403, None, "Resource not accessible"),
            (0, None, "network"),
            (200, None, ""),
        ):
            with self.subTest(protection=protection):
                writes, _, code = self.run_main(protection)
                self.assertEqual(writes, [])
                self.assertIn("Cannot read branch protection", code)

    def test_needs_pro_still_exits_3_without_writes(self):
        writes, _, code = self.run_main((403, None, "Upgrade to GitHub Pro"))
        self.assertEqual((writes, code), ([], setup_repo.EXIT_NEEDS_INPUT))

    def test_dry_run_shows_merged_checks(self):
        writes, out, _ = self.run_main((200, EXISTING, ""), "--dry-run")
        self.assertEqual(writes, [])
        self.assertIn('"context": "tests"', out)
        self.assertIn("'lint'", out)

    def test_dry_run_unreadable_shows_no_payload(self):
        writes, out, code = self.run_main((500, None, "boom"), "--dry-run")
        self.assertEqual((writes, code), ([], 0))
        self.assertNotIn("required_status_checks", out)
        self.assertIn("would stop before changing anything", out)


class Audit(unittest.TestCase):
    def run_audit(self, checks, workflows, error=""):
        """Run audit() on a protected branch. Returns (output, exit code)."""
        protection = {"required_status_checks": {"contexts": checks}}
        out = io.StringIO()
        code = 0
        with (
            mock.patch.object(setup_repo, "gh_api", return_value=(200, protection, "")),
            mock.patch.object(
                setup_repo, "fetch_workflows", return_value=(workflows, error)
            ),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(out),
        ):
            try:
                setup_repo.audit("o/r", "main")
            except SystemExit as exit_:
                code = exit_.code
        return out.getvalue(), code

    def test_unreadable_workflows_are_not_clean(self):
        out, code = self.run_audit(["test"], {}, "HTTP 403: no")
        self.assertIn("Audit incomplete", code)
        self.assertNotIn("No required check", out)

    def test_filter_found_beside_read_error(self):
        _, code = self.run_audit(["build (backend)"], {"ci.yml": FILTERED}, "boom")
        self.assertEqual(code, setup_repo.EXIT_PATH_FILTERED)

    def test_unmatched_check_is_not_clean(self):
        out, code = self.run_audit(["missing"], {"ci.yml": UNFILTERED})
        self.assertEqual(code, 0)
        self.assertIn("not checked: ['missing']", out)
        self.assertNotIn("No required check", out)

    def test_clean(self):
        out, code = self.run_audit(["test"], {"ci.yml": UNFILTERED})
        self.assertEqual(code, 0)
        self.assertIn("No required check", out)


class DefaultEnvFile(unittest.TestCase):
    def test_by_platform_and_hermes_home(self):
        home = Path.home()
        for platform, env, want in (
            ("linux", {}, home / ".hermes"),
            ("win32", {}, home / "AppData" / "Local" / "hermes"),
            ("linux", {"HERMES_HOME": "x"}, Path("x")),
        ):
            with (
                self.subTest(platform=platform, env=env),
                mock.patch.object(setup_repo.sys, "platform", platform),
                mock.patch.dict(os.environ, env),
                mock.patch.object(Path, "home", return_value=home),
            ):
                if not env:
                    os.environ.pop("HERMES_HOME", None)
                self.assertEqual(setup_repo.default_env_file(), want / ".env")


class CheckMatching(unittest.TestCase):
    def test_matrix_check_matches_job_id(self):
        filtered, unmatched = setup_repo.find_path_filtered(
            ["build (backend)", "build (frontend)"],
            {".github/workflows/ci.yml": FILTERED},
        )
        self.assertEqual(
            [f[0] for f in filtered], ["build (backend)", "build (frontend)"]
        )
        self.assertEqual(filtered[0][1:], (".github/workflows/ci.yml", ["paths"]))
        self.assertEqual(unmatched, [])

    def test_plain_job_id_and_display_name(self):
        text = FILTERED.replace("  build:\n", "  build:\n    name: Compile\n").replace(
            "    strategy:\n      matrix:\n        part: [backend, frontend]\n", ""
        )
        files = {"ci.yml": text}
        for check in ("build", "Compile"):
            with self.subTest(check=check):
                self.assertEqual(
                    len(setup_repo.find_path_filtered([check], files)[0]), 1
                )
        self.assertEqual(
            setup_repo.find_path_filtered(["build (backend)"], files),
            ([], ["build (backend)"]),
        )

    def test_expression_in_job_name(self):
        text = "on:\n  pull_request:\n    paths: ['a']\njobs:\n  x:\n    name: build (${{ matrix.part }})\n    strategy:\n      matrix:\n        part: [a]\n"
        filtered, _ = setup_repo.find_path_filtered(["build (a)"], {"ci.yml": text})
        self.assertEqual(len(filtered), 1)

    def test_reusable_workflow_caller(self):
        text = "on:\n  pull_request:\n    paths: ['a']\njobs:\n  baseline:\n    uses: o/r/.github/workflows/baseline.yml@main\n"
        filtered, _ = setup_repo.find_path_filtered(
            ["baseline / gate"], {"ci.yml": text}
        )
        self.assertEqual(len(filtered), 1)

    def test_step_uses_does_not_make_job_reusable(self):
        filtered, unmatched = setup_repo.find_path_filtered(
            ["build / x"], {"ci.yml": FILTERED}
        )
        self.assertEqual((filtered, unmatched), ([], ["build / x"]))

    def test_unfiltered_workflow_passes_and_unknown_check_is_unmatched(self):
        filtered, unmatched = setup_repo.find_path_filtered(
            ["test", "missing"], {"ci.yml": UNFILTERED}
        )
        self.assertEqual(filtered, [])
        self.assertEqual(unmatched, ["missing"])


if __name__ == "__main__":
    unittest.main()
