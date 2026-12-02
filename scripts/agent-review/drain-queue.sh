#!/usr/bin/env bash
# Review every open PR that carries the trigger label, one at a time, then swap the
# label so it is not picked up again.
#
#   drain-queue.sh [OWNER/REPO]
#
# Meant to be started by the label workflow (.github/workflows/agent-review.yml) on a
# self-hosted runner, or by hand. It does not care which PR fired the event: it reads
# the labels as they are now, so PRs labeled while it runs are picked up too.
#
# Each PR gets its own fresh review-pr.sh run (its own Claude process, no shared
# context). review-pr.sh holds the machine-wide lock, so reviews never overlap.
#
# Label outcome: the trigger label is always removed. On a review, nothing else changes
# (the review itself is the result) and any stale FLI_REVIEW_FAILED_LABEL is cleared.
# A deliberate skip (review-pr.sh exit 3: draft, or commit already reviewed) is logged
# by name and leaves the failed label alone. A failure adds FLI_REVIEW_FAILED_LABEL so
# a person can see it was not reviewed. A PR whose label was not applied by its author (or a
# trusted FLI_REVIEW_LABELERS login) is refused: no review, trigger label removed,
# FLI_REVIEW_REFUSED_LABEL added.
set -euo pipefail
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=lib.sh
. "$here/lib.sh"

env_file=${FLI_REVIEW_ENV:-$here/.env}
if [ -f "$env_file" ]; then set -a; . "$env_file"; set +a; fi

repo=${1:-${FLI_REVIEW_REPO:-}}
if [ -z "$repo" ]; then
  repo=$(git -C "$here" remote get-url origin | sed -E 's#(git@github.com:|https://github.com/)##; s#\.git$##')
fi
label=${FLI_REVIEW_LABEL:-agent-review}
failed_label=${FLI_REVIEW_FAILED_LABEL:-agent-review-failed}
max_rounds=${FLI_REVIEW_MAX_ROUNDS:-5}   # re-check for new labels this many times, then stop

# Two rules decide whether a labeled PR is reviewed here, and neither is a guess:
#
# 1. Whose usage is spent. Only PRs whose author is one of this machine's owners
#    (FLI_REVIEW_OWNER, or the older FLI_REVIEW_AUTHORS) are reviewed, each on
#    that author's own Claude token (claude_token_file in lib.sh). Anyone else's labeled PRs are
#    left exactly as they are (label kept, nothing added) for whichever reviewer does own them.
# 2. Who asked. The trigger label must have been applied by the PR's author, or by someone
#    in FLI_REVIEW_LABELERS (trusted maintainers; default none). Anyone with triage access can
#    label any PR, so without this a label from someone else would spend the author's usage.
#    A PR labeled by someone else gets no review: the trigger label is removed and
#    FLI_REVIEW_REFUSED_LABEL is added, so the PR shows it was not reviewed and why.
owners=$(owners_csv)
[ -n "$owners" ] || die "set FLI_REVIEW_OWNER (the GitHub login this machine reviews for), or FLI_REVIEW_AUTHORS"
labelers=${FLI_REVIEW_LABELERS:-}   # :- so an unset variable is "none", not an unbound-variable error
labelers=${labelers// /}
refused_label=${FLI_REVIEW_REFUSED_LABEL:-agent-review-refused}

# One line per PR this machine should consider: "NUMBER AUTHOR". Logins compare case-insensitively.
# Other people's labeled PRs keep their label, so they stay in this list: read every page, and
# say which ones are being ignored only in the first round.
list_labeled() {
  local round=$1 tok json
  tok=$("$here/mint-app-token.sh" token "$repo" read) || return 1
  json=$(GH_TOKEN=$tok gh api --paginate "repos/$repo/issues?labels=$label&state=open&per_page=100" \
    | jq -s 'add // []') || return 1
  jq -r --arg allow "$owners" '
    ($allow | ascii_downcase | split(",")) as $mine
    | .[] | select(.pull_request) | select(.user.login | ascii_downcase | IN($mine[]))
    | "\(.number) \(.user.login)"' <<<"$json" || return 1
  [ "$round" -eq 1 ] || return 0
  jq -r --arg allow "$owners" '
    ($allow | ascii_downcase | split(",")) as $mine
    | .[] | select(.pull_request) | select(.user.login | ascii_downcase | IN($mine[]) | not)
    | "ignoring #\(.number) by \(.user.login): not an owner of this reviewer, left untouched"' <<<"$json" >&2
}

# The login that most recently applied the trigger label to PR $1 (empty if there is no such
# event). Read from the issue events, because the label itself does not say who added it.
labeler_of() {
  local n=$1 tok
  tok=$("$here/mint-app-token.sh" token "$repo" read) || return 1
  GH_TOKEN=$tok gh api "repos/$repo/issues/$n/events?per_page=100" --paginate \
    | jq -rs --arg l "$label" \
      '[.[][] | select(.event == "labeled" and .label.name == $l)] | last | .actor.login // empty'
}

# labeler_allowed LABELER AUTHOR: the author asked for it, or a trusted labeler did.
labeler_allowed() {
  local who=${1,,} author=${2,,}
  [ -n "$who" ] || return 1
  [ "$who" = "$author" ] && return 0
  case ",${labelers,,}," in *",$who,"*) return 0 ;; esac
  return 1
}

# Remove a label, treating "not on the PR" (404) as fine and logging anything else
# (for example a permission error), so a label that cannot be removed is visible.
remove_label() {
  local tok=$1 n=$2 name=$3 err
  if ! err=$(GH_TOKEN=$tok gh api -X DELETE "repos/$repo/issues/$n/labels/$name" 2>&1 >/dev/null); then
    case $err in
      *"HTTP 404"*) ;;
      *) echo "warning: could not remove label '$name' from #$n: $err" >&2 ;;
    esac
  fi
}

# outcome: reviewed | skipped | failed | refused
relabel() {
  local n=$1 outcome=$2 tok
  tok=$("$here/mint-app-token.sh" token "$repo" write) || return 1
  remove_label "$tok" "$n" "$label"
  case $outcome in
    reviewed) remove_label "$tok" "$n" "$failed_label"; remove_label "$tok" "$n" "$refused_label" ;;
    failed) GH_TOKEN=$tok gh api -X POST "repos/$repo/issues/$n/labels" -f "labels[]=$failed_label" >/dev/null ;;
    refused) GH_TOKEN=$tok gh api -X POST "repos/$repo/issues/$n/labels" -f "labels[]=$refused_label" >/dev/null ;;
  esac
}

for ((round = 1; round <= max_rounds; round++)); do
  nums=$(list_labeled "$round") || die "could not list PRs labeled '$label'"
  # The issues listing can lag a few seconds behind a label that has just been added (a run fired
  # by that label once found nothing, and the PR went unreviewed). Look once more before giving up.
  if [ -z "$nums" ] && [ "$round" -eq 1 ] && [ -z "${relisted:-}" ]; then
    relisted=1; sleep "${FLI_REVIEW_RELIST_WAIT_SECS:-8}"
    nums=$(list_labeled "$round") || die "could not list PRs labeled '$label'"
  fi
  [ -n "$nums" ] || { echo "No PRs labeled '$label' for this reviewer." >&2; exit 0; }
  mapfile -t entries <<<"$nums"
  for entry in "${entries[@]}"; do
    n=${entry%% *}; author=${entry#* }
    echo "=== PR #$n by $author (round $round) ===" >&2
    if ! labeler=$(labeler_of "$n"); then
      echo "could not read who labeled #$n; not reviewing it" >&2
      relabel "$n" failed || echo "warning: could not update labels on #$n" >&2
      continue
    fi
    if ! labeler_allowed "$labeler" "$author"; then
      echo "refusing #$n: labeled by '${labeler:-unknown}', not its author '$author'${labelers:+ or a trusted labeler}; no review run" >&2
      relabel "$n" refused || echo "warning: could not update labels on #$n" >&2
      continue
    fi
    rc=0
    "$here/review-pr.sh" "$n" "$repo" || rc=$?
    case $rc in
      0) outcome=reviewed ;;
      3) outcome=skipped; echo "#$n skipped (draft, or this commit was already reviewed); label removed" >&2 ;;
      *) outcome=failed; echo "review of #$n failed (exit $rc)" >&2 ;;
    esac
    relabel "$n" "$outcome" || echo "warning: could not update labels on #$n" >&2
  done
done
echo "Stopped after $max_rounds rounds; re-run to pick up anything labeled since." >&2
