#!/usr/bin/env bash
# Mint a short-lived installation token for the reviewer GitHub App.
#
#   mint-app-token.sh token OWNER/REPO [read|write]   # prints the installation token
#   mint-app-token.sh login              # prints the app's bot login, e.g. project-reviewer[bot]
#
# Needs FLI_REVIEWER_APP_ID and FLI_REVIEWER_APP_KEY_FILE (path to the .pem).
# Tokens are scoped to the one repository and to the permissions for the mode
# (default read), even if the app was granted more. "read" is for gathering
# context; "write" only for submitting the review. Never log or echo a token.
set -euo pipefail
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=lib.sh
. "$here/lib.sh"

: "${FLI_REVIEWER_APP_ID:?set FLI_REVIEWER_APP_ID}"
: "${FLI_REVIEWER_APP_KEY_FILE:?set FLI_REVIEWER_APP_KEY_FILE}"
[ -r "$FLI_REVIEWER_APP_KEY_FILE" ] || die "cannot read $FLI_REVIEWER_APP_KEY_FILE"

api=${GITHUB_API_URL:-https://api.github.com}
jwt=$(make_jwt "$FLI_REVIEWER_APP_ID" "$FLI_REVIEWER_APP_KEY_FILE")
gh_curl() {
  curl -fsS -H "Authorization: Bearer $jwt" -H "Accept: application/vnd.github+json" \
    -H "X-GitHub-Api-Version: 2022-11-28" "$@"
}

case "${1:-}" in
  login)
    slug=$(gh_curl "$api/app" | jq -r .slug)
    printf '%s[bot]\n' "$slug"
    ;;
  token)
    repo=${2:?usage: mint-app-token.sh token OWNER/REPO [read|write]}
    mode=${3:-read}
    case "$mode" in
      read)  perms='{"pull_requests":"read","contents":"read","issues":"read"}' ;;
      write) perms='{"pull_requests":"write"}' ;;
      *) die "mode must be read or write" ;;
    esac
    body=$(jq -n --argjson p "$perms" --arg r "${repo#*/}" '{repositories:[$r],permissions:$p}')
    id=$(gh_curl "$api/repos/$repo/installation" | jq -r .id)
    [ -n "$id" ] && [ "$id" != null ] || die "app is not installed on $repo"
    gh_curl -X POST "$api/app/installations/$id/access_tokens" \
      -d "$body" \
      | jq -r .token
    ;;
  *) die "usage: mint-app-token.sh token OWNER/REPO [read|write] | login" ;;
esac
