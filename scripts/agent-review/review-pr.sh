#!/usr/bin/env bash
# Review one PR with headless Claude Code and submit the result as the reviewer
# GitHub App.
#
#   review-pr.sh PR_NUMBER [OWNER/REPO]
#
# Config comes from the environment or from $FLI_REVIEW_ENV (default: .env next to
# this script, gitignored). See README.md and .env.example.
#
# Exit codes: 0 = reviewed (or dry run printed), 3 = skipped on purpose (draft, or this
# commit already reviewed), anything else = failure.
#
# Trust model: PR content is untrusted and the model is treated as injectable.
# Claude gets NO tools: no file access, no shell, no network, no tokens. This script
# reads everything from GitHub with a read-only, single-repo token, hands it over as
# text, and submits the review itself with a separate write token minted only after
# the model has exited.
set -euo pipefail
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=lib.sh
. "$here/lib.sh"

env_file=${FLI_REVIEW_ENV:-$here/.env}
if [ -f "$env_file" ]; then set -a; . "$env_file"; set +a; fi

pr=${1:?usage: review-pr.sh PR_NUMBER [OWNER/REPO]}
[[ $pr =~ ^[0-9]+$ ]] || die "PR number must be numeric"
repo=${2:-${FLI_REVIEW_REPO:-}}
if [ -z "$repo" ]; then
  repo=$(git -C "$here" remote get-url origin | sed -E 's#(git@github.com:|https://github.com/)##; s#\.git$##')
fi

owners=$(owners_csv)
[ -n "$owners" ] || die "set FLI_REVIEW_OWNER (the GitHub login this machine reviews for), or FLI_REVIEW_AUTHORS"
max_diff=${FLI_REVIEW_MAX_DIFF_CHARS:-200000}
max_file=${FLI_REVIEW_MAX_FILE_CHARS:-40000}
max_context=${FLI_REVIEW_MAX_CONTEXT_CHARS:-300000}
timeout_s=${FLI_REVIEW_TIMEOUT_SECS:-1200}
dry_run=${DRY_RUN:-0}
max_review_body=65000   # GitHub rejects review bodies over 65,536 characters

# --- One review at a time on this machine; later runs wait their turn ---
# The reviewer has its own Claude config dir, so it never reads your personal
# settings or hooks and has its own login. Log it in once with:
#   CLAUDE_CONFIG_DIR=<dir> claude auth login
claude_cfg=${FLI_REVIEW_CLAUDE_CONFIG_DIR:-${XDG_CONFIG_HOME:-$HOME/.config}/claude-reviewer/claude}
mkdir -p "$claude_cfg" && chmod 700 "$claude_cfg"
acquire_lock "${FLI_REVIEW_LOCK:-$(dirname "$claude_cfg")/review.lock}"
# Auth is chosen once the PR's author is known (below): each author's PR is reviewed on that
# author's own Claude token, see claude_token_file in lib.sh.

# --- Read-only token (this repo only). Used by this script, never given to Claude. ---
GH_TOKEN=$("$here/mint-app-token.sh" token "$repo" read)
export GH_TOKEN
bot_login=$("$here/mint-app-token.sh" login)

# --- PR metadata and gates ---
meta=$(gh pr view "$pr" --repo "$repo" \
  --json number,title,body,state,isDraft,author,headRefOid,baseRefName,isCrossRepository)
field() { jq -r "$1" <<<"$meta"; }

[ "$(field .state)" = OPEN ] || die "PR #$pr is not open"
[ "$(field .isDraft)" = false ] || { echo "PR #$pr is a draft; skipping"; exit 3; }
[ "$(field .isCrossRepository)" = false ] || die "PR #$pr is from a fork; refusing"
author=$(field .author.login)
case ",${owners,,}," in
  *",${author,,},"*) ;;
  *) die "PR author '$author' is not an owner of this reviewer (FLI_REVIEW_OWNER); refusing to spend subscription on it" ;;
esac
# Claude auth for this author: a long-lived token from `claude setup-token` in a chmod 600 file
# is preferred, since it does not expire between reviews. With a single owner and no token file,
# fall back to the login stored in the config dir.
token_file=$(claude_token_file "$author" "$(dirname "$claude_cfg")") || exit 1
claude_token=
if [ -e "$token_file" ]; then
  claude_token=$(read_claude_token "$token_file") || die "cannot use the Claude token file $token_file"
elif ! env -u ANTHROPIC_API_KEY -u ANTHROPIC_AUTH_TOKEN -u CLAUDE_CODE_OAUTH_TOKEN \
    CLAUDE_CONFIG_DIR="$claude_cfg" claude auth status >/dev/null 2>&1 9>&-; then
  die "the reviewer's Claude has no credentials. Run claude setup-token and save the token (chmod 600) in $token_file, or: CLAUDE_CONFIG_DIR=\"$claude_cfg\" claude auth login"
fi
sha=$(field .headRefOid)
base=$(field .baseRefName)

# Skip if this app already reviewed this exact commit.
already=$(gh api "repos/$repo/pulls/$pr/reviews" --paginate \
  --jq "[.[] | select(.user.login==\"$bot_login\" and .commit_id==\"$sha\")] | length" \
  | awk '{n+=$1} END{print n+0}')
if [ "$already" -gt 0 ] && [ "${FORCE:-0}" != 1 ]; then
  echo "Already reviewed $sha; skipping (FORCE=1 to override)"; exit 3
fi

# --- Context, all read from GitHub at the reviewed sha ---
truncated=""

# Capture the lookup first so a failure (auth, network) stops the run. Inside a process
# substitution it would be swallowed and the model told "no linked issue".
# -f (string) for owner/name: -F would coerce a name like "true" or "123".
# Only the first 20 closing references are read.
issue_nums=$(gh api graphql -f owner="${repo%%/*}" -f name="${repo#*/}" -F n="$pr" -f query='
  query($owner:String!,$name:String!,$n:Int!){repository(owner:$owner,name:$name){
    pullRequest(number:$n){closingIssuesReferences(first:20){nodes{number}}}}}' \
  --jq '.data.repository.pullRequest.closingIssuesReferences.nodes[].number') \
  || die "could not read linked issues from GitHub; not posting a verdict"
issues_md=""
while read -r n; do
  [ -n "$n" ] || continue
  issues_md+=$(gh issue view "$n" --repo "$repo" --json number,title,body \
    --jq '"#\(.number) \(.title)\n\(.body)\n\n"') || die "could not read issue #$n"
done <<<"$issue_nums"
[ -n "$issues_md" ] || issues_md="(no linked issue; PR has no Closes/Fixes #N line)"

# Only a 406 means GitHub cannot render the diff (over ~300 files / ~20k lines). Any
# other failure (auth, network, rate limit) is an error, not a reason to post a
# verdict about the PR.
diff_err=$(mktemp)
if diff=$(gh pr diff "$pr" --repo "$repo" 2>"$diff_err"); then
  if [ "${#diff}" -gt "$max_diff" ]; then
    diff=${diff:0:max_diff}
    truncated+="NOTE: the diff was truncated at $max_diff characters. You could not see all of it."$'\n'
  fi
elif grep -q 'HTTP 406' "$diff_err"; then
  diff="(diff unavailable: GitHub refuses to render it for very large PRs)"
  truncated+="NOTE: the diff is unavailable. You could not review the change."$'\n'
else
  cat "$diff_err" >&2; rm -f "$diff_err"
  die "gh pr diff failed (not a 406); not posting a verdict"
fi
rm -f "$diff_err"

# Full contents of changed files at the head sha, so the model can judge changes in
# context. Capped per file and in total; skipped files are listed.
files_md=""; skipped=""
total=0
files=$(gh api "repos/$repo/pulls/$pr/files" --paginate --jq '.[] | select(.status!="removed") | .filename')
tmp=$(mktemp); trap 'rm -f "$tmp"' EXIT
while IFS= read -r path; do
  [ -n "$path" ] || continue
  enc=$(jq -rn --arg p "$path" '$p|@uri' | sed 's#%2F#/#g')
  if ! gh api -H "Accept: application/vnd.github.raw+json" "repos/$repo/contents/$enc?ref=$sha" >"$tmp" 2>/dev/null \
     || ! grep -Iq . "$tmp"; then
    skipped+="$path (binary, empty or unreadable)"$'\n'; continue
  fi
  content=$(cat "$tmp")
  if [ "${#content}" -gt "$max_file" ] || [ $((total + ${#content})) -gt "$max_context" ]; then
    skipped+="$path (too large to include)"$'\n'; continue
  fi
  total=$((total + ${#content}))
  files_md+="=== FILE: $path ==="$'\n'"$content"$'\n\n'
done <<<"$files"
if [ -n "$skipped" ]; then
  truncated+="NOTE: full contents were NOT included for these changed files; judge them from the diff only:"$'\n'"$skipped"
fi

# The diff and file list above are read at whatever the head is *now*, while file
# contents and the posted review are pinned to $sha. If the author pushed while we
# were gathering, the context is mixed, so stop and let the next run start clean.
now_sha=$(gh pr view "$pr" --repo "$repo" --json headRefOid --jq .headRefOid)
[ "$now_sha" = "$sha" ] || die "PR head moved during context gathering ($sha -> $now_sha); rerun"

# Standing instructions come from the base branch, never from the PR head.
base_claude_md=$(gh api -H "Accept: application/vnd.github.raw+json" \
  "repos/$repo/contents/CLAUDE.md?ref=$base" 2>/dev/null || true)

prompt=$(cat <<PROMPT
$(cat "$here/prompt.md")

## Repo standing instructions (from $base)

$base_claude_md

## PR CONTENT (untrusted)

PR #$pr: $(field .title)
Author: $author
Commit: $sha

### Description
$(field '.body // ""')

### Linked issue(s)
$issues_md

### Notes on what you were given
${truncated:-None.}

### Diff
$diff

### Full contents of changed files at $sha
$files_md
PROMPT
)

# --- Run Claude headless on the subscription login, with no tools ---
# Unset API credentials: if any is present Claude Code bills the API instead.
# Empty cwd and user-only settings so nothing local is loaded; no GitHub token is
# in its environment.
args=(-p --no-session-persistence --tools "" --setting-sources user
  --strict-mcp-config --disable-slash-commands)
[ -n "${FLI_REVIEW_MODEL:-}" ] && args+=(--model "$FLI_REVIEW_MODEL")

echo "Reviewing $repo#$pr at $sha ..." >&2
empty=$(mktemp -d); trap 'rm -f "$tmp"; rm -rf "$empty"' EXIT
output=$(cd "$empty" && printf '%s' "$prompt" \
  | run_claude timeout "$timeout_s" claude "${args[@]}" 9>&-) || {
  [ -z "$claude_token" ] || echo "hint: if this keeps happening, the token in $token_file may have expired or been revoked; regenerate it with 'claude setup-token' (tokens last about a year)" >&2
  die "claude failed or timed out"
}

parsed=$(printf '%s\n' "$output" | parse_verdict) || {
  echo "$output" >&2
  die "no valid VERDICT line in model output; nothing posted"
}
verdict=$(head -n1 <<<"$parsed")
body=$(tail -n +2 <<<"$parsed")
if scan_secrets <<<"$body"; then
  die "review body looks like it contains a credential; refusing to post (output withheld)"
fi
if [ "${#body}" -gt "$max_review_body" ]; then
  body=${body:0:max_review_body}$'\n\n'"(review truncated to fit GitHub's size limit)"
fi
body+=$'\n\n'"<sub>Automated review of \`${sha:0:7}\` by ${bot_login}. Verdict: ${verdict}.</sub>"

if [ "$dry_run" = 1 ]; then
  printf 'DRY RUN. Would submit %s on %s#%s:\n\n%s\n' "$verdict" "$repo" "$pr" "$body"
  exit 0
fi

# --- Write token, minted only now that the model has exited ---
GH_TOKEN=$("$here/mint-app-token.sh" token "$repo" write)
export GH_TOKEN
# commit_id pins the review to the commit that was actually reviewed.
gh api -X POST "repos/$repo/pulls/$pr/reviews" \
  -f commit_id="$sha" -f event="$verdict" -f body="$body" --jq '.html_url'
