"""Canonical pipeline store — the ONLY accessor for pipeline/store/.

One SQL row per PR (facts, each section stamped with checked_at +
against_head_sha), one per cluster (membership + analysis + outcome), and a
`runs` table ledger. Everything validates on write so reads never need
defensive parsing. Markdown is generated FROM this store (views.py) and
never parsed back.
"""
from __future__ import annotations

import re
import threading
from collections.abc import Generator, Iterable
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, TypedDict, cast

from pipeline import gates
from pipeline import profile
from pipeline import progress
from pipeline import reviewers
from pipeline import schema
from pipeline import settings
from pipeline import storekit
from pipeline import wire
from pipeline.storekit import Collection, ValidationError

if TYPE_CHECKING:
    from typing import Any

    from sqlalchemy import Select
    from sqlalchemy.engine import Row
    from sqlalchemy.sql.elements import ColumnElement

    from pipeline import model

DEFAULT_ROOT = Path(__file__).resolve().parent / "store"

DISPOSITIONS = {"merge", "request-changes", "close-dup", "close-fixed", "close-wontfix", "close-stale",
                "needs-human"}
OUTCOMES = {"merge-ready", "awaiting-authors", "needs-first-party-work", "close-out", "blocked-on-decision"}
SECURITY_VERDICTS = {"GREEN", "YELLOW", "RED"}
# out-of-scope: a scope rule closes it; product-call: a maintainer decides.
FIT_VERDICTS = {"fits", "out-of-scope", "product-call"}
DRIFT_STATES = {"applicable", "already-fixed", "conflicts"}
PR_STATES = {"open", "closed", "merged"}
THREAT_VERDICTS = {"malicious", "suspicious", "clear"}
GREPTILE_SEVERITIES = ("defects", "nits", "clean")
GREPTILE_FINDING_CLASSES = ("substantive", "nitpick")
# The sandbox tiers a base image can be built at: 0 ships the scrubbed clone, 1
# additionally bakes main's pinned dependencies in via an offline install. Both
# run with no egress; the tier names which image, and is a property of it.
VERIFY_TIERS = {0, 1}

# The lifecycle of an operator-queued sandbox verification (the verify_request
# section): queued in the app, picked up and run by the verify worker,
# parked as waiting-for-base while the runner has no usable pinned base, or
# re-queued `queued` with an attempt count after a transient failure (the
# worker retries both, bounded), and finished as done / error / cancelled.
# Terminal states stay on the record so the app can show what happened;
# re-queueing replaces the section.
VERIFY_REQUEST_STATUSES = {"queued", "running", "waiting-for-base", "done", "error",
                           "cancelled"}

# Why a verification request ended in `error` (or was transiently re-queued):
# the safety floor refused it, no usable pinned base exists on the runner, the
# PR's diff could not be fetched upstream, a headless agent failed, the sandbox
# infrastructure failed, the worker restarted mid-run, the run errored so no
# verdict is trusted (hold), or the orchestrator itself crashed.
VERIFY_ERROR_KINDS = {"refused-safety", "no-base", "fetch-error", "agent-failed",
                      "agent-unavailable", "sandbox-error", "base-lane", "interrupted",
                      "hold", "exception"}

# Who queued a verification request: the idle auto-hunter stamps its picks
# "auto", and "auto-resweep" on the lane that re-runs a concluded verification
# whose independent repro the harness broke; the app's operator path leaves the
# field unset.
VERIFY_REQUEST_SOURCES = {"operator", "auto", "auto-resweep"}

# The sources the hunter selected itself. The security-clearance precondition
# (the sandbox never runs code no adversarial review cleared), the autohunt
# run-ledger trigger, and the queue's operator-picks-first ordering all key on
# this rather than on any single spelling, so a new hunter lane is covered by
# each of them the moment it is added here.
AUTO_REQUEST_SOURCES = {"auto", "auto-resweep"}

# What an autofix request asks the fix worker to do on the PR's head branch:
# merge the base branch in so checks re-run against current base code, rebase
# onto current base behind a pinned lease to clear a conflict, have an agent
# author a change against a failing gate, or resolve a base merge's conflicts
# with agent-authored content parked for review.
FIX_ACTIONS = set(settings.FIX_ACTIONS)

# The lifecycle of a fix request: queued in any app, picked up and run by the
# fix worker, parked as awaiting-review with the authored diff for a human to
# approve, approved and pushed. `refused` covers a gate or preflight that
# blocked the push (nothing reached upstream); `failed` an action that errored.
# Terminal states stay on the record so the app can show what happened;
# re-queueing replaces the section.
FIX_REQUEST_STATUSES = {"queued", "running", "awaiting-review", "approved", "pushing",
                        "pushed", "refused", "failed", "cancelled"}

# Who queued a fix request: the idle auto-hunter stamps its picks "auto"; the
# app's operator path leaves the field unset.
FIX_REQUEST_SOURCES = {"operator", "auto", "objection"}

# every per-PR record section this code knows; an unknown section is preserved
# through save (with a stderr notice) so a checkout behind the store schema
# round-trips newer records without loss
PR_SECTIONS = ("meta", "signals", "reviews", "drift", "summary", "cluster", "analysis",
               "security", "issues", "threat", "greptile_review", "verify", "verify_request",
               "fix_request", "security_run", "design_run", "display", "responses",
               "response_ack", "author_return", "backing", "patch", "rebase_ask", "product_fit")


def run_claim_held_elsewhere(run: dict | None, *, host: str,
                                  stale_after: float) -> bool:
    """Whether `run`, a PR's `security_run` or `design_run` claim, is another
    host's live review: held by a different host and started within `stale_after` seconds.
    This host's own claim is a restart's leftover; one past its window is a
    dead machine's. Neither blocks a hunter."""
    run = run or {}
    holder = run.get("host")
    return (holder is not None and holder != host
            and not _older_than(run.get("started_at"), stale_after))


def run_failures(run: dict | None, head: str | None) -> int:
    """How many of a `security_run` or `design_run` claim's reviews failed at
    `head`. A released claim keeps the count until the head moves."""
    failures = (run or {}).get("failures") or {}
    return int(failures.get("count") or 0) if head and failures.get("head_sha") == head else 0


def _claimed(prior: dict | None, host: str) -> dict:
    run: dict = {"host": host, "started_at": storekit.now()}
    if (prior or {}).get("failures"):
        run["failures"] = (prior or {})["failures"]
    return run


def _released(run: dict, host: str, head: str | None, failed_at: str | None) -> dict | None:
    """What a released claim leaves: nothing, or its failure count at the PR's
    current `head`, one higher when the review failed at head `failed_at`."""
    failures = run.get("failures") if run_failures(run, head) else None
    if failed_at:
        failures = {"head_sha": failed_at, "count": run_failures(run, failed_at) + 1}
    return {"host": host, "failures": failures} if failures else None


def _older_than(stamp: object, seconds: float) -> bool:
    """Whether an ISO timestamp is further back than `seconds`. An absent or
    unparseable stamp reads as old: a claim that cannot say when it started is
    one nothing can wait on."""
    from datetime import datetime, timezone
    if not isinstance(stamp, str):
        return True
    try:
        at = datetime.fromisoformat(stamp)
    except ValueError:
        return True
    return (datetime.now(timezone.utc) - at).total_seconds() > seconds


def _mirror_pr(rec: dict) -> dict:
    """The prs table's convenience mirror columns. The disposition column mirrors
    the DERIVED disposition (model.Pr.disposition — the stored ANALYZE verdict
    plus any route current facts force on a merge pick). Every fact lives in this
    same row, so the derived value only changes on a row write and the column
    stays in step."""
    from pipeline import model
    row = schema.mirror_pr(rec)
    row["disposition"] = model.Pr(None, rec).disposition
    return row


def validate_pr(rec: dict) -> None:
    if not isinstance(rec.get("pr"), int):
        raise ValidationError("pr: required int")
    meta = rec.get("meta")
    if not isinstance(meta, dict):
        raise ValidationError("meta: required section")
    for field in ("title", "state", "head_sha"):
        if not meta.get(field):
            raise ValidationError(f"meta.{field}: required")
    if meta["state"] not in PR_STATES:
        raise ValidationError(f"meta.state: {meta['state']!r} not in {sorted(PR_STATES)}")
    for key in rec:
        if key != "pr" and key not in PR_SECTIONS:
            storekit.warn_unknown_section("prs", key)
    a = rec.get("analysis")
    if a:
        if a.get("disposition") not in DISPOSITIONS:
            raise ValidationError(f"analysis.disposition: {a.get('disposition')!r} not in {sorted(DISPOSITIONS)}")
        if a["disposition"] == "close-dup" and not a.get("canonical"):
            raise ValidationError("analysis.canonical: required for close-dup")
        if a.get("upstream_pr") is not None and not isinstance(a.get("upstream_pr"), int):
            raise ValidationError("analysis.upstream_pr: must be int")
        if a.get("concerns") is not None:
            errs = gates.concern_errors(a["concerns"])
            if errs:
                raise ValidationError(f"analysis.{errs[0]}")
        if a.get("scope_rule") is not None and not isinstance(a["scope_rule"], str):
            raise ValidationError("analysis.scope_rule: must be a string")
        trips = a.get("sanity_trips")
        if trips is not None and (not isinstance(trips, list)
                                  or not all(isinstance(t, str) for t in trips)):
            raise ValidationError("analysis.sanity_trips: must be a list of strings")
    cl = rec.get("cluster")
    if cl is not None:
        if "id" in cl:
            raise ValidationError("cluster.id: removed — use cluster.ids (list of ints)")
        ids = cl.get("ids", [])
        if not isinstance(ids, list) or not all(isinstance(i, int) for i in ids):
            raise ValidationError("cluster.ids: must be a list of ints")
    if a and a.get("from_cluster") is not None and not isinstance(a.get("from_cluster"), int):
        raise ValidationError("analysis.from_cluster: must be int")
    fit = rec.get("product_fit")
    if fit and fit.get("verdict") not in FIT_VERDICTS:
        raise ValidationError(
            f"product_fit.verdict: {fit.get('verdict')!r} not in {sorted(FIT_VERDICTS)}")
    s = rec.get("security")
    if s and s.get("verdict") not in SECURITY_VERDICTS:
        raise ValidationError(f"security.verdict: {s.get('verdict')!r} not in {sorted(SECURITY_VERDICTS)}")
    v = rec.get("verify")
    if v:
        if v.get("outcome") is not None and v["outcome"] not in gates.VERIFY_OUTCOMES:
            raise ValidationError(
                f"verify.outcome: {v.get('outcome')!r} not in {sorted(gates.VERIFY_OUTCOMES)}")
        if not v.get("against_base_sha"):
            raise ValidationError("verify.against_base_sha: required")
        signals = v.get("signals")
        blind = signals.get("blind_adequacy") if isinstance(signals, dict) else None
        if isinstance(blind, dict):
            rr = blind.get("repro_rejected")
            if rr is not None and not isinstance(rr, str):
                raise ValidationError(
                    "verify.signals.blind_adequacy.repro_rejected: must be a string")
    vr = rec.get("verify_request")
    if vr:
        if vr.get("status") not in VERIFY_REQUEST_STATUSES:
            raise ValidationError(
                f"verify_request.status: {vr.get('status')!r} not in "
                f"{sorted(VERIFY_REQUEST_STATUSES)}")
        if vr.get("error_kind") is not None and vr["error_kind"] not in VERIFY_ERROR_KINDS:
            raise ValidationError(
                f"verify_request.error_kind: {vr.get('error_kind')!r} not in "
                f"{sorted(VERIFY_ERROR_KINDS)}")
        if vr.get("source") is not None and vr["source"] not in VERIFY_REQUEST_SOURCES:
            raise ValidationError(
                f"verify_request.source: {vr.get('source')!r} not in "
                f"{sorted(VERIFY_REQUEST_SOURCES)}")
    fr = rec.get("fix_request")
    if fr:
        if fr.get("status") not in FIX_REQUEST_STATUSES:
            raise ValidationError(
                f"fix_request.status: {fr.get('status')!r} not in "
                f"{sorted(FIX_REQUEST_STATUSES)}")
        if fr.get("action") not in FIX_ACTIONS:
            raise ValidationError(
                f"fix_request.action: {fr.get('action')!r} not in {sorted(FIX_ACTIONS)}")
        if fr.get("source") is not None and fr["source"] not in FIX_REQUEST_SOURCES:
            raise ValidationError(
                f"fix_request.source: {fr.get('source')!r} not in "
                f"{sorted(FIX_REQUEST_SOURCES)}")
    sr = rec.get("security_run")
    if sr and not sr.get("host"):
        raise ValidationError("security_run.host: required")
    dr = rec.get("design_run")
    if dr and not dr.get("host"):
        raise ValidationError("design_run.host: required")
    d = rec.get("drift")
    if d and d.get("state") not in DRIFT_STATES:
        raise ValidationError(f"drift.state: {d.get('state')!r} not in {sorted(DRIFT_STATES)}")
    t = rec.get("threat")
    if t and t.get("verdict") not in THREAT_VERDICTS:
        raise ValidationError(f"threat.verdict: {t.get('verdict')!r} not in {sorted(THREAT_VERDICTS)}")
    pa = rec.get("patch")
    if pa and not (isinstance(pa.get("id"), str) and isinstance(pa.get("same_as"), list)
                   and all(isinstance(s, str) for s in pa["same_as"])):
        raise ValidationError("patch: needs id (a string) and same_as (a list of head SHAs)")
    gr = rec.get("greptile_review")
    if gr:
        if gr.get("severity") not in GREPTILE_SEVERITIES:
            raise ValidationError(
                f"greptile_review.severity: {gr.get('severity')!r} not in {sorted(GREPTILE_SEVERITIES)}")
        findings = gr.get("findings", [])
        if not isinstance(findings, list) or not all(isinstance(f, dict) for f in findings):
            raise ValidationError("greptile_review.findings: must be a list of dicts")
        for f in findings:
            if f.get("class") not in GREPTILE_FINDING_CLASSES:
                raise ValidationError(
                    f"greptile_review.findings[].class: {f.get('class')!r} not in "
                    f"{sorted(GREPTILE_FINDING_CLASSES)}")
    dp = rec.get("display")
    if dp and not (isinstance(dp.get("problem"), str) and isinstance(dp.get("fix"), str)
                   and isinstance(dp.get("how"), list)):
        raise ValidationError("display: needs problem, fix (strings) and how (a list)")
    rv = rec.get("reviews")
    if rv:
        for rid, entry in rv.items():
            if rid not in reviewers.REVIEWERS:
                continue
            if not isinstance(entry, dict) or entry.get("kind") not in reviewers.KINDS:
                raise ValidationError(
                    f"reviews.{rid}.kind: {(entry or {}).get('kind') if isinstance(entry, dict) else entry!r} "
                    f"not in {list(reviewers.KINDS)}")
            for field_name in ("findings", "checks"):
                val = entry.get(field_name, [])
                if not isinstance(val, list) or not all(isinstance(x, dict) for x in val):
                    raise ValidationError(f"reviews.{rid}.{field_name}: must be a list of dicts")


def validate_cluster(rec: dict) -> None:
    if not isinstance(rec.get("id"), int):
        raise ValidationError("id: required int")
    if not rec.get("root_problem"):
        raise ValidationError("root_problem: required")
    if not isinstance(rec.get("prs"), list):
        raise ValidationError("prs: required list")
    if "outcome" in rec and rec["outcome"] is not None and rec["outcome"] not in OUTCOMES:
        raise ValidationError(f"outcome: {rec['outcome']!r} not in {sorted(OUTCOMES)}")
    if rec.get("rationale_summary") is not None and not isinstance(rec["rationale_summary"], str):
        raise ValidationError("rationale_summary: must be str or null")
    if "deleted" in rec and not isinstance(rec["deleted"], bool):
        raise ValidationError("deleted: must be bool")
    props = rec.get("proposals")
    if props is not None:
        if not isinstance(props, list):
            raise ValidationError("proposals: must be a list")
        for p in props:
            if not isinstance(p, dict) or not isinstance(p.get("pr"), int):
                raise ValidationError("proposals[]: each row needs an int pr")
            if p.get("disposition") not in DISPOSITIONS:
                raise ValidationError(
                    f"proposals[].disposition: {p.get('disposition')!r} not in {sorted(DISPOSITIONS)}")


# Serializes this process's capacity-row writes (Store._save_capacity_half_if_newer).
_CAPACITY_LOCK = threading.Lock()
# The same serialization for a Slack alert's claim on a local SQLite store.
_NOTIFY_LOCK = threading.Lock()
# And for a lease's claim and release.
_LEASE_LOCK = threading.Lock()

# PR records `pr_bodies` reads per statement.
PR_BODIES_BATCH = 200
# Diff bodies run to hundreds of KB each, so a diff read ships this many per query.
LOAD_DIFFS_BATCH = 100

# The light PR copy (`light_pr`): every reviewer's summary and a parked
# resolve's conflict diff cut to LIGHT_CLIP_CHARS, and each review finding's
# body cut to its first line. Those three are most of a record's size and only
# the detail view and the workers read them whole; every gate, digest and list
# filter reads the rest, or a finding's first line, or whether a summary exists.
LIGHT_CLIP_CHARS = 200
LIGHT_SECTIONS = ("reviews", "fix_request")
_FIRST_LINE = re.compile(r"[ \t\r\n\f\v]*[^\n]*")

# `light_pr` computed server-side, so the cut text never crosses the wire. The
# Python function re-applies the same cuts to what this returns (a no-op on
# text already cut) and marks them.
_PG_LIGHT_PR = r"""(
  ((prs.data #- '{meta,body}') - 'reviews' - 'fix_request')
  || CASE
       WHEN jsonb_typeof(prs.data->'reviews') = 'object' THEN jsonb_build_object('reviews', (
         SELECT coalesce(jsonb_object_agg(r.key, CASE
           WHEN jsonb_typeof(r.value) = 'object' THEN
             (r.value - 'summary' - 'findings')
             || CASE
                  WHEN jsonb_typeof(r.value->'summary') = 'string'
                    THEN jsonb_build_object('summary', left(r.value->>'summary', LIGHT_CLIP))
                  WHEN r.value->'summary' IS NOT NULL
                    THEN jsonb_build_object('summary', r.value->'summary')
                  ELSE '{}'::jsonb END
             || CASE
                  WHEN jsonb_typeof(r.value->'findings') = 'array'
                    THEN jsonb_build_object('findings', (
                      SELECT coalesce(jsonb_agg(CASE
                        WHEN jsonb_typeof(f.value->'body') = 'string'
                          THEN f.value || jsonb_build_object(
                            'body', substring(f.value->>'body' from '^[ \t\r\n\f\v]*[^\n]*'))
                        ELSE f.value END ORDER BY f.ord), '[]'::jsonb)
                      FROM jsonb_array_elements(r.value->'findings') WITH ORDINALITY AS f(value, ord)))
                  WHEN r.value->'findings' IS NOT NULL
                    THEN jsonb_build_object('findings', r.value->'findings')
                  ELSE '{}'::jsonb END
           ELSE r.value END), '{}'::jsonb)
         FROM jsonb_each(prs.data->'reviews') AS r))
       WHEN prs.data->'reviews' IS NOT NULL THEN jsonb_build_object('reviews', prs.data->'reviews')
       ELSE '{}'::jsonb END
  || CASE
       WHEN jsonb_typeof(prs.data #> '{fix_request,result,merge_diff}') = 'string'
         THEN jsonb_build_object('fix_request', jsonb_set(
           prs.data->'fix_request', '{result,merge_diff}',
           to_jsonb(left(prs.data #>> '{fix_request,result,merge_diff}', LIGHT_CLIP))))
       WHEN prs.data->'fix_request' IS NOT NULL
         THEN jsonb_build_object('fix_request', prs.data->'fix_request')
       ELSE '{}'::jsonb END
)""".replace("LIGHT_CLIP", str(LIGHT_CLIP_CHARS))


def _clip(text: str) -> storekit.Clipped:
    return storekit.Clipped(text[:LIGHT_CLIP_CHARS])


def light_pr(rec: dict) -> dict:
    """`rec` with the long text cut as LIGHT_CLIP_CHARS describes, every cut value
    a storekit.Clipped so the record cannot be saved. Sections it does not cut
    are shared with `rec`, not copied."""
    out = dict(rec)
    reviews = rec.get("reviews")
    if isinstance(reviews, dict):
        light_reviews: dict = {}
        for rid, entry in reviews.items():
            if not isinstance(entry, dict):
                light_reviews[rid] = entry
                continue
            entry = dict(entry)
            if isinstance(entry.get("summary"), str):
                entry["summary"] = _clip(entry["summary"])
            if isinstance(entry.get("findings"), list):
                entry["findings"] = [
                    {**f, "body": storekit.Clipped(_FIRST_LINE.match(f["body"]).group(0))}  # type: ignore[union-attr]
                    if isinstance(f, dict) and isinstance(f.get("body"), str) else f
                    for f in entry["findings"]]
            light_reviews[rid] = entry
        out["reviews"] = light_reviews
    fix = rec.get("fix_request")
    result = fix.get("result") if isinstance(fix, dict) else None
    if isinstance(fix, dict) and isinstance(result, dict) and isinstance(result.get("merge_diff"), str):
        out["fix_request"] = {**fix, "result": {**result, "merge_diff": _clip(result["merge_diff"])}}
    return out


class WorkerRegistries(TypedDict):
    """`Store.load_worker_registries`: each value as its own loader returns it."""
    verify_worker: dict
    fix_worker: dict
    issue_fix_worker: dict
    worker_health: dict
    verify_base: dict[str, wire.VerifyPin]
    machine_modes: dict[str, dict]


_EVIDENCE_META = ("id", "pr", "head_sha", "author", "captured_at", "complete", "data")


def _evidence_select() -> Select[*tuple[Any, ...]]:
    """A threat_evidence read of every column but the diff blobs."""
    from sqlalchemy import select
    t = schema.threat_evidence
    return select(*(t.c[name] for name in _EVIDENCE_META))


def _evidence_record(row: Row[*tuple[Any, ...]]) -> storekit.EvidenceRecord:
    return storekit.EvidenceRecord(id=int(row[0]), pr=int(row[1]), head_sha=row[2],
                                   author=row[3], captured_at=row[4],
                                   complete=bool(row[5]), data=row[6])


_VERDICT_META = ("id", "at", "reviewer", "subject_kind", "subject", "head_sha", "base_sha",
                 "prompt_sha", "model", "verdict", "data", "label")
SUBJECT_KINDS = ("pr", "issue", "replay")


def _verdict_record(row: Row[*tuple[Any, ...]]) -> storekit.VerdictRecord:
    return storekit.VerdictRecord(**dict(zip(_VERDICT_META, row, strict=True)))


class Store:
    def __init__(self, root: Path | str | None = None):
        self.root = Path(root) if root is not None else DEFAULT_ROOT
        self.root.mkdir(parents=True, exist_ok=True)
        self.engine = storekit.get_engine(storekit.resolve_url(root, DEFAULT_ROOT))
        # One connection for the whole construction: against a networked pooler the
        # connect handshake costs far more than the schema check and guard read that
        # run over it.
        with storekit.bound_session(self.engine):
            storekit.ensure_schema(self.engine)
            storekit.refresh_schema_guard(self.engine)
        self._prs: Collection[model.Pr] = Collection(
            self.engine, schema.prs, "pr", validate_pr, self._pr_view, _mirror_pr)
        self._clusters: Collection[model.Cluster] = Collection(
            self.engine, schema.clusters, "id", validate_cluster, self._cluster_view,
            schema.mirror_cluster)
        self._held_prs: tuple[dict[int, model.Pr], str | None] | None = None
        self._held_clusters: tuple[dict[int, model.Cluster], str | None] | None = None
        self._holding = False
        self._held_lock = threading.Lock()

    def _pr_view(self, rec: dict) -> model.Pr:
        from pipeline import model
        return model.Pr(self, rec)

    def _cluster_view(self, rec: dict) -> model.Cluster:
        from pipeline import model
        return model.Cluster(self, rec)

    @contextmanager
    def batch(self) -> Generator[None]:
        """Run a block of store operations over one reused connection instead of a
        fresh one per statement. Each write still commits in its own transaction —
        durable if interrupted — so this is a pure speed-up for a loop of per-record
        reads/writes against a networked pooler. Wrap any commit loop in it."""
        with storekit.bound_session(self.engine):
            yield

    # -- PRs ----------------------------------------------------------------
    def load_pr(self, n: int) -> model.Pr | None:
        return self._prs.load(n)

    def save_pr(self, rec) -> None:
        self._prs.save(rec)

    def save_prs_many(self, prs: list[model.Pr]) -> None:
        """Persist many PR records in one validated bulk UPSERT."""
        self._prs.save_many([pr.raw for pr in prs])

    def all_prs(self) -> dict[int, model.Pr]:
        """Every PR, with `meta.body` (the PR description — ~40% of the store and
        unused by the board, summarize, gates, and suggest) omitted from the bulk
        read. The detail and deep-search paths rehydrate it per-PR via
        `pr_bodies`; everything else never touches it. Inside `holding` the
        table is read once and each later call reads only the PRs written since."""
        if not self._holding:
            return self._prs.all(omit_paths=[("meta", "body")])
        with self._held_lock:
            prs, watermark = self._held_prs or ({}, None)
            delta, high = self.prs_since(watermark)
            prs = {**prs, **delta}
            self._held_prs = (prs, high or watermark)
            return dict(prs)

    @contextmanager
    def holding(self) -> Generator[None]:
        """Hold the corpus `all_prs` and `all_clusters` return for the block, so a
        multi-stage pass that re-reads it between stages ships each row once."""
        self._holding = True
        try:
            yield
        finally:
            self._holding = False
            self._held_prs = self._held_clusters = None

    def reconciled_prs(self, numbers: Iterable[int]) -> tuple[dict[int, model.Pr], str | None]:
        """Every PR stored open or in `numbers`, body omitted, plus the watermark
        `prs_since` continues from: what a full ingest reconciles its open
        listing against."""
        from sqlalchemy import or_
        c = schema.prs.c
        return self._prs.since(None, omit_paths=[("meta", "body")],
                               where=or_(c.state == "open", storekit.among(c.pr, numbers)))

    def prs_since(self, watermark: str | None) -> tuple[dict[int, model.Pr], str | None]:
        """PRs written at or after `watermark` (all when None), body omitted, plus
        the new watermark — the incremental refetch a cached reader runs to pick up
        only changed PRs. See storekit Collection.since."""
        return self._prs.since(watermark, omit_paths=[("meta", "body")])

    def prs_light(self) -> tuple[dict[int, model.Pr], dict[int, str | None], str | None]:
        """Every PR as its `light_pr` copy with `meta.body` omitted, each one's
        saved_at, and the watermark an incremental `prs_since` continues from.
        On Postgres the cuts happen server-side."""
        from sqlalchemy import literal_column, type_coerce
        data_col = schema.prs.c.data
        if self.engine.dialect.name == "postgresql":
            col = type_coerce(literal_column(_PG_LIGHT_PR), data_col.type)
        else:
            col = storekit.strip_json_paths(data_col, self.engine.dialect.name, [("meta", "body")])
        rows, high = self._prs.stamped_rows([col])
        prs = {r[0]: self._pr_view(light_pr(r[2])) for r in rows}
        return prs, {r[0]: r[1] for r in rows}, high

    def pr_long_text(self) -> dict[int, tuple[str | None, dict[str, object]]]:
        """Each PR's saved_at and its LIGHT_SECTIONS whole — what restores a
        `prs_light` copy (`unclip_pr`)."""
        data_col = schema.prs.c.data
        rows, _ = self._prs.stamped_rows([data_col[name] for name in LIGHT_SECTIONS])
        return {r[0]: (r[1], {name: r[2 + i] for i, name in enumerate(LIGHT_SECTIONS)})
                for r in rows}

    def unclip_pr(self, pr: model.Pr, sections: dict[str, object]) -> model.Pr:
        """A `prs_light` copy with its LIGHT_SECTIONS replaced by `sections`."""
        rec = {k: v for k, v in pr.raw.items() if k not in LIGHT_SECTIONS}
        rec.update({k: v for k, v in sections.items() if v is not None})
        return self._pr_view(rec)

    def pr_ids(self) -> set[int]:
        return self._prs.ids()

    def pr_records(self, prs: dict[int, model.Pr]) -> dict[int, dict]:
        """The raw records behind `prs`, for a snapshot cache to serialize."""
        return {n: pr.raw for n, pr in prs.items()}

    def pr_views(self, recs: dict[int, dict]) -> dict[int, model.Pr]:
        """Bound views over raw records a snapshot cache read back."""
        return {n: self._pr_view(rec) for n, rec in recs.items()}

    def prs_matching(self, path: tuple[str, ...], values: list[str]) -> dict[int, model.Pr]:
        """The PRs whose record holds one of `values` at `path` — e.g.
        `(("fix_request", "status"), ["running", "pushing"])` — filtered
        server-side. See storekit Collection.where_json."""
        return self._prs.where_json(path, values)

    def clusters_since(self, watermark: str | None
                       ) -> tuple[dict[int, model.Cluster], list[int], str | None]:
        """Clusters written at or after `watermark` (all when None), split into live
        records and the ids of soft-deleted (tombstoned) ones, plus the new
        watermark — the incremental refetch for cluster changes. The watermark
        covers tombstones too, so a cached reader drops a removed cluster once and
        then advances past it. A tombstone rides the same `saved_at` channel as any
        update, so a recluster's deletions reach every operator's snapshot."""
        views, hi = self._clusters.since(watermark)
        live: dict[int, model.Cluster] = {}
        deleted: list[int] = []
        for cid, c in views.items():
            if c.raw.get("deleted"):
                deleted.append(cid)
            else:
                live[cid] = c
        return live, deleted, hi

    def pr_states(self) -> dict[int, str]:
        """Every stored PR's current state, keyed by PR number. Reads the indexed
        `state` mirror column alone, so a caller that needs nothing else never
        pulls the JSON records."""
        from sqlalchemy import select

        def q(conn) -> list:
            return conn.execute(select(schema.prs.c.pr, schema.prs.c.state)).all()
        return {r[0]: r[1] for r in storekit.read_retrying(self.engine, q) if r[1]}

    def link_rows(self, states: Iterable[str] = ("open", "merged")) -> list[dict]:
        """Number, title, description, state and head of every PR in `states`
        — what the issue, alert and advisory linkers match on — projected
        server-side and read in pages."""
        c = schema.prs.c
        rows = self._prs.rows(
            [c.state, c.head_sha, c.data[("meta", "title")].as_string(),
             c.data[("meta", "body")].as_string()],
            where=c.state.in_(sorted(set(states))))
        return [{"number": r[0], "state": r[1], "head_sha": r[2],
                 "title": r[3] or "", "body": r[4] or ""} for r in rows]

    def pr_rows(self, paths: list[tuple[str, ...]], *, states: Iterable[str] | None = None,
                numbers: Iterable[int] | None = None) -> list[tuple[dict, list]]:
        """Each PR's compact row (pr, state, title, author, head_sha, updated_at)
        plus the JSON value at each of `paths` (None where the record has none),
        in number order. `states` keeps the PRs in one of those exact states and
        `numbers` those PRs; both filter, and the columns are projected,
        server-side, so a listing never ships the PR records."""
        from sqlalchemy import and_
        c = schema.prs.c
        where = []
        if states is not None:
            where.append(c.state.in_(sorted(set(states))))
        if numbers is not None:
            where.append(storekit.among(c.pr, numbers))
        rows = self._prs.rows(
            [c.state, c.data[("meta", "title")].as_string(),
             c.data[("meta", "author")].as_string(), c.head_sha, c.updated_at,
             *(c.data[p] for p in paths)],
            where=and_(*where) if where else None)
        return [({"pr": r[0], "state": r[1], "title": r[2], "author": r[3],
                  "head_sha": r[4], "updated_at": r[5]}, list(r[6:])) for r in rows]

    def pr_bodies(self, ns: list[int]) -> dict[int, str | None]:
        """The stored `meta.body` for each of `ns` — the field `all_prs` omits.
        Projects the body server-side and reads PR_BODIES_BATCH PRs at a time, so
        no one statement ships enough to reach a shared database's statement
        timeout (issue ingest asks for every linking PR at once). Reported batch
        by batch where `progress` reports store reads."""
        from sqlalchemy import select
        ids = [int(n) for n in ns]
        body = schema.prs.c.data[("meta", "body")].as_string()
        report = progress.store_read("prs", lambda: len(ids), verb="downloading descriptions of")
        out: dict[int, str | None] = {}
        for start in range(0, len(ids), PR_BODIES_BATCH):
            batch = ids[start:start + PR_BODIES_BATCH]

            def q(conn, batch: list[int] = batch) -> list:
                return conn.execute(
                    select(schema.prs.c.pr, body)
                    .where(schema.prs.c.pr.in_(batch))).all()
            out.update({r[0]: r[1] for r in storekit.read_retrying(self.engine, q)})
            if report is not None:
                report.advance(len(batch))
        if report is not None:
            report.finish()
        return out

    def edit_pr(self, n: int) -> model.Pr:
        """A typed, auto-saving handle for mutating PR `n`. Raises KeyError if the
        PR is not in the store."""
        return self._prs.edit(n)

    def create_pr(self, n: int, meta: dict) -> model.Pr:
        """Create + persist a new PR record from its meta section and return it
        bound. Mirrors create_cluster; the meta section carries checked_at but no
        against_head_sha (meta is the head, not stamped against it)."""
        from pipeline import model
        rec = {"pr": int(n), "meta": dict(meta, checked_at=storekit.now())}
        self._prs.save(rec)
        return model.Pr(self, rec)

    # -- Clusters -----------------------------------------------------------
    def load_cluster(self, cid: int) -> model.Cluster | None:
        """The cluster `cid`, or None when absent or soft-deleted — a tombstoned
        cluster reads as gone to every caller; only `clusters_since` surfaces it
        (as a deletion) and `reap_cluster_tombstones` sees the row."""
        c = self._clusters.load(cid)
        return None if c is not None and c.raw.get("deleted") else c

    def save_cluster(self, rec) -> None:
        self._clusters.save(rec)

    def edit_cluster(self, cid: int) -> model.Cluster:
        """A typed, auto-saving handle for mutating cluster `cid`. Raises KeyError if
        the cluster is not in the store."""
        return self._clusters.edit(cid)

    def create_cluster(self, cid: int, root_problem: str,
                       *, outcome: str | None = None) -> model.Cluster:
        """Create + persist a new cluster record (empty prs) and return it bound.
        Members are wired separately via Cluster.set_members."""
        from pipeline import model
        rec = {"id": int(cid), "root_problem": root_problem, "prs": [],
               "outcome": outcome, "checked_at": storekit.now()}
        self._clusters.save(rec)
        return model.Cluster(self, rec)

    def delete_cluster(self, cid: int) -> None:
        """Soft-delete: tombstone the cluster (mark deleted, which bumps its
        saved_at) so the removal rides the `clusters_since` watermark every app
        polls and reaches each operator's snapshot without a server bounce. The row
        is hard-removed later by reap_cluster_tombstones. No-op if the cluster is
        absent or already tombstoned."""
        c = self._clusters.load(cid)
        if c is None or c.raw.get("deleted"):
            return
        rec = c.raw
        rec["deleted"] = True
        self._clusters.save(rec)

    def reap_cluster_tombstones(self, older_than_seconds: int = 3600) -> int:
        """Hard-delete tombstones whose soft-delete is older than
        `older_than_seconds`, returning how many were reaped. Out-of-band cleanup:
        the cutoff is vast next to the ~10s freshen poll, so every watermark reader
        has long since observed the removal (and a reader that was down rebuilds
        from the live rows on its next cold load, never needing the tombstone)."""
        from datetime import datetime, timedelta, timezone

        from sqlalchemy import delete as sa_delete
        cutoff = (datetime.now(timezone.utc) - timedelta(seconds=older_than_seconds)
                  ).isoformat(timespec="microseconds")
        with self.engine.begin() as conn:
            res = conn.execute(sa_delete(schema.clusters).where(
                schema.clusters.c.deleted.is_(True), schema.clusters.c.saved_at < cutoff))
        return res.rowcount or 0

    def all_clusters(self) -> dict[int, model.Cluster]:
        """Every live cluster, keyed by id; tombstoned rows awaiting reaping are
        skipped, so every consumer sees only real clusters. Held like `all_prs`
        inside `holding`."""
        if not self._holding:
            return {cid: c for cid, c in self._clusters.all().items()
                    if not c.raw.get("deleted")}
        with self._held_lock:
            clusters, watermark = self._held_clusters or ({}, None)
            live, deleted, high = self.clusters_since(watermark)
            clusters = {cid: c for cid, c in {**clusters, **live}.items()
                        if cid not in deleted}
            self._held_clusters = (clusters, high or watermark)
            return dict(clusters)

    # -- Runs ledger ----------------------------------------------------------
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
                kind="pr", data=record, ts=record.get("ts") or storekit.now()))

    def runs(self, limit: int | None = None, since: str | None = None,
             phase: str | None = None,
             prs: Iterable[int] | None = None) -> list[storekit.RunRecord]:
        """The run-ledger records, typed (PhaseRun | StoreEdit), oldest first.
        With `limit` omitted, every record; with `limit` given, only the last
        `limit` records — read newest-first with a bounded query, then
        reversed back to insertion order before returning. `since` filters to
        records inserted at or after that ISO instant, against the ledger's
        indexed `ts` column — cheap regardless of the ledger's total size —
        and composes with `limit`. `phase` keeps only that phase's records,
        filtered server-side, so a caller after one phase never ships the rest;
        `prs` likewise keeps only records naming one of those PRs."""
        from sqlalchemy import select
        query = select(schema.runs.c.data).where(schema.runs.c.kind == "pr")
        if prs is not None:
            query = query.where(schema.runs.c.data["pr"].as_integer().in_(sorted(set(prs))))
        if since is not None:
            query = query.where(schema.runs.c.ts >= since)
        if phase is not None:
            query = query.where(schema.runs.c.data["phase"].as_string() == phase)
        if limit is None:
            query = query.order_by(schema.runs.c.rowid)
            with self.engine.connect() as conn:
                rows = conn.execute(query).all()
            return [storekit.parse_run(r[0]) for r in rows]
        query = query.order_by(schema.runs.c.rowid.desc()).limit(limit)
        with self.engine.connect() as conn:
            rows = conn.execute(query).all()
        return [storekit.parse_run(r[0]) for r in reversed(rows)]

    def runs_after(self, rowid: int | None,
                   held: Iterable[int] = ()) -> list[storekit.LedgerRow[storekit.RunRecord]]:
        """The ledger's rows past `rowid` (all when None), oldest first, without
        the rowids in `held` (storekit.ledger_after)."""
        return storekit.ledger_after(self.engine, "pr", rowid, held)

    def latest_run(self, phase: str) -> storekit.RunRecord | None:
        """The newest ledger record of `phase`, read without the rest."""
        from sqlalchemy import select
        query = (select(schema.runs.c.data)
                 .where(schema.runs.c.kind == "pr")
                 .where(schema.runs.c.data["phase"].as_string() == phase)
                 .order_by(schema.runs.c.rowid.desc()).limit(1))
        with self.engine.connect() as conn:
            row = conn.execute(query).first()
        return None if row is None else storekit.parse_run(row[0])

    # -- Singleton registries (threats, action_items) -----------------------
    # Durable, cross-PR data: not head-stamped. Each registry is one row in the
    # `registries` table keyed by name; the JSON shape is unchanged.
    def _load_registry(self, name: str, default: dict) -> dict:
        from sqlalchemy import select
        with self.engine.connect() as conn:
            row = conn.execute(
                select(schema.registries.c.data)
                .where(schema.registries.c.name == name)).first()
        return row[0] if row is not None else default

    def _save_registry(self, name: str, data: dict) -> None:
        """Overwrite the registry row named `name` in one `INSERT … ON CONFLICT
        DO UPDATE`: several machines' heartbeats land on the same row at once,
        and a single atomic statement makes the loser's write a lost update the
        next tick rewrites, never a primary-key violation."""
        from sqlalchemy.dialects.postgresql import insert as pg_insert
        from sqlalchemy.dialects.sqlite import insert as sqlite_insert
        storekit.assert_writable(self.engine)
        ins = (pg_insert(schema.registries) if self.engine.dialect.name == "postgresql"
               else sqlite_insert(schema.registries))
        stmt = ins.values(name=name, data=data).on_conflict_do_update(
            index_elements=[schema.registries.c.name], set_={"data": data})
        with self.engine.begin() as conn:
            conn.execute(stmt)

    # -- AI capacity (pipeline/capacity.py) ----------------------------------
    # `ai_account:<key>` holds an account's policy, written only by the policy
    # endpoint; `ai_capacity:<key>` holds the newest reading and any pause,
    # written by every machine on the account. Each half of the capacity row
    # carries its own `at` and is replaced only by a newer one, under a row
    # lock, so machines reporting out of order never move it backwards.
    def load_ai_account(self, key: str) -> dict | None:
        return storekit._read_registry(self.engine, f"ai_account:{key}")

    def save_ai_account(self, key: str, data: dict) -> None:
        self._save_registry(f"ai_account:{key}", data)

    def load_capacity(self, key: str) -> dict:
        return storekit._read_registry(self.engine, f"ai_capacity:{key}") or {}

    def save_capacity_reading_if_newer(self, key: str, reading: dict) -> None:
        self._save_capacity_half_if_newer(key, "reading", reading)

    def save_capacity_pause_if_newer(self, key: str, pause: dict) -> None:
        self._save_capacity_half_if_newer(key, "pause", pause)

    def _save_capacity_half_if_newer(self, key: str, half: str, value: dict) -> None:
        from sqlalchemy import select, update
        from sqlalchemy.dialects.postgresql import insert as pg_insert
        from sqlalchemy.dialects.sqlite import insert as sqlite_insert
        storekit.assert_writable(self.engine)
        name = f"ai_capacity:{key}"
        reg = schema.registries
        ins = pg_insert(reg) if self.engine.dialect.name == "postgresql" else sqlite_insert(reg)
        # The row exists before it is locked, so two machines writing an
        # account's first reading serialize on it; the process lock does the
        # same for threads on a local SQLite store, whose transactions lock late.
        with _CAPACITY_LOCK, self.engine.begin() as conn:
            conn.execute(ins.values(name=name, data={}).on_conflict_do_nothing(
                index_elements=[reg.c.name]))
            row = conn.execute(select(reg.c.data).where(reg.c.name == name)
                               .with_for_update()).first()
            data = dict(row[0]) if row is not None and row[0] else {}
            held = storekit.parse_ts((data.get(half) or {}).get("at"))
            incoming = storekit.parse_ts(value.get("at"))
            if held is not None and (incoming is None or incoming <= held):
                return
            data[half] = value
            conn.execute(update(reg).where(reg.c.name == name).values(data=data))

    # -- Slack alerts (pipeline/notify.py) -----------------------------------
    # `notify:<key>` records one alert's delivery: `sending` while a machine
    # holds the claim, then `sent` or `failed`, with the tries spent. The row
    # exists before it is locked, so two machines claiming one alert serialize
    # on it and exactly one posts.
    def claim_notification(self, key: str, *, host: str, max_tries: int,
                           stale_after: float, now: datetime | None = None) -> bool:
        """Claim alert `key` for `host`: True for a new alert, one that failed
        fewer than `max_tries` times, or one left `sending` longer than
        `stale_after` seconds; False for one sent or held by a live claim."""
        from sqlalchemy import select, update
        from sqlalchemy.dialects.postgresql import insert as pg_insert
        from sqlalchemy.dialects.sqlite import insert as sqlite_insert
        storekit.assert_writable(self.engine)
        now = now or datetime.now(timezone.utc)
        name = f"notify:{key}"
        reg = schema.registries
        ins = pg_insert(reg) if self.engine.dialect.name == "postgresql" else sqlite_insert(reg)
        with _NOTIFY_LOCK, self.engine.begin() as conn:
            conn.execute(ins.values(name=name, data={}).on_conflict_do_nothing(
                index_elements=[reg.c.name]))
            row = conn.execute(select(reg.c.data).where(reg.c.name == name)
                               .with_for_update()).first()
            data = dict(row[0]) if row is not None and row[0] else {}
            status = data.get("status")
            tries = int(data.get("tries") or 0)
            if status == "sent" or tries >= max_tries:
                return False
            if status == "sending":
                age = storekit.seconds_since(data.get("at"), now)
                if age is not None and age < stale_after:
                    return False
            claimed = {"status": "sending", "host": host, "tries": tries + 1,
                       "at": now.isoformat()}
            conn.execute(update(reg).where(reg.c.name == name).values(data=claimed))
        return True

    def finish_notification(self, key: str, *, sent: bool) -> None:
        """Record how a claimed alert's post went."""
        data = dict(self._load_registry(f"notify:{key}", {}))
        data["status"] = "sent" if sent else "failed"
        self._save_registry(f"notify:{key}", data)

    # -- Leases --------------------------------------------------------------
    # `lease:<name>` names the one machine doing a job only one machine may do
    # at a time, and until when. The row exists before it is locked, so two
    # machines asking at once serialize on it and one of them holds it.
    def claim_lease(self, name: str, *, host: str, seconds: float,
                    now: datetime | None = None) -> bool:
        """Hold lease `name` for `host` for `seconds` from now: True when it
        was free, expired, or already `host`'s; False while another host holds
        it."""
        from sqlalchemy import select, update
        from sqlalchemy.dialects.postgresql import insert as pg_insert
        from sqlalchemy.dialects.sqlite import insert as sqlite_insert
        storekit.assert_writable(self.engine)
        now = now or datetime.now(timezone.utc)
        row_name = f"lease:{name}"
        reg = schema.registries
        ins = pg_insert(reg) if self.engine.dialect.name == "postgresql" else sqlite_insert(reg)
        with _LEASE_LOCK, self.engine.begin() as conn:
            conn.execute(ins.values(name=row_name, data={}).on_conflict_do_nothing(
                index_elements=[reg.c.name]))
            row = conn.execute(select(reg.c.data).where(reg.c.name == row_name)
                               .with_for_update()).first()
            data = dict(row[0]) if row is not None and row[0] else {}
            until = storekit.parse_ts(data.get("until"))
            if data.get("host") not in (None, host) and until is not None and until > now:
                return False
            conn.execute(update(reg).where(reg.c.name == row_name).values(data={
                "host": host, "until": (now + timedelta(seconds=seconds)).isoformat()}))
        return True

    def release_lease(self, name: str, *, host: str) -> None:
        """Give up lease `name` when `host` holds it."""
        from sqlalchemy import select, update
        storekit.assert_writable(self.engine)
        row_name = f"lease:{name}"
        reg = schema.registries
        with _LEASE_LOCK, self.engine.begin() as conn:
            row = conn.execute(select(reg.c.data).where(reg.c.name == row_name)
                               .with_for_update()).first()
            if row is not None and (row[0] or {}).get("host") == host:
                conn.execute(update(reg).where(reg.c.name == row_name).values(data={}))

    def append_agent_run(self, record: dict) -> None:
        """Append one agent run (`phase: agent:run`) to the agent ledger, a
        kind of its own so the PR ledger the app snapshots stays its size."""
        from sqlalchemy import insert
        storekit.parse_run(record)
        storekit.assert_writable(self.engine)
        with self.engine.begin() as conn:
            conn.execute(insert(schema.runs).values(
                kind="agent", data=record, ts=record.get("ts") or storekit.now()))

    def agent_runs(self, since: str) -> list[dict]:
        """The agent ledger's records inserted at or after `since`, oldest first."""
        from sqlalchemy import select
        query = (select(schema.runs.c.data).where(schema.runs.c.kind == "agent")
                 .where(schema.runs.c.ts >= since).order_by(schema.runs.c.rowid))
        with self.engine.connect() as conn:
            return [r[0] for r in conn.execute(query).all()]

    def agent_cost(self, since: str, by: str, *, until: str | None = None,
                   account: str | None = None,
                   unattended: bool = False) -> dict[str | None, float]:
        """The cost the CLI reports (`total_cost_usd`: the run priced at API
        rates, a real charge only on an API-key account) of the runs inserted at or after `since` (and at
        or before `until`), summed in the database per value of each record's
        `by` field ("lane", "host"): one row per group crosses the wire, never
        the runs themselves. `account` and `unattended` narrow the runs summed.
        A run with no reported cost adds nothing; a run without `by` sums
        under None."""
        from sqlalchemy import func, select
        data = schema.runs.c.data
        group = data[by].as_string().label("grp")
        query = (select(group, func.sum(data["cost_usd"].as_float()))
                 .where(schema.runs.c.kind == "agent")
                 .where(schema.runs.c.ts >= since))
        if until is not None:
            query = query.where(schema.runs.c.ts <= until)
        if account is not None:
            query = query.where(data["account"].as_string() == account)
        if unattended:
            query = query.where(data["unattended"].as_boolean())
        query = query.group_by(group)
        with self.engine.connect() as conn:
            return {k: float(v) for k, v in conn.execute(query).all() if v is not None}

    def capacity_cost(self, account: str, since: str) -> float:
        """Reported cost of `account`'s unattended agent runs since `since` —
        what an API-key account's daily budget is held to."""
        return sum(self.agent_cost(since, "lane", account=account, unattended=True).values())

    def load_reviewers(self) -> dict:
        """Each automated reviewer's latest observed activity over the open
        corpus — what `review_policy` auto-detection reads."""
        return self._load_registry("reviewers", {"seen": {}, "computed_at": None})

    def save_reviewers(self, registry: dict) -> None:
        self._save_registry("reviewers", registry)

    def load_threats(self) -> dict:
        return self._load_registry("threats", {"actors": {}, "incidents": []})

    def save_threats(self, registry: dict) -> None:
        if not isinstance(registry.get("actors"), dict):
            raise ValidationError("threats.actors: required dict")
        if not isinstance(registry.get("incidents"), list):
            raise ValidationError("threats.incidents: required list")
        self._save_registry("threats", registry)

    def load_action_items(self) -> dict:
        return self._load_registry("action_items", {"items": []})

    def save_action_items(self, registry: dict) -> None:
        if not isinstance(registry.get("items"), list):
            raise ValidationError("action_items.items: required list")
        self._save_registry("action_items", registry)

    def set_pr_section(self, n: int, name: str, value: dict | None) -> bool:
        """Replace PR `n`'s `name` section (None removes it), keeping every other
        section as stored. False when the PR is not in the store."""
        return self._prs.set_section(n, name, value)

    def load_live_sweep(self) -> dict:
        """When the app's live sweep last ran (`{swept_at}`), shared across
        operators — one operator's sweep tells every app how fresh the live
        state is, and gates the launch-time re-sweep (PROSPECTOR_LIVE_TTL_MIN)."""
        return self._load_registry("live_sweep", {"swept_at": None})

    def save_live_sweep(self, registry: dict) -> None:
        self._save_registry("live_sweep", registry)

    # -- Shared diff cache ---------------------------------------------------
    # One row per fetched PR head (`diffs` table): the capped diff text keyed
    # by the head SHA it was taken at. A head's diff never changes, so rows are
    # immutable — writes insert absent heads and leave existing ones untouched,
    # and reads need no staleness check. diff_cache.py is the one writer and
    # owns the size cap; these accessors own the rows.
    def load_diff(self, head_sha: str) -> str | None:
        """The cached diff body for `head_sha`, or None when never uploaded."""
        from sqlalchemy import select
        def q(conn) -> tuple | None:
            return conn.execute(
                select(schema.diffs.c.body)
                .where(schema.diffs.c.head_sha == head_sha)).first()
        row = storekit.read_retrying(self.engine, q)
        return None if row is None else row[0]

    def load_diffs(self, head_shas: list[str],
                   containing: list[str] | None = None) -> dict[str, str]:
        """The cached diff bodies present for `head_shas`, LOAD_DIFFS_BATCH heads
        per query — absent heads are simply missing from the result. With
        `containing`, only the diffs whose text includes one of those strings,
        matched server-side so no other diff ships. Reported batch by batch where
        `progress` reports store reads."""
        from sqlalchemy import or_, select
        heads = list(dict.fromkeys(head_shas))
        report = progress.store_read("diffs", lambda: len(heads),
                                     verb="searching" if containing else "downloading")
        out: dict[str, str] = {}
        for start in range(0, len(heads), LOAD_DIFFS_BATCH):
            batch = heads[start:start + LOAD_DIFFS_BATCH]

            def q(conn, batch: list[str] = batch) -> list:
                stmt = (select(schema.diffs.c.head_sha, schema.diffs.c.body)
                        .where(schema.diffs.c.head_sha.in_(batch)))
                if containing:
                    stmt = stmt.where(or_(*(schema.diffs.c.body.contains(text, autoescape=True)
                                            for text in containing)))
                return conn.execute(stmt).all()
            out.update({r[0]: r[1] for r in storekit.read_retrying(self.engine, q)})
            if report is not None:
                report.advance(len(batch))
        if report is not None:
            report.finish()
        return out

    def diff_heads(self, pr: int) -> list[tuple[str, str | None]]:
        """The heads of PR `pr` the shared diff cache holds, as (head_sha,
        fetched_at), newest fetch first."""
        from sqlalchemy import select
        t = schema.diffs
        stmt = (select(t.c.head_sha, t.c.fetched_at).where(t.c.pr == pr)
                .order_by(t.c.fetched_at.desc()))
        rows = storekit.read_retrying(self.engine, lambda conn: conn.execute(stmt).all())
        return [(r[0], r[1]) for r in rows]

    def save_diffs_many(self, rows: list[tuple[str, int | None, str]]) -> None:
        """Insert `(head_sha, pr, body)` rows for heads absent from the table;
        an existing head is left untouched. Validated; one statement per call."""
        from sqlalchemy.dialects.postgresql import insert as pg_insert
        from sqlalchemy.dialects.sqlite import insert as sqlite_insert
        storekit.assert_writable(self.engine)
        seen: set[str] = set()
        values: list[dict] = []
        for head_sha, pr, body in rows:
            if not head_sha or not isinstance(head_sha, str):
                raise ValidationError("diffs.head_sha: required str")
            if not body or not isinstance(body, str):
                raise ValidationError("diffs.body: required str")
            if head_sha in seen:
                continue
            seen.add(head_sha)
            values.append({"head_sha": head_sha, "pr": pr, "body": body,
                           "fetched_at": storekit.now()})
        if not values:
            return
        ins = (pg_insert(schema.diffs) if self.engine.dialect.name == "postgresql"
               else sqlite_insert(schema.diffs))
        stmt = ins.values(values).on_conflict_do_nothing(
            index_elements=[schema.diffs.c.head_sha])
        with self.engine.begin() as conn:
            conn.execute(stmt)

    # -- Threat evidence -----------------------------------------------------
    # One row per capture of a head the threat scan flagged malicious
    # (`threat_evidence` table; pipeline/threat_evidence.py is the writer). Rows
    # are insert-only: there is no update or delete accessor.
    def append_threat_evidence(self, *, pr: int, head_sha: str, author: str | None,
                               captured_at: str, complete: bool, data: dict,
                               diff_gz: bytes | None, prior_gz: bytes | None) -> int:
        """Insert one capture and return its id. Validated."""
        from sqlalchemy import insert
        if not isinstance(pr, int) or isinstance(pr, bool):
            raise ValidationError("threat_evidence.pr: required int")
        if not head_sha or not isinstance(head_sha, str):
            raise ValidationError("threat_evidence.head_sha: required str")
        if not captured_at or not isinstance(captured_at, str):
            raise ValidationError("threat_evidence.captured_at: required str")
        if not isinstance(data, dict):
            raise ValidationError("threat_evidence.data: required dict")
        for name, blob in (("diff_gz", diff_gz), ("prior_gz", prior_gz)):
            if blob is not None and not isinstance(blob, bytes):
                raise ValidationError(f"threat_evidence.{name}: bytes or None")
        storekit.assert_writable(self.engine)
        with self.engine.begin() as conn:
            return int(conn.execute(insert(schema.threat_evidence).values(
                pr=pr, head_sha=head_sha, author=author, captured_at=captured_at,
                complete=bool(complete), data=data, diff_gz=diff_gz, prior_gz=prior_gz,
            ).returning(schema.threat_evidence.c.id)).scalar_one())

    def threat_evidence(self, *, pr: int | None = None,
                        author: str | None = None) -> list[storekit.EvidenceRecord]:
        """Captures, newest first, without their blobs; `pr` and `author` filter."""
        stmt = _evidence_select()
        t = schema.threat_evidence
        if pr is not None:
            stmt = stmt.where(t.c.pr == pr)
        if author is not None:
            stmt = stmt.where(t.c.author == author)
        stmt = stmt.order_by(t.c.captured_at.desc(), t.c.id.desc())
        rows = storekit.read_retrying(self.engine, lambda conn: conn.execute(stmt).all())
        return [_evidence_record(r) for r in rows]

    def threat_evidence_heads(self) -> set[tuple[int, str]]:
        """The (pr, head_sha) pairs that have a complete capture."""
        from sqlalchemy import select
        t = schema.threat_evidence
        stmt = select(t.c.pr, t.c.head_sha).where(t.c.complete.is_(True))
        rows = storekit.read_retrying(self.engine, lambda conn: conn.execute(stmt).all())
        return {(int(r[0]), r[1]) for r in rows}

    def threat_evidence_record(self, capture_id: int) -> storekit.EvidenceRecord | None:
        stmt = _evidence_select().where(schema.threat_evidence.c.id == capture_id)
        row = storekit.read_retrying(self.engine, lambda conn: conn.execute(stmt).first())
        return None if row is None else _evidence_record(row)

    def threat_evidence_blobs(self, capture_id: int) -> storekit.EvidenceBlobs | None:
        from sqlalchemy import select
        t = schema.threat_evidence
        stmt = select(t.c.diff_gz, t.c.prior_gz).where(t.c.id == capture_id)
        row = storekit.read_retrying(self.engine, lambda conn: conn.execute(stmt).first())
        return None if row is None else storekit.EvidenceBlobs(diff_gz=row[0], prior_gz=row[1])

    # -- Review verdicts ------------------------------------------------------
    # One row per run of a Prospector-run reviewer (`review_verdicts` table;
    # pipeline/verdict_log.py is the writer).
    def append_review_verdict(self, *, at: str, reviewer: str, subject_kind: str, subject: int,
                              head_sha: str | None, base_sha: str | None, prompt_sha: str,
                              model: str, verdict: str, data: dict,
                              inputs_gz: bytes | None) -> int:
        """Insert one run and return its id. Validated."""
        from sqlalchemy import insert
        if subject_kind not in SUBJECT_KINDS:
            raise ValidationError(f"review_verdicts.subject_kind: one of {SUBJECT_KINDS}")
        if not isinstance(subject, int) or isinstance(subject, bool):
            raise ValidationError("review_verdicts.subject: required int")
        for name, value in (("at", at), ("reviewer", reviewer), ("prompt_sha", prompt_sha),
                            ("model", model), ("verdict", verdict)):
            if not value or not isinstance(value, str):
                raise ValidationError(f"review_verdicts.{name}: required str")
        if not isinstance(data, dict):
            raise ValidationError("review_verdicts.data: required dict")
        if inputs_gz is not None and not isinstance(inputs_gz, bytes):
            raise ValidationError("review_verdicts.inputs_gz: bytes or None")
        storekit.assert_writable(self.engine)
        with self.engine.begin() as conn:
            return int(conn.execute(insert(schema.review_verdicts).values(
                at=at, reviewer=reviewer, subject_kind=subject_kind, subject=subject,
                head_sha=head_sha, base_sha=base_sha, prompt_sha=prompt_sha, model=model,
                verdict=verdict, data=data, inputs_gz=inputs_gz,
            ).returning(schema.review_verdicts.c.id)).scalar_one())

    def review_verdicts(self, *, reviewer: str | None = None, subject_kind: str | None = None,
                        subject: int | None = None, since: str | None = None,
                        labeled: bool | None = None) -> list[storekit.VerdictRecord]:
        """Runs, newest first, without their inputs; each argument filters."""
        from sqlalchemy import select
        t = schema.review_verdicts
        stmt = select(*(t.c[name] for name in _VERDICT_META))
        if reviewer is not None:
            stmt = stmt.where(t.c.reviewer == reviewer)
        if subject_kind is not None:
            stmt = stmt.where(t.c.subject_kind == subject_kind)
        if subject is not None:
            stmt = stmt.where(t.c.subject == subject)
        if since is not None:
            stmt = stmt.where(t.c.at >= since)
        if labeled is not None:
            stmt = stmt.where(t.c.label.is_not(None) if labeled else t.c.label.is_(None))
        stmt = stmt.order_by(t.c.at.desc(), t.c.id.desc())
        rows = storekit.read_retrying(self.engine, lambda conn: conn.execute(stmt).all())
        return [_verdict_record(r) for r in rows]

    def review_verdict(self, verdict_id: int) -> storekit.VerdictRecord | None:
        from sqlalchemy import select
        t = schema.review_verdicts
        stmt = select(*(t.c[name] for name in _VERDICT_META)).where(t.c.id == verdict_id)
        row = storekit.read_retrying(self.engine, lambda conn: conn.execute(stmt).first())
        return None if row is None else _verdict_record(row)

    def set_review_verdict_label(self, verdict_id: int, label: dict) -> bool:
        """Set a run's label, the table's one mutable field; True when the row exists."""
        from sqlalchemy import update
        if not isinstance(label, dict):
            raise ValidationError("review_verdicts.label: required dict")
        storekit.assert_writable(self.engine)
        t = schema.review_verdicts
        with self.engine.begin() as conn:
            done = conn.execute(update(t).where(t.c.id == verdict_id).values(label=label))
        return done.rowcount == 1

    def clear_review_verdict_inputs(self, before: str) -> int:
        """Drop the inputs of unlabeled runs older than `before`; how many."""
        from sqlalchemy import update
        storekit.assert_writable(self.engine)
        t = schema.review_verdicts
        with self.engine.begin() as conn:
            done = conn.execute(update(t).where(
                t.c.at < before, t.c.label.is_(None), t.c.inputs_gz.is_not(None),
            ).values(inputs_gz=None))
        return done.rowcount

    def review_verdict_inputs(self, verdict_id: int) -> bytes | None:
        from sqlalchemy import select
        t = schema.review_verdicts
        stmt = select(t.c.inputs_gz).where(t.c.id == verdict_id)
        row = storekit.read_retrying(self.engine, lambda conn: conn.execute(stmt).first())
        return None if row is None else row[0]

    def load_author_baseline(self) -> dict:
        """Per-author PR counts for PRs closed/merged before our first ingest —
        the ones absent from the store. Captured once by `pipeline.authors` and
        summed with the live store group-by to form the author leaderboard (#453)."""
        return self._load_registry("author_baseline", {"authors": {}, "materialized_at": None})

    def save_author_baseline(self, registry: dict) -> None:
        if not isinstance(registry.get("authors"), dict):
            raise ValidationError("author_baseline.authors: required dict")
        self._save_registry("author_baseline", registry)

    # One machine's absent pin.
    _NO_PIN: wire.VerifyPin = {"base_sha": None, "tier": None, "pinned_at": None}

    def load_verify_base_hosts(self) -> dict[str, wire.VerifyPin]:
        """Every machine's pinned base, keyed by hostname (`{<hostname>:
        {base_sha, tier, pinned_at, ...}}`).

        A pin names a Docker image and a scrubbed clone on that machine's own
        disk, so each verification machine carries its own and tracks the
        default branch on its own daily cadence. Pins are never pruned: a
        machine that is merely offline still holds its artifacts.

        A record written flat (one machine's pin with no `hosts` key) reads as a
        single-entry map under the host that prepared it; that host name becomes
        the key and is dropped from the record."""
        return self._pins_by_host(self._load_registry("verify_base", {"hosts": {}}))

    @staticmethod
    def _pins_by_host(reg: dict) -> dict[str, wire.VerifyPin]:
        if "hosts" in reg:
            return cast(dict[str, wire.VerifyPin], reg["hosts"])
        host = reg.pop("prepared_on", None)
        return {str(host): cast(wire.VerifyPin, reg)} if host else {}

    def load_verify_base(self, host: str) -> wire.VerifyPin:
        """`host`'s pinned base, or the empty pin when that machine has none.
        verify_driver.prepare_base writes it; verify_pr reads the base SHA and
        tier back to name the image it boots."""
        return self.load_verify_base_hosts().get(
            host, cast(wire.VerifyPin, dict(self._NO_PIN)))

    def load_verify_worker(self) -> dict:
        """Sandbox verification-worker heartbeats, one record per host
        (`{hosts: {<hostname>: {host, pid, last_beat, schema, current_pr,
        current_reviews, autohunt, security_failed}}}`) — which machines'
        workers exist, when each last beat, the PR each is verifying (None when
        idle) and the PRs its review slots are reviewing, whether each idle
        auto-hunt is enabled, and each worker's this-process security-failure
        memory. Every worker merges its own record in each drain tick; any
        app reads the map to show which runners are online. An empty map
        means no worker has ever run against this store. A record written flat
        (a single host's heartbeat with no `hosts` key) reads as a
        single-entry map."""
        return self._beats_by_host(self._load_registry("verify_worker", {"hosts": {}}))

    @staticmethod
    def _beats_by_host(reg: dict) -> dict:
        if "hosts" in reg:
            return reg
        host = reg.get("host")
        return {"hosts": {str(host): reg}} if host else {"hosts": {}}

    # Heartbeat records that stop beating are pruned once this old — long past
    # every liveness window, so a decommissioned worker eventually leaves the map.
    _WORKER_PRUNE_SECONDS = 7 * 24 * 3600

    def _merge_beat(self, name: str, hosts: dict, record: dict) -> None:
        """Merge one host's heartbeat record into registry `name`, whose current
        `hosts` map the caller read, pruning entries stale past
        _WORKER_PRUNE_SECONDS. host and last_beat are required: a beat that
        names no machine or no time tells an app nothing about whether a runner
        is online. Each beat records the schema version its code writes, so
        another machine can tell a worker left behind by a schema bump, and its
        repository profile's stamp, so machines can tell their profiles differ. Two
        hosts' merges may race on the shared row; a lost beat is rewritten by
        the loser's next tick."""
        if not record.get("host"):
            raise ValidationError(f"{name}.host: required")
        if not record.get("last_beat"):
            raise ValidationError(f"{name}.last_beat: required")
        from datetime import datetime, timedelta, timezone
        host = str(record["host"])
        hosts = {**hosts, host: {**record, "schema": schema.STORE_SCHEMA_VERSION,
                                 "profile": profile.stamp(profile.active())}}
        cutoff = (datetime.now(timezone.utc)
                  - timedelta(seconds=self._WORKER_PRUNE_SECONDS)
                  ).isoformat(timespec="microseconds")
        hosts = {h: r for h, r in hosts.items()
                 if h == host or str(r.get("last_beat") or "") >= cutoff}
        self._save_registry(name, {"hosts": hosts})

    def _drop_beat(self, name: str, hosts: dict, host: str) -> bool:
        """Drop `host`'s record from registry `name`, whose current `hosts` map
        the caller read: a worker stopping on purpose leaves no record for the
        offline watch to escalate. Whether there was one."""
        if host not in hosts:
            return False
        self._save_registry(name, {"hosts": {h: r for h, r in hosts.items() if h != host}})
        return True

    def save_verify_worker(self, record: dict) -> None:
        self._merge_beat("verify_worker", self.load_verify_worker()["hosts"], record)

    def claim_verify_request(self, n: int, *, host: str) -> wire.VerifyRequest | None:
        """Atomically claim PR `n`'s `queued`/`waiting-for-base` verify_request
        for `host`: flip it to running (step `claimed`) only while the row is
        unchanged since it was read — a compare-and-swap on the saved_at
        write-stamp — so two workers against the shared store can never both
        run one PR. Returns the claimed section on success; None when the
        request is not claimable or another writer got there first."""
        row = self._prs.stamped(n)
        if row is None:
            return None
        rec, stamp = row
        req = rec.get("verify_request") or {}
        if req.get("status") not in ("queued", "waiting-for-base"):
            return None
        section: wire.VerifyRequest = {
            "status": "running", "step": "claimed", "host": host,
            "started_at": storekit.now()}
        if isinstance(req.get("priority"), (int, float)):
            section["priority"] = float(req["priority"])
        for field in ("queued_at", "source", "attempts"):
            if req.get(field) is not None:
                if field == "attempts" and isinstance(req[field], int):
                    section["attempts"] = req[field]
                elif field == "queued_at" and isinstance(req[field], str):
                    section["queued_at"] = req[field]
                elif field == "source" and isinstance(req[field], str):
                    section["source"] = req[field]
        head = (rec.get("meta") or {}).get("head_sha")
        storekit.stamp(
            rec, "verify_request", cast(dict, section), "against_head_sha", head)
        return section if self._prs.save_if(rec, stamp) else None

    def _prioritize(self, n: int, section: str, waiting: tuple[str, ...], priority: float) -> bool:
        """Set PR `n`'s `section` request's queue `priority` while it is still
        waiting, under a compare-and-swap on the saved_at write-stamp, so a
        worker's claim landing first is never undone. Whether it was set."""
        row = self._prs.stamped(n)
        if row is None:
            return False
        rec, stamp = row
        req = rec.get(section)
        if not isinstance(req, dict) or req.get("status") not in waiting:
            return False
        rec[section] = {**req, "priority": float(priority)}
        return self._prs.save_if(rec, stamp)

    def prioritize_verify_request(self, n: int, priority: float) -> bool:
        return self._prioritize(n, "verify_request", ("queued", "waiting-for-base"), priority)

    def prioritize_fix_request(self, n: int, priority: float) -> bool:
        return self._prioritize(n, "fix_request", ("queued",), priority)

    def load_fix_worker(self) -> dict:
        """Autofix-worker heartbeats, one record per host (`{hosts: {<hostname>:
        {host, pid, last_beat, current_pr, autohunt}}}`) — which machines' fix
        workers exist, when each last beat, the PR each is acting on (None when
        idle), and whether each idle auto-hunt is enabled. Every worker merges
        its own record in each drain tick; any app reads the map to show which
        runners are online. An empty map means no fix worker has ever run
        against this store."""
        return self._load_registry("fix_worker", {"hosts": {}})

    def save_fix_worker(self, record: dict) -> None:
        self._merge_beat("fix_worker", self.load_fix_worker()["hosts"], record)

    def load_issue_fix_worker(self) -> dict:
        """Issue-fix-lane heartbeats, one record per host (`{hosts: {<hostname>:
        {host, pid, last_beat, current_issue, current_issues, autohunt}}}`) —
        which machines' issue-fix lanes are up, when each last beat, the issues
        each is carrying out (`current_issue` the lowest, None when idle), and
        whether each one's hunter is on. Orphan recovery reads it to tell a
        claim a live lane holds from one a dead lane left; the machine roster
        and the offline watch read it beside the verify and fix registries."""
        return self._load_registry("issue_fix_worker", {"hosts": {}})

    def save_issue_fix_worker(self, record: dict) -> None:
        self._merge_beat("issue_fix_worker", self.load_issue_fix_worker()["hosts"], record)

    def clear_issue_fix_worker(self, host: str) -> bool:
        return self._drop_beat("issue_fix_worker", self.load_issue_fix_worker()["hosts"], host)

    # Each worker's health is its own registry row, so two machines' writes
    # never race on one row.
    _HEALTH_PREFIX = "worker_health:"

    def load_worker_health(self) -> dict:
        """Every worker's lane health (`{hosts: {<worker id>: record}}`), the
        record shape pipeline/worker_health.py owns: per lane, the run of
        consecutive machine-fault endings, the trip stamp, and the issue filed
        for it. An empty map means no worker has recorded an ending."""
        from sqlalchemy import select
        with self.engine.connect() as conn:
            rows = conn.execute(
                select(schema.registries.c.name, schema.registries.c.data)
                .where(self._is_health_row())).all()
        return self._health_by_host((name, rec) for name, rec in rows)

    def _is_health_row(self) -> ColumnElement[bool]:
        return schema.registries.c.name.like(f"{self._HEALTH_PREFIX}%")

    def _health_by_host(self, rows: Iterable[tuple[str, dict]]) -> dict:
        return {"hosts": {name[len(self._HEALTH_PREFIX):]: rec for name, rec in rows}}

    _WORKER_REGISTRIES = ("verify_worker", "fix_worker", "issue_fix_worker", "verify_base")

    def load_worker_registries(self) -> WorkerRegistries:
        """What `load_verify_worker`, `load_fix_worker`, `load_issue_fix_worker`,
        `load_worker_health`, `load_verify_base_hosts` and `load_machine_modes` return, read in one
        statement over one connection."""
        from sqlalchemy import or_, select
        reg = schema.registries
        with self.engine.connect() as conn:
            rows = conn.execute(
                select(reg.c.name, reg.c.data)
                .where(or_(reg.c.name.in_(self._WORKER_REGISTRIES), self._is_health_row(),
                           reg.c.name.like(f"{self._MODE_PREFIX}%")))
            ).all()
        named = {name: rec for name, rec in rows if name in self._WORKER_REGISTRIES}
        return {
            "verify_worker": self._beats_by_host(named.get("verify_worker", {"hosts": {}})),
            "fix_worker": named.get("fix_worker", {"hosts": {}}),
            "issue_fix_worker": named.get("issue_fix_worker", {"hosts": {}}),
            "worker_health": self._health_by_host(
                (name, rec) for name, rec in rows if name.startswith(self._HEALTH_PREFIX)),
            "machine_modes": {name[len(self._MODE_PREFIX):]: rec for name, rec in rows
                              if name.startswith(self._MODE_PREFIX)},
            "verify_base": self._pins_by_host(named.get("verify_base", {"hosts": {}})),
        }

    def save_worker_health(self, record: dict) -> None:
        """Write one worker's health record to its own row, keyed by `host`."""
        if not record.get("host"):
            raise ValidationError("worker_health.host: required")
        self._save_registry(f"{self._HEALTH_PREFIX}{record['host']}", record)

    def clear_worker_health(self, host: str) -> bool:
        return self._delete_registry(f"{self._HEALTH_PREFIX}{host}")

    _MODE_PREFIX = "machine_mode:"
    _LOOPS_PREFIX = "worker_loops:"

    def _rows_by_host(self, prefix: str) -> dict[str, dict]:
        from sqlalchemy import select
        with self.engine.connect() as conn:
            rows = conn.execute(
                select(schema.registries.c.name, schema.registries.c.data)
                .where(schema.registries.c.name.like(f"{prefix}%"))).all()
        return {name[len(prefix):]: rec for name, rec in rows}

    def save_machine_mode(self, record: dict) -> None:
        """An operator's mark on one machine, keyed by `host`: `{host,
        stood_down, at, by, note}`."""
        if not record.get("host"):
            raise ValidationError("machine_mode.host: required")
        self._save_registry(f"{self._MODE_PREFIX}{record['host']}", record)

    def load_machine_modes(self) -> dict[str, dict]:
        return self._rows_by_host(self._MODE_PREFIX)

    def clear_machine_mode(self, host: str) -> bool:
        return self._delete_registry(f"{self._MODE_PREFIX}{host}")

    def save_worker_loops(self, record: dict) -> None:
        """One machine's lanes and periodic-loop passes, keyed by `host`:
        `{host, at, lanes: {lane: bool}, loops: {name: {last_at, every_seconds}}}`."""
        if not record.get("host"):
            raise ValidationError("worker_loops.host: required")
        self._save_registry(f"{self._LOOPS_PREFIX}{record['host']}", record)

    def load_worker_loops(self) -> dict[str, dict]:
        return self._rows_by_host(self._LOOPS_PREFIX)

    _PAUSE_PREFIX = "lane_pause:"

    def save_lane_pause(self, record: dict) -> None:
        """The lanes an operator paused on one machine, keyed by `host`:
        `{host, lanes: {lane: {at, by}}}`."""
        if not record.get("host"):
            raise ValidationError("lane_pause.host: required")
        self._save_registry(f"{self._PAUSE_PREFIX}{record['host']}", record)

    def load_lane_pauses(self) -> dict[str, dict]:
        return self._rows_by_host(self._PAUSE_PREFIX)

    def _delete_registry(self, name: str) -> bool:
        from sqlalchemy import delete as sa_delete
        storekit.assert_writable(self.engine)
        with self.engine.begin() as conn:
            res = conn.execute(sa_delete(schema.registries)
                               .where(schema.registries.c.name == name))
        return bool(res.rowcount)

    def clear_verify_worker(self, host: str) -> bool:
        return self._drop_beat("verify_worker", self.load_verify_worker()["hosts"], host)

    def clear_fix_worker(self, host: str) -> bool:
        return self._drop_beat("fix_worker", self.load_fix_worker()["hosts"], host)

    def claim_fix_request(self, n: int, *, host: str,
                          statuses: tuple[str, ...] = ("queued",),
                          to_status: str = "running") -> dict | None:
        """Atomically claim PR `n`'s fix_request for `host`: flip it from one of
        `statuses` to `to_status` (step `claimed`) only while the row is
        unchanged since it was read — a compare-and-swap on the saved_at
        write-stamp — so two workers against the shared store can never both run
        one PR. The approved→pushing hand-off claims through the same path.
        Returns the claimed section on success; None when the request is not
        claimable or another writer got there first."""
        row = self._prs.stamped(n)
        if row is None:
            return None
        rec, stamp = row
        req = rec.get("fix_request") or {}
        if req.get("status") not in statuses:
            return None
        section: dict = {"status": to_status, "action": req.get("action"),
                         "step": "claimed", "host": host,
                         "started_at": storekit.now()}
        head = (rec.get("meta") or {}).get("head_sha")
        for field in ("queued_at", "source", "attempts", "base_sha", "result",
                      "guidance", "objection", "priority"):
            if req.get(field) is not None:
                section[field] = req[field]
        if req.get("failures") and req.get("against_head_sha") == head:
            section["failures"] = req["failures"]
        # A queued request runs on the head it finds; any later one stays on the
        # head its result was proven against, so a moved head refuses the push.
        pinned = head if req.get("status") == "queued" else req.get("against_head_sha") or head
        storekit.stamp(rec, "fix_request", section, "against_head_sha", pinned)
        return rec["fix_request"] if self._prs.save_if(rec, stamp) else None

    def claim_security_run(self, n: int, *, host: str, stale_after: float) -> bool:
        """Atomically claim PR `n`'s autohunt security review for `host` — a
        compare-and-swap on the row's write-stamp, so two idle workers never both
        spend an agent review on one PR. Returns whether the claim is held.

        A claim this host already holds is its own restart's leftover, retaken
        here. Another host's is honoured until `stale_after` seconds have passed,
        which is what frees a PR whose machine died mid-review; the window is
        sized well past a review so a slow one is never stolen."""
        row = self._prs.stamped(n)
        if row is None:
            return False
        rec, stamp = row
        if run_claim_held_elsewhere(rec.get("security_run"), host=host,
                                         stale_after=stale_after):
            return False
        rec["security_run"] = _claimed(rec.get("security_run"), host)
        return self._prs.save_if(rec, stamp)

    def release_security_run(self, n: int, *, host: str, failed_at: str | None = None) -> None:
        """Drop `host`'s claim on PR `n`'s security review, counting a review
        that failed at head `failed_at` (`run_failures`). A claim another host
        now holds is left alone: this one lost a reclaim race, and the winner's
        review is live."""
        row = self._prs.stamped(n)
        if row is None:
            return
        rec, stamp = row
        run = rec.get("security_run") or {}
        if run.get("host") not in (None, host):
            return
        rec["security_run"] = _released(run, host, (rec.get("meta") or {}).get("head_sha"),
                                        failed_at)
        self._prs.save_if(rec, stamp)

    def claim_design_run(self, n: int, *, host: str, stale_after: float) -> bool:
        """Atomically claim PR `n`'s design review for `host`, the same
        compare-and-swap and reclaim window as `claim_security_run`."""
        row = self._prs.stamped(n)
        if row is None:
            return False
        rec, stamp = row
        if run_claim_held_elsewhere(rec.get("design_run"), host=host, stale_after=stale_after):
            return False
        rec["design_run"] = _claimed(rec.get("design_run"), host)
        return self._prs.save_if(rec, stamp)

    def release_design_run(self, n: int, *, host: str, failed_at: str | None = None) -> None:
        """Drop `host`'s claim on PR `n`'s design review, leaving another host's,
        as `release_security_run` does."""
        row = self._prs.stamped(n)
        if row is None:
            return
        rec, stamp = row
        run = rec.get("design_run") or {}
        if run.get("host") not in (None, host):
            return
        rec["design_run"] = _released(run, host, (rec.get("meta") or {}).get("head_sha"),
                                      failed_at)
        self._prs.save_if(rec, stamp)

    def save_design_review(self, n: int, entry: dict, *, head_sha: str) -> bool:
        """Write `entry` as PR `n`'s design review, keeping every other
        reviewer's entry. Refused (False) when the row is gone or its head is no
        longer `head_sha`, so a verdict never lands on a head it did not judge."""
        row = self._prs.stamped(n)
        if row is None:
            return False
        rec, stamp = row
        if (rec.get("meta") or {}).get("head_sha") != head_sha:
            return False
        rec["reviews"] = {**(rec.get("reviews") or {}), reviewers.DESIGN.id: entry}
        return self._prs.save_if(rec, stamp)

    def note_design_comment(self, n: int, comment: dict, *, reviewed_sha: str) -> bool:
        """Record on PR `n`'s design review the bot comment that posted its
        findings. Refused (False) when the review is no longer the one taken at
        `reviewed_sha`."""
        row = self._prs.stamped(n)
        if row is None:
            return False
        rec, stamp = row
        entry = (rec.get("reviews") or {}).get(reviewers.DESIGN.id)
        if not entry or entry.get("reviewed_sha") != reviewed_sha:
            return False
        entry["extra"] = {**(entry.get("extra") or {}), "comment": comment}
        return self._prs.save_if(rec, stamp)

    def approve_stage(self, n: int, stage: str, override: dict, *, head_sha: str) -> bool:
        """Record on PR `n`'s `stage` verdict the operator's approval past what
        holds it, `override` = {reason, by, at}, which the gates read as
        clearing it until a new verdict replaces it. Refused (False) unless
        `gates.approvable` names `head_sha` on the record as it is saved."""
        from pipeline import model
        row = self._prs.stamped(n)
        if row is None:
            return False
        rec, stamp = row
        if gates.approvable(model.Pr(self, rec), stage) != head_sha:
            return False
        target = (rec["reviews"][reviewers.DESIGN.id] if stage == "design" else rec[stage])
        target["override"] = override
        return self._prs.save_if(rec, stamp)

    def save_verify_base(self, record: wire.VerifyPin) -> None:
        """Merge one machine's pin into the verify_base registry. host is
        required: the clone and image a pin names are local to the machine that
        built them, so a pin naming no machine tells another one nothing it can
        act on. base_sha and tier are required because together they name one
        built image (pr-verify-base:<sha12>-t<tier>), and a pin missing either
        names no image the sandbox could boot."""
        if not record.get("host"):
            raise ValidationError("verify_base.host: required")
        if not record.get("base_sha"):
            raise ValidationError("verify_base.base_sha: required")
        if record.get("tier") not in VERIFY_TIERS:
            raise ValidationError(
                f"verify_base.tier: {record.get('tier')!r} not in {sorted(VERIFY_TIERS)}")
        e2e = record.get("e2e_baseline")
        if e2e is not None and not (isinstance(e2e, dict) and all(
                isinstance(f, str) and isinstance(ts, list)
                and all(isinstance(t, str) for t in ts) for f, ts in e2e.items())):
            raise ValidationError(
                "verify_base.e2e_baseline: a map of spec file to test titles, or null")
        uncovered = record.get("e2e_uncovered", [])
        if not isinstance(uncovered, list) or not all(isinstance(u, dict) for u in uncovered):
            raise ValidationError("verify_base.e2e_uncovered: a list of records")
        if not isinstance(record.get("e2e_skipped", 0), int):
            raise ValidationError("verify_base.e2e_skipped: an int")
        hosts = dict(self.load_verify_base_hosts())
        host = record.get("host")
        assert host is not None
        hosts[host] = record
        self._save_registry("verify_base", {"hosts": hosts})

    def clear_verify_base(self, host: str) -> bool:
        """Drop `host`'s pin from the registry — the machine has removed the
        clone and image it named. Returns whether there was one."""
        hosts = dict(self.load_verify_base_hosts())
        if host not in hosts:
            return False
        del hosts[host]
        self._save_registry("verify_base", {"hosts": hosts})
        return True
