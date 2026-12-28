"""Tests for setup-repo.py. Run: python scripts/test_setup_repo.py"""

import importlib.util
import unittest
from pathlib import Path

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
