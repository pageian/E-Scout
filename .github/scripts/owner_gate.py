#!/usr/bin/env python3
"""Owner gate: a PR may touch a path only if the PR's author owns it, or one of its owners approved.

Reads .github/CODEOWNERS as it is on the BASE branch (never from the PR), lists the PR's changed
files, and for every changed path asks:

  * no owner listed for the path     -> fine (the normal review and CI rules apply)
  * the PR author is one of its owners -> fine, no extra review needed, provided every push to the
                                         PR's branch was made by the author's own account (anyone
                                         with write access can push to someone else's PR branch)
  * otherwise                         -> one of its owners must have an APPROVED review on the PR's
                                         current head commit

It is meant to run as the required status check `owner gate`. GitHub's own "require review from
code owners" cannot do the second case: an author can never approve their own PR, so an area with
a single owner could not merge its own work.

Supported CODEOWNERS syntax is deliberately small. Anything else is an error and the gate fails, so
a rule it does not understand can never quietly grant access:

  * comments (#) and blank lines
  * patterns made of literal characters and `*` / `?` inside a path segment, `\\ ` for a space
  * a leading `/` (anchored to the repo root) and a trailing `/` (directories only)
  * owners written as @user logins (teams and emails are rejected)

A wildcard in the last segment (`/docs/*`, `*.lock`) covers direct matches only, never the contents
of a matching directory; write `/docs/` to cover a directory. That is stricter than gitignore.

Who pushed is read from GitHub's own records, not from commit metadata: the pusher is recorded by
GitHub and cannot be chosen by the pusher, and it does not depend on the git identity an agent or
tool happens to commit under. Two sources are combined:

  * the CI workflow's runs on the PR branch. CI runs on every push to a PR (opened, synchronize,
    reopened; no path filter), and each run's `actor` is the account that pushed or opened it.
    It needs the `actions: read` permission.
  * the repository events feed (PushEvent) for the branch, as far as it goes. It is best-effort:
    it keeps only about 300 events or 90 days, and with the GITHUB_TOKEN of a workflow run it comes
    back empty (observed on #505). An empty or short feed does not withdraw the exemption. In
    Actions that means pushes made BEFORE the PR was opened are not seen at all, because pushes
    before a PR exists create no CI run. Attribution in Actions rests on the CI runs alone.

What this does not catch, by design of the data available: a push that leaves neither record. A
commit whose message contains `[skip ci]` creates no CI run, and a push from a cloud session
creates no PushEvent. If a teammate pushes such a commit to an owner's branch and the owner then
pushes on top, the owner's CI run covers the head and the teammate's commit is attributed to the
owner. It stops accidental and casual pushes by others, not a deliberate concealment by someone
with write access. (Commit author metadata would not catch it either unless the author were
forged.) The reviewer bot still reads the whole diff, and the owner merges.

Someone with write access can also delete the CI run their push triggered; that is the same class
of deliberate concealment. Pushes to the branch before the PR was opened (someone else pushes a
branch, the owner then opens a PR from it) are not seen unless the feed shows them.

A fresh push can take a moment to show up, so the gate retries for the head commit's record. The
lookup runs only for a PR where the exemption could change the result.

If the exemption is withdrawn on a sole owner's own PR (someone else pushed to the branch, or the
records cannot vouch for it), nobody else can approve it. Recover by pushing the work as a new branch
and PR from the author's account, or have an admin merge.

The last matching line wins, as on GitHub. A pattern that names a directory covers everything below
it. Logins compare case-insensitively.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
import urllib.parse
from dataclasses import dataclass


class GateError(Exception):
    """The gate cannot decide (bad CODEOWNERS, API failure). The check must fail."""


@dataclass(frozen=True)
class Rule:
    segments: tuple[re.Pattern[str], ...]
    anchored: bool
    dir_only: bool
    owners: tuple[str, ...]  # lowercase logins, no "@"; empty = explicitly unowned
    last_wild: bool  # last segment has * or ?: then it covers direct children only, like GitHub
    source: str


_WORD = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?$")


def _split_line(line: str) -> list[str]:
    """Split on whitespace that is not backslash-escaped; unescape `\\ `."""
    tokens: list[str] = []
    cur: list[str] = []
    i = 0
    while i < len(line):
        c = line[i]
        if c == "\\" and i + 1 < len(line) and line[i + 1] == " ":
            cur.append(" ")
            i += 2
            continue
        if c.isspace():
            if cur:
                tokens.append("".join(cur))
                cur = []
        else:
            cur.append(c)
        i += 1
    if cur:
        tokens.append("".join(cur))
    return tokens


def _segment_regex(seg: str, source: str) -> re.Pattern[str]:
    if seg == "**" or "**" in seg:
        raise GateError(f"unsupported '**' in CODEOWNERS pattern: {source}")
    if any(ch in seg for ch in "[]{}!\\"):
        raise GateError(f"unsupported character in CODEOWNERS pattern: {source}")
    out = []
    for ch in seg:
        out.append("[^/]*" if ch == "*" else "[^/]" if ch == "?" else re.escape(ch))
    return re.compile("^" + "".join(out) + "$")


def parse_codeowners(text: str) -> list[Rule]:
    rules: list[Rule] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        tokens = _split_line(line)
        pattern, owner_tokens = tokens[0], tokens[1:]
        owners: list[str] = []
        for tok in owner_tokens:
            if tok.startswith("#"):  # trailing comment
                break
            if not tok.startswith("@") or "/" in tok or not _WORD.match(tok[1:]):
                raise GateError(f"unsupported owner {tok!r} (only @user logins) in: {line}")
            owners.append(tok[1:].lower())
        dir_only = pattern.endswith("/")
        body = pattern.rstrip("/")
        anchored = body.startswith("/") or "/" in body
        body = body.lstrip("/")
        if not body or "//" in pattern:
            raise GateError(f"empty path segment in CODEOWNERS pattern: {line}")
        segments = tuple(_segment_regex(s, line) for s in body.split("/"))
        last_wild = any(ch in body.split("/")[-1] for ch in "*?")
        rules.append(Rule(segments, anchored, dir_only, tuple(owners), last_wild, line))
    return rules


def _matches(rule: Rule, path: str) -> bool:
    parts = path.split("/")
    n, k = len(parts), len(rule.segments)
    if rule.anchored:
        starts = [0]
    else:  # a bare name matches at any depth
        starts = range(n)
    for start in starts:
        end = start + k
        if end > n:
            continue
        if not all(rule.segments[j].match(parts[start + j]) for j in range(k)):
            continue
        if rule.dir_only and end == n:  # "docs/" names a directory, not a file called docs
            continue
        if end < n and rule.last_wild and not rule.dir_only:
            continue  # `/docs/*` covers docs/a.md but not docs/sub/a.md, as on GitHub
        return True
    return False


def owners_of(rules: list[Rule], path: str) -> tuple[str, ...]:
    """Owners of path: the last matching rule wins. Empty if nothing matches."""
    result: tuple[str, ...] = ()
    for rule in rules:
        if _matches(rule, path):
            result = rule.owners
    return result


def evaluate(
    rules: list[Rule],
    changed: list[str],
    author: str,
    approvers: set[str],
    author_exempt: bool = True,
) -> dict[str, tuple[str, ...]]:
    """Return {path: owners} for every changed path that is NOT satisfied. Empty means pass.

    author_exempt=False withdraws the "author owns it" shortcut (see pushes_all_by).
    """
    author = author.lower() if author_exempt else ""
    approvers = {a.lower() for a in approvers}
    missing: dict[str, tuple[str, ...]] = {}
    for path in changed:
        owners = owners_of(rules, path)
        if not owners or author in owners or approvers & set(owners):
            continue
        missing[path] = owners
    return missing


CI_WORKFLOW_PATH = ".github/workflows/ci.yml"


def pushes_all_by(
    events: list[dict],
    runs: list[dict],
    branch: str,
    author: str,
    head_sha: str,
    pr_created_at: str,
) -> tuple[bool, str, bool]:
    """Was every push to the PR's branch made by the PR author?  -> (ok, reason, retry_may_help).

    events: the repository events feed. runs: CI workflow runs of the PR branch (event=pull_request).
      * every account that pushed the branch (PushEvent) or triggered a CI run on it must be the
        author; a push by anyone else, or by a bot, withdraws the exemption;
      * the events feed is best-effort: any PushEvent it holds for the branch counts, but an empty
        or short feed does not withdraw the exemption (see the module docstring);
      pr_created_at is kept for callers and logs but no longer used to judge the feed.
      * the head commit must have a record: a CI run for it, or a push of it. A fresh push can take
        a moment to show up, which is the only case where retrying helps.
    """
    ref = f"refs/heads/{branch}"
    pushes = [
        e for e in events if e.get("type") == "PushEvent" and (e.get("payload") or {}).get("ref") == ref
    ]
    ci_runs = [r for r in runs if r.get("path") == CI_WORKFLOW_PATH and r.get("head_branch") == branch]
    seen = [(e.get("actor") or {}).get("login") or "?" for e in pushes]
    seen += [(r.get("actor") or {}).get("login") or "?" for r in ci_runs]
    others = sorted({a for a in seen if a.lower() != author.lower()})
    if others:
        return (
            False,
            f"{branch} was also pushed to by {', '.join(others)} (CI runs from an earlier PR that "
            "reused this branch name count too; renaming the branch clears them)",
            False,
        )
    covered = any((e.get("payload") or {}).get("head") == head_sha for e in pushes) or any(
        r.get("head_sha") == head_sha for r in ci_runs
    )
    if not covered:
        return False, f"no push record yet for the head commit {head_sha[:7]}", True
    return True, "", False


def approvers_on(reviews: list[dict], head_sha: str) -> set[str]:
    """Logins whose latest decisive review is an approval of head_sha.

    COMMENTED and PENDING reviews do not change a reviewer's standing. A later CHANGES_REQUESTED
    or DISMISSED replaces an earlier approval.
    """
    latest: dict[str, tuple[str, str]] = {}
    for rv in reviews:  # oldest first
        user = (rv.get("user") or {}).get("login")
        state = rv.get("state")
        if not user or state in ("COMMENTED", "PENDING"):
            continue
        latest[user.lower()] = (state, rv.get("commit_id") or "")
    return {u for u, (state, sha) in latest.items() if state == "APPROVED" and sha == head_sha}


# --- GitHub access (only this part touches the network) ---------------------------------------

_FILES_API_CAP = 3000  # the pulls/files endpoint returns at most this many files


_sleep = time.sleep  # a module attribute so tests can replace it


def _gh_json(path: str, jq: str | None = None) -> list | dict:
    cmd = ["gh", "api", "--paginate", path] + (["--jq", jq] if jq else [])
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise GateError(f"gh api {path} failed: {proc.stderr.strip()}")
    # --paginate prints one JSON document per page. Merge arrays, keep a lone object.
    dec, text, i, docs = json.JSONDecoder(), proc.stdout, 0, []
    while i < len(text):
        while i < len(text) and text[i].isspace():
            i += 1
        if i >= len(text):
            break
        try:
            doc, i = dec.raw_decode(text, i)
        except json.JSONDecodeError as exc:
            raise GateError(f"gh api {path} returned malformed JSON: {exc}") from exc
        docs.append(doc)
    if docs and all(isinstance(d, list) for d in docs):
        return [x for d in docs for x in d]
    if len(docs) == 1:
        return docs[0]
    raise GateError(f"unexpected response shape from {path}")


def _exemption(
    repo: str,
    head_repo: str | None,
    branch: str,
    author: str,
    head_sha: str,
    created_at: str,
    retries: int,
    retry_delay: float,
) -> tuple[bool, str]:
    """Whether the author exemption holds, retrying only while the head's push record is missing."""
    if head_repo != repo:
        return False, "the PR comes from a fork or a deleted repository"
    why = ""
    for attempt in range(max(1, retries)):
        events = _gh_json(f"repos/{repo}/events?per_page=100")
        runs = _gh_json(
            f"repos/{repo}/actions/runs?event=pull_request&per_page=100"
            f"&branch={urllib.parse.quote(branch, safe='/')}",
            jq=".workflow_runs",
        )
        if not isinstance(events, list) or not isinstance(runs, list):
            raise GateError("unexpected response for the repository events or CI runs")
        print(f"pusher records: {len(events)} repository events, {len(runs)} CI runs on {branch}")
        ok, why, retry = pushes_all_by(events, runs, branch, author, head_sha, created_at)
        if ok or not retry:
            return ok, why
        if attempt + 1 < retries:
            _sleep(retry_delay)
    return False, why


def run(
    repo: str,
    pr: int,
    codeowners_path: str,
    expect_head: str | None = None,
    retries: int = 1,
    retry_delay: float = 0,
) -> int:
    try:
        with open(codeowners_path, encoding="utf-8") as fh:
            rules = parse_codeowners(fh.read())
    except OSError as exc:
        raise GateError(f"cannot read {codeowners_path} (it must exist on the base branch): {exc}") from exc

    meta = _gh_json(f"repos/{repo}/pulls/{pr}")
    if not isinstance(meta, dict):
        raise GateError("unexpected response for the PR")
    try:
        author, head_sha = meta["user"]["login"], meta["head"]["sha"]
        branch, created_at = meta["head"]["ref"], meta["created_at"]
        head_repo = (meta["head"].get("repo") or {}).get("full_name")
    except (KeyError, TypeError) as exc:
        raise GateError(f"the PR reply is missing {exc}") from exc
    if expect_head and expect_head != head_sha:
        # The workflow was triggered by one push and the API already shows another (or lags).
        # Either way the status would land on a commit this run did not examine.
        raise GateError(f"head is {head_sha[:7]} but this run was triggered for {expect_head[:7]}")

    files = _gh_json(f"repos/{repo}/pulls/{pr}/files")
    if not isinstance(files, list):
        raise GateError("unexpected response for the PR's files")
    if len(files) >= _FILES_API_CAP:
        raise GateError("PR has too many files for the gate to list them all")
    changed: list[str] = []
    for f in files:  # a rename out of an owned area counts as touching the old path too
        changed.append(f["filename"])
        if f.get("previous_filename"):
            changed.append(f["previous_filename"])

    reviews = _gh_json(f"repos/{repo}/pulls/{pr}/reviews")
    if not isinstance(reviews, list):
        raise GateError("unexpected response for the PR's reviews")
    approvers = approvers_on(reviews, head_sha)

    # Decide without the author exemption first. The pusher lookup (extra API calls, retries) only
    # runs when the exemption could change the answer: some unsatisfied path lists the author as an
    # owner. A PR that touches nothing owned, or nothing the author owns, never depends on it.
    missing = evaluate(rules, changed, author, approvers, author_exempt=False)
    if any(author.lower() in owners for owners in missing.values()):
        exempt, why = _exemption(
            repo, head_repo, branch, author, head_sha, created_at, retries, retry_delay
        )
        if exempt:
            missing = evaluate(rules, changed, author, approvers, author_exempt=True)
        else:
            print(f"note: {why}; the author exemption is off")
    print(f"PR #{pr} by {author}, head {head_sha[:7]}; approvals on head: {sorted(approvers) or 'none'}")
    if not missing:
        print("owner gate: pass")
        return 0
    print("owner gate: FAIL. These paths need an approval from one of their owners:")
    by_owners: dict[tuple[str, ...], list[str]] = {}
    for path, owners in missing.items():
        by_owners.setdefault(owners, []).append(path)
    for owners, paths in by_owners.items():
        print(f"  needs one of {', '.join('@' + o for o in owners)}:")
        for p in paths[:20]:
            print(f"    {p}")
        if len(paths) > 20:
            print(f"    ... and {len(paths) - 20} more")
    return 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--repo", required=True, help="OWNER/REPO")
    ap.add_argument("--pr", required=True, type=int)
    ap.add_argument("--codeowners", required=True, help="path to the BASE branch's CODEOWNERS")
    ap.add_argument("--retries", type=int, default=8, help="tries for the head commit's push record")
    ap.add_argument("--retry-delay", type=float, default=15, help="seconds between tries")
    ap.add_argument("--head-sha", help="the head commit this run was triggered for; fail if it moved")
    args = ap.parse_args(argv)
    try:
        return run(args.repo, args.pr, args.codeowners, args.head_sha, args.retries, args.retry_delay)
    except GateError as exc:
        print(f"owner gate: ERROR, failing closed: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
