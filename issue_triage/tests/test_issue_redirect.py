"""Closing an issue the profile sends elsewhere: which issues agents read, the
two reads a close needs, and what is recorded and written."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from issue_triage import issue_redirect, public_comments
from issue_triage.issue_store import IssueStore
from pipeline import headless_agent, profile, prove, settings

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
BASE = prove.PinnedBase(sha="b" * 40, tier=2, image="img", clone=Path("/clone"))
RULE = profile.IssueRedirect(
    id="hosted-cloud", match_terms=("cloud",),
    close_when="the problem is in the hosted Cloud service.",
    keep_when="the reporter runs this code themselves.",
    redirect="Please use the Support link at the top right of the Cloud app.")


def _save(store: IssueStore, n: int, *, title: str = "Cloud tenant is down",
          body: str = "My Paperclip Cloud workspace returns 502.", association: str = "NONE",
          updated: str = "2026-12-09T00:00:00Z") -> None:
    store.save_issue({"issue": n, "meta": {"title": title, "state": "open", "body": body,
                                           "updated_at": updated, "author": "drive-by",
                                           "author_association": association}})


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("TRIAGE_ISSUE_REDIRECT", "live")
    monkeypatch.setattr(settings, "worker_id", lambda: "studio")
    monkeypatch.setattr(profile, "active", lambda: profile.RepoProfile(issue_redirects=(RULE,)))
    s = IssueStore(tmp_path)
    _save(s, 1)
    return s


@pytest.fixture
def writes(monkeypatch):
    from prospector_app.backend import executor

    calls: list[dict] = []
    status = {"value": "executed"}

    def auto_close_issue(n, **kw):
        calls.append({"n": n, **kw})
        return {"status": "dry-run" if kw["dry_run"] else status["value"], "detail": "d"}

    monkeypatch.setattr(executor, "auto_close_issue", auto_close_issue)
    monkeypatch.setattr("pipeline.bot_token.get", lambda: "tok")
    monkeypatch.setattr(prove, "pinned", lambda st: BASE)
    comments = {"text": "(none)"}
    monkeypatch.setattr(issue_redirect, "_comments", lambda n: comments["text"])
    return {"calls": calls, "status": status, "comments": comments}


def _reads(monkeypatch, *answers: tuple[str, int]) -> list[str | None]:
    """Each read answers the next of `answers`; the models asked, in order."""
    models: list[str | None] = []

    def read(clone, rule, *, title, body, comments, model):
        verdict, confidence = answers[len(models)]
        models.append(model)
        return {"verdict": verdict, "confidence": confidence, "reason": "r", "model": model}

    monkeypatch.setattr(issue_redirect, "read", read)
    monkeypatch.setattr(settings, "issue_fix_review_model", lambda: "opus")
    return models


def _run(store: IssueStore, **kw) -> list[int]:
    return issue_redirect.run(store, store.all_issues(), may_run=lambda: True, now=NOW, **kw)


# --- which issues agents read ---------------------------------------------------

def test_only_an_issue_mentioning_a_rules_term_is_read(store):
    _save(store, 2, title="Crash on start", body="cloudflare tunnel breaks it")
    assert issue_redirect.candidate(store.load_issue(1), "live") == RULE
    assert issue_redirect.candidate(store.load_issue(2), "live") is None


@pytest.mark.parametrize("association", ["OWNER", "MEMBER", "COLLABORATOR"])
def test_a_maintainers_issue_is_never_read(store, association):
    _save(store, 2, association=association)
    assert issue_redirect.candidate(store.load_issue(2), "live") is None


def test_an_issue_the_lane_took_up_or_a_pr_closes_is_not_read(store):
    store.edit_issue(1).record_fix_request({"action": "solve", "status": "queued",
                                            "source": "operator"})
    _save(store, 2)
    rec = store.load_issue(2).rec
    rec["links"] = {"github": [{"pr": 5}]}
    store.save_issue(rec)
    assert issue_redirect.candidate(store.load_issue(1), "live") is None
    assert issue_redirect.candidate(store.load_issue(2), "live") is None


def test_no_rules_or_off_reads_nothing(store, writes, monkeypatch):
    models = _reads(monkeypatch, ("close", 95), ("close", 95))
    assert _run(store, mode="off") == []
    monkeypatch.setattr(profile, "active", lambda: profile.RepoProfile())
    assert _run(store) == [] and models == []


# --- the reads ----------------------------------------------------------------

def test_two_confident_close_reads_close_it_with_the_redirect(store, writes, monkeypatch):
    models = _reads(monkeypatch, ("close", 90), ("close", 85))
    assert _run(store) == [1]
    assert models == [issue_redirect.FIRST_MODEL, "opus"]
    [call] = writes["calls"]
    assert call["kind"] == "redirect:hosted-cloud" and call["reason"] == "not_planned"
    assert call["dry_run"] is False and RULE.redirect in call["body"]
    assert call["marker"] == public_comments.marker(1, "redirect-hosted-cloud")
    assert not public_comments.problems(call["body"])
    issue = store.load_issue(1)
    assert issue.fix_public["closed"]["kind"] == "redirect:hosted-cloud"
    assert len(issue.fix_public["closed"]["evidence"]["reads"]) == 2
    assert "lease" not in issue.fix_public


@pytest.mark.parametrize("first", [("keep", 95), ("unsure", 90), ("close", 79)])
def test_a_first_read_that_does_not_hold_leaves_it_open_unasked_again(store, writes,
                                                                      monkeypatch, first):
    models = _reads(monkeypatch, first)
    assert _run(store) == [1]
    assert len(models) == 1 and writes["calls"] == []
    assert store.load_issue(1).fix_public["redirect_check"]["ok"] is False
    assert "Left open" in store.load_issue(1).fix_thread[-1]["text"]
    assert _run(store) == [] and len(models) == 1


def test_a_second_read_that_disagrees_leaves_it_open(store, writes, monkeypatch):
    _reads(monkeypatch, ("close", 95), ("unsure", 60))
    _run(store)
    assert writes["calls"] == [] and "closed" not in store.load_issue(1).fix_public


def test_an_edit_or_a_reworded_rule_reads_it_again(store, writes, monkeypatch):
    models = _reads(monkeypatch, ("keep", 90), ("keep", 90), ("keep", 90))
    _run(store)
    _save(store, 1, updated="2026-12-10T00:00:00Z")
    _run(store)
    reworded = profile.IssueRedirect(**{**RULE.__dict__, "close_when": "something else."})
    monkeypatch.setattr(profile, "active", lambda: profile.RepoProfile(issue_redirects=(reworded,)))
    _run(store)
    assert len(models) == 3


def test_a_read_that_cannot_run_retries_up_to_max_fails(store, writes, monkeypatch):
    calls: list[int] = []

    def broken(issue, rule, clone):
        calls.append(1)
        raise RuntimeError("GitHub did not answer")

    monkeypatch.setattr(issue_redirect, "judge", broken)
    for _ in range(issue_redirect.MAX_FAILS + 2):
        _run(store)
    assert len(calls) == issue_redirect.MAX_FAILS and writes["calls"] == []


def test_a_declined_read_leaves_it_open(store, writes, monkeypatch):
    def declined(issue, rule, clone):
        raise headless_agent.AgentDeclined("refused")

    monkeypatch.setattr(issue_redirect, "judge", declined)
    _run(store)
    assert issue_redirect.candidate(store.load_issue(1), "live") is None


# --- writing ------------------------------------------------------------------

def test_a_dry_run_records_apart_and_writes_nothing_live(store, writes, monkeypatch):
    _reads(monkeypatch, ("close", 90), ("close", 90))
    monkeypatch.setenv("TRIAGE_ISSUE_REDIRECT", "dry-run")
    assert _run(store) == [1]
    [call] = writes["calls"]
    assert call["dry_run"] is True
    pub = store.load_issue(1).fix_public
    assert "closed" not in pub and pub["dry"]["closed"]["kind"] == "redirect:hosted-cloud"
    assert store.load_issue(1).fix_thread[-1]["text"].startswith("Dry run: would close")
    assert _run(store) == []


def test_a_failed_write_retries_without_reading_again(store, writes, monkeypatch):
    models = _reads(monkeypatch, ("close", 90), ("close", 90))
    writes["status"]["value"] = "error"
    _run(store)
    writes["status"]["value"] = "executed"
    _run(store)
    assert len(models) == 2 and len(writes["calls"]) == 2
    assert store.load_issue(1).fix_public["closed"]["kind"] == "redirect:hosted-cloud"


def test_a_failed_write_stops_after_max_fails(store, writes, monkeypatch):
    _reads(monkeypatch, ("close", 90), ("close", 90))
    writes["status"]["value"] = "error"
    for _ in range(issue_redirect.MAX_FAILS + 2):
        _run(store)
    assert len(writes["calls"]) == issue_redirect.MAX_FAILS
    assert issue_redirect.candidate(store.load_issue(1), "live") is None


def test_a_blocked_close_is_not_tried_again(store, writes, monkeypatch):
    _reads(monkeypatch, ("close", 90), ("close", 90))
    writes["status"]["value"] = "blocked"
    _run(store)
    _run(store)
    assert len(writes["calls"]) == 1 and "closed" not in store.load_issue(1).fix_public


def test_a_new_comment_before_a_retried_close_reads_it_again(store, writes, monkeypatch):
    models = _reads(monkeypatch, ("close", 90), ("close", 90), ("keep", 95))
    writes["status"]["value"] = "error"
    _run(store)
    writes["comments"]["text"] = "drive-by (user): actually I self-host this"
    writes["status"]["value"] = "executed"
    _run(store)
    assert len(models) == 3 and len(writes["calls"]) == 1
    assert "closed" not in store.load_issue(1).fix_public


def test_a_live_pass_without_the_bots_token_does_nothing(store, writes, monkeypatch):
    models = _reads(monkeypatch, ("close", 90), ("close", 90))
    monkeypatch.setattr("pipeline.bot_token.get", lambda: None)
    assert _run(store) == [] and models == []


# --- the profile ----------------------------------------------------------------

def test_the_profile_parses_redirects_and_refuses_bad_ones():
    p = profile.parse_profile({"version": 1, "issue_redirects": [
        {"id": "hosted-cloud", "match_terms": ["cloud"], "close_when": "c", "redirect": "r"}]},
        "t")
    assert p.issue_redirects == (profile.IssueRedirect("hosted-cloud", ("cloud",), "c", "r"),)
    for bad in ({"id": "x", "match_terms": [], "close_when": "c", "redirect": "r"},
                {"id": "x", "match_terms": ["a"], "close_when": "c", "redirect": ""},
                {"id": "X Y", "match_terms": ["a"], "close_when": "c", "redirect": "r"},
                {"id": "x", "match_terms": ["a"], "close_when": "c", "redirect": "r", "z": 1}):
        with pytest.raises(SystemExit):
            profile.parse_profile({"version": 1, "issue_redirects": [bad]}, "t")


def test_a_redirect_that_trips_the_comment_guard_is_not_posted(store, writes, monkeypatch):
    _reads(monkeypatch, ("close", 90), ("close", 90))
    bad = profile.IssueRedirect(**{**RULE.__dict__, "redirect": "Ask @support, this fixes #3."})
    monkeypatch.setattr(profile, "active", lambda: profile.RepoProfile(issue_redirects=(bad,)))
    assert _run(store) == [] and writes["calls"] == []
    linked = profile.IssueRedirect(**{**RULE.__dict__, "redirect": "See https://example.com/help."})
    monkeypatch.setattr(profile, "active", lambda: profile.RepoProfile(issue_redirects=(linked,)))
    _run(store)
    assert len(writes["calls"]) == 1


def test_refresh_reads_issues_the_redirect_sweep_tracks(store, monkeypatch):
    from issue_triage import fetch_issues, issue_ingest, public_loop
    from pipeline import gh

    monkeypatch.setenv("TRIAGE_ISSUE_FIX_PUBLIC", "off")
    monkeypatch.setenv("TRIAGE_ISSUE_REDIRECT", "dry-run")
    public_loop._refreshed.clear()
    store.edit_issue(1).record_fix_public({"redirect_check": {"ok": False, "reads": []}})
    raws = [{"number": 1, "title": "Crash", "body": "", "user": {"login": "a"},
             "author_association": "NONE"},
            {"number": 2, "title": "Cloud tenant down", "body": "", "user": {"login": "b"},
             "author_association": "NONE"},
            {"number": 3, "title": "Crash", "body": "", "user": {"login": "c"},
             "author_association": "NONE"}]
    monkeypatch.setattr(gh, "gh_list", lambda path, **kw: raws)
    fetched: list[list[int]] = []
    monkeypatch.setattr(fetch_issues, "fetch_numbers", lambda ns: fetched.append(ns) or [])
    monkeypatch.setattr(issue_ingest, "ingest_records", lambda *a: None)
    public_loop.refresh(store, now=NOW)
    assert fetched == [[1, 2]]
