"""INGEST transforms: gh / issue-link payloads → store sections.
Network calls live in thin helpers; everything tested here is pure."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from pipeline import ci_signal
from pipeline import gh
from pipeline import ingest
from pipeline.review_fetch import PrFeed
from pipeline.testsupport import set_section
from pipeline.store import Store


GH_PR = {
    "number": 5001,
    "title": "fix(heartbeat): clear stale lock",
    "body": "Fixes #123",
    "user": {"login": "contributor1"},
    "state": "open",
    "draft": False,
    "head": {"sha": "deadbeef"},
    "base": {"ref": "main"},
    "html_url": "https://github.com/test-owner/test-repo/pull/5001",
    "created_at": "2026-05-01T00:00:00Z",
    "updated_at": "2026-06-09T00:00:00Z",
    "merged_at": None,
}


LIVE_FETCH = ingest.live_prs.fetch
FEED_FETCH = ingest.review_fetch.fetch_feeds


@pytest.fixture(autouse=True)
def _no_live_network(monkeypatch):
    """Unit tests opt into live facts explicitly; ordinary ingest tests stay offline."""
    monkeypatch.setattr(ingest.live_prs, "fetch", lambda prs, **kw: ({}, set()))
    monkeypatch.setattr(ingest.review_fetch, "fetch_feeds", lambda numbers, **kw: {})


def _greptile_feed(n: int, sha: str, score: int = 5) -> PrFeed:
    """A feed whose Greptile check at `sha` names `score`."""
    return PrFeed(pr=n, head_sha=sha, updated_at="2026-06-09T00:00:00Z", check_runs=[
        {"app": "greptile-apps", "name": "Greptile Review", "status": "completed",
         "conclusion": "success" if score == 5 else "failure",
         "title": f"Confidence {score}/5", "summary": "", "url": "u"},
        {"app": "github-actions", "name": "Build", "status": "completed",
         "conclusion": "success", "title": None, "summary": None, "url": None}])


def _reviews(score: int = 5, sha: str = "deadbeef") -> dict:
    return {"greptile": {"kind": "review", "score": score, "reviewed_sha": sha,
                         "findings": [], "checks": [], "extra": {}},
            "pr_updated_at": "2026-06-09T00:00:00Z"}


class TestMetaFromGh:
    def test_maps_fields(self):
        meta = ingest.meta_from_gh(GH_PR)
        assert meta["title"].startswith("fix(heartbeat)")
        assert meta["author"] == "contributor1"
        assert meta["head_sha"] == "deadbeef"
        assert meta["state"] == "open"
        assert meta["draft"] is False

    def test_records_base_and_head_refs(self):
        pr = dict(GH_PR, head={"sha": "deadbeef", "ref": "layer-2",
                               "repo": {"full_name": "test-owner/test-repo"}},
                  base={"ref": "layer-1"})
        meta = ingest.meta_from_gh(pr)
        assert (meta["base"], meta["head_ref"], meta["head_repo"]) == (
            "layer-1", "layer-2", "test-owner/test-repo")

    def test_deleted_head_repo_reads_none(self):
        assert ingest.meta_from_gh(dict(GH_PR, head={"sha": "d", "repo": None}))["head_repo"] is None

    def test_merged_state(self):
        merged = dict(GH_PR, state="closed", merged_at="2026-06-01T00:00:00Z")
        assert ingest.meta_from_gh(merged)["state"] == "merged"

    def test_captures_comments_and_reactions(self):
        pr = dict(GH_PR, comments=7, reactions={"total_count": 3, "+1": 3})
        meta = ingest.meta_from_gh(pr)
        assert meta["comments"] == 7
        assert meta["reactions_total"] == 3

    def test_missing_comments_and_reactions_are_none(self):
        meta = ingest.meta_from_gh(GH_PR)
        assert meta["comments"] is None
        assert meta["reactions_total"] is None

    def test_records_whether_maintainers_may_push(self):
        assert ingest.meta_from_gh(dict(GH_PR, maintainer_can_modify=True))["maintainer_can_modify"] is True
        assert ingest.meta_from_gh(GH_PR)["maintainer_can_modify"] is None

    def test_reactions_without_total_count_is_none(self):
        pr = dict(GH_PR, reactions={"url": "https://api.github.com/..."})
        assert ingest.meta_from_gh(pr)["reactions_total"] is None


class TestDriftFromSignals:
    def test_applicable_when_mergeable(self):
        assert ingest.drift_from_signals({"mergeable": True})["state"] == "applicable"

    def test_conflicts_when_not(self):
        assert ingest.drift_from_signals({"mergeable": False})["state"] == "conflicts"

    def test_unknown_mergeable_defaults_applicable(self):
        assert ingest.drift_from_signals({})["state"] == "applicable"


class TestCiFromGithubData:
    """GitHub's authoritative CI verdict, combining the check-runs API and the
    legacy commit-status API the way the PR Checks tab does."""

    def test_all_checks_success_is_passing(self):
        runs = [{"status": "completed", "conclusion": "success"},
                {"status": "completed", "conclusion": "success"}]
        assert ci_signal.verdict(runs, []) == "passing"

    def test_any_failed_run_is_failing(self):
        runs = [{"status": "completed", "conclusion": "success"},
                {"status": "completed", "conclusion": "failure"}]
        assert ci_signal.verdict(runs, []) == "failing"

    def test_incomplete_run_is_pending(self):
        runs = [{"status": "completed", "conclusion": "success"},
                {"status": "in_progress", "conclusion": None}]
        assert ci_signal.verdict(runs, []) == "pending"

    def test_skipped_and_neutral_do_not_fail(self):
        runs = [{"status": "completed", "conclusion": "skipped"},
                {"status": "completed", "conclusion": "neutral"},
                {"status": "completed", "conclusion": "success"}]
        assert ci_signal.verdict(runs, []) == "passing"

    def test_failure_outranks_pending(self):
        runs = [{"status": "in_progress", "conclusion": None},
                {"status": "completed", "conclusion": "failure"}]
        assert ci_signal.verdict(runs, []) == "failing"

    def test_legacy_status_failure_is_failing(self):
        assert ci_signal.verdict([], [{"state": "failure"}]) == "failing"
        assert ci_signal.verdict([], [{"state": "error"}]) == "failing"

    def test_legacy_status_pending_is_pending(self):
        assert ci_signal.verdict([], [{"state": "pending"}]) == "pending"

    def test_combines_check_runs_and_statuses(self):
        runs = [{"status": "completed", "conclusion": "success"}]
        statuses = [{"state": "success"}]
        assert ci_signal.verdict(runs, statuses) == "passing"

    def test_no_signal_returns_none(self):
        # GitHub has nothing to say → caller keeps the stored value.
        assert ci_signal.verdict([], []) is None


class TestIssueLinks:
    def test_pr_to_issue_map(self):
        links = [
            {"issue": 42, "pain": 0.9, "candidates": [
                {"pr": 5001, "how": "explicit"}, {"pr": 5002, "how": "subsystem"}]},
            {"issue": 43, "pain": 0.5, "candidates": [{"pr": 5001, "how": "subsystem"}]},
        ]
        by_pr = ingest.issues_by_pr(links)
        assert by_pr[5001] == [{"issue": 42, "pain": 0.9, "how": "explicit"},
                               {"issue": 43, "pain": 0.5, "how": "subsystem"}]
        assert by_pr[5002] == [{"issue": 42, "pain": 0.9, "how": "subsystem"}]

    def test_load_from_issue_store(self, tmp_path):
        """load_issue_links inverts the SQL issue store: each issue's candidate PRs
        become PR→issue entries, carrying the issue's cluster pain."""
        from issue_triage import issue_store
        st = issue_store.IssueStore(tmp_path)
        i42 = st.create_issue(42, {"title": "crash", "state": "open", "updated_at": "T"})
        i42.set_links([{"pr": 5001, "how": "explicit"}, {"pr": 5002, "how": "subsystem"}])
        i43 = st.create_issue(43, {"title": "slow", "state": "open", "updated_at": "T"})
        i43.set_links([{"pr": 5001, "how": "subsystem"}])
        st.create_issue(44, {"title": "no candidates", "state": "open", "updated_at": "T"})
        cl = st.create_issue_cluster(9, "crashes")
        cl.set_members([42, 43])
        cl.set_pain(0.7)

        by_pr = ingest.load_issue_links(st)
        assert by_pr[5001] == [{"issue": 42, "pain": 0.7, "how": "explicit"},
                               {"issue": 43, "pain": 0.7, "how": "subsystem"}]
        assert by_pr[5002] == [{"issue": 42, "pain": 0.7, "how": "subsystem"}]
        # issue 44 has no candidate PRs → it links to nothing
        assert 44 not in {e["issue"] for links in by_pr.values() for e in links}

    def test_load_reads_only_each_issues_cluster_and_candidates(self, tmp_path, monkeypatch):
        """Linking projects two fields server-side; it never pulls the issue
        records themselves (bodies, scans, fix runs)."""
        from issue_triage import issue_store
        st = issue_store.IssueStore(tmp_path)
        st.create_issue(42, {"title": "crash", "state": "open", "updated_at": "T",
                             "body": "x" * 5000}).set_links([{"pr": 10, "how": "subsystem"}])
        st.create_issue(43, {"title": "slow", "state": "open", "updated_at": "T"})
        cl = st.create_issue_cluster(9, "crashes")
        cl.set_members([42])
        cl.set_pain(0.4)
        monkeypatch.setattr(st, "all_issues",
                            lambda **kw: pytest.fail("linking read whole issue records"))

        assert st.link_rows() == {42: (9, [{"pr": 10, "how": "subsystem"}]), 43: (None, [])}
        by_pr = ingest.load_issue_links(st, prs=[{"number": 11, "body": "Fixes #43"}])
        assert by_pr == {10: [{"issue": 42, "pain": 0.4, "how": "subsystem"}],
                         11: [{"issue": 43, "pain": None, "how": "explicit"}]}

    def test_live_pr_body_reference_does_not_wait_for_issue_reingest(self, tmp_path):
        from issue_triage import issue_store
        st = issue_store.IssueStore(tmp_path)
        st.create_issue(3846, {"title": "query alias", "state": "open", "updated_at": "T"})

        by_pr = ingest.load_issue_links(st, prs=[{
            "number": 4032, "body": "Refs upstream issue #3846"}])

        assert by_pr[4032] == [
            {"issue": 3846, "pain": None, "how": "body-ref"}]

    def test_live_explicit_reference_overrides_stored_subsystem_match(self, tmp_path):
        from issue_triage import issue_store
        st = issue_store.IssueStore(tmp_path)
        issue = st.create_issue(42, {"title": "crash", "state": "open", "updated_at": "T"})
        issue.set_links([{"pr": 10, "how": "subsystem"}])

        by_pr = ingest.load_issue_links(st, prs=[{"number": 10, "body": "Fixes #42"}])

        assert by_pr[10] == [{"issue": 42, "pain": None, "how": "explicit"}]

    def test_live_body_removal_clears_stored_direct_reference(self, tmp_path):
        from issue_triage import issue_store
        st = issue_store.IssueStore(tmp_path)
        issue = st.create_issue(42, {"title": "crash", "state": "open", "updated_at": "T"})
        issue.set_links([{"pr": 10, "how": "explicit"}])

        by_pr = ingest.load_issue_links(st, prs=[{"number": 10, "body": "No issue link."}])

        assert 10 not in by_pr


class TestBuildSignals:
    def test_override_copies_existing_at_the_same_head(self):
        sig = ingest._build_signals(existing_signals={"mergeable": True, "against_head_sha": "h"},
                                    ci_override="passing", head="h")
        assert sig == {"mergeable": True, "against_head_sha": "h", "ci": "passing"}

    def test_no_override_is_none(self):
        assert ingest._build_signals(existing_signals=None, ci_override=None) is None

    def test_no_override_leaves_existing_unwritten(self):
        # The bulk path passes no overrides; stored signals stay untouched.
        assert ingest._build_signals(existing_signals={"ci": "passing"},
                                     ci_override=None) is None

    def test_facts_stamped_at_another_head_are_dropped(self):
        existing = {"ci": "failing", "mergeable": False, "has_tests": False,
                    "diffstat": {"additions": 1, "deletions": 0, "changed_files": 1}}
        assert ingest._build_signals(existing_signals=existing, ci_override=None, mergeable_override=True,
                                     head="new") == {"mergeable": True}

    def test_ci_failures_travel_with_ci(self):
        facts = {"failures": [{"name": "review", "started_at": "t"}], "body_edited_at": "u"}
        sig = ingest._build_signals(existing_signals={}, ci_override="failing",
                                    ci_failures_override=facts)
        assert sig == {"ci": "failing", "ci_failures": facts}
        # A verdict without failure facts drops the old ones.
        assert ingest._build_signals(existing_signals=sig, ci_override="passing") == {"ci": "passing"}


class TestUpsert:
    def test_upsert_new_pr(self, tmp_path):
        store = Store(tmp_path)
        ingest.upsert_pr(store, GH_PR, issues=[{"issue": 42, "pain": 0.9, "how": "explicit"}])
        rec = store.load_pr(5001)
        assert rec.head_sha == "deadbeef"
        assert rec.section("issues")["linked"][0]["issue"] == 42

    def test_upsert_writes_row_once_per_pr(self, tmp_path, monkeypatch):
        store = Store(tmp_path)
        writes: list[int] = []
        orig = store._prs.save
        monkeypatch.setattr(store._prs, "save", lambda rec: (writes.append(1), orig(rec))[1])
        issues = [{"issue": 42, "pain": 0.9, "how": "explicit"}]
        ingest.upsert_pr(store, GH_PR, issues=issues)
        assert len(writes) == 1  # new PR: a single row write, not one per section
        writes.clear()
        ingest.upsert_pr(store, GH_PR, issues=issues)
        assert len(writes) == 1  # existing-PR refresh: still one write

    def test_head_move_stales_old_sections(self, tmp_path):
        store = Store(tmp_path)
        ingest.upsert_pr(store, GH_PR, ci_override="passing")
        set_section(store, 5001, "analysis", {"disposition": "merge", "rationale": "r"})
        moved = dict(GH_PR, head={"sha": "NEW000"})
        ingest.upsert_pr(store, moved, ci_override="passing")
        rec = store.load_pr(5001)
        from pipeline.freshness import is_current, stale_sections
        assert not is_current(rec, "analysis")          # analysis was for old head
        assert is_current(rec, "signals")               # signals refreshed at upsert
        assert "analysis" in stale_sections(rec)

    def test_persists_new_draft(self, tmp_path):
        store = Store(tmp_path)
        pr = ingest.upsert_pr(store, dict(GH_PR, draft=True))
        assert pr is not None
        rec = store.load_pr(5001)
        assert rec is not None
        assert rec.raw["meta"]["draft"] is True

    def test_existing_pr_gone_draft_is_marked(self, tmp_path):
        store = Store(tmp_path)
        ingest.upsert_pr(store, GH_PR)
        ingest.upsert_pr(store, dict(GH_PR, draft=True))
        assert store.load_pr(5001).raw["meta"]["draft"] is True

    def test_reviews_override_stored_and_stamped(self, tmp_path):
        store = Store(tmp_path)
        ingest.upsert_pr(store, GH_PR, reviews_override=_reviews(4, "abc000ff"))
        rec = store.load_pr(5001)
        assert rec.greptile == 4 and rec.greptile_reviewed_sha == "abc000ff"
        assert rec.section("reviews")["against_head_sha"] == "deadbeef"
        assert rec.section("reviews")["pr_updated_at"] == "2026-06-09T00:00:00Z"

    def test_applies_overrides(self, tmp_path):
        st = Store(tmp_path)
        ingest.upsert_pr(st, GH_PR, ci_override="passing", reviews_override=_reviews())
        sig = st.load_pr(5001).signals
        assert sig["ci"] == "passing"
        assert st.load_pr(5001).greptile == 5
        # overrides also derive drift from the fresh signals
        assert st.load_pr(5001).section("drift")["state"] == "applicable"

    def test_no_overrides_writes_no_signals(self, tmp_path):
        st = Store(tmp_path)
        ingest.upsert_pr(st, GH_PR)
        assert st.load_pr(5001).signals is None

    def test_bulk_reingest_preserves_existing_sections(self, tmp_path):
        # A corpus re-upsert carries no overrides, so signals and reviews stamped
        # earlier (live sweep, single-PR refresh) survive untouched.
        store = Store(tmp_path)
        ingest.upsert_pr(store, GH_PR, ci_override="passing", reviews_override=_reviews())
        ingest.upsert_pr(store, GH_PR)
        rec = store.load_pr(5001)
        assert rec.ci == "passing"
        assert rec.greptile == 5 and rec.greptile_reviewed_sha == "deadbeef"


class TestUpsertAll:
    def test_counts_upserted_drafts_and_open_ids(self, tmp_path):
        st = Store(tmp_path)
        prs = [GH_PR, dict(GH_PR, number=5002, draft=True)]
        with st.batch():
            existing = st.all_prs()
            res = ingest._upsert_all(st, prs, issue_links={}, existing_prs=existing)
        assert res["upserted"] == 2
        assert res["drafts"] == 1
        assert res["open_ids"] == {5001, 5002}

    def test_reuses_snapshot_and_writes_bounded_chunks(self, tmp_path, monkeypatch):
        st = Store(tmp_path)
        ingest.upsert_pr(st, GH_PR, reviews_override=_reviews())
        existing = st.all_prs()
        prs = [dict(GH_PR, number=n, head={"sha": f"sha-{n}"})
               for n in (5001, 5002, 5003)]
        batches: list[list[int]] = []
        save_many = st.save_prs_many

        monkeypatch.setattr(
            st, "load_pr", lambda n: pytest.fail("bulk ingest must not load per PR"))
        monkeypatch.setattr(
            st, "save_prs_many",
            lambda prs, **kw: (batches.append([pr.number for pr in prs]), save_many(prs))[1])

        with st.batch():
            ingest._upsert_all(
                st, prs, issue_links={}, existing_prs=existing, batch_size=2)

        assert batches == [[5001, 5002], [5003]]
        assert st.all_prs()[5001].greptile == 5  # non-ingest facts survive staging

    def test_stores_batched_live_facts_for_matching_head(self, tmp_path):
        st = Store(tmp_path)
        facts = {
            5001: {"head": "deadbeef", "ci": "passing", "mergeable": "MERGEABLE",
                   "diffstat": {"additions": 12, "deletions": 3, "changed_files": 4},
                   "has_tests": True},
        }
        with st.batch():
            ingest._upsert_all(st, [GH_PR], issue_links={}, existing_prs={}, live_facts=facts)

        rec = st.load_pr(5001)
        assert rec.signals["diffstat"] == {"additions": 12, "deletions": 3,
                                           "changed_files": 4}
        assert rec.signals["has_tests"] is True
        assert rec.ci == "passing"
        assert rec.mergeable is True

    def test_maintainer_edits_come_from_live_facts_and_are_kept(self, tmp_path):
        st = Store(tmp_path)
        with st.batch():
            ingest._upsert_all(st, [GH_PR], issue_links={}, existing_prs={},
                               live_facts={5001: {"maintainer_can_modify": False}})
        assert st.load_pr(5001).maintainer_can_modify is False
        with st.batch():
            ingest._upsert_all(st, [GH_PR], issue_links={}, existing_prs=st.all_prs())
        assert st.load_pr(5001).maintainer_can_modify is False

    def test_probed_facts_keep_the_stored_signals_and_reviews(self, tmp_path):
        st = Store(tmp_path)
        diffstat = {"additions": 12, "deletions": 3, "changed_files": 4}
        ingest.upsert_pr(st, GH_PR, ci_override="failing", mergeable_override=True,
                         diffstat_override=diffstat, has_tests_override=True,
                         reviews_override=_reviews())
        facts = {5001: {"head": "deadbeef", "mergeable": "CONFLICTING",
                        "updated_at": "2026-06-09T00:00:00Z"}}
        with st.batch():
            ingest._upsert_all(st, [GH_PR], issue_links={}, existing_prs=st.all_prs(),
                               live_facts=facts)

        rec = st.load_pr(5001)
        assert (rec.ci, rec.mergeable, rec.greptile) == ("failing", False, 5)
        assert rec.signals["diffstat"] == diffstat and rec.signals["has_tests"] is True

    def test_ignores_batched_facts_for_a_different_head(self, tmp_path):
        st = Store(tmp_path)
        facts = {
            5001: {"head": "older", "diffstat": {"additions": 1, "deletions": 0,
                                                    "changed_files": 1}},
        }
        with st.batch():
            ingest._upsert_all(st, [GH_PR], issue_links={}, existing_prs={}, live_facts=facts)

        assert st.load_pr(5001).signals is None

    def test_head_move_does_not_make_unresolved_ci_current(self, tmp_path):
        st = Store(tmp_path)
        ingest.upsert_pr(st, GH_PR, ci_override="passing", mergeable_override=True)
        moved = dict(GH_PR, head={"sha": "new-head"})
        facts = {
            5001: {"head": "new-head", "ci": None, "mergeable": "UNKNOWN",
                   "diffstat": {"additions": 2, "deletions": 1, "changed_files": 1},
                   "has_tests": False},
        }

        with st.batch():
            ingest._upsert_all(
                st, [moved], issue_links={}, existing_prs=st.all_prs(), live_facts=facts)

        rec = st.load_pr(5001)
        assert rec.ci is None
        assert rec.mergeable is None
        assert rec.signals["diffstat"] == {"additions": 2, "deletions": 1,
                                           "changed_files": 1}


def test_a_stored_full_read_lets_the_next_fetch_probe_alone(tmp_path, monkeypatch):
    run = {"__typename": "CheckRun", "name": "Build", "status": "COMPLETED",
           "conclusion": "SUCCESS", "checkSuite": {"app": {"slug": "github-actions"}}}
    rollup = {"state": "SUCCESS", "contexts": {
        "checkRunCountsByState": [{"state": "SUCCESS", "count": 1}],
        "statusContextCountsByState": [], "pageInfo": {"hasNextPage": False}, "nodes": [run]}}
    node = {"state": "OPEN", "headRefOid": "deadbeef", "mergeable": "MERGEABLE",
            "additions": 1, "deletions": 0, "changedFiles": 1, "files": {"nodes": []},
            "commits": {"nodes": [{"commit": {"statusCheckRollup": rollup}}]}}
    full_reads = []

    def gh_graphql(query, **kw):
        if "contexts(first: 0)" not in query:
            full_reads.append(query)
        return {"data": {"repository": {"p0": node}}}

    monkeypatch.setattr(ingest.live_prs, "gh_graphql", gh_graphql)
    monkeypatch.setattr(ingest.live_prs, "required_checks", lambda *a, **k: [])
    st = Store(tmp_path)
    facts, _ = LIVE_FETCH([5001], stored=st.all_prs())
    with st.batch():
        ingest._upsert_all(st, [GH_PR], issue_links={}, existing_prs=st.all_prs(),
                           live_facts=facts)
    facts, _ = LIVE_FETCH([5001], stored=st.all_prs())
    assert len(full_reads) == 1
    assert "ci" not in facts[5001] and st.load_pr(5001).ci == "passing"


@pytest.mark.parametrize("stage", ["probe", "reviews", "checks"])
def test_rate_limit_saves_partial_ingest_and_stops_reads(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str) -> None:
    from issue_triage import issue_ingest

    store = Store(tmp_path)
    ingest.upsert_pr(store, GH_PR, reviews_override=_reviews())
    ingest.upsert_pr(store, dict(GH_PR, number=99))
    listed = [dict(GH_PR, number=n, title="updated") for n in (5000, 5001, 5002)]
    monkeypatch.setattr(ingest, "fetch_open_prs", lambda mx: listed)
    monkeypatch.setattr(ingest, "load_issue_links", lambda **kw: {})
    monkeypatch.setattr(ingest, "fetch_pr", lambda n: pytest.fail("unexpected closure check"))
    monkeypatch.setattr(issue_ingest, "main", lambda *a, **kw: pytest.fail("unexpected issue ingest"))
    monkeypatch.setattr(ingest.live_prs, "fetch", LIVE_FETCH)
    monkeypatch.setattr(ingest.review_fetch, "fetch_feeds", FEED_FETCH)
    monkeypatch.setattr(ingest.review_fetch, "CHUNK_SIZE", 1)
    waits: list[float] = []
    monkeypatch.setattr(gh, "time", SimpleNamespace(sleep=waits.append))
    updated = "2026-06-10T00:00:00Z"
    node = {"headRefOid": "deadbeef", "updatedAt": updated,
            "additions": 2, "deletions": 1, "changedFiles": 1}
    page = {"nodes": [], "pageInfo": {"hasNextPage": True, "endCursor": "next"}}
    paged = dict(node, commits={"nodes": [{"commit": {"statusCheckRollup": {"contexts": page}}}]})
    calls: list[str] = []

    def query(q: str, variables: dict[str, str], timeout: int) -> tuple[dict | None, str]:
        calls.append(q)
        if "contexts(first: 0)" in q and stage != "probe":
            return {"data": {"repository": {}}}, ""
        if "files(first:" in q:
            return {"data": {"repository": {"p0": node, "p1": paged if stage == "checks" else node,
                                             "p2": node}}}, ""
        if "reviews(last:" in q and "number: 5000" in q:
            return {"data": {"repository": {"p0": node}}}, ""
        return None, "You have exceeded a secondary rate limit. (HTTP 403)"

    monkeypatch.setattr(gh, "_graphql_once", query)
    assert ingest.main(["--store", str(tmp_path)]) == 0
    assert waits == [60, 120, 240]
    assert len(calls) == {"probe": 4, "reviews": 7, "checks": 6}[stage]
    assert store.load_pr(99).state == "open"
    assert store.load_pr(5002).title == "updated"
    assert store.load_pr(5001).greptile == 5
    assert ingest.needs_conversation(store.load_pr(5001), "deadbeef", updated)
    if stage == "reviews":
        assert store.load_pr(5000).reviews["pr_updated_at"] == updated
    stats = store.runs()[-1].raw["stats"]
    assert stats["rate_limited"] and stats["upserted"] == 3
    assert stats["live_facts_fetched"] == {"probe": 0, "reviews": 3, "checks": 1}[stage]


class TestTargetedIngest:
    def test_parse_pr_ids(self):
        assert ingest._parse_pr_ids("1, 2 ,3") == {1, 2, 3}

    def test_select_new_prs(self):
        prs = [dict(GH_PR, number=1), dict(GH_PR, number=2)]
        out = ingest._select_new_prs(prs, {1})
        assert [p["number"] for p in out] == [2]

    def test_main_new_ingests_only_absent(self, tmp_path, monkeypatch):
        store = Store(tmp_path)
        ingest.upsert_pr(store, GH_PR)  # seed 5001
        new_pr = dict(GH_PR, number=6002, head={"sha": "newsha"})
        monkeypatch.setattr(ingest, "fetch_open_prs", lambda mx=None: [GH_PR, new_pr])
        monkeypatch.setattr(ingest, "load_issue_links", lambda **_: {})
        monkeypatch.setattr(
            ingest.live_prs, "fetch",
            lambda prs, **kw: ({6002: {"head": "newsha", "ci": "passing",
                                 "mergeable": "MERGEABLE",
                                 "diffstat": {"additions": 8, "deletions": 2,
                                              "changed_files": 3},
                                 "has_tests": False}}, set()))
        rc = ingest.main(["--new", "--store", str(tmp_path)])
        assert rc == 0
        assert store.load_pr(6002).signals["diffstat"] == {
            "additions": 8, "deletions": 2, "changed_files": 3}
        assert store.runs()[-1].raw["stats"]["upserted"] == 1

    def test_main_prs_ingests_requested_only(self, tmp_path, monkeypatch):
        store = Store(tmp_path)
        b = dict(GH_PR, number=7002, head={"sha": "s2"})
        fetched: list[int] = []
        monkeypatch.setattr(ingest, "fetch_open_prs",
                            lambda mx=None: pytest.fail("--prs must not fetch the open corpus"))
        monkeypatch.setattr(ingest, "fetch_pr",
                            lambda n: fetched.append(n) or b)
        monkeypatch.setattr(ingest, "load_issue_links", lambda **_: {})
        monkeypatch.setattr(ingest.review_fetch, "fetch_feeds",
                            lambda numbers, **kw: {7002: _greptile_feed(7002, "s2")})
        rc = ingest.main(["--prs", "7002", "--store", str(tmp_path)])
        assert rc == 0
        assert fetched == [7002]
        rec = store.load_pr(7002)
        assert rec.ci == "passing"
        assert rec.greptile == 5
        assert rec.greptile_reviewed_sha == "s2"
        assert store.runs()[-1].raw["stats"]["upserted"] == 1

    def test_refresh_stores_every_reviewer_regardless_of_policy(self, tmp_path, monkeypatch, active_reviewers):
        # Detection needs the data, so a reviewer's entry is stored even when the
        # policy does not gate on it.
        active_reviewers()
        store = Store(tmp_path)
        b = dict(GH_PR, number=7003, head={"sha": "s3"})
        monkeypatch.setattr(ingest, "fetch_pr", lambda n: b)
        monkeypatch.setattr(ingest, "load_issue_links", lambda **_: {})
        monkeypatch.setattr(ingest.review_fetch, "fetch_feeds",
                            lambda numbers, **kw: {7003: _greptile_feed(7003, "s3", 4)})
        out = ingest.refresh_prs(store, [7003])
        assert out[0]["pr"] == 7003
        rec = store.load_pr(7003)
        assert rec.greptile == 4 and rec.ci == "passing"

    def test_refresh_records_unknown_ci_without_a_feed(self, tmp_path, monkeypatch):
        store = Store(tmp_path)
        b = dict(GH_PR, number=7004, head={"sha": "s4"})
        monkeypatch.setattr(ingest, "fetch_pr", lambda n: b)
        monkeypatch.setattr(ingest, "load_issue_links", lambda **_: {})
        ingest.refresh_prs(store, [7004])
        rec = store.load_pr(7004)
        assert rec.ci == "unknown" and rec.reviews is None

    def test_main_prs_and_new_refreshes_only_absent_requested(self, tmp_path, monkeypatch):
        store = Store(tmp_path)
        ingest.upsert_pr(store, dict(GH_PR, number=7001))
        refreshed: list[int] = []
        monkeypatch.setattr(
            ingest, "refresh_prs",
            lambda st, numbers: refreshed.extend(numbers) or [])

        rc = ingest.main(["--new", "--prs", "7001,7002", "--store", str(tmp_path)])

        assert rc == 0
        assert refreshed == [7002]

    def test_main_full_chains_issue_ingest(self, tmp_path, monkeypatch):
        """A full ingest runs the issue ingest after the PR sweep; --skip-issues
        and the targeted modes do not."""
        from issue_triage import issue_ingest
        monkeypatch.setattr(ingest, "fetch_open_prs", lambda mx=None: [GH_PR])
        monkeypatch.setattr(ingest, "load_issue_links", lambda **_: {})
        calls: list[tuple[list[str] | None, list[dict] | None]] = []
        monkeypatch.setattr(issue_ingest, "main",
                            lambda argv=None, open_prs=None: calls.append((argv, open_prs)))
        assert ingest.main(["--store", str(tmp_path)]) == 0
        row = ingest.open_link_row(GH_PR)
        assert calls == [([], [row])]
        assert ingest.main(["--store", str(tmp_path), "--skip-issues"]) == 0
        assert ingest.main(["--new", "--store", str(tmp_path)]) == 0
        assert ingest.main(["--store", str(tmp_path), "--max", "1"]) == 0
        assert calls == [([], [row]), ([], None)]  # a capped listing is not the open corpus

    def test_main_links_issues_against_every_pr_still_open(self, tmp_path, monkeypatch):
        """A stored-open PR the listing missed joins the open link rows when it
        reads back open; when one cannot be read back, the issue ingest reads the
        store's open PRs instead."""
        from issue_triage import issue_ingest
        missed = dict(GH_PR, number=5002)
        ingest.upsert_pr(Store(tmp_path), missed)
        monkeypatch.setattr(ingest, "fetch_open_prs", lambda mx=None: [GH_PR])
        monkeypatch.setattr(ingest, "load_issue_links", lambda **_: {})
        calls: list[list[dict] | None] = []
        monkeypatch.setattr(issue_ingest, "main",
                            lambda argv=None, open_prs=None: calls.append(open_prs))
        monkeypatch.setattr(ingest, "fetch_pr", lambda n: missed)
        assert ingest.main(["--store", str(tmp_path)]) == 0
        monkeypatch.setattr(ingest, "fetch_pr", lambda n: None)
        assert ingest.main(["--store", str(tmp_path)]) == 0
        assert calls == [[ingest.open_link_row(GH_PR), ingest.open_link_row(missed)], None]

    def test_main_full_recomputes_reviewers_registry(self, tmp_path, monkeypatch):
        """A full ingest records each reviewer's latest activity over the open
        corpus — the registry auto-detection reads."""
        store = Store(tmp_path)
        monkeypatch.setattr(ingest, "fetch_open_prs", lambda mx=None: [GH_PR])
        monkeypatch.setattr(ingest, "load_issue_links", lambda **_: {})
        monkeypatch.setattr(ingest.review_fetch, "fetch_feeds",
                            lambda numbers, **kw: {5001: _greptile_feed(5001, "deadbeef")})
        assert ingest.main(["--store", str(tmp_path), "--skip-issues"]) == 0
        seen = store.load_reviewers()["seen"]
        assert seen["greptile"]["prs"] == 1 and seen["greptile"]["last_observed_at"]
        assert store.load_pr(5001).greptile == 5

    def test_upsert_all_rereads_conversation_only_when_needed(self, tmp_path, monkeypatch):
        st = Store(tmp_path)
        ingest.upsert_pr(st, GH_PR, reviews_override=_reviews())
        existing = st.all_prs()
        asked: list[list[int]] = []
        monkeypatch.setattr(ingest.review_fetch, "fetch_feeds",
                            lambda numbers, **kw: asked.append(list(numbers)) or {})
        facts = {5001: {"head": "deadbeef", "updated_at": "2026-06-09T00:00:00Z", "ci": "passing",
                        "mergeable": "MERGEABLE", "check_runs": [], "statuses": [],
                        "diffstat": {"additions": 1, "deletions": 0, "changed_files": 1},
                        "has_tests": False}}
        with st.batch():
            ingest._upsert_all(st, [GH_PR], issue_links={}, existing_prs=existing, live_facts=facts)
        assert asked == []
        assert st.load_pr(5001).greptile == 5
        facts[5001]["updated_at"] = "2026-06-10T00:00:00Z"
        with st.batch():
            ingest._upsert_all(st, [GH_PR], issue_links={}, existing_prs=st.all_prs(), live_facts=facts)
        assert asked == [[5001]]

    def test_needs_conversation(self):
        from pipeline.model import Pr
        assert ingest.needs_conversation(None, "h", "t1") is True
        pr = Pr(None, {"pr": 1, "meta": {"head_sha": "h"},
                       "reviews": {"pr_updated_at": "t1", "against_head_sha": "h"}})
        assert ingest.needs_conversation(pr, "h", "t1") is False
        assert ingest.needs_conversation(pr, "h2", "t1") is True
        assert ingest.needs_conversation(pr, "h", "t2") is True

    def test_main_full_reads_only_open_and_listed_prs(self, tmp_path, monkeypatch):
        st = Store(tmp_path)
        ingest.upsert_pr(st, GH_PR)
        ingest.upsert_pr(st, dict(GH_PR, number=7000, state="closed"))
        monkeypatch.setattr(ingest, "fetch_open_prs", lambda mx=None: [GH_PR])
        monkeypatch.setattr(ingest, "load_issue_links", lambda **_: {})
        monkeypatch.setattr(Store, "all_prs", lambda self: pytest.fail("ingest reads no closed history"))
        read: list[set[int]] = []
        reconciled = Store.reconciled_prs

        def recording(store, numbers):
            got = reconciled(store, numbers)
            read.append(set(got[0]))
            return got

        monkeypatch.setattr(Store, "reconciled_prs", recording)
        assert ingest.main(["--store", str(tmp_path), "--skip-issues"]) == 0
        assert read == [{5001}]

    def test_main_full_reconciles_closure_from_loaded_snapshot(self, tmp_path, monkeypatch):
        store = Store(tmp_path)
        ingest.upsert_pr(store, GH_PR)
        closed = dict(GH_PR, state="closed")
        monkeypatch.setattr(ingest, "fetch_open_prs", lambda mx=None: [])
        monkeypatch.setattr(ingest, "load_issue_links", lambda **_: {})
        monkeypatch.setattr(ingest, "fetch_pr", lambda n: closed)
        monkeypatch.setattr(
            Store, "edit_pr", lambda self, n: pytest.fail("closure must use the snapshot"))

        assert ingest.main(["--store", str(tmp_path), "--skip-issues"]) == 0
        assert store.load_pr(5001).state == "closed"
        ingest_run = next(r for r in store.runs() if r.phase == "ingest")
        assert ingest_run.raw["stats"]["state_transitions"] == 1


class TestRefreshPrs:
    def test_refreshes_ci_and_reviewers_from_the_feed(self, tmp_path, monkeypatch):
        import json as _json
        st = Store(tmp_path)

        monkeypatch.setattr(ingest, "load_issue_links", lambda **_: {})
        monkeypatch.setattr(ingest.review_fetch, "fetch_feeds",
                            lambda numbers, **kw: {5001: _greptile_feed(5001, "deadbeef", 4)})
        monkeypatch.setattr(ingest.subprocess, "run",
                            lambda *a, **k: SimpleNamespace(returncode=0, stdout=_json.dumps(GH_PR)))

        ingest.refresh_prs(st, [5001])
        rec = st.load_pr(5001)
        # Greptile's failing threshold check is the reviewer's verdict, not CI.
        assert rec.ci == "passing"
        assert rec.greptile == 4 and rec.greptile_reviewed_sha == "deadbeef"


class TestWatchHelpers:
    """What a watch pass takes from GitHub's recently-updated listing."""

    def _stored(self, tmp_path) -> Store:
        store = Store(tmp_path)
        ingest.upsert_pr(store, GH_PR)                                    # 5001 open @ deadbeef
        ingest.upsert_pr(store, dict(GH_PR, number=5002, head={"sha": "s2"}))
        ingest.upsert_pr(store, dict(GH_PR, number=5003, state="closed", head={"sha": "s3"}))
        return store

    def test_select_changed_takes_new_moved_and_reopened_open_prs(self, tmp_path):
        store = self._stored(tmp_path)
        listed = [dict(GH_PR, number=6001, head={"sha": "n1"}),          # new
                  dict(GH_PR, number=5002, head={"sha": "pushed"}),      # moved head
                  dict(GH_PR, number=5003, head={"sha": "s3"}),          # reopened
                  GH_PR]                                                 # unchanged
        changed = ingest.select_changed(listed, store.all_prs())
        assert [p["number"] for p in changed.upsert] == [6001, 5002, 5003]
        assert changed.closed == []

    def test_select_changed_names_stored_open_prs_github_closed(self, tmp_path):
        store = self._stored(tmp_path)
        listed = [dict(GH_PR, state="closed", merged_at="2026-06-10T00:00:00Z"),
                  dict(GH_PR, number=5003, state="closed", head={"sha": "s3"}),
                  dict(GH_PR, number=7001, state="closed", head={"sha": "x"})]
        changed = ingest.select_changed(listed, store.all_prs())
        assert changed.upsert == []
        assert [p["number"] for p in changed.closed] == [5001]

    def test_upsert_listed_records_each_listed_pr(self, tmp_path, monkeypatch):
        store = self._stored(tmp_path)
        monkeypatch.setattr(ingest, "load_issue_links", lambda **_: {})
        stats = ingest.upsert_listed(store, [dict(GH_PR, number=6001, head={"sha": "n1"}),
                                             dict(GH_PR, number=5002, head={"sha": "pushed"})])
        assert stats["upserted"] == 2
        assert store.load_pr(6001).head_sha == "n1"
        assert store.load_pr(5002).head_sha == "pushed"

    def test_record_closed_sets_each_pr_s_state(self, tmp_path):
        store = self._stored(tmp_path)
        n = ingest.record_closed(store, [dict(GH_PR, state="closed",
                                              merged_at="2026-06-10T00:00:00Z")])
        assert n == 1
        assert store.load_pr(5001).state == "merged"

    def test_fetch_updated_prs_reads_pages_until_one_reaches_past_since(self, monkeypatch):
        pages = {1: [dict(GH_PR, number=n, updated_at=f"2026-06-10T00:{59 - i:02d}:00Z")
                     for i, n in enumerate(range(100))],
                 2: [dict(GH_PR, number=200, updated_at="2026-06-09T23:59:00Z")]
                    + [dict(GH_PR, number=201 + i, updated_at="2026-06-08T00:00:00Z")
                       for i in range(99)],
                 3: [dict(GH_PR, number=300, updated_at="2026-06-01T00:00:00Z")]}
        asked: list[int] = []

        def fake_list(path: str, **_):
            page = int(path.rsplit("page=", 1)[1])
            asked.append(page)
            return pages[page]
        monkeypatch.setattr(ingest, "gh_list", fake_list)
        out = ingest.fetch_updated_prs("2026-06-09T00:00:00Z")
        assert asked == [1, 2]
        assert [p["number"] for p in out][-1] == 200 and len(out) == 101
