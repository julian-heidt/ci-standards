#!/usr/bin/env python3
"""Fail a pull request whose title does not say what kind of change it is.

The title comes from the PR_TITLE environment variable. It is untrusted text,
so it must never be pasted into a shell line.

Accepted: fix, feat, refactor, docs or chore, an optional (scope), an optional
!, a colon, a space and some text. Run: python scripts/check_title.py
"""

import os
import re
import sys

KINDS = ("fix", "feat", "refactor", "docs", "chore")
PATTERN = re.compile("(?:" + "|".join(KINDS) + r")(?:\([^()]+\))?!?: +\S")


def main() -> int:
    title = os.environ.get("PR_TITLE", "")
    if not title.strip():
        print(
            "The PR title was not passed in (PR_TITLE is empty or missing).",
            file=sys.stderr,
        )
        return 1
    if PATTERN.match(title):
        return 0
    print(f'PR title: "{title}"', file=sys.stderr)
    print("It does not start with a kind of change.", file=sys.stderr)
    print(
        f'Start it with one of {", ".join(KINDS)}, for example "chore: {title}".',
        file=sys.stderr,
    )
    print('Change it with: gh pr edit <number> --title "chore: ..."', file=sys.stderr)
    print(
        "Then push again, because a new title alone does not rerun this check. "
        'An empty commit is enough: git commit --allow-empty -m "chore: rerun checks"',
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
