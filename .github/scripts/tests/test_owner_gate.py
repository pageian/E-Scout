"""Owner gate: CODEOWNERS matching, who counts as approved, and fail-closed parsing."""

from __future__ import annotations

import owner_gate
import pytest
from owner_gate import (
    GateError,
    approvers_on,
    evaluate,
    owners_of,
    parse_codeowners,
    pushes_all_by,
)

CODEOWNERS = r"""
# comment
/.github/ @boss
/ACE/ @boss
/ACE/sim/ @zed @boss
/FLi\ STUDIO/ @mal @boss
/docs/ @mal @boss
/README.md @boss
*.lock @boss
/ACE/open/ # an explicitly unowned subfolder
"""


@pytest.fixture
def rules():
    return parse_codeowners(CODEOWNERS)


def test_last_match_wins_and_directory_covers_children(rules):
    assert owners_of(rules, "ACE/app/lib/main.dart") == ("boss",)
    assert owners_of(rules, "ACE/sim/Assets/a.cs") == ("zed", "boss")


def test_unowned_paths_and_explicitly_unowned_override(rules):
    assert owners_of(rules, "tools/x.py") == ()
    assert owners_of(rules, "ACE/open/x") == ()


def test_escaped_space_pattern(rules):
    assert owners_of(rules, "FLi STUDIO/a.md") == ("mal", "boss")
    assert owners_of(rules, "FLi/STUDIO/a.md") == ()


def test_anchoring(rules):
    assert owners_of(rules, "docs/a.md") == ("mal", "boss")
    assert owners_of(rules, "other/docs/a.md") == ()  # /docs/ is anchored to the root
    assert owners_of(rules, "README.md") == ("boss",)
    assert owners_of(rules, "sub/README.md") == ()


def test_unanchored_glob_matches_at_any_depth(rules):
    assert owners_of(rules, "yarn.lock") == ("boss",)
    assert owners_of(rules, "a/b/pubspec.lock") == ("boss",)


def test_trailing_slash_means_directory_only():
    rules = parse_codeowners("docs/ @a\n")
    assert owners_of(rules, "docs/x.md") == ("a",)
    assert owners_of(rules, "x/docs/y.md") == ("a",)
    assert owners_of(rules, "docs") == ()  # a file named docs is not the directory


def test_logins_are_case_insensitive():
    rules = parse_codeowners("/a/ @Boss\n")
    assert evaluate(rules, ["a/x"], "BOSS", set()) == {}
    assert evaluate(rules, ["a/x"], "other", {"bOsS"}) == {}


def test_author_who_owns_the_path_needs_no_approval(rules):
    assert evaluate(rules, ["ACE/sim/a", "ACE/sim/b"], "zed", set()) == {}


def test_other_authors_need_an_owner_approval(rules):
    missing = evaluate(rules, ["ACE/sim/a"], "stranger", set())
    assert missing == {"ACE/sim/a": ("zed", "boss")}
    assert evaluate(rules, ["ACE/sim/a"], "stranger", {"zed"}) == {}


def test_owner_of_one_area_needs_approval_in_another(rules):
    missing = evaluate(rules, ["ACE/sim/a", "ACE/app/b"], "zed", set())
    assert missing == {"ACE/app/b": ("boss",)}
    assert evaluate(rules, ["ACE/sim/a", "ACE/app/b"], "zed", {"boss"}) == {}


def test_an_approval_from_a_non_owner_does_not_count(rules):
    assert evaluate(rules, ["ACE/app/b"], "zed", {"mal"}) == {"ACE/app/b": ("boss",)}


def test_unowned_changes_always_pass(rules):
    assert evaluate(rules, ["tools/x.py"], "stranger", set()) == {}


def _rv(user, state, sha):
    return {"user": {"login": user}, "state": state, "commit_id": sha}


def test_approvals_only_count_on_the_current_head():
    reviews = [_rv("boss", "APPROVED", "old"), _rv("zed", "APPROVED", "new")]
    assert approvers_on(reviews, "new") == {"zed"}


def test_later_review_replaces_earlier_but_comments_do_not():
    reviews = [_rv("boss", "APPROVED", "h"), _rv("boss", "COMMENTED", "h")]
    assert approvers_on(reviews, "h") == {"boss"}
    reviews = [_rv("boss", "APPROVED", "h"), _rv("boss", "CHANGES_REQUESTED", "h")]
    assert approvers_on(reviews, "h") == set()
    reviews = [_rv("boss", "APPROVED", "h"), _rv("boss", "DISMISSED", "h")]
    assert approvers_on(reviews, "h") == set()


def test_deleted_user_reviews_are_ignored():
    assert approvers_on([{"user": None, "state": "APPROVED", "commit_id": "h"}], "h") == set()


@pytest.mark.parametrize(
    "line",
    [
        "/a/** @x",  # recursive globs
        "/a/[ab] @x",  # character classes
        "!/a/ @x",  # negation
        "/a/ @org/team",  # teams
        "/a/ dev@example.com",  # emails
        "/a/ boss",  # owner without @
        "/a//b/ @x",  # empty segment
    ],
)
def test_unsupported_syntax_is_an_error_not_a_guess(line):
    with pytest.raises(GateError):
        parse_codeowners(line + "\n")


def test_real_codeowners_file_parses_and_protects_its_own_controls():
    from pathlib import Path

    text = (Path(__file__).resolve().parents[2] / "CODEOWNERS").read_text()
    rules = parse_codeowners(text)
    for control in (
        ".github/CODEOWNERS",
        ".github/scripts/owner_gate.py",
        ".github/workflows/ci.yml",
        "scripts/agent-review/review-pr.sh",
        "CLAUDE.md",
    ):
        assert owners_of(rules, control) == ("pageian",), control
    assert evaluate(rules, [".github/CODEOWNERS"], "someone-else", set()) != {}
    assert evaluate(rules, [".github/CODEOWNERS"], "pageian", set()) == {}
    assert evaluate(rules, ["src/app.py"], "someone-else", set()) == {}


# --- wildcard and syntax details ----------------------------------------------------------------


def test_trailing_star_covers_direct_children_only_like_github():
    rules = parse_codeowners("/docs/* @a\n/docs/sub/ @b\n")
    assert owners_of(rules, "docs/x.md") == ("a",)
    assert owners_of(rules, "docs/sub/x.md") == ("b",)
    # the reverse order must not let /docs/* swallow the specific rule's files
    rules = parse_codeowners("/docs/sub/ @b\n/docs/* @a\n")
    assert owners_of(rules, "docs/sub/x.md") == ("b",)


@pytest.mark.parametrize("line", ["/a//b/ @x", "//a/ @x", "a// @x"])
def test_doubled_slashes_are_an_error(line):
    with pytest.raises(GateError):
        parse_codeowners(line + "\n")


# --- who pushed ---------------------------------------------------------------------------------

CREATED = "2026-11-01T00:00:00Z"
BRANCH = "feat"


def _push(actor, head="h1", branch=BRANCH, at="2026-11-02T00:00:00Z"):
    return {
        "type": "PushEvent",
        "created_at": at,
        "actor": {"login": actor},
        "payload": {"ref": f"refs/heads/{branch}", "head": head},
    }


def _ci(actor, head="h1", branch=BRANCH, path=".github/workflows/ci.yml"):
    return {"path": path, "head_branch": branch, "head_sha": head, "actor": {"login": actor}}


def _other(at="2026-10-30T00:00:00Z"):
    """Some unrelated event; it also sets how far back the feed reaches."""
    return {"type": "IssuesEvent", "created_at": at, "actor": {"login": "x"}, "payload": {}}


def test_pushes_all_by_the_author_hold_the_exemption():
    events = [_push("Boss", "h1"), _push("boss", "h2"), _other()]
    assert pushes_all_by(events, [], BRANCH, "boss", "h2", CREATED) == (True, "", False)


def test_a_ci_run_for_the_head_covers_it_when_there_is_no_push_event():
    # Pushes from a cloud session leave no PushEvent; the CI run's actor is the pusher.
    runs = [_ci("boss", "h1"), _ci("boss", "h2")]
    assert pushes_all_by([_other()], runs, BRANCH, "boss", "h2", CREATED) == (True, "", False)


def test_a_push_by_someone_else_withdraws_it_whatever_the_commits_say():
    events = [_push("boss", "h1"), _push("intruder", "h2"), _other()]
    ok, why, retry = pushes_all_by(events, [], BRANCH, "boss", "h2", CREATED)
    assert not ok and "intruder" in why and not retry


def test_a_ci_run_triggered_by_someone_else_withdraws_it():
    runs = [_ci("boss", "h1"), _ci("intruder", "h2")]
    ok, why, retry = pushes_all_by([_other()], runs, BRANCH, "boss", "h2", CREATED)
    assert not ok and "intruder" in why and not retry


def test_a_bot_push_withdraws_it():
    events = [_push("boss", "h1"), _push("github-actions[bot]", "h2"), _other()]
    assert not pushes_all_by(events, [], BRANCH, "boss", "h2", CREATED)[0]


def test_other_branches_and_other_workflows_are_ignored():
    events = [_push("boss", "h1"), _push("zed", "z1", branch="other"), _other()]
    runs = [_ci("zed", "z1", branch="other"), _ci("zed", "h1", path=".github/workflows/other.yml")]
    assert pushes_all_by(events, runs, BRANCH, "boss", "h1", CREATED)[0]


def test_a_head_covered_only_by_another_workflow_is_not_covered():
    runs = [_ci("boss", "h1", path=".github/workflows/other.yml")]
    ok, _why, retry = pushes_all_by([_other()], runs, BRANCH, "boss", "h1", CREATED)
    assert not ok and retry


def test_a_missing_head_record_is_retryable_and_not_a_pass():
    events = [_push("boss", "old"), _other()]
    ok, why, retry = pushes_all_by(events, [_ci("boss", "old")], BRANCH, "boss", "new", CREATED)
    assert not ok and retry and "new"[:7] in why


def test_an_empty_or_short_feed_does_not_withdraw_the_exemption():
    # With a workflow's GITHUB_TOKEN the events feed is empty; CI runs alone must still vouch.
    runs = [_ci("boss", "h1")]
    assert pushes_all_by([], runs, BRANCH, "boss", "h1", CREATED) == (True, "", False)
    short = [_push("boss", "h1", at="2026-11-05T00:00:00Z")]  # newer than the PR's creation
    assert pushes_all_by(short, runs, BRANCH, "boss", "h1", CREATED) == (True, "", False)


def test_an_empty_feed_and_no_ci_run_for_the_head_is_retryable_not_a_pass():
    ok, _why, retry = pushes_all_by([], [], BRANCH, "boss", "h1", CREATED)
    assert not ok and retry


def test_a_push_seen_in_a_short_feed_still_counts_against_the_author():
    events = [_push("intruder", "h1", at="2026-11-05T00:00:00Z")]
    assert not pushes_all_by(events, [_ci("boss", "h1")], BRANCH, "boss", "h1", CREATED)[0]


def test_author_exemption_can_be_withdrawn(rules):
    assert evaluate(rules, ["ACE/a"], "boss", set()) == {}
    assert evaluate(rules, ["ACE/a"], "boss", set(), author_exempt=False) == {"ACE/a": ("boss",)}
    assert evaluate(rules, ["ACE/a"], "boss", {"boss"}, author_exempt=False) == {}


# --- run(): the GitHub-facing flow, with the API stubbed ----------------------------------------

REPO = "o/r"


def _stub_api(
    monkeypatch,
    *,
    files,
    events=None,
    runs=None,
    reviews=(),
    author="stranger",
    head="h1",
    head_repo=REPO,
):
    """Stub gh. By default the feed holds one clean push of the head by the author."""
    if events is None:
        events = [_push(author, head), _other()]
    if runs is None:
        runs = [_ci(author, head)]
    calls = {"events": 0}

    def fake(path, jq=None):
        if "/actions/runs" in path:
            return list(runs)
        if path.endswith("/files"):
            return list(files)
        if path.endswith("/reviews"):
            return list(reviews)
        if "/events" in path:
            calls["events"] += 1
            return list(events)
        return {
            "user": {"login": author},
            "created_at": CREATED,
            "head": {"sha": head, "ref": BRANCH, "repo": {"full_name": head_repo} if head_repo else None},
        }

    monkeypatch.setattr(owner_gate, "_gh_json", fake)
    return calls


@pytest.fixture
def codeowners_file(tmp_path):
    f = tmp_path / "CODEOWNERS"
    f.write_text("/ACE/ @boss\n/tools/ @zed\n")
    return str(f)


def test_run_passes_for_an_owner_who_pushed_their_own_work(monkeypatch, codeowners_file):
    _stub_api(monkeypatch, author="boss", files=[{"filename": "ACE/a"}])
    assert owner_gate.run(REPO, 1, codeowners_file) == 0


def test_run_passes_for_a_cloud_session_push_that_left_no_push_event(monkeypatch, codeowners_file):
    # An agent commits as "Claude" but the owner's account pushed: only the pusher counts, and no
    # commit data is read at all. The pusher shows up as the actor of the CI run.
    _stub_api(
        monkeypatch,
        author="boss",
        files=[{"filename": "ACE/a"}],
        events=[_other()],
        runs=[_ci("boss", "h0"), _ci("boss", "h1")],
    )
    assert owner_gate.run(REPO, 1, codeowners_file) == 0


def test_run_fails_when_someone_else_pushed_to_an_owners_pr(monkeypatch, codeowners_file, capsys):
    runs = [_ci("boss", "h0"), _ci("intruder", "h1")]
    _stub_api(monkeypatch, author="boss", files=[{"filename": "ACE/a"}], runs=runs)
    assert owner_gate.run(REPO, 1, codeowners_file) == 1
    assert "intruder" in capsys.readouterr().out


def test_run_withdraws_the_exemption_for_a_fork(monkeypatch, codeowners_file):
    _stub_api(monkeypatch, author="boss", files=[{"filename": "ACE/a"}], head_repo="fork/r")
    assert owner_gate.run(REPO, 1, codeowners_file) == 1
    _stub_api(monkeypatch, author="boss", files=[{"filename": "ACE/a"}], head_repo=None)
    assert owner_gate.run(REPO, 1, codeowners_file) == 1


def test_run_retries_until_the_head_push_appears(monkeypatch, codeowners_file):
    slept = []
    monkeypatch.setattr(owner_gate, "_sleep", slept.append)
    state = {"n": 0}
    late = [_push("boss", "h1"), _other()]
    early = [_push("boss", "old"), _other()]

    def fake(path, jq=None):
        if "/actions/runs" in path:
            return []
        if "/events" in path:
            state["n"] += 1
            return early if state["n"] < 3 else late
        if path.endswith("/files"):
            return [{"filename": "ACE/a"}]
        if path.endswith("/reviews"):
            return []
        return {"user": {"login": "boss"}, "created_at": CREATED,
                "head": {"sha": "h1", "ref": BRANCH, "repo": {"full_name": REPO}}}

    monkeypatch.setattr(owner_gate, "_gh_json", fake)
    assert owner_gate.run(REPO, 1, codeowners_file, retries=5, retry_delay=7) == 0
    assert state["n"] == 3 and slept == [7, 7]


def test_run_gives_up_after_the_retries(monkeypatch, codeowners_file, capsys):
    slept = []
    monkeypatch.setattr(owner_gate, "_sleep", slept.append)
    calls = _stub_api(
        monkeypatch,
        author="boss",
        files=[{"filename": "ACE/a"}],
        events=[_push("boss", "old"), _other()],
        runs=[_ci("boss", "old")],
    )
    assert owner_gate.run(REPO, 1, codeowners_file, retries=3, retry_delay=1) == 1
    assert calls["events"] == 3 and len(slept) == 2
    assert "no push record yet" in capsys.readouterr().out


def test_run_does_not_retry_when_retrying_cannot_help(monkeypatch, codeowners_file):
    monkeypatch.setattr(owner_gate, "_sleep", lambda s: pytest.fail("slept"))
    runs = [_ci("intruder", "h1")]
    calls = _stub_api(monkeypatch, author="boss", files=[{"filename": "ACE/a"}], runs=runs)
    assert owner_gate.run(REPO, 1, codeowners_file, retries=5, retry_delay=1) == 1
    assert calls["events"] == 1


def test_run_counts_a_rename_out_of_an_owned_area(monkeypatch, codeowners_file):
    # Moving ACE/x to elsewhere is a change to ACE even though the new path is unowned.
    moved = [{"filename": "elsewhere/x", "previous_filename": "ACE/x"}]
    _stub_api(monkeypatch, files=moved)
    assert owner_gate.run(REPO, 1, codeowners_file) == 1
    _stub_api(
        monkeypatch,
        files=moved,
        reviews=[{"user": {"login": "boss"}, "state": "APPROVED", "commit_id": "h1"}],
    )
    assert owner_gate.run(REPO, 1, codeowners_file) == 0


def test_run_ignores_approval_of_an_older_commit(monkeypatch, codeowners_file):
    _stub_api(
        monkeypatch,
        files=[{"filename": "ACE/a"}],
        reviews=[{"user": {"login": "boss"}, "state": "APPROVED", "commit_id": "old"}],
    )
    assert owner_gate.run(REPO, 1, codeowners_file) == 1


def test_run_fails_closed_at_the_file_cap(monkeypatch, codeowners_file):
    files = [{"filename": f"free/{i}"} for i in range(3000)]
    _stub_api(monkeypatch, files=files)
    with pytest.raises(GateError):
        owner_gate.run(REPO, 1, codeowners_file)


def test_run_errors_without_a_codeowners_file(monkeypatch, tmp_path):
    _stub_api(monkeypatch, files=[])
    with pytest.raises(GateError):
        owner_gate.run(REPO, 1, str(tmp_path / "missing"))


def test_gh_json_merges_pages_and_keeps_a_single_object(monkeypatch):
    import subprocess

    def fake_run(out):
        return lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout=out, stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run('[{"a":1}]\n[{"a":2},{"a":3}]'))
    assert owner_gate._gh_json("x") == [{"a": 1}, {"a": 2}, {"a": 3}]
    monkeypatch.setattr(subprocess, "run", fake_run('{"k":1}'))
    assert owner_gate._gh_json("x") == {"k": 1}
    monkeypatch.setattr(
        subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 1, stdout="", stderr="no")
    )
    with pytest.raises(GateError):
        owner_gate._gh_json("x")


def test_run_fails_if_the_head_moved_since_the_trigger(monkeypatch, codeowners_file):
    _stub_api(monkeypatch, author="boss", files=[{"filename": "ACE/a"}])
    assert owner_gate.run(REPO, 1, codeowners_file, expect_head="h1") == 0
    with pytest.raises(GateError):
        owner_gate.run(REPO, 1, codeowners_file, expect_head="h0")


def test_malformed_api_output_is_a_clean_error(monkeypatch, codeowners_file):
    import subprocess

    monkeypatch.setattr(
        subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout="{oops", stderr="")
    )
    with pytest.raises(GateError):
        owner_gate._gh_json("x")
    monkeypatch.setattr(owner_gate, "_gh_json", lambda path: {"unexpected": 1})
    with pytest.raises(GateError):
        owner_gate.run(REPO, 1, codeowners_file)


def test_ci_workflow_keeps_the_triggers_the_gate_relies_on():
    """The pusher check reads CI runs, so CI must run on every PR push, with no path filter."""
    import re
    from pathlib import Path

    text = (Path(__file__).resolve().parents[2] / "workflows" / "ci.yml").read_text()
    assert "types: [opened, synchronize, reopened]" in text
    assert not re.search(r"^\s+paths(-ignore)?:", text, re.MULTILINE)
    assert owner_gate.CI_WORKFLOW_PATH == ".github/workflows/ci.yml"


def test_pusher_lookup_never_runs_when_the_exemption_cannot_matter(monkeypatch, codeowners_file):
    """A failing lookup must not block a PR that touches nothing owned, or nothing the author owns."""
    real = owner_gate._gh_json

    def boom(path, jq=None):
        if "/events" in path or "/actions/runs" in path:
            raise GateError("lookup refused")
        return real(path, jq)

    # Unowned path: passes without ever asking who pushed.
    _stub_api(monkeypatch, files=[{"filename": "free/x"}])
    stub = owner_gate._gh_json
    monkeypatch.setattr(
        owner_gate, "_gh_json", lambda path, jq=None: boom(path, jq) if "/events" in path or "/actions/runs" in path else stub(path, jq)
    )
    assert owner_gate.run(REPO, 1, codeowners_file) == 0
    # Owned by someone else, not the author: fails on the missing approval, still no lookup.
    _stub_api(monkeypatch, files=[{"filename": "ACE/a"}], author="zed")
    stub = owner_gate._gh_json
    monkeypatch.setattr(
        owner_gate, "_gh_json", lambda path, jq=None: boom(path, jq) if "/events" in path or "/actions/runs" in path else stub(path, jq)
    )
    assert owner_gate.run(REPO, 1, codeowners_file) == 1
    # Already approved by an owner: passes, still no lookup.
    _stub_api(
        monkeypatch,
        files=[{"filename": "ACE/a"}],
        reviews=[{"user": {"login": "boss"}, "state": "APPROVED", "commit_id": "h1"}],
    )
    stub = owner_gate._gh_json
    monkeypatch.setattr(
        owner_gate, "_gh_json", lambda path, jq=None: boom(path, jq) if "/events" in path or "/actions/runs" in path else stub(path, jq)
    )
    assert owner_gate.run(REPO, 1, codeowners_file) == 0


def test_pusher_lookup_failure_still_blocks_an_owners_own_pr(monkeypatch, codeowners_file):
    _stub_api(monkeypatch, author="boss", files=[{"filename": "ACE/a"}])
    stub = owner_gate._gh_json

    def boom(path, jq=None):
        if "/events" in path:
            raise GateError("lookup refused")
        return stub(path, jq)

    monkeypatch.setattr(owner_gate, "_gh_json", boom)
    with pytest.raises(GateError):
        owner_gate.run(REPO, 1, codeowners_file)


def test_unexpected_events_or_runs_replies_are_clean_errors(monkeypatch, codeowners_file):
    _stub_api(monkeypatch, author="boss", files=[{"filename": "ACE/a"}])
    stub = owner_gate._gh_json
    monkeypatch.setattr(
        owner_gate, "_gh_json", lambda path, jq=None: {"oops": 1} if "/events" in path else stub(path, jq)
    )
    with pytest.raises(GateError):
        owner_gate.run(REPO, 1, codeowners_file)
