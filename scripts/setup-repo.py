#!/usr/bin/env python3
"""Apply the ci-standards repo rules to one GitHub repo with the gh CLI.

Run it as Julian's gh login. It is safe to run again: every step sets state
instead of adding to it.
"""

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

SECRET_NAME = "OPENROUTER_CI_KEY"
REQUIRED_CHECKS = ["baseline / gate", "ai-review / review"]
EXIT_NEEDS_INPUT = 3


def default_env_file() -> Path:
    home = os.environ.get("HERMES_HOME") or str(
        Path.home() / "AppData" / "Local" / "hermes"
    )
    return Path(home) / ".env"


def read_env_value(path: Path, name: str) -> str | None:
    """Return the last non-empty value of NAME in a dotenv file, without logging it."""
    if not path.is_file():
        return None
    value = None
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        line = line.removeprefix("export ")
        key, sep, raw = line.partition("=")
        if sep and key.strip() == name:
            raw = raw.strip()
            if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "\"'":
                raw = raw[1:-1]
            value = raw or None
    return value


def gh(args: list[str], stdin: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["gh", *args], input=stdin, capture_output=True, text=True, check=False
    )


def gh_api(
    method: str, path: str, body: dict | None = None
) -> tuple[int, dict | list | None, str]:
    """Call the GitHub API. Returns (http status or 0, parsed JSON or None, error text)."""
    args = ["api", "-X", method, "-H", "Accept: application/vnd.github+json", path]
    stdin = None
    if body is not None:
        args += ["--input", "-"]
        stdin = json.dumps(body)
    proc = gh(args, stdin)
    text = proc.stdout.strip()
    parsed = None
    if text:
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            parsed = None
    if proc.returncode == 0:
        return 200, parsed, ""
    status = 0
    message = proc.stderr.strip()
    if isinstance(parsed, dict):
        status = int(parsed.get("status") or 0)
        message = parsed.get("message") or message
    if not status and "HTTP " in proc.stderr:
        digits = proc.stderr.split("HTTP ", 1)[1][:3]
        status = int(digits) if digits.isdigit() else 0
    return status, parsed, message


def needs_pro(status: int, message: str) -> bool:
    return status == 403 and "upgrade" in message.lower()


def protection_payload(contexts: list[str]) -> dict:
    return {
        "required_status_checks": {"strict": False, "contexts": contexts},
        "enforce_admins": False,
        "required_pull_request_reviews": {
            "required_approving_review_count": 1,
            "dismiss_stale_reviews": True,
            "require_code_owner_reviews": False,
        },
        "restrictions": None,
        "allow_force_pushes": False,
        "allow_deletions": False,
    }


def describe_current_protection(repo: str, branch: str) -> str:
    status, data, message = gh_api("GET", f"repos/{repo}/branches/{branch}/protection")
    if status == 200 and isinstance(data, dict):
        contexts = (data.get("required_status_checks") or {}).get("contexts", [])
        return f"protected already, required checks: {contexts or 'none'}"
    if status == 404:
        return "not protected"
    if needs_pro(status, message):
        return "cannot be protected on this plan (private repo, GitHub Pro not active)"
    return f"unknown (HTTP {status}: {message})"


def fail_needs_pro(repo: str) -> None:
    print(
        f"\nGitHub refused branch protection on {repo} with 403 'Upgrade to GitHub Pro'.\n"
        "Julian: upgrade julian-heidt to GitHub Pro (github.com/settings/billing/plans),\n"
        "then re-run this script. Nothing else was changed after this step.",
        file=sys.stderr,
    )
    sys.exit(EXIT_NEEDS_INPUT)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--repo",
        required=True,
        help="OWNER/NAME, for example julian-heidt/app-monitoring",
    )
    parser.add_argument(
        "--branch", help="branch to protect, default is the repo's default branch"
    )
    parser.add_argument(
        "--agent-user",
        help="machine account to add as a collaborator with write access",
    )
    parser.add_argument(
        "--require-check",
        action="append",
        default=[],
        metavar="CONTEXT",
        help="extra required check, for example 'tests'. Repeatable.",
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        default=default_env_file(),
        help="dotenv file holding " + SECRET_NAME,
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print what would change and change nothing",
    )
    args = parser.parse_args()

    status, repo_info, message = gh_api("GET", f"repos/{args.repo}")
    if status != 200 or not isinstance(repo_info, dict):
        sys.exit(
            f"Cannot read {args.repo} (HTTP {status}: {message}). Check the name and `gh auth status`."
        )
    branch = args.branch or repo_info["default_branch"]
    visibility = "private" if repo_info.get("private") else "public"
    can_admin = bool((repo_info.get("permissions") or {}).get("admin"))
    contexts = REQUIRED_CHECKS + [
        c for c in args.require_check if c not in REQUIRED_CHECKS
    ]
    payload = protection_payload(contexts)
    secret_value = read_env_value(args.env_file, SECRET_NAME)

    print(f"Repo:    {args.repo} ({visibility}), branch {branch}")
    print(
        f"Admin:   {'yes' if can_admin else 'NO, the gh login cannot change settings here'}"
    )
    print(f"Today:   {describe_current_protection(args.repo, branch)}")
    print(f"\n1. Protect {branch} with:")
    print(json.dumps(payload, indent=2))
    print("\n2. Enable auto-merge on the repo (allow_auto_merge=true).")
    if args.agent_user:
        print(
            f"3. Add {args.agent_user} as a collaborator with write access (the account must accept the invite)."
        )
    else:
        print("3. No --agent-user given, so no collaborator is added.")
    print(
        f"4. Set the repo secret {SECRET_NAME} from {args.env_file}, piped over stdin. Value in file: {'found' if secret_value else 'MISSING'}."
    )

    if args.dry_run:
        print("\nDry run, nothing changed.")
        if not secret_value:
            print(
                f"A real run would stop before changing anything: {SECRET_NAME} is missing."
            )
        return

    if not secret_value:
        print(
            f"\n{SECRET_NAME} is missing or empty in {args.env_file}.\n"
            f"Julian: add a line {SECRET_NAME}=<OpenRouter key capped at $5 a month> to that file, then re-run.",
            file=sys.stderr,
        )
        sys.exit(EXIT_NEEDS_INPUT)
    if not can_admin:
        sys.exit(f"The gh login has no admin access to {args.repo}.")

    status, _, message = gh_api(
        "PUT", f"repos/{args.repo}/branches/{branch}/protection", payload
    )
    if needs_pro(status, message):
        fail_needs_pro(args.repo)
    if status != 200:
        sys.exit(f"Branch protection failed (HTTP {status}): {message}")
    print(f"\nProtected {branch}.")

    status, _, message = gh_api(
        "PATCH", f"repos/{args.repo}", {"allow_auto_merge": True}
    )
    if status != 200:
        sys.exit(f"Enabling auto-merge failed (HTTP {status}): {message}")
    print("Auto-merge enabled.")

    if args.agent_user:
        status, _, message = gh_api(
            "PUT",
            f"repos/{args.repo}/collaborators/{args.agent_user}",
            {"permission": "push"},
        )
        if status != 200:
            sys.exit(f"Adding {args.agent_user} failed (HTTP {status}): {message}")
        print(
            f"Added {args.agent_user} with write access. The account has to accept the invitation."
        )

    proc = gh(["secret", "set", SECRET_NAME, "--repo", args.repo], stdin=secret_value)
    if proc.returncode != 0:
        sys.exit(f"Setting {SECRET_NAME} failed: {proc.stderr.strip()}")
    print(f"Secret {SECRET_NAME} set.")


if __name__ == "__main__":
    main()
