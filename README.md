# ci-standards

Shared CI for Julian's repos. Every repo runs the same baseline checks, gets an AI review comment on each pull request, and has a protected main branch that needs a passing CI run and one approval to merge.

The design and the decisions behind it are in `plans/ci-and-agent-merging.md` in the Hermes home directory.

## What runs

A repo calls two reusable workflows from its own `.github/workflows/ci.yml`.

`baseline.yml` runs on pull requests, and on pushes to main in public repos. A private repo skips the push run, because its minutes are billed and the change already passed on the PR. That gives up two things: catching a break from two PRs that each passed alone, and checking a direct push to main. Each language check runs only when the repo has files of that type.

| Check | Runs when the repo has |
| --- | --- |
| trailing whitespace, end of file newline, files over 1 MB, merge-conflict markers | any text file |
| gitleaks over the full git history | always |
| ruff check and ruff format --check | `.py` files |
| shellcheck and shfmt -d | `.sh` or `.bash` files, or files without an extension that have a shell shebang |
| PSScriptAnalyzer, in `pwsh` on Linux | `.ps1` or `.psm1` files |
| eslint, and prettier --check | `.js`, `.jsx`, `.ts`, `.tsx`, `.mjs`, `.cjs` files |
| hadolint | a `Dockerfile`, `Dockerfile.*` or `*.Dockerfile` |
| yamllint | `.yml` or `.yaml` files |
| `docker compose config` | YAML files with a top-level `services:` key |

All checks are steps of one job, `gate`. Each check step runs even when an earlier one fails, so one run lists every problem, and the job fails if any of them failed. That job, shown as `baseline / gate`, is the check branch protection requires.

Tool versions are pinned at the top of `baseline.yml`, and the downloaded binaries are checked against SHA-256 sums. The job runs on `ubuntu-slim`, the 1 vCPU runner, which costs a third as much per minute as `ubuntu-latest` and stops a job after 15 minutes.

PSScriptAnalyzer runs there too. The step first defines the aliases that Windows has and Linux lacks, so `PSAvoidUsingCmdletAliases` still reports `ls`, `rm` or `sort`. It is still weaker than on Windows, because Windows-only cmdlets do not exist on Linux and rules that look a command up cannot see them. For example, `New-Service` without its mandatory parameters passes, and so does `service` written for `Get-Service`.

Settings that differ from each tool's defaults:

- ruff uses the repo's `pyproject.toml` or `ruff.toml` when present.
- shfmt reads `.editorconfig` when present. Otherwise it checks two-space indents (`-i 2 -ci`).
- eslint runs only when the repo configures it. Prettier runs with the repo's config if there is one, and otherwise checks JS and TS files with its defaults. Either way the repo's dependencies install first when a `package.json` exists.
- hadolint fails on warnings and errors, not on info.
- yamllint uses the `relaxed` preset with no line-length limit and no document-start marker. A `.yamllint`, `.yamllint.yml` or `.yamllint.yaml` in the repo replaces it.
- PSScriptAnalyzer fails on errors and warnings except `PSAvoidUsingWriteHost`. A `PSScriptAnalyzerSettings.psd1` in the repo replaces that.
- gitleaks uses `.gitleaks.toml` when the repo has one.

Excluding files: a repo can keep stored data out of every check except gitleaks with a `.ci-exclude` file at its root. One git glob pathspec per line, `#` starts a comment, and `**` matches any number of directories:

```text
# Frozen run output, not code.
results/**
fixtures/**/*.patch
```

A pull request is checked with the base branch's `.ci-exclude`, so a change to it takes effect once it is merged. To exclude files a repo does not have yet, merge the `.ci-exclude` change first. A push run reads the file it checked out.

The excluded files skip the whitespace, end-of-file, large-file, ruff, shellcheck, shfmt, prettier, hadolint, yamllint and compose checks. To exclude a directory, write `dir/**`, because a bare `dir` or `dir/` matches nothing. A pattern git rejects fails the run. The excluded files are still scanned by gitleaks, so exclude a path from gitleaks with an allowlist in `.gitleaks.toml`. eslint, prettier on a repo with a prettier config, and PSScriptAnalyzer read their own ignore files and do not use `.ci-exclude`. The pre-push hook does not read it either; mirror the paths in an `exclude:` regex in `.pre-commit-config.yaml`.

`ai-review.yml` runs on pull requests, after `baseline`. It asks Jev, TypeSafe's decision model (`typesafe/jev-1.14`, $0.042 per million input tokens, output free), yes/no questions about the whole change through the OpenRouter Decisions API (`POST https://openrouter.ai/api/v1/decisions`). Jev is not a chat model. It returns a probability per question, not text. The workflow posts the answers as one comment, and later pushes to the same PR update that comment.

Six questions decide the result, and each asks whether there is a problem: obvious bug, breaks a review rule, secret or credential, debug leftovers, tests missing, and out of scope. The same request also asks one question per review rule, so the comment can name the rule that scored high. Those are information only. The state sent with the questions holds the PR title and description, the rules, the list of changed files and the diff.

- P(problem) of 0.7 or more on any of the six fails the check. From 0.4 up to 0.7 the check passes and the row is marked unsure. Below 0.4 it passes.
- A score from 0.65 to 0.75 is asked twice more, and the median of the three decides. The comment shows all three.
- The comment is a table with each question, its answer, its probability and its result, then what was not reviewed, the rules that scored 0.4 or more and the files in each round (only counts above 300 files).
- CI results and merge state come from the GitHub API and are listed separately in the comment. The model is not asked about them.
- It is a comment only. It never approves or requests changes. A reviewer's approval is the gate.
- `REVIEW.md` is read from the base branch, so a PR cannot loosen its own review. The default rules are in the workflow. A rule is a list item, with any indented lines under it.
- The whole change goes in one request, using Jev's [long-context mode](https://docs.typesafe.ai/models#long-context): 262,144 tokens instead of 64,000 per request and 32,000 per question. The workflow sends TypeSafe's `TypeSafe-Danger-Zone-Long-Context` header. In tests on 2026-12-27, OpenRouter took long requests with or without it, and about 900,000 bytes of code or JSON fit. TypeSafe says accuracy can drop as a request gets longer.
- A change too big for one request is reviewed in rounds. Files that share a name with their test (`photos.py` and `test_photos.py`) stay in the same round when they fit, and a file too big for one round is split between lines. Each question shows its worst round, and the comment says how many there were. The workflow starts at 900,000 bytes, and when the API answers `max_tokens_exceeded` it repacks into smaller rounds.
- Anything not reviewed fails the check and is named in the comment: a binary file, a submodule or a Git LFS file that was added or changed, or input the model says it read only in part. The exceptions are never reviewed, do not fail the check, and are named in every comment: lock files (`package-lock.json`, `yarn.lock`, `pnpm-lock.yaml`, `poetry.lock`, `uv.lock`, `Cargo.lock`, `go.sum`, `flake.lock`), `.min.js` and `.min.css` files, and binary or LFS image and font files (`png`, `jpg`, `jpeg`, `gif`, `webp`, `avif`, `ico`, `icns`, `bmp`, `tif`, `tiff`, `heic`, `heif`, `woff`, `woff2`, `ttf`, `otf`, `eot`). A text file with one of the image or font extensions is reviewed, and so are `svg` and text that replaces a binary file. A file renamed to one of these names from a name outside its list is not exempt. A list of more than 200 names ends with a count, and the job log has all of them. A PR description or `REVIEW.md` too large to send whole fails the check too. Neither is cut.
- The diff comes from `git`, because the GitHub API leaves out large patches. The job fetches the merge base and the head commit into a bare repository and compares them. Nothing is checked out.
- IP addresses and email addresses are replaced with `<ip>` and `<email>` before sending, because the OpenRouter guardrail rejects them.
- If the key is missing, or `git` or OpenRouter fails, the job fails and the comment says why. It does not quietly pass.
- A PR with merge conflicts does not trigger any workflow, so its required checks stay pending until the conflict is resolved.
- The workflow input `dry-run: true` builds the requests and posts a stub comment without calling the model. It exists for testing the plumbing.
- The first step of the `review` job adds `julian-heidt` as assignee on every PR whose author is someone else (agent apps, Renovate, anyone). Julian gets many work review requests, so assignment replaces a review request. The step needs `pull-requests: write`, which `templates/ci.yml` already grants on the `ai-review` job. A caller with a narrower `permissions:` block must add that line. The step skips PRs Julian wrote and PRs he is already assigned to.
- The second step runs `gh pr merge "$PR_URL" --auto --squash` on every PR, whoever wrote it (agents, Renovate, Julian). This enables auto-merge and is not a merge: GitHub merges only after an approving review and the required checks pass. The step skips draft PRs, which cannot have auto-merge, and PRs that already have it. If enabling fails, for example because the repo does not allow auto-merge or a fork PR has a read-only token, the step logs a warning and the job goes on, so it never fails `ai-review / review`. The template lists `ready_for_review` under `pull_request` types, so marking a draft ready runs the step.
- Because of that step, the `review` job holds `contents: write` and `pull-requests: write`. The job never checks out PR code and runs nothing from the PR, and it has to stay that way. `templates/ci.yml` grants both permissions on the `ai-review` job only, and a caller with a narrower `permissions:` block must add `contents: write`. **Order:** a reusable workflow that asks for more permission than its caller grants fails at startup validation, and the `ai-review / review` check never runs. Update each caller first, then merge a change here that asks for more.

The model id is set in `AI_REVIEW_MODEL` in `ai-review.yml`. `typesafe/jev-1.13` is the fallback id. Probabilities differ between decision models, so re-check the thresholds after changing it.

## Releases

Callers pin each reusable workflow to the commit SHA of a release, with the tag in a comment:

```yaml
uses: julian-heidt/ci-standards/.github/workflows/baseline.yml@7c1e00f2bb7decd69acebdd37c570ae08cbe5c42 # v1.0.0
```

This repo is public and its workflows run in other repos with their token and secrets, so a push to `main` must not reach them by itself. `ai-review` gets one secret by name, `OPENROUTER_CI_KEY`, never `secrets: inherit`.

A change here reaches a caller only after a new release and a pin bump in that repo. To release, tag a commit on `main` whose CI passed (`gh release create vX.Y.Z --target <sha>`), then update the SHA and tag in `templates/ci.yml` and in the callers. Renovate, where a repo runs it, reads the tag comment and proposes the bump. That bump PR runs the new workflows before anyone approves it, so read the release before tagging it.

## Post-merge dispatch

Auto-merge merges as `GITHUB_TOKEN`, and GitHub starts no workflows for a push made with that token. A repo whose `main` has a push-triggered workflow, such as an image build that a deploy pulls from, would merge a PR and never run it. `workflow_dispatch` is the documented exception: `GITHUB_TOKEN` may start a workflow that way. A review event is created by the reviewer, not by `GITHUB_TOKEN`, so it does start workflows.

`post-merge-dispatch.yml` is a reusable workflow that uses both facts. The caller runs it on `pull_request_review`. It does nothing unless the review is an approval on a PR from the same repo, not a fork, into the default branch. It then checks the PR every 15 seconds for up to 20 minutes. That covers the time the required checks take to finish, since auto-merge waits for them. When the PR is merged, it goes on only if GitHub Actions did the merge, because a merge by Julian or an app already starts the push workflows. It then runs `gh workflow run FILE --ref main` for each file in the `dispatch` input. If the PR is closed without merging, or is still open after 20 minutes, it logs a notice and ends without failing. A file that does not exist or has no `workflow_dispatch` trigger logs a warning and does not fail the run. A second approval of the same PR cancels the first run, so the dispatch happens once.

The inputs:

| Input | Meaning |
| --- | --- |
| `dispatch` | Workflow file names to dispatch after the merge, separated by spaces or newlines, for example `build.yml` |
| `paths` | Optional. An extended regex, not a glob, matched against the names of the files the PR changed, for example `^src/.*\.ts$`. The workflows are dispatched only when a file matches. Empty means always dispatch. If the file list cannot be read or grep rejects the regex, it dispatches. |

`workflow_dispatch` ignores a workflow's `paths:` filter, so set `paths` to match the filter on the push trigger. It applies to every file named in `dispatch`.

The job needs `actions: write`, `pull-requests: read` and `contents: read`, and uses only `GITHUB_TOKEN`. The commented job in `templates/ci.yml` carries that `permissions:` block, so uncomment it with the job.

To use it, uncomment the `post-merge-dispatch` job in the repo's `ci.yml` and set `dispatch`. Every workflow it names must have `workflow_dispatch:` under `on:`, next to its `push:` trigger. The template skips `baseline` on review events, and the `ai-review` jobs already run only on pull requests, so an approval runs nothing else. A repo with no push-on-main workflow can delete the `pull_request_review` trigger and the job. A PR is usually approved after the checks finish, so the wait is usually short. A dispatched run starts from the tip of `main`, which includes the merged PR and anything merged after it.

## Add a repo

1. Copy `templates/ci.yml` to `.github/workflows/ci.yml` in the repo. Keep its `permissions:` blocks as they are, including `contents: write` on the `ai-review` job, which the auto-merge step in `ai-review.yml` needs. Without that line the `ai-review / review` check never runs. Optionally copy `templates/.pre-commit-config.yaml` to `.pre-commit-config.yaml` and run `pre-commit install`.
2. Run the setup script (below) to protect main, enable auto-merge and delete-on-merge, and set the secret.
3. Open a PR with the two files. The checks are required from then on, so the PR itself shows whether the repo passes the baseline.

Private repos can call these workflows only because this repo's Actions access is set to "Accessible from repositories owned by the user". It was set once with:

```sh
echo '{"access_level":"user"}' | gh api -X PUT repos/julian-heidt/ci-standards/actions/permissions/access --input -
```

## Repo-specific tests

Add a job to the repo's own `ci.yml`, next to `baseline`:

```yaml
  tests:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
      - run: ./run-tests.sh
```

Add the job to `needs` on `ai-review` so the review sees its result, then make it required:

```sh
python scripts/setup-repo.py --repo julian-heidt/NAME --require-check tests
```

Every required check must run on every pull request. Do not put `paths:`, `paths-ignore:` or `branches:` filters on the `pull_request` trigger of a workflow that holds a required job. When a PR skips the filter, the workflow never starts, the required check stays pending forever, and even an approved PR stays blocked.

To run work only for some paths, run the job always and decide inside it. Compare against the base branch in the first step, and put an `if:` on the later steps. The job still finishes with success when it has nothing to do, so the check reports:

```yaml
on:
  pull_request:          # no paths: or paths-ignore: here

jobs:
  tests:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
        with:
          fetch-depth: 0
      - id: changed
        env:
          BASE: ${{ github.base_ref }}
        run: |
          if git diff --quiet "origin/$BASE...HEAD" -- backend/; then
            echo "run=false" >> "$GITHUB_OUTPUT"
          else
            echo "run=true" >> "$GITHUB_OUTPUT"
          fi
      - if: steps.changed.outputs.run == 'true'
        run: ./run-tests.sh
```

The setup script checks the `paths` part of this rule. `--require-check` reads the repo's workflows and refuses when the workflow behind the check has `paths` or `paths-ignore` on `pull_request`. `--audit` reports the same problem for the checks that are already required.

Put repo-specific review rules in `REVIEW.md` at the repo root. Write them as a plain list of things to flag or ignore.

## The setup script

`scripts/setup-repo.py` takes a repo and uses the `gh` login of whoever runs it, so run it as Julian. It:

1. Protects the default branch: pull requests required, `baseline / gate` and `ai-review / review` required, one approving review, stale approvals dismissed, force pushes and deletion blocked. Admins can bypass, which is how Julian merges his own PRs.

   A code owner review is not required, so an approval from an agent app counts and can unlock a merge. Who may approve which PR is set by the rules in `hermes-config`, not by GitHub.
2. Turns on auto-merge for the repo (`allow_auto_merge=true`), which the auto-merge step in `ai-review.yml` needs.
3. Turns on automatic deletion of head branches after merge (`delete_branch_on_merge=true`).
4. Sets the repo secret `OPENROUTER_CI_KEY` from the `OPENROUTER_CI_KEY` line in the Hermes `.env`: under `HERMES_HOME` if set, else `~/AppData/Local/hermes` on Windows and `~/.hermes` elsewhere. The value goes to `gh secret set` on stdin and is never printed.

The script does not add collaborators. Agents act as GitHub Apps (`julian-heidt-jarvis` on rack-pc, `julian-heidt-dume` on ai-laptop) that are installed on all of Julian's repos, so they already have repo access.

```sh
python scripts/setup-repo.py --repo julian-heidt/NAME --dry-run
python scripts/setup-repo.py --repo julian-heidt/NAME
```

Re-running is safe. Run it again to add a required check or after rotating the key. Checks the branch already requires are kept, with the app each one is tied to, even when the run does not name them. The script never removes a required check: do that by hand on the repo's branch protection settings page on GitHub. Removing one of the two default checks there does not last, because the next run adds it back. If the current protection cannot be read (anything but success or 404, which means the branch is not protected), the script stops before changing anything. `--dry-run` prints the settings and what is already in place, and changes nothing. `--env-file` points at a different dotenv file. `--branch` protects a branch other than the default.

Branch protection on a private repo needs GitHub Pro. On the Free plan GitHub answers 403 and the script exits with code 3 and a message saying so.

Exit code 4 means a required check comes from a workflow with `paths` or `paths-ignore` on its `pull_request` trigger. Before applying any `--require-check`, the script reads the repo's `.github/workflows` and matches the check to a job by name or id, including matrix forms such as `build (backend)`. A match with a path filter stops the script with code 4 before anything changes. `--allow-path-filtered` overrides that. A check that matches no job only prints a warning. `--audit` reads the checks already required on the branch, prints the ones from path-filtered workflows, exits with code 4 if there are any, and changes nothing. If it finds none but could not read every workflow, it exits with code 1. Checks that match no job are listed as not checked. Reading branch protection needs admin access, so with a read-only token the audit stops with the 403 message.

## Agents

Agents open PRs with `gh pr create --assignee julian-heidt`, so the assignment exists before CI runs. The assign step in `ai-review.yml` covers PRs opened without it.

Right after that, agents run `gh pr merge <n> --auto --squash` on every PR they open. This enables auto-merge and is not a merge. The PR merges only once it is approved and the required checks pass. Jarvis approves the team agents' PRs and Julian approves the rest, as `rules/base.md` in `hermes-config` sets out. Agents never merge directly, never use `--admin` and never approve their own PR. The auto-merge step in `ai-review.yml` does the same for every PR, so the agent command is a harmless repeat and a PR opened without it is still covered.

The agent or team that opened a PR watches its checks. When `ai-review / review` fails, it investigates the comment, since it knows why the change was made. No second model reviews the change.

## Pre-push hook

`templates/.pre-commit-config.yaml` runs the same linters and gitleaks at the `pre-push` stage. It needs `pre-commit` and `gitleaks` on the PATH, plus node, docker and pwsh for the hooks that use them. The `rev` pins match the versions in `baseline.yml`. Update both together.
