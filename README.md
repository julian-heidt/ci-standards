# ci-standards

Shared CI for Julian's repos. Every repo runs the same baseline checks, gets an AI review comment on each pull request, and has a protected main branch that needs a passing CI run and Julian's approval to merge.

The design and the decisions behind it are in `plans/ci-and-agent-merging.md` in the Hermes home directory.

## What runs

A repo calls two reusable workflows from its own `.github/workflows/ci.yml`.

`baseline.yml` runs on pull requests and on pushes to main. Each language check runs only when the repo has files of that type.

| Check | Runs when the repo has |
| --- | --- |
| trailing whitespace, end of file newline, files over 1 MB, merge-conflict markers | any text file |
| gitleaks over the full git history | always |
| ruff check and ruff format --check | `.py` files |
| shellcheck and shfmt -d | `.sh` or `.bash` files, or files with a shell shebang |
| PSScriptAnalyzer, on a Windows runner | `.ps1` or `.psm1` files |
| eslint, and prettier --check | `.js`, `.jsx`, `.ts`, `.tsx`, `.mjs`, `.cjs` files |
| hadolint | a `Dockerfile`, `Dockerfile.*` or `*.Dockerfile` |
| yamllint | `.yml` or `.yaml` files |
| `docker compose config` | YAML files with a top-level `services:` key |

Every step runs even when an earlier one fails, so one run lists every problem. The final `gate` job passes only when all of them passed or were skipped. That job, shown as `baseline / gate`, is the check branch protection requires.

Tool versions are pinned at the top of `baseline.yml`, and the downloaded binaries are checked against SHA-256 sums. The Linux job costs one runner for a few minutes. The Windows job starts only for repos with PowerShell files, and Windows minutes count double on private repos.

Settings that differ from each tool's defaults:

- ruff uses the repo's `pyproject.toml` or `ruff.toml` when present.
- shfmt reads `.editorconfig` when present. Otherwise it checks two-space indents (`-i 2 -ci`).
- eslint runs only when the repo configures it. Prettier runs with the repo's config if there is one, and otherwise checks JS and TS files with its defaults. Either way the repo's dependencies install first when a `package.json` exists.
- hadolint fails on warnings and errors, not on info.
- yamllint uses the `relaxed` preset with no line-length limit and no document-start marker. A `.yamllint`, `.yamllint.yml` or `.yamllint.yaml` in the repo replaces it.
- PSScriptAnalyzer fails on errors and warnings except `PSAvoidUsingWriteHost`. A `PSScriptAnalyzerSettings.psd1` in the repo replaces that.
- gitleaks uses `.gitleaks.toml` when the repo has one.

`ai-review.yml` runs on pull requests, after `baseline`. It collects the diff, the CI results for the head commit, the merge state, the default rules in the workflow and the repo's `REVIEW.md`. It sends them in one prompt to `deepseek/deepseek-v4-flash-0731` on OpenRouter ($0.06 per million input tokens, $0.18 per million output tokens when picked) and posts the answer as one comment. Later pushes to the same PR update that comment.

- It is a comment only. It never approves or requests changes, and the check is green whenever the review ran, even when the verdict is "blockers found". Julian's approval is the gate.
- `REVIEW.md` is read from the base branch, so a PR cannot loosen its own review.
- The prompt holds at most 100,000 characters of diff and 20,000 per file. Lock files are skipped. The comment says so when anything was cut.
- If the key is missing or OpenRouter fails, the job fails and the comment says why. It does not quietly pass.
- A PR with merge conflicts does not trigger any workflow, so its required checks stay pending until the conflict is resolved.
- The workflow input `dry-run: true` builds the prompt and posts a stub comment without calling the model. It exists for testing the plumbing.

The model id is set in `AI_REVIEW_MODEL` in `ai-review.yml`. To change it, pick a new id on OpenRouter and edit that one line.

## Add a repo

1. Copy `templates/ci.yml` to `.github/workflows/ci.yml` in the repo. Optionally copy `templates/.pre-commit-config.yaml` to `.pre-commit-config.yaml` and run `pre-commit install`.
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

Put repo-specific review rules in `REVIEW.md` at the repo root. Write them as a plain list of things to flag or ignore.

## The setup script

`scripts/setup-repo.py` takes a repo and uses the `gh` login of whoever runs it, so run it as Julian. It:

1. Protects the default branch: pull requests required, `baseline / gate` and `ai-review / review` required, one approving review, stale approvals dismissed, force pushes and deletion blocked. Admins can bypass, which is how Julian merges his own PRs.
2. Turns on auto-merge for the repo.
3. Turns on automatic deletion of head branches after merge (`delete_branch_on_merge=true`).
4. Sets the repo secret `OPENROUTER_CI_KEY` from the `OPENROUTER_CI_KEY` line in the Hermes `.env`. The value goes to `gh secret set` on stdin and is never printed.

The script does not add collaborators. Agents act as GitHub Apps (`julian-heidt-jarvis` on rack-pc, `julian-heidt-dume` on ai-laptop) that are installed on all of Julian's repos, so they already have repo access.

```sh
python scripts/setup-repo.py --repo julian-heidt/NAME --dry-run
python scripts/setup-repo.py --repo julian-heidt/NAME
```

Every step sets state, so re-running is safe. Run it again after changing the required checks or rotating the key. `--dry-run` prints the settings and what is already in place, and changes nothing. `--env-file` points at a different dotenv file. `--branch` protects a branch other than the default.

Branch protection on a private repo needs GitHub Pro. On the Free plan GitHub answers 403 and the script exits with code 3 and a message saying so.

## Pre-push hook

`templates/.pre-commit-config.yaml` runs the same linters and gitleaks at the `pre-push` stage. It needs `pre-commit` and `gitleaks` on the PATH, plus node, docker and pwsh for the hooks that use them. The `rev` pins match the versions in `baseline.yml`. Update both together.
