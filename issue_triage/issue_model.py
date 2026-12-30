"""Domain model over the issue store: typed, invariant-owning mutation of issue
and issue-cluster records. These objects are the ONLY way disposition, curation,
and membership state should change — each method mutates, stamps, and persists in
one call, mirroring pipeline/model.py for PRs.
"""
from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any, NamedTuple

from pipeline import storekit
from issue_triage import link_prs
from issue_triage.issue_freshness import FIX_SCAN_CRITERIA, UPDATED_BOUND, is_current

if TYPE_CHECKING:
    from issue_triage.issue_store import IssueStore


def _stamp(rec: dict, section: str, payload: dict, against_updated_at: str | None) -> None:
    """Stage one section, stamping checked_at and (for UPDATED_BOUND sections) the
    updated_at the fact was computed against. Does not persist — typed methods
    stage then persist once, so a multi-section mutation is a single write."""
    token_field = "against_updated_at" if section in UPDATED_BOUND else None
    token_value = (against_updated_at or rec["meta"]["updated_at"]) if token_field else None
    storekit.stamp(rec, section, payload, token_field, token_value)


class Verdict(NamedTuple):
    disposition: str | None
    source: dict[str, Any]
    supporting_pr: int | None = None


class Issue:
    """A store-bound, auto-saving wrapper around one issue record."""

    def __init__(self, store: IssueStore | None, rec: dict):
        self._store = store
        self.rec = rec

    @property
    def raw(self) -> dict:
        return self.rec

    @property
    def number(self) -> int:
        return self.rec["issue"]

    def section(self, name: str) -> dict | None:
        return self.rec.get(name)

    def _meta(self) -> dict:
        return self.rec.get("meta") or {}

    @property
    def title(self) -> str | None:
        return self._meta().get("title")

    @property
    def body(self) -> str | None:
        return self._meta().get("body")

    @property
    def state(self) -> str | None:
        return self._meta().get("state")

    @property
    def state_reason(self) -> str | None:
        return self._meta().get("state_reason")

    @property
    def author(self) -> str | None:
        return self._meta().get("author")

    @property
    def author_association(self) -> str | None:
        return self._meta().get("author_association")

    @property
    def assignees(self) -> list[str]:
        return self._meta().get("assignees") or []

    @property
    def labels(self) -> list[str]:
        return self._meta().get("labels") or []

    @property
    def updated_at(self) -> str | None:
        return self._meta().get("updated_at")

    @property
    def last_edited_at(self) -> str | None:
        return self._meta().get("last_edited_at")

    @property
    def content_updated_at(self) -> str | None:
        return self._meta().get("content_updated_at")

    @property
    def created_at(self) -> str | None:
        return self._meta().get("created_at")

    @property
    def comments(self) -> int:
        return self._meta().get("comments") or 0

    @property
    def reactions_total(self) -> int:
        return self._meta().get("reactions_total") or 0

    @property
    def thumbs_up(self) -> int:
        return self._meta().get("thumbs_up") or 0

    @property
    def url(self) -> str | None:
        return self._meta().get("url")

    @property
    def subsystem(self) -> str | None:
        return (self.rec.get("summary") or {}).get("subsystem")

    @property
    def identifiers(self) -> list[str]:
        return (self.rec.get("summary") or {}).get("identifiers") or []

    @property
    def repro_grade(self) -> str | None:
        return (self.rec.get("repro") or {}).get("grade")

    @property
    def repro_score(self) -> int | None:
        return (self.rec.get("repro") or {}).get("score")

    def _supporting_pr(self, pr_states: dict[int, str]) -> int | None:
        analysis = self.rec["analysis"]
        github = {r["pr"]: r.get("state") for r in self.github_links if r.get("pr")}
        if pr := analysis.get("linked_pr"):
            return pr if pr_states.get(pr, github.get(pr)) == "open" else None

        # For prose-only verdicts with multiple PRs, require a GitHub closing reference.
        text = analysis.get("rationale") or ""
        refs = {int(n) for n in re.findall(r"(?:\bPR\s*#?|/pull/)(\d+)\b", text, re.I)}
        refs = refs or (link_prs.parse_body_issue_refs(text) - {self.number})
        if len(refs) > 1:
            refs.intersection_update(github)
        return next((n for n in sorted(refs) if pr_states.get(n, github.get(n)) == "open"), None)

    @property
    def disposition(self) -> str | None:
        return self.verdict({}).disposition

    def verdict(self, pr_states: dict[int, str]) -> Verdict:
        """Select the disposition and its evidence together."""
        analysis = self.rec.get("analysis") or {}
        route = analysis.get("disposition")
        scan = self.rec.get("fix_scan") or {}
        status = scan.get("status") if is_current(self, "fix_scan") else None
        if status == "fixed" and scan.get("fixed_by") is not None:
            result = Verdict("close-fixed", scan)
        elif status == "obsolete" and route != "close-dup":
            result = Verdict("close-stale", scan)
        elif status == "likely-fixed" and route not in ("close-dup", "close-fixed"):
            result = Verdict("likely-fixed", scan)
        elif route == "link-pr":
            pr = self._supporting_pr(pr_states)
            result = Verdict(route if pr else None, analysis, pr)
        elif (route not in ("close-dup", "close-fixed")
              and (self.rec.get("fix_triage") or {}).get("verdict") == "ask"
              and is_current(self, "fix_triage")):
            result = Verdict("request-changes", analysis)
        else:
            result = Verdict(route, analysis)
        if self.state == "closed" and (self.fix_public.get("closed") or {}).get("disputed"):
            return Verdict("close-disputed", result.source)
        return result

    @property
    def canonical(self) -> int | None:
        return (self.rec.get("analysis") or {}).get("canonical")

    @property
    def fixed_by(self) -> int | None:
        return (self.rec.get("fix_scan") or {}).get("fixed_by")

    @property
    def rationale(self) -> str | None:
        return self.verdict({}).source.get("rationale")

    @property
    def gist(self) -> str | None:
        return self.verdict({}).source.get("gist")

    @property
    def candidate_prs(self) -> list[dict]:
        return (self.rec.get("links") or {}).get("candidates") or []

    @property
    def github_links(self) -> list[dict]:
        """The PRs GitHub itself reports as closing this issue."""
        return (self.rec.get("links") or {}).get("github") or []

    @property
    def cluster_id(self) -> int | None:
        return (self.rec.get("cluster") or {}).get("id")

    @property
    def resolution(self) -> dict | None:
        return self.rec.get("resolution")

    @property
    def fix_scan(self) -> dict | None:
        """The find-fixed verdict, without its freshness bookkeeping."""
        sec = self.rec.get("fix_scan")
        if sec is None:
            return None
        return {k: v for k, v in sec.items()
                if k not in ("checked_at", "against_updated_at", "criteria")}

    def _fix_section(self, name: str) -> dict | None:
        sec = self.rec.get(name)
        if sec is None:
            return None
        return {k: v for k, v in sec.items() if k != "checked_at"}

    @property
    def fix_request(self) -> dict | None:
        """The pending issue-fix action (`issue_store.ISSUE_FIX_ACTIONS`)."""
        return self._fix_section("fix_request")

    @property
    def fix_run(self) -> dict | None:
        """The latest issue-fix attempt, distilled for display."""
        return self._fix_section("fix_run")

    @property
    def fix_thread(self) -> list[dict]:
        """The operator's comments and answers and the worker's notes, oldest
        first."""
        return list((self.rec.get("fix_thread") or {}).get("entries") or [])

    @property
    def fix_followup(self) -> dict | None:
        """Where the follow-up on the proposed pull request stands
        (`issue_triage.followup`)."""
        return self._fix_section("fix_followup")

    @property
    def fix_public(self) -> dict:
        """What the public loop has set and posted on GitHub for this issue
        (`issue_triage.public_loop`); empty when it has done nothing."""
        return self._fix_section("fix_public") or {}

    @property
    def fix_choice(self) -> dict | None:
        """Another author's pull request an operator chose as the fix
        (`issue_triage.fix_choice`)."""
        return self._fix_section("fix_choice")

    @property
    def fix_triage(self) -> dict | None:
        """Whether the issue is worth a fix attempt (`issue_triage.fixability`)."""
        return self._fix_section("fix_triage")

    @property
    def feature_screen(self) -> dict | None:
        """The feature-request screen's verdict for the maintainers' shortlist."""
        return self._fix_section("feature_screen")

    @property
    def feature_decision(self) -> dict | None:
        """The maintainers' call on a feature request: implement or decline."""
        return self._fix_section("feature_decision")

    def set_display(self, payload: dict) -> None:
        """Stamp the page's plain-language card (issue_triage/issue_display.py)."""
        _stamp(self.rec, "display", payload, None)
        self._persist()

    def record_fix_triage(self, section: dict) -> None:
        """Write the triage alone, so a request claimed meanwhile survives."""
        assert self._store is not None, "a store-less Issue view is read-only"
        _stamp(self.rec, "fix_triage", section, None)
        self._store.set_issue_section(self.number, "fix_triage", self.rec["fix_triage"])

    def record_feature_screen(self, section: dict) -> None:
        """Write the screen alone, so a decision recorded meanwhile survives."""
        assert self._store is not None, "a store-less Issue view is read-only"
        _stamp(self.rec, "feature_screen", section, None)
        self._store.set_issue_section(self.number, "feature_screen", self.rec["feature_screen"])

    def stage_feature_screen(self, section: dict) -> None:
        """Stage the screen without persisting, for a compare-and-swap."""
        _stamp(self.rec, "feature_screen", section, None)

    def record_feature_decision(self, section: dict) -> None:
        """Write the decision alone, so a screen recorded meanwhile survives."""
        assert self._store is not None, "a store-less Issue view is read-only"
        _stamp(self.rec, "feature_decision", section, None)
        self._store.set_issue_section(self.number, "feature_decision",
                                      self.rec["feature_decision"])

    def clear_feature_decision(self) -> None:
        """Remove the decision alone, so a screen recorded meanwhile survives."""
        assert self._store is not None, "a store-less Issue view is read-only"
        self.rec.pop("feature_decision", None)
        self._store.set_issue_section(self.number, "feature_decision", None)

    def stage_fix_public(self, section: dict) -> None:
        """Stage the public-loop record without persisting, for a
        compare-and-swap."""
        _stamp(self.rec, "fix_public", {k: v for k, v in section.items()
                                        if k != "checked_at"}, None)

    def record_fix_public(self, section: dict) -> None:
        self.stage_fix_public(section)
        self._persist()

    def stage_fix_request(self, section: dict) -> None:
        """Stage the fix request without persisting, for a compare-and-swap."""
        _stamp(self.rec, "fix_request", {k: v for k, v in section.items()
                                         if k != "checked_at"}, None)

    def record_fix_request(self, section: dict) -> None:
        self.stage_fix_request(section)
        self._persist()

    def record_fix_run(self, section: dict) -> None:
        _stamp(self.rec, "fix_run", section, None)
        self._persist()

    def stage_fix_followup(self, section: dict) -> None:
        """Stage the follow-up record without persisting, for a
        compare-and-swap."""
        _stamp(self.rec, "fix_followup", section, None)

    def record_fix_followup(self, section: dict) -> None:
        self.stage_fix_followup(section)
        self._persist()

    def stage_fix_thread(self, entry: dict, *, keep: int = 50) -> None:
        """Stage `entry` ({at, by, kind, text}) onto the thread without
        persisting, keeping the newest `keep`."""
        entries = [*self.fix_thread, entry][-keep:]
        _stamp(self.rec, "fix_thread", {"entries": entries}, None)

    def append_fix_thread(self, entry: dict, *, keep: int = 50) -> None:
        self.stage_fix_thread(entry, keep=keep)
        self._persist()

    def _persist(self) -> None:
        assert self._store is not None, "a store-less Issue view is read-only"
        self._store.save_issue(self.rec)

    def set_meta(self, meta: dict) -> None:
        _stamp(self.rec, "meta", meta, None)
        self._persist()

    def _links_with(self, **changes: list[dict]) -> dict[str, list[dict]]:
        """The stored `links` section carrying `changes`, its freshness stamps
        dropped (`_stamp` writes them back). Each link source — the computed
        `candidates`, GitHub's own `github` references — is written on its own,
        so the section merges."""
        kept: dict[str, list[dict]] = {
            k: v for k, v in (self.rec.get("links") or {}).items()
            if k not in ("checked_at", "against_updated_at")}
        kept.update(changes)
        return kept

    def apply_facts(self, meta: dict, *, summary: dict | None = None,
                    repro: dict | None = None, links: list[dict] | None = None,
                    github: list[dict] | None = None) -> None:
        """Stage the ingest-owned fact sections and persist them in one save, so
        a single write lands an issue's whole ingest atomically (mirrors
        Pr.apply_facts)."""
        self.stage_facts(meta, summary=summary, repro=repro, links=links, github=github)
        self._persist()

    def stage_facts(self, meta: dict, *, summary: dict | None = None,
                    repro: dict | None = None, links: list[dict] | None = None,
                    github: list[dict] | None = None) -> None:
        """Stamp the ingest-owned fact sections in memory without persisting.
        `meta` is always set; `summary`, `repro`, `links` (the computed candidate
        PRs) and `github` (GitHub's closing references) are set only when
        provided. A caller staging onto a freshly read record persists it with a
        compare-and-swap (IssueStore.save_issue_if); `apply_facts` stages through
        this method and saves."""
        _stamp(self.rec, "meta", meta, None)
        if summary is not None:
            _stamp(self.rec, "summary", summary, None)
        if repro is not None:
            _stamp(self.rec, "repro", repro, None)
        changes: dict[str, list[dict]] = {}
        if links is not None:
            changes["candidates"] = links
        if github is not None:
            changes["github"] = github
        if changes:
            _stamp(self.rec, "links", self._links_with(**changes), None)

    def set_summary(self, subsystem: str | None, identifiers: list[str], *,
                    updated_at: str | None = None) -> None:
        _stamp(self.rec, "summary", {"subsystem": subsystem, "identifiers": identifiers}, updated_at)
        self._persist()

    def set_repro(self, repro: dict, *, updated_at: str | None = None) -> None:
        _stamp(self.rec, "repro", repro, updated_at)
        self._persist()

    def set_links(self, candidates: list[dict]) -> None:
        _stamp(self.rec, "links", self._links_with(candidates=candidates), None)
        self._persist()

    def route_to(self, disposition: str, rationale: str, *, canonical: int | None = None,
                 fixed_by: int | None = None, linked_pr: int | None = None,
                 asks: list[str] | None = None,
                 gist: str | None = None, updated_at: str | None = None) -> None:
        """Set this issue's analysis disposition. `gist` is a plain-language
        restatement of what the issue is. A close-dup must carry a canonical and a
        close-fixed a fixed_by (both enforced on save)."""
        section: dict = {"disposition": disposition, "rationale": rationale}
        if canonical is not None:
            section["canonical"] = int(canonical)
        if fixed_by is not None:
            section["fixed_by"] = int(fixed_by)
        if disposition == "link-pr" and linked_pr is not None:
            section["linked_pr"] = linked_pr
        cleaned = [a for a in (asks or []) if a]
        if cleaned:
            section["asks"] = cleaned
        if gist:
            section["gist"] = gist
        _stamp(self.rec, "analysis", section, updated_at)
        self._persist()

    def record_fixed(self, fixed_by: int, *, rationale: str, gist: str | None = None,
                     upstream_date: str | None = None, title: str = "",
                     updated_at: str | None = None) -> None:
        """Record the fixer in links tagged `how='fix-found'` (a
        detector-discovered, non-explicit fixer) plus the fix_scan evidence. The
        close-fixed route follows from it on read. One persisted write."""
        candidates = list((self.rec.get("links") or {}).get("candidates") or [])
        if not any(c.get("pr") == int(fixed_by) and c.get("how") == "fix-found"
                   for c in candidates):
            candidates.append({"pr": int(fixed_by), "how": "fix-found", "title": title})
        _stamp(self.rec, "links", self._links_with(candidates=candidates), None)
        self.record_fix_scan("fixed", gist=gist, rationale=rationale, updated_at=updated_at,
                             fixed_by=int(fixed_by), upstream_date=upstream_date)

    def record_fix_scan(self, status: str, *, gist: str | None = None,
                        rationale: str | None = None,
                        updated_at: str | None = None, **found: object) -> None:
        """Record a fix-scan outcome with whatever else the scan `found`; the
        disposition follows on read (`_scan_route`)."""
        scan = {"status": status, "criteria": FIX_SCAN_CRITERIA,
                **{k: v for k, v in {"gist": gist, "rationale": rationale, **found}.items() if v}}
        _stamp(self.rec, "fix_scan", scan, updated_at)
        self._persist()

    def clear_cluster(self) -> None:
        self.rec.pop("cluster", None)
        self._persist()

    def stage_cluster(self, cid: int) -> None:
        """Stage the cluster backref in memory without persisting — the caller
        saves many staged issues in one bulk write (IssueStore.save_issues_many)."""
        _stamp(self.rec, "cluster", {"id": int(cid)}, None)

    def record_live_state(self, state: str, state_reason: str | None = None) -> None:
        """Persist GitHub-owned open/closed state and its reason into the shared
        store. The executor calls this right after it changes an issue upstream, so
        every operator sees the result at once — without waiting for the next INGEST
        closure-reconciliation sweep. The issue-side analog of Pr.record_live_state."""
        meta = dict(self.section("meta") or {})
        meta["state"] = state
        meta["state_reason"] = state_reason
        _stamp(self.rec, "meta", meta, None)
        self._persist()


class IssueCluster:
    """A store-bound, auto-saving wrapper around one issue-cluster record. Owns the
    two-way membership link (cluster.members <-> each member's issue.cluster.id)."""

    def __init__(self, store: IssueStore, rec: dict):
        self._store = store
        self.rec = rec

    @property
    def raw(self) -> dict:
        return self.rec

    @property
    def id(self) -> int:
        return self.rec["id"]

    @property
    def title(self) -> str | None:
        return self.rec.get("title")

    @property
    def subsystem(self) -> str | None:
        return self.rec.get("subsystem")

    @property
    def members(self) -> list[int]:
        return self.rec.get("members") or []

    @property
    def canonical(self) -> int | None:
        return self.rec.get("canonical")

    @property
    def pain(self) -> float | None:
        return self.rec.get("pain")

    @property
    def needs_review(self) -> bool:
        return bool(self.rec.get("needs_review"))

    @property
    def curation(self) -> dict | None:
        return self.rec.get("curation")

    def _persist(self) -> None:
        self.rec["checked_at"] = storekit.now()
        self._store.save_issue_cluster(self.rec)

    def add_member(self, n: int) -> None:
        """Add issue `n` to this cluster and point its backref here. Idempotent."""
        n = int(n)
        if n not in self.rec["members"]:
            self.rec["members"] = sorted(set(self.rec["members"]) | {n})
            self._persist()
        iss = self._store.edit_issue(n)
        _stamp(iss.rec, "cluster", {"id": self.id}, None)
        iss._persist()

    def remove_member(self, n: int) -> None:
        """Remove issue `n` and clear its backref, but only if the backref still
        points here (the issue may have moved elsewhere)."""
        n = int(n)
        if n in self.rec["members"]:
            self.rec["members"] = [x for x in self.rec["members"] if x != n]
            self._persist()
        iss = self._store.load_issue(n)
        if iss and iss.cluster_id == self.id:
            iss.raw.pop("cluster", None)
            self._store.save_issue(iss)

    def set_members(self, members: list[int]) -> None:
        """Reconcile membership to exactly `members`: add the missing (wiring each
        backref), remove the departed (clearing the backref iff it still points
        here)."""
        want = {int(m) for m in members}
        current = {int(x) for x in self.rec.get("members") or []}
        for n in sorted(want - current):
            self.add_member(n)
        for n in sorted(current - want):
            self.remove_member(n)

    def set_pain(self, pain: float) -> None:
        self.rec["pain"] = pain
        self._persist()

    def set_needs_review(self, flag: bool) -> None:
        self.rec["needs_review"] = bool(flag)
        self._persist()

    def record_curation(self, curation: dict) -> None:
        """Store the /diagnose-issue-cluster verdict. If it names a canonical, mirror
        it to the cluster's canonical field (the survivor issue)."""
        self.rec["curation"] = curation
        if curation.get("canonical") is not None:
            self.rec["canonical"] = int(curation["canonical"])
        self._persist()
