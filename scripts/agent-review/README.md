# Review agent

Runs Claude Code headless on your machine, reviews one PR, and submits the review
as a GitHub App (`project-reviewer[bot]` or whatever you name it). Model usage
bills to your Claude subscription. It uses no GitHub Actions minutes.

Scope: this is step 1 of the plan (reviewer only). It reviews a PR you point it at.
There is no polling, fix loop, merge or issue pickup yet.

## One-time setup

1. Create a GitHub App (Settings > Developer settings > GitHub Apps).
   - Repository permissions: **Pull requests: Read & write**, **Contents: Read**,
     **Issues: Read** (to read acceptance criteria; the plan listed only the first
     two). Nothing else. No webhook needed.
   - Install it on this repo only.
2. Generate a private key, save the `.pem` outside the repo, `chmod 600` it.
3. `cp .env.example .env` and set `FLI_REVIEWER_APP_ID`, `FLI_REVIEWER_APP_KEY_FILE`,
   `FLI_REVIEW_OWNER` (your login; older setups used `FLI_REVIEW_AUTHORS`). `.env` is gitignored.
4. Give the reviewer its own Claude credentials. Two routes; the token wins if both exist.
   - **Long-lived token (preferred; use this for the label trigger).** Run
     `claude setup-token`, then save the token it prints to
     `~/.config/claude-reviewer/oauth-token` (`chmod 600`; the script refuses any other
     mode). Lines starting with `#` in that file are ignored, so note the creation date
     there: `# created 2026-11-13`. The token lasts about a year. When it expires, a
     review fails with a hint to regenerate it; the same file path is reused. Override
     the path with `FLI_REVIEW_CLAUDE_TOKEN_FILE`.

     **Several people on one machine:** list their logins in `FLI_REVIEW_OWNER` (comma-separated)
     and save each person's own token as `oauth-token-<login>` (lowercase, `chmod 600`) next to
     that file. A PR is reviewed on its author's token only. If that file is missing the review
     fails; it never falls back to another person's token or login, and
     `FLI_REVIEW_CLAUDE_TOKEN_FILE` is rejected when there is more than one owner.
     A machine that already lists several logins on one shared `oauth-token` will fail every
     review until each person has their own file, and a stray trailing comma in the list
     (`ian,`) counts as several owners. The per-author token is passed as `CLAUDE_CODE_OAUTH_TOKEN`;
     it is expected to win over any login stored in the config dir, so on a multi-owner machine
     do not leave a personal login there.
   - **Config-dir login (fallback, used only when there is no token file).** It uses its
     own config directory (`~/.config/claude-reviewer/claude`, override with
     `FLI_REVIEW_CLAUDE_CONFIG_DIR`), so it has a separate login and never reads your
     personal `~/.claude` settings or hooks:
     `CLAUDE_CONFIG_DIR=~/.config/claude-reviewer/claude claude auth login`. This login
     can expire while nobody is at the machine.

   Either way it bills to your subscription. The script unsets `ANTHROPIC_API_KEY` (it
   would switch billing to the API), `ANTHROPIC_AUTH_TOKEN` and, unless the token file
   is in use, `CLAUDE_CODE_OAUTH_TOKEN`, so a token that merely happens to be in the
   environment is never used. The token reaches `claude` as an environment variable, not
   an argument.
5. Linux only. Needs `gh`, `jq`, `openssl`, `curl`, `git`, `timeout` (GNU coreutils)
   and `flock` (util-linux).

## Use

```bash
DRY_RUN=1 scripts/agent-review/review-pr.sh 123   # print the review, post nothing
scripts/agent-review/review-pr.sh 123             # submit it
```

The script skips drafts, forks, closed PRs, and commits it already reviewed
(`FORCE=1` overrides the last one). Rerun after the author pushes.

## Safety design

PR text, issue text, the diff and file contents are untrusted. Several people can
open PRs, and each review spends your subscription. The model is assumed to be
injectable, so the design limits what an injected model can reach.

- **Claude has no tools** (`--tools ""`): no file access, no shell, no network. The
  app key, `.env`, Claude credentials and SSH keys are not reachable from it.
  Verified that a Read of an arbitrary local file is not executed.
- **Context is built by the script** from GitHub at the reviewed commit: diff, linked
  issues, and full contents of changed files (capped; skipped files are listed to the
  model, which must not approve what it could not see). `CLAUDE.md` comes from the
  base branch.
- **Two tokens.** A read token (contents/pull_requests/issues read, this repo only)
  is used by the script to gather context. The write token (pull_requests write,
  this repo only) is minted after Claude exits, only to submit the review. Neither
  is in Claude's environment.
- **Author allowlist** (`FLI_REVIEW_AUTHORS`) is required and fail-closed.
- **Body scan:** the review is not posted if it contains a PEM block, a GitHub or
  Anthropic token, or a JWT-shaped string. A backstop; the model has nothing
  secret to leak.
- Malformed output (no final `VERDICT:` line) posts nothing. The review is pinned
  to the reviewed `commit_id`, and bodies are cut to GitHub's size limit.
- Forks, drafts, closed PRs, and already-reviewed commits are skipped. If GitHub
  cannot render the diff (very large PRs), the model is told and must not approve.
- Claude runs from an empty directory with `--setting-sources user`, so nothing
  local is loaded. `ANTHROPIC_API_KEY` is unset, since it would switch billing to
  the API.

Trade-off: the model cannot explore files beyond the changed ones. If that proves
too limiting, the next step is a read-only GitHub MCP server given the read token.

## One review at a time

The script takes a lock (`flock`, in `review.lock` next to the reviewer's config
directory) before it does anything. If another review is running, from your terminal
or anywhere else on this machine, it waits (up to `FLI_REVIEW_LOCK_WAIT_SECS`,
default 3600, then it fails) and then runs. The lock frees itself when
the process exits, including when it is killed.

## Label trigger (self-hosted runner)

Add the `agent-review` label to a PR and `.github/workflows/agent-review.yml` runs
`drain-queue.sh` on a self-hosted runner on your machine. No hosted minutes are used,
and the app key and Claude login never leave that machine.

- `drain-queue.sh` reviews every open PR with the label, one at a time, each in its own
  fresh `review-pr.sh` run. It then removes `agent-review`, and adds
  `agent-review-failed` if that review failed. To re-review after a push, add the label
  again (`FORCE=1` is not needed: a new commit is a new sha).
- Which PR fired the event does not matter, so PRs labeled while a run is going are
  picked up. The workflow's concurrency group allows one running and one pending run.
- The workflow uses `pull_request_target`, so it always runs the version on `main`, and
  it runs the scripts from the runner's own clone, never from PR code. Only people with
  triage access or above can label, and `FLI_REVIEW_AUTHORS` still gates the author.

**Runner exposure.** `pull_request_target` only protects this workflow. Anyone who can
push a branch can add a different workflow with `runs-on: [self-hosted, linux,
agent-reviewer]`, and it would run on the machine that holds the app key and the Claude
login. Before going live: put the runner in a runner group limited to this repo, keep it
off any other repo, protect `.github/workflows/` (CODEOWNERS plus "Require review from
Code Owners" on `main`), and only keep the runner online while you want it.

One-time setup on the runner machine:

1. Clone the repo somewhere stable and keep it on `main`, for example
   `~/reviewer/E-Scout`. Put `.env` in `scripts/agent-review/` there, and log the
   reviewer's Claude in (setup above).
2. Install a GitHub Actions runner for this repo (Settings > Actions > Runners > New
   self-hosted runner) with the extra labels `linux,agent-reviewer`.
3. Add `FLI_REVIEWER_HOME=<path to the clone>` to the `.env` file in the runner's install
   directory (not a GitHub repo variable: the path belongs to this machine). The runner
   reads that file only at startup, so restart it afterwards
   (`sudo ./svc.sh stop && sudo ./svc.sh start`).
4. Create the labels `agent-review` and `agent-review-failed`.

## Branch protection

An approval from this app counts toward required approvals when the app has write
access and is not the PR author. So the bot alone can satisfy a "1 approval" rule
for PRs it reviews. That is acceptable for scaffolding. Before real data or
contractors, keep a human approval required on sensitive paths with CODEOWNERS.

## Test

`./test.sh` covers verdict parsing, secret scanning and JWT signing offline. The GitHub calls and
the Claude call have not been run end to end; that needs the app from setup.

## Still unverified

- Subscription rate-limit behaviour on large diffs.
