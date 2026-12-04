"""The public loop's writes: swapping a status label, creating it the first
time, and posting a comment once."""
from __future__ import annotations

import json
import subprocess

import pytest

from prospector_app.backend import activity, executor, safety_guard


@pytest.fixture
def gh(monkeypatch):
    state: dict = {"labels": [], "posts": [], "events": [], "existing": set(),
                   "comments": [], "fail": {}}
    monkeypatch.setattr(executor, "_FIX_LABELS_MADE", set())

    def label_bot_run(op, label, *, number=None):
        state["labels"].append((op, label, number))
        code, err = state["fail"].get(op, (0, ""))
        return subprocess.CompletedProcess([], code, "", err)

    monkeypatch.setattr(safety_guard, "label_bot_run", label_bot_run)
    monkeypatch.setattr("pipeline.gh.gh_json",
                        lambda path: {"name": "x"} if path.rsplit("/", 1)[-1] in
                        state["existing"] else None)

    def bot_run(argv, **kw):
        state["posts"].append(argv)
        return subprocess.CompletedProcess(argv, 0, json.dumps({"html_url": "https://c/1"}), "")

    monkeypatch.setattr(executor, "bot_run", bot_run)
    monkeypatch.setattr("pipeline.gh.issue_comments", lambda n, timeout=60: [
        {"user": {"login": c["login"]}, "body": c["body"]} for c in state["comments"]])
    monkeypatch.setattr(activity, "record",
                        lambda kind, **f: state["events"].append((kind, f)) or f)
    return state


def test_a_label_swap_removes_the_old_label_and_creates_the_new_one_once(gh, monkeypatch):
    monkeypatch.setattr("pipeline.bot_token.get", lambda: "tok")
    res = executor.set_fix_label(9, add="needs answer", remove="fix in progress", issue=7,
                                 dry_run=False)
    assert res["status"] == "executed" and res["pr"] == 9
    assert gh["labels"] == [("remove", "fix in progress", 9), ("create", "needs answer", None),
                            ("add", "needs answer", 9)]
    executor.set_fix_label(7, add="needs answer", remove=None, issue=7, dry_run=False)
    assert gh["labels"][-1] == ("add", "needs answer", 7)
    assert [c[0] for c in gh["labels"]].count("create") == 1
    assert gh["events"][0][0] == "issue-fix-label"


def test_a_label_already_gone_counts_as_removed(gh, monkeypatch):
    monkeypatch.setattr("pipeline.bot_token.get", lambda: "tok")
    gh["fail"]["remove"] = (1, "gh: Label does not exist (HTTP 404)")
    res = executor.set_fix_label(7, add=None, remove="couldn't fix", issue=7, dry_run=False)
    assert res["status"] == "executed"


def test_a_label_that_cannot_be_created_is_an_error(gh, monkeypatch):
    monkeypatch.setattr("pipeline.bot_token.get", lambda: "tok")
    gh["fail"]["create"] = (1, "gh: Resource not accessible by integration (HTTP 403)")
    res = executor.set_fix_label(7, add="needs answer", remove=None, issue=7, dry_run=False)
    assert res["status"] == "error" and ("add", "needs answer", 7) not in gh["labels"]


def test_a_label_write_without_a_token_is_a_dry_run(gh):
    res = executor.set_fix_label(7, add="needs answer", remove=None, issue=7, dry_run=False)
    assert res["status"] == "dry-run" and res["forced"] and gh["labels"] == []


def test_a_comment_posts_as_the_bot_unless_its_marker_is_already_there(gh, monkeypatch):
    monkeypatch.setattr("pipeline.bot_token.get", lambda: "tok")
    monkeypatch.setenv("TRIAGE_BOT_LOGIN", "triagebot")
    res = executor.post_fix_comment(7, "Body\n<!-- m -->", marker="<!-- m -->", issue=7,
                                    comment_kind="no-fix", dry_run=False)
    assert res["status"] == "executed" and res["url"] == "https://c/1"
    [argv] = gh["posts"]
    assert argv[2].endswith("/issues/7/comments") and argv[-1] == "body=Body\n<!-- m -->"
    gh["comments"].append({"login": "triagebot[bot]", "body": "Body\n<!-- m -->"})
    again = executor.post_fix_comment(7, "Body\n<!-- m -->", marker="<!-- m -->", issue=7,
                                      comment_kind="no-fix", dry_run=False)
    assert again["status"] == "exists" and len(gh["posts"]) == 1
    assert {e[0] for e in gh["events"]} == {"issue-fix-comment"}


def test_another_author_s_copy_of_the_marker_does_not_count(gh, monkeypatch):
    monkeypatch.setattr("pipeline.bot_token.get", lambda: "tok")
    monkeypatch.setenv("TRIAGE_BOT_LOGIN", "triagebot")
    gh["comments"].append({"login": "someone", "body": "<!-- m -->"})
    res = executor.post_fix_comment(7, "B <!-- m -->", marker="<!-- m -->", issue=7,
                                    comment_kind="no-fix", dry_run=False)
    assert res["status"] == "executed"


def test_a_marker_quoted_inside_another_bot_comment_does_not_count(gh, monkeypatch):
    monkeypatch.setattr("pipeline.bot_token.get", lambda: "tok")
    monkeypatch.setenv("TRIAGE_BOT_LOGIN", "triagebot")
    gh["comments"].append({"login": "triagebot[bot]", "body": "<!-- m --> and then more"})
    res = executor.post_fix_comment(7, "B\n<!-- m -->", marker="<!-- m -->", issue=7,
                                    comment_kind="no-fix", dry_run=False)
    assert res["status"] == "executed"


# --- the unattended close ------------------------------------------------------

OUTSIDER = {"state": "open", "user": {"login": "drive-by"}, "author_association": "NONE"}


@pytest.fixture
def closing(gh, monkeypatch):
    monkeypatch.setenv("TRIAGE_BOT_LOGIN", "triagebot")
    gh["live"] = dict(OUTSIDER)
    gh["closes"] = []
    monkeypatch.setattr("pipeline.gh.gh_json", lambda path, timeout=60: gh["live"])

    def close_bot_run(number, reason):
        gh["closes"].append((number, reason))
        code, err = gh["fail"].get("close", (0, ""))
        return subprocess.CompletedProcess([], code, "", err)

    monkeypatch.setattr(safety_guard, "close_bot_run", close_bot_run)
    monkeypatch.setattr("pipeline.bot_token.get", lambda: "tok")
    monkeypatch.setattr("prospector_app.backend.issues.reflect_issue_state",
                        lambda n, state, reason=None: gh.setdefault("reflected", []).append(
                            (n, state, reason)))
    return gh


def _auto_close(**over) -> dict:
    return executor.auto_close_issue(**{"n": 7, "kind": "not-in-repo", "reason": "not_planned",
                                        "body": "Body\n<!-- m -->", "marker": "<!-- m -->",
                                        "dry_run": False, **over})


def test_an_unattended_close_comments_then_closes_as_the_bot(closing):
    res = _auto_close()
    assert res["status"] == "executed"
    [argv] = closing["posts"]
    assert argv[-1] == "body=Body\n<!-- m -->"
    assert closing["closes"] == [(7, "not_planned")]
    assert closing["reflected"] == [(7, "closed", "not planned")]
    [(kind, event)] = closing["events"]
    assert kind == "issue-close" and event["action"] == "CLOSE_ISSUE_AUTO"
    assert event["reason"] == "not-in-repo"


def test_an_unattended_close_posts_its_comment_once(closing):
    closing["comments"].append({"login": "triagebot[bot]", "body": "Body\n<!-- m -->"})
    assert _auto_close()["status"] == "executed"
    assert closing["posts"] == [] and closing["closes"] == [(7, "not_planned")]


@pytest.mark.parametrize(("live", "why"), [
    ({**OUTSIDER, "pull_request": {"url": "u"}}, "a pull request"),
    ({**OUTSIDER, "state": "closed"}, "not open"),
    ({**OUTSIDER, "author_association": "MEMBER"}, "a maintainer's issue"),
    ({**OUTSIDER, "author_association": "OWNER"}, "a maintainer's issue"),
])
def test_an_unattended_close_is_refused_live_without_writing(closing, live, why):
    closing["live"] = live
    for dry in (False, True):
        res = _auto_close(dry_run=dry)
        assert res["status"] == "blocked" and why in res["detail"]
    assert closing["posts"] == [] and closing["closes"] == []


def test_an_unanswered_live_read_is_an_error_to_retry(closing):
    closing["live"] = None
    res = _auto_close()
    assert res["status"] == "error" and "did not answer" in res["detail"]
    assert closing["posts"] == [] and closing["closes"] == []


def test_an_unattended_close_without_a_token_is_a_logged_dry_run(closing, monkeypatch):
    monkeypatch.setattr("pipeline.bot_token.get", lambda: None)
    res = _auto_close()
    assert res["status"] == "dry-run" and res["forced"] is True
    assert closing["posts"] == [] and closing["closes"] == []
    assert closing["events"][0][1]["dry_run"] is True


def test_a_failed_unattended_close_is_an_error_and_not_reflected(closing):
    closing["fail"]["close"] = (1, "HTTP 403")
    res = _auto_close()
    assert res["status"] == "error" and res["detail"].startswith("close failed")
    assert "reflected" not in closing


# --- the follow-up issue --------------------------------------------------------

@pytest.fixture
def filing(gh, monkeypatch):
    state: dict = {"runs": [], "subs": [], "linked": 0}

    def subissue_bot_run(parent, title, body):
        state["runs"].append((parent, title, body))
        made = subprocess.CompletedProcess([], 0, json.dumps({"id": 1, "number": 55}), "")
        return made, subprocess.CompletedProcess([], state["linked"], "", "HTTP 422")

    monkeypatch.setattr(safety_guard, "subissue_bot_run", subissue_bot_run)
    monkeypatch.setattr("pipeline.gh.gh_list", lambda path, **kw: state["subs"])
    monkeypatch.setattr("pipeline.bot_token.get", lambda: "tok")
    return state


def test_a_follow_up_issue_is_filed_once_under_its_parent(gh, filing):
    res = executor.file_subissue(7, "x should be 2", "Split from #7\n<!-- m -->",
                                 marker="<!-- m -->", dry_run=False)
    assert res["status"] == "executed" and res["number"] == 55
    assert filing["runs"] == [(7, "x should be 2", "Split from #7\n<!-- m -->")]
    filing["subs"].append({"number": 55, "body": "Split from #7\n<!-- m -->"})
    again = executor.file_subissue(7, "x should be 2", "Split from #7\n<!-- m -->",
                                   marker="<!-- m -->", dry_run=False)
    assert again["status"] == "exists" and again["number"] == 55 and len(filing["runs"]) == 1
    assert {e[0] for e in gh["events"]} == {"issue-file"}


def test_a_follow_up_issue_that_cannot_be_attached_is_an_error(gh, filing):
    filing["linked"] = 1
    res = executor.file_subissue(7, "t", "Split from #7\n<!-- m -->", marker="<!-- m -->",
                                 dry_run=False)
    assert res["status"] == "error" and "could not attach" in res["detail"]


def test_a_follow_up_issue_on_a_dry_run_files_nothing(gh, filing):
    res = executor.file_subissue(7, "t", "Split from #7\n<!-- m -->", marker="<!-- m -->",
                                 dry_run=True)
    assert res["status"] == "dry-run" and filing["runs"] == []
