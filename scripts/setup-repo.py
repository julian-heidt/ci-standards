#!/usr/bin/env python3
"""Apply the ci-standards repo rules to one GitHub repo with the gh CLI.

Run it as Julian's gh login. It is safe to run again: every step sets state,
except that required checks already on the branch are kept and only added to.

Before it applies a --require-check it reads the repo's workflows and refuses
(exit code 4) if the workflow behind the check has paths or paths-ignore on
pull_request. --audit lists such checks among the ones already required.
"""

import argparse
import base64
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import quote

SECRET_NAME = "OPENROUTER_CI_KEY"
REQUIRED_CHECKS = ["baseline / gate", "ai-review / review"]
# Exit codes: 1 is any other failure, 3 means Julian must act (GitHub Pro, missing key).
EXIT_NEEDS_INPUT = 3
# 4 means a required check comes from a workflow whose pull_request trigger has
# `paths` or `paths-ignore`. Such a workflow does not start on PRs that touch
# other files, so the required check stays pending and the PR stays blocked.
# `--require-check` refuses with 4 unless `--allow-path-filtered` is given.
# `--audit` exits with 4 when it finds such a check.
EXIT_PATH_FILTERED = 4
PR_EVENTS = ("pull_request", "pull_request_target")
FILTER_KEYS = ("paths", "paths-ignore")


def default_env_file() -> Path:
    home = os.environ.get("HERMES_HOME")
    if home:
        return Path(home) / ".env"
    if sys.platform == "win32":
        return Path.home() / "AppData" / "Local" / "hermes" / ".env"
    return Path.home() / ".hermes" / ".env"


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


def merge_checks(protection: dict, wanted: list[str]) -> list[dict]:
    """Keep every check the branch already requires and add the missing wanted ones."""
    required = protection.get("required_status_checks") or {}
    # A null app_id means any app. Omitting it in the PUT would pin a recent one.
    checks = [
        {
            "context": c["context"],
            "app_id": -1 if c.get("app_id") is None else c["app_id"],
        }
        for c in required.get("checks") or []
    ]
    present = {c["context"] for c in checks}
    for context in [*(required.get("contexts") or []), *wanted]:
        if context not in present:
            checks.append({"context": context})
            present.add(context)
    return checks


def protection_payload(checks: list[dict]) -> dict:
    return {
        "required_status_checks": {"strict": False, "checks": checks},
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


def describe_current_protection(status: int, data, message: str) -> str:
    if status == 200 and isinstance(data, dict):
        contexts = [c["context"] for c in merge_checks(data, [])]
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


# Workflow parsing. The script has no PyYAML dependency, so this is a small
# indentation-based reader that handles what workflow files use: nested keys,
# block lists, inline lists, block scalars (`run: |`) and comments. It does not
# handle anchors or multi-line flow collections. It reads the trigger key `on`
# as a plain string, so the PyYAML quirk of parsing `on` as boolean True does
# not apply. The key `true`/`True` is accepted as well in case a file was
# written that way.

_KEY_LINE = re.compile(r"""^("[^"]*"|'[^']*'|[^\s'"\[{][^:]*?)\s*:(?:\s+(.*))?$""")
_BLOCK_SCALAR = re.compile(r"^[|>][+-]?\d*[+-]?$")
_EXPRESSION = re.compile(r"\$\{\{.*?\}\}")


def _strip_comment(line: str) -> str:
    quote_char = None
    for i, ch in enumerate(line):
        if quote_char:
            if ch == quote_char:
                quote_char = None
        elif ch in "\"'":
            quote_char = ch
        elif ch == "#" and (i == 0 or line[i - 1].isspace()):
            return line[:i].rstrip()
    return line


def _unquote(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value


def _new_node(value: str = "") -> dict:
    return {"value": value, "children": {}, "items": []}


def parse_workflow(text: str) -> dict:
    """Read workflow YAML into nested nodes: {"value", "children", "items"}."""
    root = _new_node()
    stack = [(-1, root)]
    skip_below = None  # indent of a key whose block scalar is being skipped
    for raw in text.splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("#") or stripped in ("---", "..."):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        if skip_below is not None:
            if indent > skip_below:
                continue
            skip_below = None
        line = _strip_comment(stripped)
        while line == "-" or line.startswith("- "):
            rest = line[1:]
            indent += 1 + len(rest) - len(rest.lstrip())
            line = rest.strip()
        if not line:
            continue
        while stack[-1][0] >= indent:
            stack.pop()
        parent = stack[-1][1]
        match = _KEY_LINE.match(line)
        if not match:
            parent["items"].append(_unquote(line))
            continue
        key = _unquote(match.group(1))
        value = (match.group(2) or "").strip()
        if _BLOCK_SCALAR.match(value):
            skip_below = indent
            value = ""
        node = _new_node(value)
        parent["children"][key] = node
        stack.append((indent, node))
    return root


def pull_request_filters(text: str) -> list[str]:
    """Return the path filters (`paths`, `paths-ignore`) on the workflow's pull_request trigger.

    An empty list means the workflow starts on every pull request, or has no
    pull_request trigger at all.
    """
    children = parse_workflow(text)["children"]
    trigger = next((children[k] for k in ("on", "true", "True") if k in children), None)
    if trigger is None:
        return []
    found = set()
    for event in PR_EVENTS:
        node = trigger["children"].get(event)
        if node is not None:
            found.update(k for k in FILTER_KEYS if k in node["children"])
            # Flow style: `pull_request: { paths: [...] }`
            found.update(
                re.findall(r"(?<![\w-])(paths-ignore|paths)\s*:", node["value"])
            )
    # Flow style: `on: { pull_request: { paths: [...] } }`
    for event in PR_EVENTS:
        for body in re.findall(event + r"\s*:\s*\{([^{}]*)\}", trigger["value"]):
            found.update(re.findall(r"(?<![\w-])(paths-ignore|paths)\s*:", body))
    return sorted(found)


def workflow_jobs(text: str) -> list[dict]:
    """List the jobs of a workflow: id, display name, matrix flag, reusable-call flag."""
    jobs = parse_workflow(text)["children"].get("jobs")
    result = []
    for job_id, node in (jobs["children"] if jobs else {}).items():
        children = node["children"]
        name = _unquote(children["name"]["value"]) if "name" in children else ""
        strategy = children.get("strategy")
        result.append(
            {
                "id": job_id,
                "name": name or job_id,
                "matrix": bool(strategy and "matrix" in strategy["children"]),
                "reusable": "uses" in children,
            }
        )
    return result


def _label_regex(label: str) -> str:
    parts = _EXPRESSION.split(label)
    return ".+".join(re.escape(p) for p in parts)


def job_matches_check(job: dict, check: str) -> bool:
    """True when the job produces the status check named `check`.

    A matrix job reports as `name (value)`, so `build (backend)` matches a
    matrix job named or id'd `build`. A job that calls a reusable workflow
    reports as `caller / called`, so `baseline / gate` matches the caller job
    `baseline`.
    """
    check = check.strip()
    for label in {job["id"], job["name"]}:
        pattern = _label_regex(label)
        if re.fullmatch(pattern, check):
            return True
        if job["matrix"] and re.fullmatch(pattern + r" \(.+\)", check):
            return True
        if job["reusable"] and re.fullmatch(pattern + r" / .+", check):
            return True
    return False


def find_path_filtered(
    checks: list[str], workflows: dict[str, str]
) -> tuple[list[tuple[str, str, list[str]]], list[str]]:
    """Match checks to workflow files. `workflows` maps file path to its text.

    Returns (filtered, unmatched). `filtered` holds (check, file, filters) for
    each check produced by a workflow whose pull_request trigger has a path
    filter. `unmatched` lists checks no workflow job produces.
    """
    filtered = []
    unmatched = []
    for check in checks:
        matched = False
        for path, text in sorted(workflows.items()):
            if any(job_matches_check(job, check) for job in workflow_jobs(text)):
                matched = True
                filters = pull_request_filters(text)
                if filters:
                    filtered.append((check, path, filters))
        if not matched:
            unmatched.append(check)
    return filtered, unmatched


def fetch_workflows(repo: str, ref: str) -> tuple[dict[str, str], str]:
    """Read .github/workflows/*.yml from the repo. Returns (files, error text)."""
    suffix = "?ref=" + quote(ref, safe="")
    status, listing, message = gh_api(
        "GET", f"repos/{repo}/contents/.github/workflows{suffix}"
    )
    if status == 404:
        return {}, ""
    if status != 200 or not isinstance(listing, list):
        return {}, f"HTTP {status}: {message}"
    files = {}
    for entry in listing:
        path = entry.get("path", "")
        if entry.get("type") != "file" or not path.endswith((".yml", ".yaml")):
            continue
        status, data, message = gh_api("GET", f"repos/{repo}/contents/{path}{suffix}")
        if status != 200 or not isinstance(data, dict) or "content" not in data:
            return files, f"{path}: HTTP {status}: {message}"
        files[path] = base64.b64decode(data["content"]).decode("utf-8", "replace")
    return files, ""


def check_path_filters(
    repo: str, ref: str, checks: list[str]
) -> tuple[list[tuple[str, str, list[str]]], list[str], str]:
    """Warn about unverifiable checks. Returns (filtered, unmatched, read error)."""
    workflows, error = fetch_workflows(repo, ref)
    if error:
        print(
            f"Warning: could not read all workflows of {repo}: {error}", file=sys.stderr
        )
    filtered, unmatched = find_path_filtered(checks, workflows)
    for check in unmatched:
        print(
            f"Warning: no workflow job in {repo} matches the check '{check}', so its path filters could not be checked.",
            file=sys.stderr,
        )
    return filtered, unmatched, error


def print_path_filtered(
    filtered: list[tuple[str, str, list[str]]], file=sys.stderr
) -> None:
    for check, path, filters in filtered:
        print(
            f"  '{check}' comes from {path}, whose pull_request trigger has {', '.join(filters)}.",
            file=file,
        )


def audit(repo: str, branch: str) -> None:
    """Report required checks that come from path-filtered workflows. Changes nothing."""
    status, data, message = gh_api("GET", f"repos/{repo}/branches/{branch}/protection")
    if status == 404:
        print(
            f"{branch} is not protected, so no checks are required. Nothing to audit."
        )
        return
    if status != 200 or not isinstance(data, dict):
        sys.exit(
            f"Cannot read branch protection of {repo}:{branch} (HTTP {status}: {message}). "
            "Run the audit with a gh login that can read it."
        )
    required = data.get("required_status_checks") or {}
    checks = list(required.get("contexts") or [])
    checks += [
        c["context"]
        for c in required.get("checks") or []
        if c.get("context") and c["context"] not in checks
    ]
    print(f"Required checks: {checks or 'none'}")
    filtered, unmatched, error = check_path_filters(repo, branch, checks)
    if not filtered:
        if error:
            sys.exit(
                f"Audit incomplete: could not read all workflows of {repo} ({error})."
            )
        if unmatched:
            print(f"No path filter found, but these were not checked: {unmatched}")
        else:
            print("No required check comes from a path-filtered workflow.")
        return
    print(
        "Required checks from path-filtered workflows (these stay pending on PRs that skip the paths):"
    )
    print_path_filtered(filtered, file=sys.stdout)
    print(
        "Fix: remove the paths filter and decide inside the job. See 'Repo-specific tests' in the README."
    )
    sys.exit(EXIT_PATH_FILTERED)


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
    parser.add_argument(
        "--audit",
        action="store_true",
        help="report required checks that come from path-filtered workflows and change nothing. Exits with code 4 if it finds any.",
    )
    parser.add_argument(
        "--allow-path-filtered",
        action="store_true",
        help="apply --require-check even when its workflow has paths or paths-ignore on pull_request",
    )
    args = parser.parse_args()
    if args.audit and args.require_check:
        parser.error(
            "--audit only reads the current required checks, drop --require-check"
        )

    status, repo_info, message = gh_api("GET", f"repos/{args.repo}")
    if status != 200 or not isinstance(repo_info, dict):
        sys.exit(
            f"Cannot read {args.repo} (HTTP {status}: {message}). Check the name and `gh auth status`."
        )
    branch = args.branch or repo_info["default_branch"]
    if args.audit:
        audit(args.repo, branch)
        return
    if args.require_check:
        filtered, _, _ = check_path_filters(args.repo, branch, args.require_check)
        if filtered and not args.allow_path_filtered:
            print(
                f"\nRefusing to require checks from path-filtered workflows in {args.repo}.\n"
                "A workflow with paths or paths-ignore on pull_request does not start on PRs\n"
                "that skip those paths, so the required check stays pending and the PR stays blocked:",
                file=sys.stderr,
            )
            print_path_filtered(filtered)
            print(
                "\nRemove the filter and decide inside the job (see 'Repo-specific tests' in the README),\n"
                "or pass --allow-path-filtered to require the check anyway. Nothing was changed.",
                file=sys.stderr,
            )
            sys.exit(EXIT_PATH_FILTERED)
        if filtered:
            print(
                "Warning: --allow-path-filtered given, requiring path-filtered checks:",
                file=sys.stderr,
            )
            print_path_filtered(filtered)
    visibility = "private" if repo_info.get("private") else "public"
    can_admin = bool((repo_info.get("permissions") or {}).get("admin"))
    status, current, message = gh_api(
        "GET", f"repos/{args.repo}/branches/{branch}/protection"
    )
    readable = status == 404 or (status == 200 and isinstance(current, dict))
    existing = current if status == 200 and readable else {}
    payload = protection_payload(
        merge_checks(existing, REQUIRED_CHECKS + args.require_check)
    )
    secret_value = read_env_value(args.env_file, SECRET_NAME)

    print(f"Repo:    {args.repo} ({visibility}), branch {branch}")
    print(
        f"Admin:   {'yes' if can_admin else 'NO, the gh login cannot change settings here'}"
    )
    print(f"Today:   {describe_current_protection(status, current, message)}")
    if readable:
        print(f"\n1. Protect {branch} with:")
        print(json.dumps(payload, indent=2))
    else:
        print(
            f"\n1. Protect {branch}: settings not shown, the existing required checks cannot be read."
        )
    print("\n2. Enable auto-merge on the repo (allow_auto_merge=true).")
    print("3. Delete head branches after merge (delete_branch_on_merge=true).")
    print(
        f"4. Set the repo secret {SECRET_NAME} from {args.env_file}, piped over stdin. Value in file: {'found' if secret_value else 'MISSING'}."
    )

    if args.dry_run:
        print("\nDry run, nothing changed.")
        if not secret_value:
            print(
                f"A real run would stop before changing anything: {SECRET_NAME} is missing."
            )
        if not readable:
            print(
                "A real run would stop before changing anything: branch protection cannot be read."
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
    if needs_pro(status, message):
        fail_needs_pro(args.repo)
    if not readable:
        sys.exit(
            f"Cannot read branch protection of {args.repo}:{branch} (HTTP {status}: {message}). "
            "Nothing was changed, so no required check is overwritten."
        )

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

    status, _, message = gh_api(
        "PATCH", f"repos/{args.repo}", {"delete_branch_on_merge": True}
    )
    if status != 200:
        sys.exit(f"Enabling delete-on-merge failed (HTTP {status}): {message}")
    print("Delete-on-merge enabled.")

    proc = gh(["secret", "set", SECRET_NAME, "--repo", args.repo], stdin=secret_value)
    if proc.returncode != 0:
        sys.exit(f"Setting {SECRET_NAME} failed: {proc.stderr.strip()}")
    print(f"Secret {SECRET_NAME} set.")


if __name__ == "__main__":
    main()
