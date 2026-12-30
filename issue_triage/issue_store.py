"""Canonical issue store — the ONLY accessor for issue_triage/store/.

One SQL row per issue (facts, each section stamped checked_at + against_updated_at),
one per issue-cluster (membership + curation + pain), and a shared runs table ledger.
Everything validates on write so reads never need defensive parsing.
Markdown is generated FROM this store (issue_views.py), never parsed back. Mirrors
pipeline/store.py for PRs, over the shared storekit core.
"""
from __future__ import annotations

from collections.abc import Generator, Iterable, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

from pipeline import schema
from pipeline import storekit
from pipeline.storekit import Collection, ValidationError

if TYPE_CHECKING:
    from issue_triage import issue_model

DEFAULT_ROOT = Path(__file__).resolve().parent / "store"

ISSUE_DISPOSITIONS = {"close-dup", "request-repro", "link-pr", "needs-human", "close-fixed"}
ISSUE_STATES = {"open", "closed"}
ISSUE_RESOLUTION_STATES = {"pending", "closed-dup"}
REPRO_GRADES = {"A", "B", "C", "D", "F"}
FIX_SCAN_STATES = {"fixed", "likely-fixed", "obsolete", "not-fixed"}
ISSUE_FIX_ACTIONS = ("solve", "send-back", "answer", "ask-reporter", "propose")
ISSUE_FIX_STATUSES = ("queued", "running", "done", "failed", "cancelled")
ISSUE_FIX_SOURCES = ("operator", "hunter", "reporter", "followup", "public")
# Where the follow-up on an issue's proposed pull request stands
# (`issue_triage.followup`).
FOLLOWUP_STATES = ("watching", "ready", "handed-back", "done")
TRIAGE_VERDICTS = ("go", "ask", "skip")
# How a `done` follow-up's pull request ended.
FOLLOWUP_CLOSED_AS = ("merged", "closed")
# The heavy paths a light read drops: candidate PRs and mockup pages.
LIGHT_OMIT = [("links", "candidates"), ("feature_screen", "mockup")]
# What listing, ordering and picking a queued fix request reads.
QUEUE_PATHS = [("meta", "title"), ("meta", "author"), ("meta", "author_association"),
               ("fix_request",), ("fix_run", "host"), ("fix_run", "question", "question")]
ISSUE_SECTIONS = ("meta", "summary", "repro", "cluster", "analysis", "links", "resolution",
                  "fix_scan", "fix_request", "fix_run", "fix_thread", "fix_followup",
                  "fix_public", "fix_triage", "fix_choice", "feature_screen", "feature_decision",
                  "responses", "author_return", "display")


def validate_issue(rec: dict) -> None:
    if not isinstance(rec.get("issue"), int):
        raise ValidationError("issue: required int")
    meta = rec.get("meta")
    if not isinstance(meta, dict):
        raise ValidationError("meta: required section")
    for field in ("title", "state", "updated_at"):
        if not meta.get(field):
            raise ValidationError(f"meta.{field}: required")
    if meta["state"] not in ISSUE_STATES:
        raise ValidationError(f"meta.state: {meta['state']!r} not in {sorted(ISSUE_STATES)}")
    for key in rec:
        if key != "issue" and key not in ISSUE_SECTIONS:
            storekit.warn_unknown_section("issues", key)
    a = rec.get("analysis")
    if a:
        if a.get("disposition") not in ISSUE_DISPOSITIONS:
            raise ValidationError(
                f"analysis.disposition: {a.get('disposition')!r} not in {sorted(ISSUE_DISPOSITIONS)}")
        if "linked_pr" in a and (type(a["linked_pr"]) is not int or a["linked_pr"] <= 0):
            raise ValidationError("analysis.linked_pr: expected a positive PR number")
        if a["disposition"] == "close-dup" and not a.get("canonical"):
            raise ValidationError("analysis.canonical: required for close-dup")
        if a["disposition"] == "close-fixed" and not a.get("fixed_by"):
            raise ValidationError("analysis.fixed_by: required for close-fixed")
    rp = rec.get("repro")
    if rp and rp.get("grade") not in REPRO_GRADES:
        raise ValidationError(f"repro.grade: {rp.get('grade')!r} not in {sorted(REPRO_GRADES)}")
    r = rec.get("resolution")
    if r and r.get("status") not in ISSUE_RESOLUTION_STATES:
        raise ValidationError(
            f"resolution.status: {r.get('status')!r} not in {sorted(ISSUE_RESOLUTION_STATES)}")
    fs = rec.get("fix_scan")
    if fs and fs.get("status") not in FIX_SCAN_STATES:
        raise ValidationError(
            f"fix_scan.status: {fs.get('status')!r} not in {sorted(FIX_SCAN_STATES)}")
    if fs and fs["status"] == "obsolete":
        if fs.get("fixed_by"):
            raise ValidationError("fix_scan.fixed_by: an obsolete issue has no fixer")
        for field in ("evidence", "explanation"):
            if not fs.get(field):
                raise ValidationError(f"fix_scan.{field}: required for obsolete")
    fr = rec.get("fix_request")
    if fr:
        for field, allowed in (("action", ISSUE_FIX_ACTIONS), ("status", ISSUE_FIX_STATUSES),
                               ("source", ISSUE_FIX_SOURCES)):
            if fr.get(field) not in allowed:
                raise ValidationError(
                    f"fix_request.{field}: {fr.get(field)!r} not in {list(allowed)}")
    run = rec.get("fix_run")
    if run and not isinstance(run.get("ending"), str):
        raise ValidationError("fix_run.ending: required")
    thread = rec.get("fix_thread")
    if thread and not isinstance(thread.get("entries"), list):
        raise ValidationError("fix_thread.entries: required list")
    fu = rec.get("fix_followup")
    if fu:
        if not isinstance(fu.get("pr"), int):
            raise ValidationError("fix_followup.pr: required int")
        if fu.get("state") not in FOLLOWUP_STATES:
            raise ValidationError(
                f"fix_followup.state: {fu.get('state')!r} not in {list(FOLLOWUP_STATES)}")
        if fu.get("closed_as") is not None and fu["closed_as"] not in FOLLOWUP_CLOSED_AS:
            raise ValidationError(f"fix_followup.closed_as: {fu['closed_as']!r} not in "
                                  f"{list(FOLLOWUP_CLOSED_AS)}")
    tri = rec.get("fix_triage")
    if tri and tri.get("verdict") not in TRIAGE_VERDICTS:
        raise ValidationError(
            f"fix_triage.verdict: {tri.get('verdict')!r} not in {list(TRIAGE_VERDICTS)}")
    pub = rec.get("fix_public")
    if pub:
        for field in ("labels", "posted", "queued"):
            if not isinstance(pub.get(field, {}), dict):
                raise ValidationError(f"fix_public.{field}: must be a mapping")


def validate_issue_cluster(rec: dict) -> None:
    if not isinstance(rec.get("id"), int):
        raise ValidationError("id: required int")
    if not rec.get("title"):
        raise ValidationError("title: required")
    if not isinstance(rec.get("members"), list):
        raise ValidationError("members: required list")
    if rec.get("canonical") is not None and not isinstance(rec["canonical"], int):
        raise ValidationError("canonical: must be int or null")



def _mirror_issue(rec: dict) -> dict:
    """Mirror issue-local facts. Readers with PR states use Issue.verdict."""
    from issue_triage import issue_model
    row = schema.mirror_issue(rec)
    row["disposition"] = issue_model.Issue(None, rec).disposition
    return row


class IssueStore:
    def __init__(self, root: Path | str | None = None):
        self.root = Path(root) if root is not None else DEFAULT_ROOT
        self.root.mkdir(parents=True, exist_ok=True)
        self.engine = storekit.get_engine(storekit.resolve_url(root, DEFAULT_ROOT))
        with storekit.bound_session(self.engine):
            storekit.ensure_schema(self.engine)
            storekit.refresh_schema_guard(self.engine)
        self._issues: Collection[issue_model.Issue] = Collection(
            self.engine, schema.issues, "issue", validate_issue, self._issue_view,
            _mirror_issue)
        self._clusters: Collection[issue_model.IssueCluster] = Collection(
            self.engine, schema.issue_clusters, "id", validate_issue_cluster,
            self._cluster_view, schema.mirror_issue_cluster)

    def _issue_view(self, rec: dict) -> issue_model.Issue:
        from issue_triage import issue_model
        return issue_model.Issue(self, rec)

    def _cluster_view(self, rec: dict) -> issue_model.IssueCluster:
        from issue_triage import issue_model
        return issue_model.IssueCluster(self, rec)

    @contextmanager
    def batch(self) -> Generator[None]:
        """Run a block of store operations over one reused connection instead of a
        fresh one per statement. Each write still commits in its own transaction —
        durable if interrupted — so this is a pure speed-up for a loop of per-record
        reads/writes against a networked pooler. Wrap any commit loop in it."""
        with storekit.bound_session(self.engine):
            yield

    # -- Issues -------------------------------------------------------------
    def load_issue(self, n: int) -> issue_model.Issue | None:
        return self._issues.load(n)

    def save_issue(self, rec) -> None:
        self._issues.save(rec)

    def stamped_issue(self, n: int) -> tuple[issue_model.Issue, str | None] | None:
        """Issue `n` bound to this store, plus the row's saved_at write-stamp —
        the read half of a save_issue_if compare-and-swap. None when absent."""
        got = self._issues.stamped(n)
        if got is None:
            return None
        rec, stamp = got
        return self._issue_view(rec), stamp

    def save_issue_if(self, issue: issue_model.Issue,
                      expected_saved_at: str | None) -> bool:
        """Write `issue` only while the row's write-stamp still equals
        `expected_saved_at`, and report whether the write landed. False means
        another writer got there first and this record is stale."""
        return self._issues.save_if(issue.raw, expected_saved_at)

    def set_issue_section(self, n: int, name: str, value: dict | None) -> bool:
        """Replace issue `n`'s `name` section (None removes it), keeping every
        other section as stored. False when the issue is not in the store."""
        return self._issues.set_section(n, name, value)

    def claim_fix_request(self, n: int, *, host: str,
                          hosts: frozenset[str] | None = None) -> dict | None:
        """Claim issue `n`'s queued fix request for `host`: set it `running`
        under a compare-and-swap, so two workers never both take it. A request
        whose follow-up needs the files of an earlier run is claimed only by the
        host that run names (`hosts`, None for any). Returns the claimed section,
        or None when the request is not queued, belongs to another host, or
        another writer got there first."""
        got = self.stamped_issue(n)
        if got is None:
            return None
        issue, stamp = got
        req = issue.fix_request
        if not req or req.get("status") != "queued":
            return None
        if hosts is not None and host not in hosts:
            return None
        claimed = {**req, "status": "running", "host": host, "started_at": storekit.now()}
        issue.stage_fix_request(claimed)
        return claimed if self.save_issue_if(issue, stamp) else None

    def prioritize_fix_request(self, n: int, priority: float) -> bool:
        """Set issue `n`'s queued fix request's queue `priority` under a
        compare-and-swap, so a worker's claim landing first is never undone.
        Whether it was set."""
        got = self.stamped_issue(n)
        if got is None:
            return False
        issue, stamp = got
        req = issue.fix_request
        if not req or req.get("status") != "queued":
            return False
        issue.stage_fix_request({**req, "priority": float(priority)})
        return self.save_issue_if(issue, stamp)

    def edit_issue(self, n: int) -> issue_model.Issue:
        """A typed, auto-saving handle for mutating issue `n`. Raises KeyError if
        the issue is not in the store."""
        return self._issues.edit(n)

    def save_issues_many(self, recs: list[dict]) -> None:
        """Persist many issue records in one validated bulk UPSERT."""
        self._issues.save_many(recs)

    def all_issues(self, *, omit_candidates: bool = False,
                   numbers: Iterable[int] | None = None) -> dict[int, issue_model.Issue]:
        """Every issue, or only those in `numbers`, filtered server-side."""
        omit = [("links", "candidates")] if omit_candidates else None
        where = (None if numbers is None
                 else storekit.among(schema.issues.c.issue, numbers))
        return self._issues.all(omit_paths=omit, where=where)

    def reconciled_issues(self, numbers: Iterable[int]) -> dict[int, issue_model.Issue]:
        """Every issue stored open or in `numbers`, candidates omitted: what an
        ingest compares its open fetch with and sweeps for closures."""
        from sqlalchemy import or_
        c = schema.issues.c
        return self._issues.all(omit_paths=[("links", "candidates")],
                                where=or_(c.state == "open", storekit.among(c.issue, numbers)))

    def issues_since(self, watermark: str | None, *, light: bool = False
                     ) -> tuple[dict[int, issue_model.Issue], str | None]:
        """`light` drops the LIGHT_OMIT paths server-side."""
        return self._issues.since(watermark, omit_paths=LIGHT_OMIT if light else None)

    def issues_matching(self, path: tuple[str, ...],
                        values: list[str]) -> dict[int, issue_model.Issue]:
        """The issues whose record holds one of `values` at `path`, filtered
        server-side. See storekit Collection.where_json."""
        return self._issues.where_json(path, values)

    def fix_queue(self, statuses: Iterable[str]) -> dict[int, issue_model.Issue]:
        """The issues whose fix request is in one of `statuses`, each holding only
        its QUEUE_PATHS, projected server-side. Such a partial record has no
        `meta.state`, so a save of it is refused."""
        data = schema.issues.c.data
        rows = self._issues.rows(
            [data[p] for p in QUEUE_PATHS],
            where=data[("fix_request", "status")].as_string().in_(sorted(set(statuses))))
        out = {}
        for n, *values in rows:
            rec: dict = {"issue": n}
            for path, value in zip(QUEUE_PATHS, values, strict=True):
                if value is not None:
                    section = rec
                    for key in path[:-1]:
                        section = section.setdefault(key, {})
                    section[path[-1]] = value
            out[n] = self._issue_view(rec)
        return out

    def hunted_since(self, since: str) -> int:
        """How many issues hold a hunter's fix request queued at or after
        `since`, counted server-side."""
        from sqlalchemy import and_
        data = schema.issues.c.data
        return self._issues.count(and_(
            data[("fix_request", "source")].as_string() == "hunter",
            data[("fix_request", "queued_at")].as_string() >= since))

    def closed_out_since(self, since: str, *, dry: bool) -> int:
        """How many issues Prospector closed unattended at or after `since`
        (`close_out`), or with `dry` would have in a dry run, counted
        server-side."""
        data = schema.issues.c.data
        path = ("fix_public", "dry", "closed", "at") if dry else ("fix_public", "closed", "at")
        return self._issues.count(data[path].as_string() >= since)

    def issue_ids(self) -> set[int]:
        return self._issues.ids()

    def issue_rows(self, paths: list[tuple[str, ...]], *, states: Iterable[str] | None = None,
                   numbers: Iterable[int] | None = None,
                   present: Sequence[tuple[str, ...]] = ()) -> list[tuple[dict, list]]:
        """Each issue's compact row (issue, state, state_reason, title, author,
        updated_at) plus the JSON value at each of `paths` (None where the
        record has none), then whether each of `present` holds a value, in
        number order. `states` keeps the issues in one of those exact states and
        `numbers` those issues; both filter, and the columns are projected,
        server-side, so a listing never ships the issue records."""
        from sqlalchemy import and_
        c = schema.issues.c
        where = []
        if states is not None:
            where.append(c.state.in_(sorted(set(states))))
        if numbers is not None:
            where.append(storekit.among(c.issue, numbers))
        rows = self._issues.rows(
            [c.state, c.data[("meta", "state_reason")].as_string(),
             c.data[("meta", "title")].as_string(), c.data[("meta", "author")].as_string(),
             c.updated_at, *(c.data[p] for p in paths),
             *(c.data[p].as_string().is_not(None) for p in present)],
            where=and_(*where) if where else None)
        return [({"issue": r[0], "state": r[1], "state_reason": r[2], "title": r[3],
                  "author": r[4], "updated_at": r[5]}, list(r[6:])) for r in rows]

    def link_rows(self) -> dict[int, tuple[int | None, list[dict]]]:
        """Every issue's cluster id and candidate PRs (`links.candidates`), keyed
        by number — what the PR ingest inverts into each PR's linked issues —
        projected server-side and read in pages, so linking never ships the
        rest of the issue records."""
        c = schema.issues.c
        rows = self._issues.rows([c.data[("cluster", "id")].as_integer(),
                                  c.data[("links", "candidates")]])
        return {r[0]: (r[1], r[2] or []) for r in rows}

    def issue_records(self, issues: dict[int, issue_model.Issue]) -> dict[int, dict]:
        """The raw records behind `issues`, for a snapshot cache to serialize."""
        return {n: issue.raw for n, issue in issues.items()}

    def issue_views(self, recs: dict[int, dict]) -> dict[int, issue_model.Issue]:
        """Bound views over raw records a snapshot cache read back."""
        return {n: self._issue_view(rec) for n, rec in recs.items()}

    def load_issues(self, ns: list[int]) -> dict[int, issue_model.Issue]:
        from sqlalchemy import select
        ids = [int(n) for n in ns]
        if not ids:
            return {}

        def q(conn):
            return conn.execute(
                select(schema.issues.c.issue, schema.issues.c.data)
                .where(schema.issues.c.issue.in_(ids))).all()
        rows = storekit.read_retrying(self.engine, q)
        return {r[0]: self._issue_view(r[1]) for r in rows}

    def create_issue(self, n: int, meta: dict) -> issue_model.Issue:
        """Create + persist a new issue record from its meta section and return it
        bound. The meta section carries checked_at but no against_updated_at (meta
        carries updated_at, it is not stamped against it)."""
        from issue_triage import issue_model
        rec = {"issue": int(n), "meta": dict(meta, checked_at=storekit.now())}
        self._issues.save(rec)
        return issue_model.Issue(self, rec)

    # -- Issue clusters -----------------------------------------------------
    def load_issue_cluster(self, cid: int) -> issue_model.IssueCluster | None:
        return self._clusters.load(cid)

    def save_issue_cluster(self, rec) -> None:
        self._clusters.save(rec)

    def edit_issue_cluster(self, cid: int) -> issue_model.IssueCluster:
        return self._clusters.edit(cid)

    def delete_issue_clusters(self, cids: list[int]) -> None:
        """Delete many issue-cluster rows in one statement. Backrefs of issues
        pointing at them are the caller's to rewire (the cluster driver stages
        replacements and bulk-saves)."""
        self._clusters.delete_many(cids)

    def save_issue_clusters_many(self, recs: list[dict]) -> None:
        """Persist many issue-cluster records in one validated bulk UPSERT."""
        self._clusters.save_many(recs)

    def all_issue_clusters(self) -> dict[int, issue_model.IssueCluster]:
        return self._clusters.all()

    def issue_clusters_since(self, watermark: str | None
                             ) -> tuple[dict[int, issue_model.IssueCluster], str | None]:
        return self._clusters.since(watermark)

    def create_issue_cluster(self, cid: int, title: str, *, subsystem: str | None = None,
                             members: list[int] | None = None) -> issue_model.IssueCluster:
        """Create + persist a new issue-cluster (empty members unless given) and
        return it bound. Members are wired via IssueCluster.set_members so each
        member's backref is set."""
        from issue_triage import issue_model
        rec = {"id": int(cid), "title": title, "subsystem": subsystem,
               "members": [], "canonical": None, "needs_review": False,
               "checked_at": storekit.now()}
        self._clusters.save(rec)
        cl = issue_model.IssueCluster(self, rec)
        if members:
            cl.set_members(members)
        return cl

    # -- Runs ledger --------------------------------------------------------
    def append_run(self, record: dict, *, stamp: bool = True) -> None:
        """Append one ledger record, validated: it must parse as one of the
        ledger's two shapes (storekit.parse_run) or the append raises. The
        record names this machine as its `host` unless `stamp` is False, which
        an import of rows another machine wrote passes."""
        from sqlalchemy import insert
        if stamp:
            record = storekit.stamp_host(record)
        storekit.parse_run(record)
        storekit.assert_writable(self.engine)
        with self.engine.begin() as conn:
            conn.execute(insert(schema.runs).values(
                kind="issue", data=record, ts=record.get("ts") or storekit.now()))

    def runs(self) -> list[storekit.RunRecord]:
        """The issue ledger's records, typed (PhaseRun | StoreEdit), oldest first."""
        from sqlalchemy import select
        with self.engine.connect() as conn:
            rows = conn.execute(
                select(schema.runs.c.data)
                .where(schema.runs.c.kind == "issue")
                .order_by(schema.runs.c.rowid)).all()
        return [storekit.parse_run(r[0]) for r in rows]

    def runs_after(self, rowid: int | None,
                   held: Iterable[int] = ()) -> list[storekit.LedgerRow[storekit.RunRecord]]:
        """The issue ledger's rows past `rowid` (all when None), oldest first,
        without the rowids in `held` (storekit.ledger_after)."""
        return storekit.ledger_after(self.engine, "issue", rowid, held)
