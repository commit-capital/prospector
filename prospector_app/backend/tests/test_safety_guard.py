"""The safety guard is the load-bearing read-only enforcement. Test it hard."""
import subprocess

import pytest

from prospector_app.backend import safety_guard as sg

BLOCKED = [
    ["gh", "pr", "comment", "5", "--body", "x"],
    ["gh", "pr", "close", "5"],
    ["gh", "pr", "edit", "5", "--title", "x"],
    ["gh", "pr", "merge", "5"],
    ["gh", "pr", "review", "5", "--approve"],
    ["gh", "pr", "create", "--title", "x"],
    ["gh", "pr", "reopen", "5"],
    ["gh", "pr", "ready", "5"],
    ["gh", "issue", "create", "--title", "x"],
    ["gh", "issue", "close", "5"],
    ["gh", "issue", "comment", "5", "--body", "x"],
    ["gh", "api", "-X", "POST", "repos/x/issues/5/comments"],
    ["gh", "api", "--method", "POST", "repos/x"],
    ["gh", "api", "-X", "PATCH", "repos/x"],
    ["gh", "api", "-X", "DELETE", "repos/x"],
    ["gh", "api", "-X", "PUT", "repos/x"],
    ["git", "push", "origin", "main"],
    ["curl", "-X", "POST", "https://api.github.com/repos/x"],
    ["curl", "--request", "DELETE", "https://api.github.com/x"],
    ["rm", "-rf", "/"],            # not an allowed binary
    ["bash", "-c", "gh pr close 5"],  # not an allowed binary
]

ALLOWED = [
    ["gh", "pr", "diff", "5", "--repo", "test-owner/test-repo"],
    ["gh", "api", "repos/test-owner/test-repo/pulls/5"],
    ["gh", "api", "repos/x/commits/abc/check-runs"],
    ["git", "log", "--oneline"],
    ["git", "status"],
    ["claude", "-p", "/diagnose-pr-cluster 29"],
    ["python3", "script.py"],
]


@pytest.mark.parametrize("argv", BLOCKED)
def test_blocked(argv):
    with pytest.raises(sg.WriteAttemptBlocked):
        sg.assert_read_only(argv)


@pytest.mark.parametrize("argv", ALLOWED)
def test_allowed(argv):
    sg.assert_read_only(argv)  # must not raise


def test_read_run_uses_operator_login_environment(monkeypatch):
    monkeypatch.setenv("GH_TOKEN", "expired-app-token")
    monkeypatch.setenv("GITHUB_TOKEN", "expired-actions-token")
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    seen = {}

    def fake_run(argv, **kwargs):
        seen["env"] = kwargs["env"]
        return type("Result", (), {"returncode": 0, "stdout": "{}", "stderr": ""})()

    monkeypatch.setattr(sg.subprocess, "run", fake_run)
    sg.run(["gh", "api", "repos/test-owner/test-repo"])
    assert "GH_TOKEN" not in seen["env"]
    assert "GITHUB_TOKEN" not in seen["env"]


# --- sanctioned bot-write path -------------------------------------------
BOT_OK = [
    ["gh", "pr", "comment", "123", "--body", "thanks"],
    ["gh", "pr", "close", "123"],
    ["gh", "pr", "reopen", "123"],
    ["gh", "pr", "review", "123", "--approve", "--body", "lgtm"],
    ["gh", "pr", "review", "123", "--request-changes", "--body", "please fix"],
    ["gh", "api", "repos/test-owner/test-repo/issues/123/comments", "-f", "body=x"],
    ["gh", "api", "--method", "POST", "repos/test-owner/test-repo/pulls/123/comments", "-f", "body=x"],
    ["gh", "api", "-X", "DELETE", "repos/test-owner/test-repo/issues/comments/456"],
    ["gh", "api", "--method", "DELETE", "repos/test-owner/test-repo/issues/comments/456"],
    # dismiss our own request-changes review on reopen (#70)
    ["gh", "api", "--method", "PUT", "repos/test-owner/test-repo/pulls/123/reviews/456/dismissals",
     "-f", "message=withdrawn", "-f", "event=DISMISS"],
]
BOT_BLOCKED = [
    ["gh", "pr", "merge", "123"],          # merge never allowed
    ["gh", "pr", "edit", "123"],
    ["gh", "issue", "create", "-t", "x"],  # not allowlisted
    ["git", "push"],                       # not gh
    ["gh", "pr", "diff", "123"],           # read op is not a bot-write op
    ["gh", "api", "-X", "DELETE", "repos/test-owner/test-repo/pulls/123"],  # DELETE only for comments
    ["gh", "api", "-X", "DELETE", "repos/test-owner/test-repo/issues/123"],  # not an issue itself
    ["gh", "api", "--method", "PUT", "repos/test-owner/test-repo/pulls/123/merge"],  # merge-by-API never allowed
    ["gh", "api", "--method", "PUT", "repos/test-owner/test-repo/pulls/123/reviews/456"],  # only /dismissals
]


@pytest.mark.parametrize("argv", BOT_OK)
def test_bot_write_allowed_shape(argv):
    sg.assert_bot_write(argv)  # shape ok


@pytest.mark.parametrize("argv", BOT_BLOCKED)
def test_bot_write_blocked_shape(argv):
    with pytest.raises(sg.WriteAttemptBlocked):
        sg.assert_bot_write(argv)


def _replacement(**over) -> dict:
    return {"title": "t", "body": "b", "head": "pushbot:prospector/replace-pr-42-0123abcd",
            "base": sg.settings.default_branch(), "maintainer_can_modify": False, **over}


def test_the_guard_admits_a_replacement_from_the_push_users_branch(monkeypatch):
    monkeypatch.setenv("TRIAGE_PUSH_LOGIN", "pushbot")
    sg.assert_replace_write(_replacement())


@pytest.mark.parametrize("over", [
    {"head": "someone:prospector/replace-pr-42-0123abcd"},
    {"head": "pushbot:main"},
    {"head": "pushbot:prospector/issue-7-0123abcd"},
    {"head": "pushbot:prospector/replace-pr-42-0123abcd-x"},
    {"head": "pushbot:prospector/replace-pr-0-0123abcd"},
    {"head": "pushbot:prospector/replace-pr-42-fix-the-thing"},
    {"base": "release"},
    {"maintainer_can_modify": True},
    {"draft": False},
    {"title": 3},
])
def test_the_guard_refuses_any_other_replacement(monkeypatch, over):
    monkeypatch.setenv("TRIAGE_PUSH_LOGIN", "pushbot")
    with pytest.raises(sg.WriteAttemptBlocked):
        sg.assert_replace_write(_replacement(**over))


def test_a_lane_branch_proposal_cannot_open_from_a_replacement_branch(monkeypatch):
    monkeypatch.setenv("TRIAGE_PUSH_LOGIN", "pushbot")
    with pytest.raises(sg.WriteAttemptBlocked):
        sg.assert_propose_write(_replacement())


@pytest.mark.parametrize("write", [
    lambda: sg.bot_run(["gh", "pr", "close", "123"]),
    lambda: sg.chat_bot_run(["gh", "pr", "edit", "123", "--title", "x"]),
    lambda: sg.alert_bot_run(["gh", "api", "-X", "PATCH", "repos/o/r/dependabot/alerts/3"]),
    lambda: sg.bot_merge_run(["gh", "pr", "merge", "123", "--squash"]),
    lambda: sg.label_bot_run("add", "needs answer", number=12),
    lambda: sg.close_bot_run(12, "completed"),
    lambda: sg.subissue_bot_run(12, "t", "Split from #12."),
    lambda: sg.propose_bot_run({"title": "t", "body": "b", "head": "pushbot:prospector/issue-7-0123abcd",
                                "base": sg.settings.default_branch(), "maintainer_can_modify": False}),
    lambda: sg.replace_bot_run(_replacement()),
])
def test_every_bot_write_refuses_without_a_token(monkeypatch, write):
    # the load-bearing guarantee: no token → never write (would be default login)
    monkeypatch.setenv("TRIAGE_PUSH_LOGIN", "pushbot")
    monkeypatch.setattr(
        sg.subprocess, "run",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("subprocess must not run")),
    )
    with pytest.raises(sg.WriteAttemptBlocked, match="without a"):
        write()


CHAT_BOT_OK = [
    ["gh", "pr", "comment", "123", "--body", "thanks"],
    ["gh", "pr", "edit", "123", "--title", "better title"],
    ["gh", "issue", "create", "--title", "bug", "--body", "details"],
    ["gh", "issue", "edit", "123", "--title", "better title"],
    ["gh", "issue", "reopen", "123"],
    ["gh", "run", "rerun", "456", "--failed"],
]


@pytest.mark.parametrize("argv", CHAT_BOT_OK)
def test_chat_bot_write_allowed_shape(argv):
    sg.assert_chat_bot_write(argv)


# --- sanctioned bot-MERGE path (org-admin model) -------------------------
def test_bot_merge_accepts_match_head_commit(monkeypatch):
    # pinning the merge to the verified head (--match-head-commit) is still a
    # sanctioned `gh pr merge <n>` — the guard must not reject the extra flag,
    # and it forwards the argv unchanged.
    from types import SimpleNamespace
    seen: dict = {}

    def fake_run(argv, **kw):
        seen["argv"] = argv
        seen["token"] = kw["env"]["GH_TOKEN"]
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(sg.subprocess, "run", fake_run)
    monkeypatch.setattr(sg, "assert_store_writes_safe", lambda: None)
    monkeypatch.setattr("pipeline.bot_token.get", lambda: "tok_realish")
    argv = ["gh", "pr", "merge", "123", "--repo", "x/y", "--squash",
            "--match-head-commit", "abc123def"]
    sg.bot_merge_run(argv)
    assert seen == {"argv": argv, "token": "tok_realish"}


def test_store_schema_status_blocks_an_older_checkout(monkeypatch):
    monkeypatch.setattr(sg.schema, "STORE_SCHEMA_VERSION", 12)
    monkeypatch.setattr(sg.storekit, "refresh_schema_guard", lambda engine: 13)

    status = sg.store_schema_status()

    assert status["code_version"] == 12
    assert status["store_version"] == 13
    assert status["write_block"] == (
        "This server supports store schema v12, but the shared store is v13. "
        "Live actions are disabled until this server checkout is updated."
    )


@pytest.mark.parametrize(("runner", "argv"), [
    (sg.bot_run, ["gh", "pr", "close", "123"]),
    (sg.chat_bot_run, ["gh", "pr", "edit", "123", "--title", "x"]),
    (sg.alert_bot_run, ["gh", "api", "-X", "PATCH",
                        "repos/o/r/dependabot/alerts/3", "-f", "state=dismissed"]),
    (sg.bot_merge_run, ["gh", "pr", "merge", "123", "--squash"]),
])
def test_bot_write_paths_refuse_a_stale_store(monkeypatch, runner, argv):
    monkeypatch.setattr("pipeline.bot_token.get", lambda: "tok_realish")
    monkeypatch.setattr(
        sg, "store_schema_status",
        lambda: {"code_version": 12, "store_version": 13, "write_block": "stale server"},
    )
    monkeypatch.setattr(
        sg.subprocess, "run",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("subprocess must not run")),
    )

    with pytest.raises(sg.WriteAttemptBlocked, match="stale server"):
        runner(argv)


def test_bot_merge_rejects_non_merge_even_with_token(monkeypatch):
    # the merge path only ever runs `gh pr merge <n>` — nothing else
    monkeypatch.setattr("pipeline.bot_token.get", lambda: "tok_realish")
    for argv in (["gh", "pr", "close", "123"], ["gh", "pr", "edit", "123"],
                 ["gh", "api", "-X", "POST", "repos/x"], ["git", "push"]):
        with pytest.raises(sg.WriteAttemptBlocked):
            sg.bot_merge_run(argv)


def test_merge_still_blocked_on_the_ordinary_paths():
    # defense in depth: `gh pr merge` is rejected by the read-only guard AND the
    # comment/close bot-write allowlist — it ONLY runs via bot_merge_run.
    with pytest.raises(sg.WriteAttemptBlocked):
        sg.assert_read_only(["gh", "pr", "merge", "5"])
    with pytest.raises(sg.WriteAttemptBlocked):
        sg.assert_bot_write(["gh", "pr", "merge", "5"])


# --- the issue-fix status labels -----------------------------------------------

def _label_runs(monkeypatch) -> list[tuple[list[str], str | None]]:
    from types import SimpleNamespace
    seen: list[tuple[list[str], str | None]] = []

    def fake_run(argv, **kw):
        seen.append((argv, kw.get("input")))
        return SimpleNamespace(returncode=0, stdout="{}", stderr="")

    monkeypatch.setattr(sg.subprocess, "run", fake_run)
    monkeypatch.setattr(sg, "assert_store_writes_safe", lambda: None)
    monkeypatch.setattr("pipeline.bot_token.get", lambda: "tok")
    return seen


def test_a_status_label_is_added_removed_or_created_and_nothing_else(monkeypatch):
    import json
    seen = _label_runs(monkeypatch)
    repo = sg.settings.repo()
    sg.label_bot_run("add", "needs answer", number=12)
    sg.label_bot_run("remove", "couldn't fix", number=12)
    sg.label_bot_run("create", "fix in progress")
    (add, payload), (remove, _), (create, made) = seen
    assert add == ["gh", "api", "--method", "POST", f"repos/{repo}/issues/12/labels",
                   "--input", "-"]
    assert json.loads(payload or "") == {"labels": ["needs answer"]}
    assert remove == ["gh", "api", "--method", "DELETE",
                      f"repos/{repo}/issues/12/labels/couldn%27t%20fix"]
    assert create[-3:] == [f"repos/{repo}/labels", "--input", "-"]
    assert json.loads(made or "")["name"] == "fix in progress"


@pytest.mark.parametrize(("op", "label", "number"), [
    ("add", "bug", 12),
    ("add", "needs answer", None),
    ("add", "needs answer", 0),
    ("remove", "wontfix", 12),
    ("create", "needs answer", 12),
    ("rename", "needs answer", 12),
])
def test_any_other_label_write_is_refused(monkeypatch, op, label, number):
    seen = _label_runs(monkeypatch)
    with pytest.raises(sg.WriteAttemptBlocked):
        sg.label_bot_run(op, label, number=number)
    assert seen == []


# --- the unattended issue close ------------------------------------------------

def test_an_unattended_close_patches_one_issue_closed_and_nothing_else(monkeypatch):
    import json
    seen = _label_runs(monkeypatch)
    sg.close_bot_run(12, "not_planned")
    sg.close_bot_run(13, "completed")
    (argv, payload), (_, done) = seen
    assert argv == ["gh", "api", "--method", "PATCH", f"repos/{sg.settings.repo()}/issues/12",
                    "--input", "-"]
    assert json.loads(payload or "") == {"state": "closed", "state_reason": "not_planned"}
    assert json.loads(done or "")["state_reason"] == "completed"


@pytest.mark.parametrize(("number", "reason"), [
    (12, "duplicate"),
    (12, "reopened"),
    (12, "not planned"),
    (0, "completed"),
    (-3, "completed"),
    (True, "completed"),
    ("12", "completed"),
    ("12; gh repo delete", "completed"),
])
def test_any_other_close_is_refused(monkeypatch, number, reason):
    seen = _label_runs(monkeypatch)
    with pytest.raises(sg.WriteAttemptBlocked):
        sg.close_bot_run(number, reason)
    assert seen == []


# --- the follow-up issue ----------------------------------------------------------

def _subissue_runs(monkeypatch, made: str = '{"id": 991, "number": 55}'):
    from types import SimpleNamespace
    seen: list[tuple[list[str], str | None]] = []

    def fake_run(argv, **kw):
        seen.append((argv, kw.get("input")))
        return SimpleNamespace(returncode=0, stdout=made if len(seen) == 1 else "{}", stderr="")

    monkeypatch.setattr(sg.subprocess, "run", fake_run)
    monkeypatch.setattr(sg, "assert_store_writes_safe", lambda: None)
    monkeypatch.setattr("pipeline.bot_token.get", lambda: "tok")
    return seen


def test_a_follow_up_issue_is_filed_with_a_title_and_body_and_attached_to_its_parent(
        monkeypatch):
    import json
    seen = _subissue_runs(monkeypatch)
    made, linked = sg.subissue_bot_run(12, "x should be 2", "Split from #12, by @a.")
    assert made.returncode == 0 and linked is not None
    (create, body), (attach, link) = seen
    repo = sg.settings.repo()
    assert create == ["gh", "api", "--method", "POST", f"repos/{repo}/issues", "--input", "-"]
    assert json.loads(body or "") == {"title": "x should be 2", "body": "Split from #12, by @a."}
    assert attach == ["gh", "api", "--method", "POST", f"repos/{repo}/issues/12/sub_issues",
                      "--input", "-"]
    assert json.loads(link or "") == {"sub_issue_id": 991}


def test_a_follow_up_issue_with_no_id_back_is_not_attached(monkeypatch):
    seen = _subissue_runs(monkeypatch, made="{}")
    _, linked = sg.subissue_bot_run(12, "t", "Split from #12.")
    assert linked is None and len(seen) == 1


@pytest.mark.parametrize(("parent", "title", "body"), [
    (0, "t", "Split from #0."),
    (True, "t", "Split from #1."),
    ("12", "t", "Split from #12."),
    (12, "", "Split from #12."),
    (12, "  ", "Split from #12."),
    (12, "t" * (sg.SUBISSUE_TITLE_MAX + 1), "Split from #12."),
    (12, "t", "Split from #12." + "x" * sg.SUBISSUE_BODY_MAX),
    (12, "t", "Split from #123."),
    (12, "t", "Split from other/repo#12."),
    (12, "t", "No parent named here."),
    (12, 3, "Split from #12."),
])
def test_any_other_follow_up_issue_is_refused(monkeypatch, parent, title, body):
    seen = _subissue_runs(monkeypatch)
    with pytest.raises(sg.WriteAttemptBlocked):
        sg.subissue_bot_run(parent, title, body)
    assert seen == []


def test_an_unattended_close_refuses_a_store_ahead_of_this_checkout(monkeypatch):
    seen = _label_runs(monkeypatch)

    def ahead() -> None:
        raise sg.WriteAttemptBlocked("store ahead")

    monkeypatch.setattr(sg, "assert_store_writes_safe", ahead)
    with pytest.raises(sg.WriteAttemptBlocked):
        sg.close_bot_run(12, "completed")
    assert seen == []


@pytest.mark.parametrize("stderr, dropped", [
    ("HTTP 401: Bad credentials (https://api.github.com/graphql)", True),
    ("HTTP 422: Validation Failed", False),
])
def test_a_rejected_token_is_dropped_so_the_next_write_mints(monkeypatch, stderr, dropped):
    forgot = []
    monkeypatch.setattr("pipeline.bot_token.get", lambda: "tok")
    monkeypatch.setattr("pipeline.bot_token.forget", lambda: forgot.append(True))
    monkeypatch.setattr(sg.subprocess, "run", lambda argv, **kw: subprocess.CompletedProcess(
        argv, 1, stdout="", stderr=stderr))
    sg.bot_run(["gh", "pr", "close", "123"])
    assert forgot == ([True] if dropped else [])
