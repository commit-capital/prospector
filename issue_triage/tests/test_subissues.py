"""Filing the requests a merged fix left as sub-issues of the report."""
from __future__ import annotations

import pytest

from issue_triage import subissues
from issue_triage.issue_store import IssueStore

TRIAGE = {"verdict": "go", "kind": "defect", "primary": "x should be 2",
          "requests": ["x should be 2", "add a --verbose flag", "log the retry"]}
MERGED = {"pr": 40, "state": "done", "closed_as": "merged"}


@pytest.fixture
def store(tmp_path):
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

    def file_subissue(parent, title, body, *, marker, dry_run):
        assert marker in body and f"#{parent}" in body
        calls.append((parent, title, body, dry_run))
        return {"status": "dry-run" if dry_run else "executed", "number": 100 + len(calls)}

    monkeypatch.setattr(executor, "file_subissue", file_subissue)
    return calls


def test_a_merged_fix_files_each_other_request_once_crediting_the_author(store, filed):
    assert subissues.sweep(store, mode="live") == 1
    assert [c[1] for c in filed] == ["add a --verbose flag", "log the retry"]
    body = filed[0][2]
    assert "Split from #7, reported by `@nicky`" in body and "#40 fixed one" in body
    assert "log the retry" in body and not any(c[3] for c in filed)
    record = store.load_issue(7).fix_followup["subissues"]
    assert record["pr"] == 40 and [f["number"] for f in record["filed"]] == [101, 102]
    assert subissues.sweep(store, mode="live") == 0 and len(filed) == 2


def test_a_dry_run_notes_what_it_would_file_and_files_it_later(store, filed):
    assert subissues.sweep(store, mode="dry-run") == 1
    assert all(c[3] for c in filed)
    assert "would file" in store.load_issue(7).fix_thread[-1]["text"]
    assert "subissues" not in store.load_issue(7).fix_followup
    assert subissues.sweep(store, mode="live") == 1


def test_a_failed_filing_is_tried_again(store, filed, monkeypatch):
    from prospector_app.backend import executor
    monkeypatch.setattr(executor, "file_subissue", lambda *a, **k: {"status": "error"})
    subissues.sweep(store, mode="live")
    assert "subissues" not in store.load_issue(7).fix_followup


@pytest.mark.parametrize("over", [
    {"fix_followup": {**MERGED, "closed_as": "closed"}},
    {"fix_followup": {"pr": 40, "state": "watching"}},
    {"fix_triage": {**TRIAGE, "requests": ["x should be 2"]}},
    {"fix_triage": {k: v for k, v in TRIAGE.items() if k != "primary"}},
    {"meta": {"title": "t", "state": "open", "body": "b", "updated_at": "2026-10-10T00:00:00Z",
              "author": "maint", "author_association": "MEMBER"}},
])
def test_only_a_merged_fix_of_a_community_report_with_requests_left_files(store, filed, over):
    store.save_issue({**store.load_issue(7).raw, **over})
    assert subissues.sweep(store, mode="live") == 0 and filed == []


def test_off_files_nothing(store, filed):
    assert subissues.sweep(store, mode="off") == 0 and filed == []


def test_a_request_that_would_close_or_ping_is_filed_inert(store, filed):
    from issue_triage import public_comments
    store.save_issue({**store.load_issue(7).raw, "fix_triage": {
        **TRIAGE, "requests": ["x should be 2", "this fixes #9 for @someone"]}})
    subissues.sweep(store, mode="live")
    [(_, title, body, _)] = filed
    assert public_comments.problems(body) == [] and "fixes #9" not in title
