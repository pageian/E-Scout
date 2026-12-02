---
name: pr-review-loop
description: Get one or more pull requests through this repo's review agent: label them for review, wait for the review, answer the findings, and hand back approved PRs. Use whenever you open a PR in this repo, or when the user asks you to run the review process on a PR or a set of PRs (for example "/pr-review-loop 437 438").
---

# PR review loop

How a coding agent gets a PR through the review agent. It applies to one PR or several: run the loop
for each PR independently, and label and poll them together. It says nothing about how to choose or
implement the work; that comes from the user's prompt and `CLAUDE.md`.

Arguments: PR numbers. With none, use the PRs you opened in this session.

Run every command below from the `E-Scout` checkout (or one of its worktrees): `gh` takes
`{owner}/{repo}` from the current directory's remote. Check with `gh repo view --json nameWithOwner`
if unsure.

You merge the PR yourself once the reviewer has approved it (step 5). Never use `--admin` or
anything else that bypasses branch protection. Being asked to open a PR authorises pushing its branch,
pushing review fixes to it, and merging it after approval; it authorises nothing else.

## 1. The PR is ready for review

- Open it ready for review, not as a draft: the review agent skips drafts.
- First line of the body: `Closes #<n>` for each issue it finishes, or `Refs #<n>` if it does not
  finish one. If there is no issue, leave the line out and say so in **Why**. The reviewer reads linked issues for acceptance criteria.
- Body sections: **Why**, **What**, a **Decision to check** section when you chose between options,
  and **Not verified** saying plainly what you did not run or look at.
- Lint, typecheck and tests ran before you pushed. Say which failures also happen on clean `main`.
- Do not edit `.github/workflows/**`: a push rule blocks everyone but admins. Stop and tell the user.

## 2. Ask for the review

The review agent runs when the `agent-review` label is added, one PR at a time on the user's machine.
Add it for every PR that is ready, with the REST API:

```bash
gh api -X POST repos/{owner}/{repo}/issues/<pr>/labels -f 'labels[]=agent-review'
```

Do not use `gh pr edit --add-label`: it fails here on a deprecated Projects (classic) field. The label
is removed automatically when a review finishes, and `agent-review-failed` is added if it failed.

## 3. Wait

Poll every minute or two, for up to about 20 minutes per queued PR (reviews run one at a time, so
allow for the queue):

```bash
sha=$(gh pr view <pr> --json headRefOid --jq .headRefOid)
gh api repos/{owner}/{repo}/pulls/<pr>/reviews --paginate \
  --jq ".[] | select(.user.login == \"fli-claude-reviewer[bot]\" and .commit_id == \"$sha\") | .state" | tail -n 1
gh api repos/{owner}/{repo}/issues/<pr>/labels --jq '[.[].name]'
gh run list --workflow "Agent review" --limit 3
```

The review you want is the reviewer app's (`fli-claude-reviewer[bot]`) latest review on the commit you
pushed (reviews come back oldest first, hence `tail -n 1`). If no review ever comes from that login, do
not accept some other bot's review: stop and ask the user. If `agent-review-failed` appears,
or nothing arrives in time, read the run log (`gh run view <id> --log-failed`) and tell the user. Do not
retry in a loop. Common causes: the runner is offline, or the PR author is not in the reviewer's
author allowlist (set on the user's machine), or the author has no Claude token file on it.

## 4. Answer the review

Read the whole review: acceptance-criteria results, **Blocking** and **Non-blocking** items.

- **Blocking:** fix every one. If you disagree, say why in a PR comment and ask the user.
- **Non-blocking:** fix the ones that are cheap and clearly right. Reply with a short reason for the
  rest. Do not skip any silently.
- Check each finding against the code before acting. The reviewer sees only the diff and the changed
  files, so it can be wrong or lack context.
- If a finding points at work outside this PR's scope, do not grow the PR. Say so in a PR comment and
  tell the user.
- Push the fixes, then post one PR comment listing what you changed and what you did not, and why.
- A new commit needs a new review: add the label again (step 2) and wait (step 3).

A PR is ready to merge when the reviewer approves its current head commit and no blocking item is
unanswered. After three review rounds without that, stop and hand back to the user instead.

## 5. Merge

Merge a PR only when all of these hold: the reviewer app's review is `APPROVED` and is on the PR's
current head commit (`gh pr view <pr> --json headRefOid`), no blocking item is unanswered, and required
checks have passed (`gh pr checks <pr>`).

If `owner gate` is red, read its log (`gh run view <id> --log`). It lists the paths and the owners who
must approve. That is a human's approval, which the reviewer app's cannot satisfy: stop and tell the user
whose approval is missing. Do not label the PR for another review, and do not push to someone else's branch.

```bash
gh pr merge <pr> --squash
```

Squash is the repo's style, and the repo setting deletes the branch on merge. For stacked PRs, merge the earlier one
first. After a squash merge, the next PR still carries the original commits: rebase it onto `main` (or
retarget it) and push, which needs a fresh review. If the merge is refused (a required check
or review is missing), do not work around it: report what is missing and stop for that PR.

After merging, check that the issues in `Closes #n` are closed (`gh issue view <n> --json state`). If one
is not, say so.

## 6. Report

Per PR: the link, the reviewer's final verdict, what you fixed, what you left and why, whether it merged (if `owner gate` stopped it, name the owners whose approval is missing),
which issues it closed, and anything not verified. For a PR you did not merge, say what stopped it.
