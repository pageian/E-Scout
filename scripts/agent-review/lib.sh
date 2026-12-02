#!/usr/bin/env bash
# Shared helpers for the review agent. Sourced, not executed.

# owners_csv: the GitHub logins whose PRs this machine may spend Claude usage on, as a
# comma-separated list with no spaces. Several logins can share one machine, each reviewed on their
# own Claude token (see claude_token_file). Set as FLI_REVIEW_OWNER; the older FLI_REVIEW_AUTHORS
# list is still read when FLI_REVIEW_OWNER is not set. Empty if neither is.
owners_csv() { local v=${FLI_REVIEW_OWNER:-${FLI_REVIEW_AUTHORS:-}}; printf '%s' "${v// /}"; }

# acquire_lock FILE: take an exclusive lock on fd 9 for the life of the process. If
# another review holds it, wait. The kernel releases it when the process exits, even
# if it is killed, so there is no stale-lock cleanup. Waiting is bounded
# (FLI_REVIEW_LOCK_WAIT_SECS, default 3600) so a stuck holder shows up as an error
# rather than a silent hang. Callers should close fd 9 (9>&-) for long-lived
# children such as claude, so a survivor cannot keep the lock after this script exits.
acquire_lock() {
  command -v flock >/dev/null || die "flock not found (util-linux)"
  exec 9>"$1" || die "cannot open lock file $1"
  if ! flock -n 9; then
    echo "Another review is running; waiting for it to finish ..." >&2
    flock -w "${FLI_REVIEW_LOCK_WAIT_SECS:-3600}" 9 || die "timed out waiting for the review lock ($1)"
  fi
}

b64url() { openssl base64 -A | tr '+/' '-_' | tr -d '='; }

# make_jwt APP_ID KEY_FILE -> RS256 JWT for authenticating as the GitHub App.
make_jwt() {
  local app_id=$1 key_file=$2 now header payload signing_input sig
  now=$(date +%s)
  header=$(printf '{"alg":"RS256","typ":"JWT"}' | b64url)
  payload=$(printf '{"iat":%d,"exp":%d,"iss":"%s"}' $((now - 60)) $((now + 540)) "$app_id" | b64url)
  signing_input="$header.$payload"
  sig=$(printf '%s' "$signing_input" | openssl dgst -sha256 -sign "$key_file" | b64url)
  printf '%s.%s' "$signing_input" "$sig"
}

# parse_verdict: reads model output on stdin.
# Succeeds only if the last non-empty line is exactly "VERDICT: APPROVE" or
# "VERDICT: REQUEST_CHANGES". Prints "<VERDICT>\n<body>" where body is everything
# before that line. Anything else fails, so a malformed run never posts a review.
parse_verdict() {
  local text last verdict
  text=$(cat)
  last=$(printf '%s\n' "$text" | awk 'NF{l=$0} END{print l}' | tr -d '\r')
  case "$last" in
    "VERDICT: APPROVE") verdict=APPROVE ;;
    "VERDICT: REQUEST_CHANGES") verdict=REQUEST_CHANGES ;;
    *) return 1 ;;
  esac
  printf '%s\n' "$verdict"
  printf '%s\n' "$text" | awk -v last="$last" '{lines[NR]=$0} END{
    n=NR; while (n>0 && lines[n] !~ /[^[:space:]]/) n--;   # drop trailing blanks
    for (i=1;i<n;i++) print lines[i]                         # drop verdict line
  }'
}

die() { echo "error: $*" >&2; exit 1; }

# scan_secrets: reads text on stdin. Succeeds (exit 0) if it looks like it contains
# a credential. Backstop only: the model has no tools and no tokens, so this should
# never fire; if it does, the review is not posted.
scan_secrets() {
  grep -Eq -- '-----BEGIN [A-Z ]*(PRIVATE KEY|CERTIFICATE)|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-ant-[A-Za-z0-9_-]{10,}|eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}'
}

# claude_token_file AUTHOR DIR: the file holding the Claude token to spend on a PR by AUTHOR.
# Several people can share one reviewer machine, and each PR must be reviewed on its own
# author's Claude subscription, so the token is chosen by author: DIR/oauth-token-<login>
# (login lowercased). With a single owner the older DIR/oauth-token is used when there is no
# per-author file, and FLI_REVIEW_CLAUDE_TOKEN_FILE may name any file. With several owners
# there is no fallback and no override: a missing per-author file fails the review, so one
# person's token is never used for someone else's PR.
claude_token_file() {
  local author=${1,,} dir=$2 owners
  [[ $author =~ ^[a-z0-9]([a-z0-9-]*[a-z0-9])?$ ]] || { echo "error: unexpected PR author login '$1'" >&2; return 1; }
  owners=$(owners_csv)
  if [ -n "${FLI_REVIEW_CLAUDE_TOKEN_FILE:-}" ]; then
    case $owners in
      *,*) echo "error: FLI_REVIEW_CLAUDE_TOKEN_FILE cannot be used with several owners; use $dir/oauth-token-<login> per person" >&2; return 1 ;;
    esac
    printf '%s' "$FLI_REVIEW_CLAUDE_TOKEN_FILE"; return 0
  fi
  if [ -e "$dir/oauth-token-$author" ]; then printf '%s' "$dir/oauth-token-$author"; return 0; fi
  case $owners in
    *,*) echo "error: no Claude token for '$author': expected $dir/oauth-token-$author (chmod 600, from their 'claude setup-token'); not falling back to anyone else's" >&2; return 1 ;;
  esac
  printf '%s' "$dir/oauth-token"
}

# read_claude_token FILE: print the long-lived Claude token (from `claude setup-token`)
# stored in FILE (lines starting with # are ignored). Fails if the file is readable by group/other or holds no token, so a
# loose permission is an error rather than a quiet leak.
read_claude_token() {
  local f=$1 mode tok
  [ -f "$f" ] || return 1
  mode=$(stat -c %a "$f") || return 1
  case "$mode" in
    400|600) ;;
    *) echo "error: $f has mode $mode; run: chmod 600 $f" >&2; return 1 ;;
  esac
  tok=$(grep -v '^[[:space:]]*#' "$f" | tr -d '[:space:]')   # '#' lines are notes, e.g. creation date
  [ -n "$tok" ] || { echo "error: $f is empty" >&2; return 1; }
  printf '%s' "$tok"
}

# run_claude CMD...: run CMD (claude) with Claude auth set up. API credentials are
# always unset, since any of them switches billing to the API. If $claude_token is
# set it is passed as CLAUDE_CODE_OAUTH_TOKEN, as an environment assignment and not
# an argument, so it never shows up in the process list. Otherwise claude uses the
# login in $claude_cfg. GitHub tokens are never passed through.
run_claude() {
  if [ -n "${claude_token:-}" ]; then
    CLAUDE_CODE_OAUTH_TOKEN=$claude_token env -u ANTHROPIC_API_KEY -u ANTHROPIC_AUTH_TOKEN \
      -u GH_TOKEN -u GITHUB_TOKEN CLAUDE_CONFIG_DIR="$claude_cfg" "$@"
  else
    env -u ANTHROPIC_API_KEY -u ANTHROPIC_AUTH_TOKEN -u CLAUDE_CODE_OAUTH_TOKEN \
      -u GH_TOKEN -u GITHUB_TOKEN CLAUDE_CONFIG_DIR="$claude_cfg" "$@"
  fi
}
