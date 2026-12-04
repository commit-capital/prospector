"""Product fit: the profile's scope rules, the standalone screen, and the
close-wontfix route they drive."""
import pytest

from pipeline import analyze_driver as ad
from pipeline import diff_cache
from pipeline import product_fit
from pipeline import profile
from pipeline.store import Store
from pipeline.testsupport import reviews_section, set_section

NOW = "2026-06-10T00:00:00+00:00"
SCOPE = profile.ProductScope(core="Thin core.", rules=(
    profile.ScopeRule("vendor-integration", "a vendor lists itself in a built-in catalog.",
                      "Ship it as a custom MCP connection or an external plugin."),))
PROF = profile.RepoProfile(product_scope=SCOPE, trusted_authors=("maint",))


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(profile, "active", lambda: PROF)
    monkeypatch.setattr(diff_cache, "DIFFS", tmp_path / "diffs")
    monkeypatch.setattr(diff_cache, "_gh_pr_diff", lambda pr: None)
    monkeypatch.setattr(diff_cache, "_synthesize_diff", lambda pr: None)


def _standalone(store, n, head="h1", author="a", draft=False):
    store.save_pr({
        "pr": n, "meta": {"title": f"t{n}", "author": author, "state": "open", "draft": draft,
                          "head_sha": head, "checked_at": NOW},
        "signals": {"ci": "passing", "mergeable": True, "checked_at": NOW,
                    "against_head_sha": head},
        "reviews": reviews_section(head, NOW),
        "drift": {"state": "applicable", "checked_at": NOW, "against_head_sha": head},
        "summary": {"one_liner": f"does {n}", "subsystem": "ui", "mechanism": "m",
                    "identifiers": [], "paths": [], "primary_change": f"primary {n}",
                    "secondary_changes": [], "checked_at": NOW, "against_head_sha": head}})
    set_section(store, n, "cluster", {})


def _fit(store, n, verdict, rule=None, rules=None):
    store.edit_pr(n).record_product_fit(verdict, "Adds Acme's catalog card.",
                                        rules=rules or product_fit.fingerprint(SCOPE), rule=rule)


class TestProfile:
    def test_parses_rules(self):
        p = profile.parse_profile({"version": 1, "product_scope": {
            "core": "c", "rules": [{"id": "x-y", "close_when": "w", "redirect": "r"}]}}, "t")
        assert p.product_scope.rules == (profile.ScopeRule("x-y", "w", "r"),)

    def test_omitted_means_no_rules(self):
        assert profile.parse_profile({"version": 1}, "t").product_scope.rules == ()

    @pytest.mark.parametrize("rules, match", [
        ([{"id": "Bad Id", "close_when": "w", "redirect": "r"}], "slug"),
        ([{"id": "a", "close_when": "", "redirect": "r"}], "close_when"),
        ([{"id": "a", "close_when": "w", "redirect": "r"}] * 2, "duplicate"),
        ([{"id": "a", "close_when": "w", "redirect": "r", "x": 1}], "unknown"),
    ])
    def test_malformed_rules_are_hard_errors(self, rules, match):
        with pytest.raises(SystemExit, match=match):
            profile.parse_profile({"version": 1, "product_scope": {"rules": rules}}, "t")


class TestPending:
    def test_selects_unscreened_standalone_prs(self, tmp_path):
        s = Store(tmp_path)
        _standalone(s, 1)
        _standalone(s, 2)
        _fit(s, 2, "fits")
        _standalone(s, 3, author="maint")
        _standalone(s, 4, author="dependabot[bot]")
        assert [r.number for r in product_fit.pending(s.all_prs(), SCOPE)] == [1]

    def test_rule_change_rescreens(self, tmp_path):
        s = Store(tmp_path)
        _standalone(s, 1)
        _fit(s, 1, "fits", rules="older-rules")
        assert [r.number for r in product_fit.pending(s.all_prs(), SCOPE)] == [1]

    def test_no_rules_screens_nothing(self, tmp_path):
        s = Store(tmp_path)
        _standalone(s, 1)
        assert product_fit.pending(s.all_prs(), profile.ProductScope()) == []


class TestCommit:
    def test_records_valid_verdicts_and_refuses_the_rest(self, tmp_path):
        s = Store(tmp_path)
        for n in (1, 2, 3):
            _standalone(s, n)
        asked = {n: s.load_pr(n) for n in (1, 2, 3)}
        written, errs = product_fit.commit(s, {"prs": [
            {"pr": 1, "head_sha": "h1", "verdict": "out-of-scope",
             "rule": "vendor-integration", "reason": "Acme card."},
            {"pr": 2, "head_sha": "h1", "verdict": "out-of-scope", "rule": "made-up"},
            {"pr": 3, "head_sha": "other", "verdict": "fits"},
            {"pr": 9, "head_sha": "h1", "verdict": "fits"},
        ]}, asked, SCOPE)
        assert written == 1 and len(errs) == 3
        fit = s.load_pr(1).section("product_fit")
        assert (fit["verdict"], fit["rule"]) == ("out-of-scope", "vendor-integration")
        assert s.load_pr(2).section("product_fit") is None

    def test_malformed_answers_are_refused_not_raised(self, tmp_path):
        s = Store(tmp_path)
        _standalone(s, 1)
        asked = {1: s.load_pr(1)}
        assert product_fit.commit(s, [], asked, SCOPE)[0] == 0  # type: ignore[arg-type]
        written, errs = product_fit.commit(s, {"prs": ["x", {"pr": 1, "head_sha": "h1",
                                                            "verdict": "product-call"}]},
                                           asked, SCOPE)
        assert written == 0 and any("needs a reason" in e for e in errs)


class TestOrphanRouting:
    def test_out_of_scope_closes_wontfix_citing_the_rule(self, tmp_path):
        s = Store(tmp_path)
        _standalone(s, 1)
        _fit(s, 1, "out-of-scope", rule="vendor-integration")
        assert ad.disposition_orphans(s) == 1
        a = s.load_pr(1).section("analysis")
        assert (a["disposition"], a["scope_rule"]) == ("close-wontfix", "vendor-integration")
        assert "external plugin" in a["rationale"]

    def test_product_call_goes_to_a_human(self, tmp_path):
        s = Store(tmp_path)
        _standalone(s, 1)
        _fit(s, 1, "product-call")
        ad.disposition_orphans(s)
        assert s.load_pr(1).section("analysis")["disposition"] == "needs-human"

    def test_fits_stays_merge(self, tmp_path):
        s = Store(tmp_path)
        _standalone(s, 1)
        _fit(s, 1, "fits")
        ad.disposition_orphans(s)
        assert s.load_pr(1).section("analysis")["disposition"] == "merge"

    def test_a_verdict_after_a_merge_pick_redispositions(self, tmp_path):
        s = Store(tmp_path)
        _standalone(s, 1)
        ad.disposition_orphans(s)
        _fit(s, 1, "out-of-scope", rule="vendor-integration")
        assert ad.disposition_orphans(s) == 1
        assert s.load_pr(1).section("analysis")["disposition"] == "close-wontfix"
        assert ad.disposition_orphans(s) == 0

    def test_a_draft_out_of_scope_closes(self, tmp_path):
        s = Store(tmp_path)
        _standalone(s, 1, draft=True)
        _fit(s, 1, "out-of-scope", rule="vendor-integration")
        ad.disposition_orphans(s)
        assert s.load_pr(1).section("analysis")["disposition"] == "close-wontfix"

    def test_trusted_author_never_closes(self, tmp_path):
        s = Store(tmp_path)
        _standalone(s, 1, author="maint")
        _fit(s, 1, "out-of-scope", rule="vendor-integration")
        ad.disposition_orphans(s)
        assert s.load_pr(1).section("analysis")["disposition"] == "merge"

    def test_a_fits_verdict_undoes_a_screen_close(self, tmp_path):
        s = Store(tmp_path)
        _standalone(s, 1)
        _fit(s, 1, "out-of-scope", rule="vendor-integration")
        ad.disposition_orphans(s)
        _fit(s, 1, "fits")
        assert ad.disposition_orphans(s) == 1
        assert s.load_pr(1).section("analysis")["disposition"] == "merge"

    def test_edited_rules_hold_a_close_until_rescreened(self, tmp_path, monkeypatch):
        s = Store(tmp_path)
        _standalone(s, 1)
        _fit(s, 1, "out-of-scope", rule="vendor-integration")
        ad.disposition_orphans(s)
        edited = profile.ProductScope(core="Edited.", rules=SCOPE.rules)
        monkeypatch.setattr(profile, "active", lambda: profile.RepoProfile(product_scope=edited))
        assert ad.disposition_orphans(s) == 0
        assert s.load_pr(1).section("analysis")["disposition"] == "close-wontfix"

    def test_a_removed_rule_undoes_its_close(self, tmp_path, monkeypatch):
        s = Store(tmp_path)
        _standalone(s, 1)
        _fit(s, 1, "out-of-scope", rule="vendor-integration")
        ad.disposition_orphans(s)
        monkeypatch.setattr(profile, "active", lambda: profile.RepoProfile())
        assert ad.disposition_orphans(s) == 1
        assert s.load_pr(1).section("analysis")["disposition"] == "merge"

    def test_a_cluster_analysis_is_left_alone(self, tmp_path):
        s = Store(tmp_path)
        _standalone(s, 1)
        set_section(s, 1, "analysis", {"disposition": "request-changes", "rationale": "r",
                                       "asks": ["fix"], "from_cluster": 4})
        _fit(s, 1, "out-of-scope", rule="vendor-integration")
        assert ad.disposition_orphans(s) == 0

    def test_a_stale_verdict_routes_nothing(self, tmp_path):
        s = Store(tmp_path)
        _standalone(s, 1)
        _fit(s, 1, "out-of-scope", rule="vendor-integration", rules="older-rules")
        ad.disposition_orphans(s)
        assert s.load_pr(1).section("analysis")["disposition"] == "merge"


class TestAnalyzePrompt:
    def test_rules_fill_the_prompt(self):
        text = ad.with_scope(ad.ANALYZE_PROMPT)
        assert "`vendor-integration`" in text and "scope_rule" in text
        assert "__SCOPE" not in text and "__WONTFIX_SCOPE__" not in text

    def test_no_rules_drop_the_section(self, monkeypatch):
        monkeypatch.setattr(profile, "active", lambda: profile.RepoProfile())
        text = ad.with_scope(ad.ANALYZE_PROMPT)
        assert "Product scope" not in text and "__SCOPE" not in text

    def test_commit_refuses_an_unknown_scope_rule(self, tmp_path):
        s = Store(tmp_path)
        _standalone(s, 1)
        s.save_cluster({"id": 1, "root_problem": "x", "prs": [], "outcome": None,
                        "checked_at": NOW})
        s.edit_cluster(1).set_members([1])
        row = {"pr": 1, "head_sha": "h1", "disposition": "close-wontfix", "rationale": "r"}
        payload = {"cluster_id": 1, "outcome": "close-out", "rationale": "r"}
        errs = ad.commit_analysis(s, {**payload, "prs": [{**row, "scope_rule": "nope"}]})
        assert any("scope_rule" in e for e in errs)
        assert ad.commit_analysis(s, {**payload, "prs": [{**row,
                                                          "scope_rule": "vendor-integration"}]}) == []
        assert s.load_pr(1).scope_rule == "vendor-integration"


class TestCloseComment:
    def test_scope_close_quotes_the_redirect(self):
        from prospector_app.backend import decisions, models
        text = decisions.default_comment(models.CloseAction(
            action="CLOSE_WONTFIX", scope_rule="vendor-integration"))
        assert "custom MCP connection" in text
        generic = decisions.default_comment(models.CloseAction(action="CLOSE_WONTFIX"))
        assert "approach conflicts" in generic
        gone = decisions.default_comment(models.CloseAction(action="CLOSE_WONTFIX",
                                                            scope_rule="removed"))
        assert "approach" not in gone


class TestRun:
    def test_screens_in_batches_and_records(self, tmp_path, monkeypatch):
        s = Store(tmp_path)
        for n in range(1, 13):
            _standalone(s, n)
        batches = []

        def fake_screen(batch, scope, on_event=None):
            batches.append([e["pr"] for e in batch])
            return {"prs": [{"pr": e["pr"], "head_sha": e["head_sha"], "verdict": "fits",
                             "reason": ""} for e in batch]}
        monkeypatch.setattr(product_fit, "screen", fake_screen)
        recorded, stop = product_fit.run(s, s.all_prs(), concurrency=2, say=lambda _: None)
        assert (recorded, stop) == (12, None)
        assert sorted(len(b) for b in batches) == [2, 10]
        assert product_fit.pending(s.all_prs(), SCOPE) == []
