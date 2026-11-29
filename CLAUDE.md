# E-Scout — working rules

## Git

- **Never `git add -A` or `git add .`** — explicit paths only.
- Don't push unless asked. Don't commit on the default branch without branching first.

## Pull requests

- When you open a PR, run the `pr-review-loop` skill (`.claude/skills/pr-review-loop`) on it:
  label it for the review agent, answer the review, and merge it once the reviewer app has
  approved and the required checks (`CI gate` and `owner gate`) are green. Don't merge a PR that
  has not been through that loop, and never use `--admin`.
- `.github/CODEOWNERS` says who owns which paths. A PR that touches a path its author doesn't own
  needs an approving review from one of that path's owners, enforced by the `owner gate` check.
  Don't merge around it, and don't push to a PR branch you didn't open. If it fails, say whose
  approval is missing.
- Being asked to open a PR is the ask that "Don't push unless asked" requires: it covers pushing
  that PR's branch, pushing review fixes to it, and merging it after the reviewer app approves.
  It does not cover pushing anything else, or merging a PR you were not asked to open.
