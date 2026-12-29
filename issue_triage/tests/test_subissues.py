"""Filing the requests a merged fix left as sub-issues of the report."""
from __future__ import annotations

import pytest

from issue_triage import public_comments, subissues
from issue_triage.issue_store import IssueStore

TRIAGE = {"verdict": "go", "kind": "defect", "primary": "x should be 2",
          "requests": ["x should be 2", "add a --verbose flag", "log the retry"]}
MERGED = {"pr": 40, "state": "done", "closed_as": "merged"}


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("TRIAGE_ISSUE_FIX_PUBLIC_SCOPE", "all")
    monkeypatch.setenv("TRIAGE_ISSUE_SUBISSUES", "live")
    s = IssueStore(tmp_path)
    s.save_issue({"issue": 7, "meta": {"title": "x is wrong", "state": "open", "body": "b",
                                       "updated_at": "2026-10-10T00:00:00Z", "author": "nicky",
                                       "author_association": "NONE"},
                  "fix_triage": TRIAGE, "fix_followup": MERGED,
                  "fix_run": {"ending": "fixed", "proposal": {"pr": 40}}})
    return s


@pytest.fixture
def filed(monkeypatch):
    from prospector_app.backend import executor
    calls: list[tuple] = []
    status = {"next": "executed"}

    def file_subissue(parent, title, body, *, marker, dry_run):
        assert marker in body and f"#{parent}" in body and not dry_run
        calls.append((parent, title, body))
        return {"status": status["next"], "number": 100 + len(calls)}

    monkeypatch.setattr(executor, "file_subissue", file_subissue)
    calls_status = calls, status
    return calls_status


def _record(store) -> dict:
    return store.load_issue(7).fix_followup["subissues"]


def test_a_merged_fix_files_each_other_request_once_crediting_the_author(store, filed):
    calls, _ = filed
    assert subissues.sweep(store, store.all_issues()) == 1
    assert [c[1] for c in calls] == ["add a --verbose flag", "log the retry"]
    body = calls[0][2]
    assert "Split from #7, reported by `@nicky`" in body and "#40 fixed one" in body
    assert "log the retry" in body and public_comments.problems(body) == []
    rec = _record(store)
    assert rec["pr"] == 40 and sorted(r["number"] for r in rec["requests"].values()) == [101, 102]
    assert subissues.sweep(store, store.all_issues()) == 0 and len(calls) == 2


def test_a_re_triage_that_reorders_the_requests_files_none_twice(store, filed):
    calls, _ = filed
    subissues.sweep(store, store.all_issues())
    store.save_issue({**store.load_issue(7).raw, "fix_triage": {
        **TRIAGE, "requests": ["log the retry", "x should be 2", "add a --verbose flag"]}})
    assert subissues.sweep(store, store.all_issues()) == 0 and len(calls) == 2


def test_a_dry_run_notes_once_and_files_on_a_later_live_pass(store, filed, monkeypatch):
    calls, _ = filed
    monkeypatch.setenv("TRIAGE_ISSUE_SUBISSUES", "dry-run")
    assert subissues.sweep(store, store.all_issues()) == 1 and subissues.sweep(store, store.all_issues()) == 0
    thread = store.load_issue(7).fix_thread
    assert sum("would file" in e["text"] for e in thread) == 1 and calls == []
    monkeypatch.setenv("TRIAGE_ISSUE_SUBISSUES", "live")
    assert subissues.sweep(store, store.all_issues()) == 1 and len(calls) == 2


def test_a_community_issue_under_a_dry_run_scope_is_only_noted(store, filed, monkeypatch):
    calls, _ = filed
    monkeypatch.setenv("TRIAGE_ISSUE_FIX_PUBLIC_SCOPE", "all-dry-run")
    assert subissues.sweep(store, store.all_issues()) == 1 and calls == []


def test_a_failed_filing_is_tried_up_to_its_limit(store, filed):
    calls, status = filed
    status["next"] = "error"
    for _ in range(subissues.MAX_TRIES + 2):
        subissues.sweep(store, store.all_issues())
    assert len(calls) == 2 * subissues.MAX_TRIES


def test_a_filing_left_unattached_is_never_filed_again(store, filed):
    calls, status = filed
    status["next"] = "unattached"
    subissues.sweep(store, store.all_issues())
    assert subissues.sweep(store, store.all_issues()) == 0 and len(calls) == 2


def test_a_request_that_would_close_or_ping_is_filed_inert(store, filed):
    calls, _ = filed
    store.save_issue({**store.load_issue(7).raw, "fix_triage": {
        **TRIAGE, "requests": ["x should be 2", "this fixes #9 for @someone"]}})
    subissues.sweep(store, store.all_issues())
    [(_, title, body)] = calls
    assert public_comments.problems(body) == [] and "fixes #9" not in title


@pytest.mark.parametrize("over", [
    {"fix_followup": {**MERGED, "closed_as": "closed"}},
    {"fix_followup": {"pr": 40, "state": "watching"}},
    {"fix_triage": {**TRIAGE, "requests": ["x should be 2"]}},
    {"fix_triage": {k: v for k, v in TRIAGE.items() if k != "primary"}},
    {"meta": {"title": "t", "state": "open", "body": "b", "updated_at": "2026-10-10T00:00:00Z",
              "author": "maint", "author_association": "MEMBER"}},
])
def test_only_a_merged_fix_of_a_community_report_with_requests_left_files(store, filed, over):
    calls, _ = filed
    store.save_issue({**store.load_issue(7).raw, **over})
    assert subissues.sweep(store, store.all_issues()) == 0 and calls == []


@pytest.mark.parametrize("env", [("TRIAGE_ISSUE_SUBISSUES", "off"),
                                 ("TRIAGE_ISSUE_FIX_PUBLIC", "off"),
                                 ("TRIAGE_ISSUE_FIX_PUBLIC_SCOPE", "maintainers")])
def test_off_or_out_of_scope_files_nothing(store, filed, monkeypatch, env):
    calls, _ = filed
    monkeypatch.setenv(*env)
    assert subissues.sweep(store, store.all_issues()) == 0 and calls == []
