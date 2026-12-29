"""Closing an obsolete report: the live re-check of its verdict, the default
comment, and a mixed bulk selection. GitHub is never touched."""
from __future__ import annotations

import asyncio
import json

import pytest

from issue_triage import fetch_issues, issue_store
from pipeline import settings
from prospector_app.backend import bulk, executor, issues, models

JUDGED = "2026-01-02T00:00:00Z"
LATER = "2026-01-03T00:00:00Z"


@pytest.fixture
def upstream(tmp_path, monkeypatch) -> dict[int, dict]:
    """Issues 10 and 11 obsolete, 12 still broken; what GitHub reports for each."""
    monkeypatch.setattr(issues, "STORE_ROOT", tmp_path)
    monkeypatch.setattr(executor.activity, "record", lambda *a, **k: None)
    st = issue_store.IssueStore(tmp_path)
    live = {}
    for n in (10, 11, 12):
        iss = st.create_issue(n, {"title": "t", "state": "open", "updated_at": JUDGED,
                                  "content_updated_at": JUDGED})
        if n == 12:
            iss.record_fix_scan("not-fixed")
        else:
            iss.record_fix_scan("obsolete", evidence={"what_changed": "removed"},
                                explanation="HipChat sync was removed in 3.0, see @ada.")
        live[n] = {"number": n, "state": "open", "updated_at": JUDGED, "content_updated_at": JUDGED}
    monkeypatch.setattr(fetch_issues, "fetch_numbers", lambda ns: [live[n] for n in ns if n in live])
    return live


@pytest.fixture
def writes(monkeypatch) -> list[list[str]]:
    calls: list[list[str]] = []

    class Ok:
        returncode = 0
        stderr = ""

    monkeypatch.setattr("pipeline.bot_token.get", lambda: "tok")
    monkeypatch.setattr(executor, "_has_bot_comment", lambda n, contains=None: False)
    monkeypatch.setattr(executor, "bot_run", lambda argv, **kw: (calls.append(argv), Ok())[1])
    return calls


def _close(n: int, *, dry_run: bool) -> dict:
    return executor.close_issue_with_comment(
        n, models.IssueCloseBody(disposition="obsolete"), dry_run=dry_run)


def test_a_dry_run_writes_nothing(upstream, writes):
    res = _close(10, dry_run=True)
    assert (res["status"], res["action"]) == ("dry-run", "CLOSE_ISSUE_OBSOLETE")
    assert writes == []


def test_a_live_close_posts_the_explanation_and_closes_not_planned(upstream, writes):
    assert _close(10, dry_run=False)["status"] == "executed"
    comment, close = writes
    assert "HipChat sync was removed in 3.0" in comment[-1]
    assert "@ada" not in comment[-1]
    assert close == ["gh", "issue", "close", "10", "--repo", settings.repo(), "--reason", "not planned"]


@pytest.mark.parametrize("now", [
    pytest.param({"state": "closed"}, id="closed upstream"),
    pytest.param({"updated_at": LATER, "content_updated_at": LATER}, id="reporter replied since"),
    pytest.param(None, id="GitHub unreadable"),
])
def test_a_close_is_refused_when_the_live_issue_moved(upstream, writes, now):
    if now is None:
        del upstream[10]
    else:
        upstream[10].update(now)
    assert _close(10, dry_run=False)["status"] == "blocked"
    assert writes == []


def test_a_label_since_the_scan_does_not_block_the_close(upstream, writes):
    upstream[10]["updated_at"] = LATER
    assert _close(10, dry_run=False)["status"] == "executed"


def test_a_mixed_bulk_selection_closes_only_the_eligible_selected_issues(upstream, writes):
    async def drain() -> list[dict]:
        items = [models.IssueBulkCloseItem(issue=n, disposition="obsolete") for n in (10, 12)]
        return [ev async for ev in bulk.run_issue_closes(items, dry_run=False)]

    results = [json.loads(e["data"]) for e in asyncio.run(drain()) if e["event"] == "result"]
    assert {r["issue"]: r["status"] for r in results} == {10: "executed", 12: "blocked"}
    assert {argv[3] for argv in writes} == {"10"}
