#!/usr/bin/env bash
# Offline tests for the pure parts: verdict parsing and JWT signing.
set -euo pipefail
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
. "$here/lib.sh"
fail=0
check() { if [ "$2" = "$3" ]; then echo "ok   $1"; else echo "FAIL $1: got [$2] want [$3]"; fail=1; fi; }

# parse_verdict
out=$(printf 'Looks fine.\n\nVERDICT: APPROVE\n\n' | parse_verdict)
check approve "$(head -n1 <<<"$out")" APPROVE
check approve-body "$(tail -n +2 <<<"$out")" "Looks fine."
out=$(printf 'a\nb\nVERDICT: REQUEST_CHANGES' | parse_verdict)
check request-changes "$(head -n1 <<<"$out")" REQUEST_CHANGES
check multi-line-body "$(tail -n +2 <<<"$out")" $'a\nb'
check no-verdict "$(printf 'hello' | parse_verdict >/dev/null && echo parsed || echo rejected)" rejected
check mid-text-verdict "$(printf 'VERDICT: APPROVE\nbut actually no' | parse_verdict >/dev/null && echo parsed || echo rejected)" rejected
check decorated "$(printf '**VERDICT: APPROVE**' | parse_verdict >/dev/null && echo parsed || echo rejected)" rejected
check empty "$(printf '' | parse_verdict >/dev/null && echo parsed || echo rejected)" rejected

# scan_secrets
check scan-pem "$(printf -- '-----BEGIN RSA PRIVATE KEY-----\nabc' | scan_secrets && echo hit || echo clean)" hit
check scan-ghs "$(printf 'token ghs_%s' abcdefghijklmnopqrstuvwxyz0123 | scan_secrets && echo hit || echo clean)" hit
check scan-pat "$(printf 'github_pat_%s' abcdefghijklmnopqrstuvwxyz0123 | scan_secrets && echo hit || echo clean)" hit
check scan-anthropic "$(printf 'sk-ant-api03-abcdefghij' | scan_secrets && echo hit || echo clean)" hit
check scan-jwt "$(printf 'eyJhbGciOiJSUzI1NiJ9.eyJpc3MiOiIxMjMifQ.sig' | scan_secrets && echo hit || echo clean)" hit
check scan-clean "$(printf 'Looks good. See src/auth.ts:12 for the ghost_user case.' | scan_secrets && echo hit || echo clean)" clean

# make_jwt: signature verifies against the public key, claims are correct
tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
openssl genrsa -out "$tmp/k.pem" 2048 2>/dev/null
openssl rsa -in "$tmp/k.pem" -pubout -out "$tmp/pub.pem" 2>/dev/null
jwt=$(make_jwt 4242 "$tmp/k.pem")
IFS=. read -r h p s <<<"$jwt"
unb64() { local x=$1; while [ $(( ${#x} % 4 )) -ne 0 ]; do x+="="; done; printf '%s' "$x" | tr '_-' '/+' | openssl base64 -d -A; }
unb64 "$s" > "$tmp/sig"
printf '%s' "$h.$p" | openssl dgst -sha256 -verify "$tmp/pub.pem" -signature "$tmp/sig" >/dev/null \
  && check jwt-signature ok ok || check jwt-signature bad ok
check jwt-iss "$(unb64 "$p" | jq -r .iss)" 4242
check jwt-ttl "$(unb64 "$p" | jq '.exp - .iat')" 600
# acquire_lock: a second holder is refused while the first runs, and the lock frees on exit
lockf=$tmp/review.lock
( acquire_lock "$lockf"; sleep 2 ) 2>/dev/null &
holder=$!
sleep 0.5
check lock-held "$(flock -n "$lockf" true && echo free || echo held)" held
wait "$holder"
check lock-released "$(flock -n "$lockf" true && echo free || echo held)" free
# acquire_lock: waiting is bounded, so a stuck holder is an error, not a hang
( acquire_lock "$lockf"; sleep 3 ) 2>/dev/null &
holder=$!
sleep 0.5
check lock-wait-timeout "$( (FLI_REVIEW_LOCK_WAIT_SECS=1 acquire_lock "$lockf") 2>&1 | grep -c 'timed out waiting')" 1
wait "$holder"
# read_claude_token: accepts a 600 file (trimmed), rejects loose modes, empty and missing
printf 'sk-ant-oat01-abc\n' > "$tmp/tok"; chmod 600 "$tmp/tok"
check token-read "$(read_claude_token "$tmp/tok")" sk-ant-oat01-abc
printf '# created 2026-11-13\n  sk-ant-oat01-abc  \n' > "$tmp/tok"
check token-comment-skipped "$(read_claude_token "$tmp/tok")" sk-ant-oat01-abc
chmod 644 "$tmp/tok"
check token-loose-mode "$(read_claude_token "$tmp/tok" 2>/dev/null && echo read || echo rejected)" rejected
: > "$tmp/empty"; chmod 600 "$tmp/empty"
check token-empty "$(read_claude_token "$tmp/empty" 2>/dev/null && echo read || echo rejected)" rejected
check token-missing "$(read_claude_token "$tmp/none" 2>/dev/null && echo read || echo rejected)" rejected
# run_claude: the token reaches the child's environment, not its arguments; API and
# GitHub credentials never do; without a token any ambient OAuth token is dropped.
cat > "$tmp/fakeclaude" <<'FC'
#!/bin/sh
echo "tok=$CLAUDE_CODE_OAUTH_TOKEN key=$ANTHROPIC_API_KEY auth=$ANTHROPIC_AUTH_TOKEN gh=$GH_TOKEN cfg=$CLAUDE_CONFIG_DIR args=$*"
FC
chmod +x "$tmp/fakeclaude"
claude_cfg=/cfg
out=$(claude_token=T1 ANTHROPIC_API_KEY=k ANTHROPIC_AUTH_TOKEN=a GH_TOKEN=g run_claude "$tmp/fakeclaude" -p)
check run-claude-token "$out" "tok=T1 key= auth= gh= cfg=/cfg args=-p"
out=$(claude_token= CLAUDE_CODE_OAUTH_TOKEN=ambient ANTHROPIC_API_KEY=k run_claude "$tmp/fakeclaude" -p)
check run-claude-no-token "$out" "tok= key= auth= gh= cfg=/cfg args=-p"
# claude_token_file: the token is chosen by the PR's author. Several owners never fall back.
d=$tmp/tokdir; mkdir -p "$d"; : > "$d/oauth-token-malcolm"
two() { env -u FLI_REVIEW_CLAUDE_TOKEN_FILE FLI_REVIEW_OWNER=Ian,Malcolm bash -c '. "$1"; shift; claude_token_file "$@"' _ "$here/lib.sh" "$@" 2>/dev/null || echo refused; }
check tokfile-per-author "$(two Malcolm "$d")" "$d/oauth-token-malcolm"
check tokfile-missing-no-fallback "$(two ian "$d")" refused
check tokfile-override-refused-with-several "$(FLI_REVIEW_CLAUDE_TOKEN_FILE=/x FLI_REVIEW_OWNER=Ian,Malcolm bash -c '. "$1"; claude_token_file malcolm "$2"' _ "$here/lib.sh" "$d" 2>/dev/null || echo refused)" refused
check tokfile-bad-login "$(two '../x' "$d")" refused
one() { env -u FLI_REVIEW_CLAUDE_TOKEN_FILE FLI_REVIEW_OWNER=ian bash -c '. "$1"; shift; claude_token_file "$@"' _ "$here/lib.sh" "$@"; }
touch "$d/oauth-token-ian"
check tokfile-single-per-author-wins "$(one ian "$d")" "$d/oauth-token-ian"
rm "$d/oauth-token-ian"
check tokfile-single-legacy "$(one ian "$d")" "$d/oauth-token"
check tokfile-single-override "$(FLI_REVIEW_CLAUDE_TOKEN_FILE=/x FLI_REVIEW_OWNER=ian bash -c '. "$1"; claude_token_file ian /d' _ "$here/lib.sh")" /x
# owners_csv: FLI_REVIEW_OWNER wins; FLI_REVIEW_AUTHORS is the older fallback; spaces are dropped
check owners-prefers-owner "$(FLI_REVIEW_OWNER=a FLI_REVIEW_AUTHORS=b owners_csv)" a
check owners-fallback "$(env -u FLI_REVIEW_OWNER FLI_REVIEW_AUTHORS='a, b' bash -c '. "$1"; owners_csv' _ "$here/lib.sh")" a,b
check owners-empty "$(env -u FLI_REVIEW_OWNER -u FLI_REVIEW_AUTHORS bash -c '. "$1"; owners_csv' _ "$here/lib.sh")" ""
# drain-queue.sh: reviews each labeled PR it is allowed to, always removes the trigger label,
# and adds the failed label only when review-pr.sh failed. Stubs stand in for gh and the scripts.
#   #1 alice, labeled by alice        reviewed
#   #2 alice, labeled by alice        review fails
#   #3 bob,   labeled by bob          skipped (draft / already reviewed)
#   #4 carol (not an owner)           ignored: untouched, not even a failed label
#   #5 a labeled issue, not a PR      ignored
#   #6 alice, labeled by mallory      refused: no review, refused label
#   #7 alice, labeled by dana         reviewed (dana is a trusted labeler)
#   #8 alice, no "labeled" event      refused: fail closed
#   #9 ALICE-cased login, by alice    reviewed (logins compare case-insensitively)
d=$tmp/drain; mkdir -p "$d/bin"
cp "$here/drain-queue.sh" "$here/lib.sh" "$d/"
cat > "$d/review-pr.sh" <<'RP'
#!/bin/sh
echo "review-pr $1" >> "$STUB_LOG"
case "$1" in 1|7|9) exit 0;; 3) exit 3;; *) exit 1;; esac   # 2 fails
RP
printf '#!/bin/sh\necho tok\n' > "$d/mint-app-token.sh"
cat > "$d/bin/gh" <<'GH'
#!/bin/sh
echo "$*" >> "$STUB_LOG"
case "$*" in
  *"issues?labels="*)
    n=$(cat "$STUB_STATE" 2>/dev/null || echo 0); echo $((n+1)) > "$STUB_STATE"
    if [ "$n" = 0 ]; then
      printf '[{"number":1,"pull_request":{},"user":{"login":"alice"}},'
      printf '{"number":2,"pull_request":{},"user":{"login":"alice"}},'
      printf '{"number":3,"pull_request":{},"user":{"login":"bob"}},'
      printf '{"number":4,"pull_request":{},"user":{"login":"carol"}}]\n'   # end of page 1
      printf '[{"number":5,"user":{"login":"alice"}},'                       # page 2
      printf '{"number":6,"pull_request":{},"user":{"login":"alice"}},'
      printf '{"number":7,"pull_request":{},"user":{"login":"alice"}},'
      printf '{"number":8,"pull_request":{},"user":{"login":"alice"}},'
      printf '{"number":9,"pull_request":{},"user":{"login":"ALICE"}}]\n'
    else printf '[{"number":4,"pull_request":{},"user":{"login":"carol"}}]\n'; fi ;;   # carol's label stays on GitHub
  *"/events"*)
    n=$(echo "$*" | sed -E 's#.*issues/([0-9]+)/events.*#\1#')
    case $n in
      3) actor=bob ;; 6) actor=mallory ;; 7) actor=dana ;; 9) actor=Alice ;;
      8) echo '[]'; exit 0 ;;                       # no labeled event at all
      *) actor=alice ;;
    esac
    # an older label event by someone else must not count: only the latest one does
    printf '[{"event":"labeled","label":{"name":"agent-review"},"actor":{"login":"mallory"}},'
    printf '{"event":"labeled","label":{"name":"other"},"actor":{"login":"mallory"}},'
    printf '{"event":"labeled","label":{"name":"agent-review"},"actor":{"login":"%s"}}]\n' "$actor" ;;
esac
GH
chmod +x "$d"/review-pr.sh "$d"/mint-app-token.sh "$d"/bin/gh "$d"/drain-queue.sh
log=$tmp/drain.log
STUB_LOG=$log STUB_STATE=$tmp/drain.state PATH="$d/bin:$PATH" FLI_REVIEW_ENV=/dev/null \
  FLI_REVIEW_OWNER="alice, bob" FLI_REVIEW_LABELERS="dana" FLI_REVIEW_REPO=o/r \
  "$d/drain-queue.sh" >"$tmp/drain.out" 2>&1 \
  && drain=ok || drain=fail
check drain-exit "$drain" ok
n_of_in() { grep -c -- "$2" "$1" || true; }
n_of() { n_of_in "$log" "$1"; }
check drain-removes-label-1 "$(n_of '-X DELETE repos/o/r/issues/1/labels/agent-review$')" 1
check drain-removes-label-2 "$(n_of '-X DELETE repos/o/r/issues/2/labels/agent-review$')" 1
check drain-no-failed-on-ok "$(n_of 'issues/1/labels -f labels\[\]=agent-review-failed')" 0
check drain-failed-on-fail "$(n_of 'issues/2/labels -f labels\[\]=agent-review-failed')" 1
check drain-skip-removes-label "$(n_of '-X DELETE repos/o/r/issues/3/labels/agent-review$')" 1
check drain-skip-no-failed "$(n_of 'issues/3/labels -f labels')" 0
check drain-ok-clears-stale-failed "$(n_of '-X DELETE repos/o/r/issues/1/labels/agent-review-failed')" 1
check drain-ok-clears-stale-refused "$(n_of '-X DELETE repos/o/r/issues/1/labels/agent-review-refused')" 1
# #4 and #5: completely untouched, and no review
check drain-other-author-untouched "$(n_of 'issues/4/')" 0
check drain-issue-untouched "$(n_of 'issues/5/')" 0
check drain-other-author-logged "$(grep -c 'ignoring #4 by carol' "$tmp/drain.out")" 1
check drain-other-author-not-reviewed "$(n_of '^review-pr 4$')" 0
# #6: someone other than the author labeled it: no review, trigger label gone, refused label added
check drain-stranger-not-reviewed "$(n_of '^review-pr 6$')" 0
check drain-stranger-label-removed "$(n_of '-X DELETE repos/o/r/issues/6/labels/agent-review$')" 1
check drain-stranger-refused-label "$(n_of 'issues/6/labels -f labels\[\]=agent-review-refused')" 1
check drain-stranger-no-failed "$(n_of 'issues/6/labels -f labels\[\]=agent-review-failed')" 0
check drain-stranger-logged "$(grep -c "refusing #6: labeled by 'mallory'" "$tmp/drain.out")" 1
# #7: a trusted labeler may ask on someone's behalf
check drain-trusted-labeler-reviewed "$(n_of '^review-pr 7$')" 1
# #8: no labeled event found: fail closed, refused
check drain-no-event-not-reviewed "$(n_of '^review-pr 8$')" 0
check drain-no-event-refused "$(n_of 'issues/8/labels -f labels\[\]=agent-review-refused')" 1
# #9: login case differences do not matter
check drain-case-insensitive "$(n_of '^review-pr 9$')" 1
# the allowlist is required: no owner configured is an error, not "review everyone"
check drain-needs-owner "$(env -u FLI_REVIEW_OWNER -u FLI_REVIEW_AUTHORS STUB_LOG=$log PATH="$d/bin:$PATH" FLI_REVIEW_ENV=/dev/null FLI_REVIEW_REPO=o/r "$d/drain-queue.sh" >/dev/null 2>&1 && echo ran || echo refused)" refused
# Default configuration for a deployment still on the older variable: only FLI_REVIEW_AUTHORS set,
# FLI_REVIEW_OWNER and FLI_REVIEW_LABELERS unset (optional variables left out must mean "none"). It must run (an unset
# optional variable is "none", not an error), review the author's own labels, and refuse everyone
# else's, including #7, whose labeler (dana) is trusted only when FLI_REVIEW_LABELERS names her.
log2=$tmp/drain2.log
env -u FLI_REVIEW_OWNER -u FLI_REVIEW_LABELERS STUB_LOG=$log2 STUB_STATE=$tmp/drain2.state \
  PATH="$d/bin:$PATH" FLI_REVIEW_ENV=/dev/null FLI_REVIEW_AUTHORS="alice, bob" FLI_REVIEW_REPO=o/r \
  "$d/drain-queue.sh" >"$tmp/drain2.out" 2>&1 && drain2=ok || drain2=fail
check default-config-runs "$drain2" ok
check default-config-author-reviewed "$(n_of_in "$log2" '^review-pr 1$')" 1
check default-config-stranger-refused "$(n_of_in "$log2" 'issues/6/labels -f labels\[\]=agent-review-refused')" 1
check default-config-no-trusted-labeler "$(n_of_in "$log2" '^review-pr 7$')" 0
check default-config-labeler-refused "$(n_of_in "$log2" 'issues/7/labels -f labels\[\]=agent-review-refused')" 1
# "ignoring" is logged once, not again in every round
check ignoring-logged-once "$(grep -c 'ignoring #4 by carol' "$tmp/drain2.out")" 1
# A listing that comes back empty is re-read once (it can lag a just-added label).
d3=$tmp/relist; mkdir -p "$d3/bin"; cp "$d/drain-queue.sh" "$d/lib.sh" "$d/review-pr.sh" "$d/mint-app-token.sh" "$d3/"
cat > "$d3/bin/gh" <<'GH'
#!/bin/sh
echo "$*" >> "$STUB_LOG"
case "$*" in
  *"issues?labels="*)
    n=$(cat "$STUB_STATE" 2>/dev/null || echo 0); echo $((n+1)) > "$STUB_STATE"
    if [ "$n" != 1 ] || [ "$LATE" != 1 ]; then echo '[]'
    else echo '[{"number":1,"pull_request":{},"user":{"login":"alice"}}]'; fi ;;
  *"/events"*)
    echo '[{"event":"labeled","label":{"name":"agent-review"},"actor":{"login":"alice"}}]' ;;
esac
GH
chmod +x "$d3"/bin/gh "$d3"/review-pr.sh "$d3"/mint-app-token.sh "$d3"/drain-queue.sh
log3=$tmp/relist-late.log
LATE=1 STUB_LOG=$log3 STUB_STATE=$tmp/relist-late.state PATH="$d3/bin:$PATH" FLI_REVIEW_ENV=/dev/null   FLI_REVIEW_OWNER=alice FLI_REVIEW_REPO=o/r FLI_REVIEW_RELIST_WAIT_SECS=0 "$d3/drain-queue.sh" >/dev/null 2>&1 \
  && relist=ok || relist=fail
check relist-late-label-exit "$relist" ok
check relist-late-label-reviewed "$(n_of_in "$log3" '^review-pr 1$')" 1
log4=$tmp/relist-empty.log
LATE=0 STUB_LOG=$log4 STUB_STATE=$tmp/relist-empty.state PATH="$d3/bin:$PATH" FLI_REVIEW_ENV=/dev/null   FLI_REVIEW_OWNER=alice FLI_REVIEW_REPO=o/r FLI_REVIEW_RELIST_WAIT_SECS=0 "$d3/drain-queue.sh" >/dev/null 2>&1 \
  && relist2=ok || relist2=fail
check relist-empty-exit "$relist2" ok
check relist-empty-two-listings "$(n_of_in "$log4" 'issues?labels=')" 2
check relist-empty-no-review "$(n_of_in "$log4" '^review-pr')" 0
exit $fail
