"""Append-only activity log — an audit trail of what the app has done.

Records the consequential events (live posts/closes, reopens, handoff emits) so
the team can review their combined work and undo it. Dry-runs are recorded too,
flagged, so previews are visible.

Events are stored in the ``activity`` table of the shared store database (same
SQLite/Postgres file as the PR/issue store). Each event is stamped with the
human ``operator`` (from git identity) so the dashboard can attribute and break
down by teammate. The table is append-only, and the app holds it in memory
(`_HeldLog`), reading only the events its copy lacks.

Every event carries a semantic top-level ``kind`` (#40) so aggregation is a
``Counter`` over one field, not a string-parse of ``action``:

    merge | close | comment | review | line-comment | review-retrigger | pr-edit
      | resubmit | pr-replace | reopen | undo | handoff | reconcile | issue-close | issue-reopen
      | issue-comment | issue-fix-rerun | issue-fix | …

PR kinds and issue kinds are disjoint, so ``summarize`` never mixes the two —
an issue close is ``issue-close``, never a PR ``close`` or ``comment``, and an
issue reopen is ``issue-reopen``, never the PR ``reopen`` that drives PR velocity.
``close`` events also carry a ``reason`` (duplicate / already-fixed / stale /
manual). Rows written with a mechanical kind (``execute``, ``review``,
``line_comment``, ``emit``) or stored under the catch-all ``comment``
carry an ``action`` like ``CLOSE_DUP`` or ``REVIEW:approve``; ``canonical_kind``
reads the action first, so every row is normalized on read with no migration.
``verb`` is each event's human phrase ("requested changes", "rebased").
"""
from __future__ import annotations

import functools
import getpass
import logging
import os
import re
import subprocess
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone, tzinfo
from typing import TYPE_CHECKING

from pipeline import reviewers
from pipeline import schema
from pipeline import settings
from pipeline import store
from pipeline import storekit
from prospector_app.backend import run_ledger
from prospector_app.backend import snapshot_cache
from prospector_app.backend.snapshot import LazySnapshot

if TYPE_CHECKING:
    from issue_triage.issue_model import Issue
    from pipeline.model import Pr


_logger = logging.getLogger(__name__)
_TABLES_READY = False


def _engine() -> storekit.Engine:
    """The shared store engine (same DB as the PR/issue store; one cached engine
    per URL). Ensures the activity/chat tables exist once per process, so any
    entry point can record — not only the app, which builds Store() at
    startup."""
    global _TABLES_READY
    eng = storekit.get_engine(storekit.resolve_url(None, store.DEFAULT_ROOT))
    if not _TABLES_READY:
        schema.METADATA.create_all(eng)
        _TABLES_READY = True
    return eng


# The semantic vocabulary (#40). Aggregation groups on these.
KINDS = ("merge", "close", "comment", "review", "line-comment", "review-retrigger",
         "design-findings", "design-approve", "security-approve",
         "verify-approve", "pr-edit",
         "resubmit", "pr-replace", "reopen", "undo", "handoff", "reconcile",
         "issue-close", "issue-reopen", "issue-comment", "alert-dismiss", "issue-propose",
         "issue-question", "issue-fix-label", "issue-fix-comment", "issue-fix-rerun", "issue-fix",
         "issue-file")

# The kinds that post text on a PR as the bot — the dashboard's "comments" tally.
COMMENT_KINDS = frozenset({"comment", "review", "line-comment", "review-retrigger",
                           "design-findings"})

# A mechanical `action` that alone decides the kind, whatever kind the row was stored under.
_ACTION_KIND = {
    "LINE_COMMENT": "line-comment",
    "REVIEW_RETRIGGER": "review-retrigger",
    "DESCRIBE": "pr-edit",
    "RESUBMIT": "resubmit",
    "REBASE": "resubmit",
    "UPDATE_BRANCH": "resubmit",
    "RESOLVE_CONFLICTS": "resubmit",
    "REPLACE": "pr-replace",
    "RERUN": "issue-fix-rerun",
    "COMMENT_ISSUE": "issue-comment",
}


@dataclass(frozen=True)
class ActivityScope:
    """One dashboard selection, applied uniformly to PRs and activity events.

    An author scope contains that author's PR numbers and therefore excludes
    issue events. An operator scope keeps events attributed to that operator
    while retaining the repository's open backlog as the shared remainder in
    progress metrics. Supplying both intersects the two dimensions.
    """

    pr_numbers: frozenset[int] | None = None
    operator: str | None = None

    @classmethod
    def from_selection(
        cls,
        prs: dict[int, Pr],
        *,
        pr_author: str | None = None,
        operator: str | None = None,
    ) -> ActivityScope:
        numbers = (frozenset(n for n, rec in prs.items() if rec.author == pr_author)
                   if pr_author else None)
        return cls(pr_numbers=numbers, operator=operator)

    def prs(self, prs: dict[int, Pr]) -> dict[int, Pr]:
        if self.pr_numbers is None:
            return prs
        return {n: rec for n, rec in prs.items() if n in self.pr_numbers}

    def events(self, events: list[dict]) -> list[dict]:
        out = events
        if self.operator:
            out = [ev for ev in out if (ev.get("operator") or "—") == self.operator]
        if self.pr_numbers is not None:
            out = [ev for ev in out
                   if ev.get("pr") is not None and int(ev["pr"]) in self.pr_numbers]
        return out

# CLOSE_* action → the human reason recorded on a close event.
CLOSE_REASONS = {
    "CLOSE_DUP": "duplicate",
    "CLOSE_FIXED": "already-fixed",
    "CLOSE_STALE": "stale",
    "CLOSE_WONTFIX": "won't-fix",
    "CLOSE_OVERSIZED": "oversized",
    "CLOSE": "manual",
}


def canonical_kind(event: dict) -> str:
    """Map any event — current semantic kind or legacy mechanical kind — onto
    the #40 vocabulary. Pure; safe to call on already-normalized events.

    The action checks come before the kind check so a row stored under a
    broader kind (``comment``, ``issue-propose``) reads as what it did."""
    action = (event.get("action") or "").upper()
    if action.startswith("CLOSE_ISSUE"):
        return "issue-close"
    if action.startswith("REVIEW:"):
        return "review"
    if action in _ACTION_KIND:
        return _ACTION_KIND[action]
    k = (event.get("kind") or "").lower()
    if k in KINDS:
        return k
    if k == "merge" or action == "MERGE":
        return "merge"
    if k == "reopen" or action == "REOPEN":
        return "reopen"
    if k in ("emit", "handoff"):
        return "handoff"
    if k == "undo":
        return "undo"
    if action in CLOSE_REASONS:
        return "close"
    # legacy "execute" (non-close) posted a comment without closing → comment.
    return "comment"


_REVIEW_VERB = {"APPROVE": "approved", "REQUEST-CHANGES": "requested changes",
                "REQUEST_CHANGES": "requested changes"}
_RESUBMIT_VERB = {"REBASE": "rebased", "UPDATE_BRANCH": "merged the base",
                  "RESOLVE_CONFLICTS": "resolved conflicts"}
_PROPOSE_VERB = {"PROPOSE": "opened a fix PR", "UPDATE": "updated the fix PR"}
_FIX_VERB = {"FIX_SOLVE": "asked for a fix", "FIX_SEND_BACK": "sent the fix back",
             "FIX_ANSWER": "answered the fix's question", "FIX_ASK_REPORTER": "asked the reporter",
             "FIX_PROPOSE": "asked for the fix PR", "FIX_APPROVE": "approved the fix",
             "FIX_CHOOSE": "went with another PR", "FIX_UNCHOOSE": "withdrew the chosen PR",
             "FIX_CANCEL": "cancelled the fix request"}
_VERB = {
    "merge": "merged", "close": "closed", "comment": "commented", "reopen": "reopened",
    "undo": "undid an action", "handoff": "handed off", "reconcile": "reconciled",
    "line-comment": "commented on a line", "design-findings": "posted design findings",
    "design-approve": "approved the design review",
    "security-approve": "approved the YELLOW security verdict",
    "verify-approve": "approved the escalated verification",
    "pr-edit": "rewrote the description",
    "resubmit": "pushed a fix", "pr-replace": "opened a replacement PR",
    "issue-close": "closed", "issue-reopen": "reopened",
    "issue-comment": "commented", "alert-dismiss": "dismissed the alert",
    "issue-question": "asked a question", "issue-fix-label": "labelled",
    "issue-fix-comment": "commented", "issue-fix-rerun": "re-ran CI",
    "issue-file": "filed a follow-up issue for",
}


def verb(event: dict) -> str:
    """The human verb phrase for a normalized event, without its object."""
    kind = event.get("kind") or ""
    action = (event.get("action") or "").upper()
    if kind == "review":
        return _REVIEW_VERB.get(action.removeprefix("REVIEW:"), "reviewed")
    if kind == "review-retrigger":
        rid = event.get("reviewer")
        reviewer = reviewers.REVIEWERS.get(rid) if isinstance(rid, str) else None
        return f"re-triggered {reviewer.label if reviewer else 'a review'}"
    if kind == "resubmit":
        return _RESUBMIT_VERB.get(action, "pushed a fix")
    if kind == "issue-propose":
        return _PROPOSE_VERB.get(action, "proposed a fix")
    if kind == "issue-fix":
        return _FIX_VERB.get(action, "directed the fix")
    return _VERB.get(kind, kind)


def close_reason(event: dict) -> str | None:
    return CLOSE_REASONS.get((event.get("action") or "").upper())


def normalize(event: dict) -> dict:
    """Return the canonical read shape, including recorded branch transitions."""
    out = dict(event)
    out["kind"] = canonical_kind(event)
    branch_transition = isinstance(out.get("from_sha"), str) and isinstance(out.get("to_sha"), str)
    if branch_transition:
        out["kind"] = "resubmit"
    if out["kind"] == "close" and not out.get("reason"):
        r = close_reason(event)
        if r:
            out["reason"] = r
    if branch_transition and not out.get("status"):
        out["status"] = "dry-run" if out.get("dry_run") else "executed"
    return out


def _git_config(key: str) -> str | None:
    """`git config <key>` resolved from the process working directory, or None
    if unset/git unavailable. Used to identify the operator without prompting."""
    try:
        r = subprocess.run(["git", "config", "--get", key],
                           capture_output=True, text=True, timeout=5)
    except Exception:
        return None
    val = (r.stdout or "").strip()
    return val or None


def _slug(s: str) -> str:
    """A filesystem-safe, attributable shard name: lowercased, non-alnum → '-'."""
    return re.sub(r"-+", "-", re.sub(r"[^a-z0-9]+", "-", s.lower())).strip("-") or "unknown"


@functools.lru_cache(maxsize=1)
def operator() -> dict:
    """Who is running the app, resolved unobtrusively (never prompts): the
    ``PROSPECTOR_OPERATOR`` env override → git ``user.name`` / ``user.email`` → OS
    login. ``name`` is shown in the UI; ``slug`` is the per-operator shard name
    (derived from the name so the file is easily attributable)."""
    env = os.environ.get("PROSPECTOR_OPERATOR")
    name = env or _git_config("user.name")
    email = None if env else _git_config("user.email")
    try:
        login = getpass.getuser()
    except Exception:
        login = None
    display = name or email or login or "unknown"
    slug = _slug(name or (email.split("@")[0] if email else None) or login or "unknown")
    return {"name": display, "email": email, "slug": slug}


def record(kind: str, **fields) -> dict:
    """Append one event to the activity log. Raises storekit.ForeignRepoError when
    this process targets a different repo than the store was stamped with — an
    event carries a bare PR/issue number, so such a row is indistinguishable from
    a real one once written."""
    op = operator()
    fields.setdefault("operator", op["name"])
    if op["email"]:
        fields.setdefault("operator_email", op["email"])
    # Which machine recorded the event — with several operators and worker
    # machines sharing one log, attribution needs the host beside the person.
    fields.setdefault("machine", settings.worker_id())
    # Timezone-aware UTC, never naive local: the merged feed orders by this instant.
    entry = {"at": storekit.now(), "kind": kind, **fields}
    entry = normalize(entry)  # store the semantic kind, not the mechanical one
    eng = _engine()
    storekit.assert_repo(eng)
    with eng.begin() as conn:
        conn.execute(schema.activity.insert().values(**schema.activity_row(entry)))
    log = _log
    if log is not None and log.engine is eng:
        log.recorded += 1
    return entry


def record_issue_fix(n: int, action: str, detail: str, **fields: object) -> None:
    """Log the operator's decision `action` on issue `n`'s fix (`fix_review`,
    `fix_choice`). The decision is already saved and posts nothing upstream, so
    its status is ``recorded`` and a failed append is logged, never raised."""
    try:
        record("issue-fix", issue=int(n), action=f"FIX_{action.upper().replace('-', '_')}",
               status="recorded", dry_run=False, detail=detail, **fields)
    except Exception:
        _logger.exception("activity log write failed for issue #%s %s", n, action)


def _instant(e: dict) -> datetime:
    """The event's true instant, for ordering across operators. Parse ``at`` to an
    aware UTC datetime so two teammates in different timezones sort by when things
    actually happened, not by each machine's wall-clock string. A naive legacy
    stamp (written before we recorded offsets) is read as UTC — deterministic and
    reader-independent; a missing or unparseable stamp sorts oldest."""
    return storekit.parse_ts(e.get("at")) or datetime.min.replace(tzinfo=timezone.utc)


def _read(stmt) -> list[dict]:
    """Run a read `stmt` selecting the `data` column and return the normalized
    rows. AUTOCOMMIT so a read holds no transaction — a stalled or killed reader
    can't strand a server session idle-in-transaction (which would pin a pooler
    backend and block DDL), matching storekit.read_retrying."""
    eng = _engine()
    with eng.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        rows = conn.execute(stmt).all()
    return [normalize(r[0]) for r in rows]


LEDGER_CACHE_NAME = "activity"
CHECK_DEBOUNCE = 10.0  # seconds


class ActivityTable:
    """The `activity` table behind `engine`, read as a ledger
    (`run_ledger.LedgerSource`): each row's rowid, `at` and normalized event."""

    def __init__(self, engine: storekit.Engine) -> None:
        self.engine = engine

    def runs_after(self, rowid: int | None,
                   held: Iterable[int] = ()) -> list[storekit.LedgerRow[dict]]:
        """The events past `rowid` (all when None), oldest first, without the
        rowids in `held`, read under AUTOCOMMIT as `_read` reads."""
        from sqlalchemy import select
        act = schema.activity
        query = select(act.c.rowid, act.c.at, act.c.data)
        if rowid is not None:
            query = query.where(act.c.rowid > rowid)
        have = sorted(held)
        if have:
            query = query.where(act.c.rowid.not_in(have))
        with self.engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            rows = conn.execute(query.order_by(act.c.rowid)).all()
        return [storekit.LedgerRow(int(r[0]), r[1], normalize(r[2])) for r in rows]


def _held(record: dict) -> dict:
    """A disk-copy event read back; anything but an object refuses the copy."""
    if not isinstance(record, dict):
        raise ValueError(f"activity copy row is not an event: {type(record).__name__}")
    return normalize(record)


class _HeldLog:
    """The activity log of the store behind `engine`, held in memory: a ledger
    over its table (`run_ledger.RunLedger`) started from this machine's disk
    copy, and its events sorted by true instant. The first read loads it; a
    read past CHECK_DEBOUNCE brings it current on a background thread; a read
    after this process recorded an event brings it current first."""

    def __init__(self, engine: storekit.Engine) -> None:
        self.engine = engine
        self.ledger = run_ledger.RunLedger(ActivityTable(engine), snapshot_cache.LedgerFile(
            LEDGER_CACHE_NAME, engine.url.render_as_string(hide_password=True),
            _held, lambda ev: ev))
        self.events: list[dict] = []
        self.recorded = 0  # events this process recorded
        self.read_through = 0  # of those, how many the held events include
        self.snapshot = LazySnapshot(self._freshen, debounce=CHECK_DEBOUNCE)

    def _freshen(self, full: bool) -> None:
        """`full` is irrelevant: the ledger reads only the rows it lacks."""
        through = self.recorded
        events = [r.record for r in self.ledger.rows()]
        events.sort(key=_instant)
        self.events, self.read_through = events, through

    def read(self) -> list[dict]:
        if self.recorded > self.read_through:
            self.snapshot.refresh()
        else:
            self.snapshot.ensure()
        return self.events


_log: _HeldLog | None = None


def _held_log() -> _HeldLog:
    """The held log of the store `_engine` names, started over when it names
    another."""
    global _log
    eng = _engine()
    log = _log
    if log is None or log.engine is not eng:
        log = _log = _HeldLog(eng)
    return log


def refresh() -> None:
    """Bring the held activity log current now."""
    _held_log().snapshot.refresh()


def _all_sorted() -> list[dict]:
    """Every event, normalized and ordered oldest-first by true instant
    (`_instant`: offset-aware, so teammates' timezones interleave correctly),
    from the held log. Callers read the list without changing it."""
    return _held_log().read()


def events_for_prs(prs: list[int]) -> list[dict]:
    """Events touching one of `prs`, normalized and newest-first by true instant.
    A targeted read on the indexed `pr` column, so the per-PR views never scan the
    whole activity log."""
    from sqlalchemy import select
    ids = [int(n) for n in prs]
    if not ids:
        return []
    out = _read(select(schema.activity.c.data).where(schema.activity.c.pr.in_(ids)))
    out.sort(key=_instant, reverse=True)  # newest-first
    return out


def recent(limit: int = 200) -> list[dict]:
    return list(reversed(_all_sorted()[-limit:]))  # newest first


# A live event with one of these statuses actually happened upstream (#10).
DONE_STATUSES = {"executed", "merged", "closed", "reopened"}


def is_landed(ev: dict) -> bool:
    """True when ``ev`` is a live action that actually happened upstream (#10):
    not a dry-run, and with a terminal status in ``DONE_STATUSES``. Errors,
    skips, and pending attempts don't count. The single source of truth for
    "did this action land" — run_state, progress, and summarize all defer to it
    so an errored/retried attempt is never tallied as a completed action."""
    return not ev.get("dry_run") and ev.get("status") in DONE_STATUSES


def run_state(prs) -> dict[int, dict]:
    """The latest *live* (non-dry-run) consequential action per PR, so the UI
    can show what's already been done and guard a re-fire (#10).

    A reopen is the operator's undo: if it's the newest action, the PR is back
    to actionable (``done": False``). Errors/skips are ignored — only actions
    that landed count. Returns ``{pr: {kind, status, at, action, reason, done,
    undoable}}`` for the subset of ``prs`` that have any landed action."""
    want = {int(n) for n in prs}
    if not want:
        return {}
    latest: dict[int, dict] = {}
    for ev in events_for_prs(list(want)):  # newest-first; first landed hit per PR wins
        pr = ev.get("pr")
        if pr is None or not is_landed(ev):
            continue
        pr = int(pr)
        if pr not in latest:
            latest[pr] = ev
    out: dict[int, dict] = {}
    for pr, ev in latest.items():
        kind = ev.get("kind")
        out[pr] = {
            "kind": kind,
            "status": ev.get("status"),
            "at": ev.get("at"),
            "action": ev.get("action"),
            "reason": ev.get("reason"),
            "done": kind in ("close", "merge"),   # reopen → undone → actionable again
            "undoable": kind == "close",          # closes reopen; merges are permanent
        }
    return out


# A non-dry-run event with one of these statuses didn't take effect upstream,
# so it's not part of "what was done to this PR".
FAILED_STATUSES = {"error", "skipped", "blocked"}


def for_pr(n: int) -> list[dict]:
    """Every real action taken on PR ``n``, newest-first — the per-PR record of
    who did what (close/merge/reopen/comment/review). Dry-run previews and
    failed/skipped attempts are excluded; each row carries the bot ``identity``
    that posted it and the human ``operator`` who initiated it."""
    n = int(n)
    out: list[dict] = []
    for ev in events_for_prs([n]):  # newest-first, only this PR
        if ev.get("dry_run") or ev.get("status") in FAILED_STATUSES:
            continue
        out.append({
            "kind": ev.get("kind"),
            "action": ev.get("action"),
            "status": ev.get("status"),
            "identity": ev.get("identity"),
            "operator": ev.get("operator"),
            "at": ev.get("at"),
            "reason": ev.get("reason"),
            "detail": ev.get("detail"),
            "event_url": ev.get("event_url"),  # deep-link to the exact GitHub event, when captured
            "verb": verb(ev),
            "initiator": ev.get("initiator"),  # "worker" when the automation acted on its own
            "to_sha": ev.get("to_sha"),  # a push: the head it left the branch at
        })
    return out


def for_issue(n: int) -> list[dict]:
    """Every real action taken on issue ``n``, newest-first — the per-issue
    record of who did what (close/reopen/comment). Issue events carry their
    number inside the event body rather than the indexed ``pr`` column, so this
    scans the whole (small) log. Dry-run previews and failed/skipped attempts
    are excluded; each row carries the bot ``identity`` that posted it and the
    human ``operator`` who initiated it."""
    n = int(n)
    out: list[dict] = []
    for ev in reversed(_all_sorted()):  # newest-first
        num = ev.get("issue")
        if not isinstance(num, (int, str)) or str(num) != str(n):
            continue
        if ev.get("dry_run") or ev.get("status") in FAILED_STATUSES:
            continue
        out.append({
            "kind": ev.get("kind"),
            "action": ev.get("action"),
            "status": ev.get("status"),
            "identity": ev.get("identity"),
            "operator": ev.get("operator"),
            "at": ev.get("at"),
            "reason": ev.get("reason"),
            "detail": ev.get("detail"),
            "canonical": ev.get("canonical"),  # dup closes: the canonical issue
            "fixed_by": ev.get("fixed_by"),    # fixed closes: the fixing PR
            "via": ev.get("via"),              # e.g. "merge" for a merge-side-effect close
        })
    return out


def all_events() -> list[dict]:
    """The whole normalized log, newest-first. Small enough to fold in memory."""
    return recent(limit=10**8)


def _bucket_key(ev: dict, group_by: str, day: str) -> str | None:
    if group_by == "day":
        return day or None
    if group_by == "week":
        try:
            y, w, _ = date.fromisoformat(day).isocalendar()
            return f"{y}-W{w:02d}"
        except ValueError:
            return None
    if group_by == "cluster":
        return ev.get("cluster_id") or "—"
    if group_by == "identity":
        return ev.get("identity") or "—"
    if group_by == "operator":
        return ev.get("operator") or "—"
    return None


def summarize(events, *, group_by: str = "day", include_dry_run: bool = False,
              since: str | None = None, until: str | None = None,
              identity: str | None = None, operator: str | None = None,
              tz: tzinfo | None = None) -> dict:
    """Fold activity events into totals + grouped buckets for the dashboard
    (#42). Counts only landed actions (``is_landed``) — errored/skipped attempts
    never tally; dry-runs count only when ``include_dry_run``. ``since``/``until``
    are inclusive ``YYYY-MM-DD`` bounds on the event day; ``identity`` (posting
    bot) and ``operator`` (human teammate) filter to one actor. Buckets are sorted
    chronologically for day/week, and by descending volume otherwise.

    Each UTC timestamp is bucketed (and bounded by ``since``/``until``) on its day
    in ``tz`` — the operator's local timezone by default — so a late-evening action
    lands on the local bar the operator sees it on, matching ``firehose_stats``.

    Returns ``{range, group_by, totals: {kind: n}, buckets: [{key, total,
    <kind>: n}]}`` — totals and every bucket carry a count for each of KINDS."""
    if group_by not in ("day", "week", "cluster", "identity", "operator"):
        group_by = "day"
    local_tz = tz or datetime.now(timezone.utc).astimezone().tzinfo or timezone.utc
    totals = {k: 0 for k in KINDS}
    buckets: dict[str, dict] = {}
    for ev in events:
        # Only count landed actions (#10); a dry-run is shown solely when the
        # operator opts in. Errored/skipped attempts count in neither view, so a
        # retried action — e.g. a merge that errored then succeeded — tallies once.
        if not is_landed(ev) and not (include_dry_run and ev.get("dry_run")):
            continue
        if identity and (ev.get("identity") or "—") != identity:
            continue
        if operator and (ev.get("operator") or "—") != operator:
            continue
        day = local_day(ev.get("at"), local_tz)
        if since and day and day < since:
            continue
        if until and day and day > until:
            continue
        kind = ev.get("kind")
        if kind not in totals:
            continue
        key = _bucket_key(ev, group_by, day)
        if key is None:
            continue
        totals[kind] += 1
        b = buckets.get(key)
        if b is None:
            b = buckets[key] = {"key": key, "total": 0, **{k: 0 for k in KINDS}}
        b[kind] += 1
        b["total"] += 1
    ordered = (sorted(buckets.values(), key=lambda b: b["key"]) if group_by in ("day", "week")
               else sorted(buckets.values(), key=lambda b: (-b["total"], b["key"])))
    return {
        "range": {"since": since, "until": until},
        "group_by": group_by,
        "totals": totals,
        "buckets": ordered,
    }


def local_day(stamp: str | None, tz: tzinfo) -> str:
    """The calendar day of a UTC-stamped ISO timestamp in timezone ``tz``.

    The store stamps every ``at`` / ``created_at`` in UTC, but the app shows
    and buckets them in the operator's local time, so a late-evening action
    (already "tomorrow" in UTC) sits on today's local bar. A naive timestamp is
    read as UTC; an unparseable one falls back to its bare date prefix."""
    if not stamp:
        return ""
    try:
        dt = datetime.fromisoformat(stamp)
    except ValueError:
        return stamp[:10]
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(tz).date().isoformat()


def open_counts(spans: Iterable[tuple[str, str | None]], days: list[str]) -> list[int]:
    """How many (opened_day, closed_day) spans are open at the end of each day.
    A None closed_day is still open."""
    if not days:
        return []
    first = days[0]
    delta = dict.fromkeys(days, 0)
    base = 0
    for opened, closed in spans:
        if closed is not None and closed <= opened:
            continue
        for day, step in ((opened, 1), (closed, -1)):
            if day is None:
                continue
            if day < first:
                base += step
            elif day in delta:
                delta[day] += step
    out: list[int] = []
    for d in days:
        base += delta[d]
        out.append(base)
    return out


def firehose_stats(
    prs: dict[int, Pr],
    issues: dict[int, Issue],
    n_days: int = 30,
    events: list[dict] | None = None,
    today: date | None = None,
    tz: tzinfo | None = None,
    start_date: date | None = None,
) -> dict:
    """Aggregate incoming-vs-triaged stats for the firehose panel.

    Counts new PRs and issues opened on the upstream repo (by ``created_at``)
    against our landed triage actions broken down by kind (close / merge /
    reopen / issue-close) per day over the last ``n_days``, plus 7-day and
    full-period totals.

    When ``start_date`` is provided it overrides ``n_days`` and spans from
    that date to today — use this for "all time" queries.

    Every UTC timestamp is bucketed by its day in ``tz`` (the operator's local
    timezone by default), and the window ends on today in that same zone — so an
    action stamped just after UTC midnight lands on the local bar the operator
    sees it on, not a UTC day past the window's edge.

    ``today`` and ``tz`` override the wall-clock date and zone — pass them in
    tests for determinism."""
    local_tz = tz or datetime.now(timezone.utc).astimezone().tzinfo or timezone.utc
    today_d = today or datetime.now(local_tz).date()
    if start_date is not None:
        n_days = (today_d - start_date).days + 1
    days = [(today_d - timedelta(days=i)).isoformat() for i in range(n_days - 1, -1, -1)]
    day_set = set(days)

    pr_incoming: dict[str, int] = {d: 0 for d in days}
    for rec in prs.values():
        day = local_day(rec.created_at, local_tz)
        if day in day_set:
            pr_incoming[day] += 1

    iss_incoming: dict[str, int] = {d: 0 for d in days}
    for iss in issues.values():
        day = local_day(iss.created_at, local_tz)
        if day in day_set:
            iss_incoming[day] += 1

    if events is None:
        events = all_events()
    pr_closed: dict[str, int] = {d: 0 for d in days}
    pr_merged: dict[str, int] = {d: 0 for d in days}
    pr_reopened: dict[str, int] = {d: 0 for d in days}
    iss_closed: dict[str, int] = {d: 0 for d in days}
    # A closed item's close time is the later of our landed close and its
    # upstream updated_at. updated_at is the close time when ingest re-fetched
    # the item after it closed, and earlier when the live sweep saw the close.
    our_close: dict[tuple[str, int], str] = {}
    for ev in events:
        if not is_landed(ev):
            continue
        kind = ev.get("kind")
        corpus = {"close": "pr", "merge": "pr", "issue-close": "issue"}.get(kind or "")
        if corpus and ev.get(corpus) is not None:
            key = (corpus, int(ev[corpus]))
            our_close[key] = max(our_close.get(key, ""), ev.get("at") or "")
        day = local_day(ev.get("at"), local_tz)
        if kind == "issue-close":
            if day in iss_closed:
                iss_closed[day] += 1
            continue
        if kind == "close" and day in pr_closed:
            pr_closed[day] += 1
        elif kind == "merge" and day in pr_merged:
            pr_merged[day] += 1
        elif kind == "reopen" and day in pr_reopened:
            pr_reopened[day] += 1

    def span(kind: str, n: int, created: str | None, state: str | None,
             updated: str | None) -> tuple[str, str | None]:
        closed = None if state == "open" else local_day(
            max(our_close.get((kind, n), ""), updated or ""), local_tz)
        return local_day(created, local_tz), closed

    pr_open = open_counts(
        (span("pr", n, rec.created_at, rec.state, rec.updated_at) for n, rec in prs.items()), days)
    iss_open = open_counts(
        (span("issue", n, i.created_at, i.state, i.updated_at) for n, i in issues.items()), days)

    last7 = set(days[-7:])
    return {
        "days": days,
        "pr_incoming": [pr_incoming[d] for d in days],
        "pr_closed": [pr_closed[d] for d in days],
        "pr_merged": [pr_merged[d] for d in days],
        "pr_reopened": [pr_reopened[d] for d in days],
        "iss_incoming": [iss_incoming[d] for d in days],
        "iss_closed": [iss_closed[d] for d in days],
        "pr_open": pr_open,
        "iss_open": iss_open,
        "totals": {
            "pr_incoming_7d": sum(pr_incoming[d] for d in last7),
            "pr_closed_7d": sum(pr_closed[d] for d in last7),
            "pr_merged_7d": sum(pr_merged[d] for d in last7),
            "pr_reopened_7d": sum(pr_reopened[d] for d in last7),
            "iss_incoming_7d": sum(iss_incoming[d] for d in last7),
            "iss_closed_7d": sum(iss_closed[d] for d in last7),
            "pr_incoming_nd": sum(pr_incoming.values()),
            "pr_closed_nd": sum(pr_closed.values()),
            "pr_merged_nd": sum(pr_merged.values()),
            "pr_reopened_nd": sum(pr_reopened.values()),
            "iss_incoming_nd": sum(iss_incoming.values()),
            "iss_closed_nd": sum(iss_closed.values()),
        },
    }


# The runs-ledger phases that refresh each corpus's incoming picture. The full
# PR ingest and the new-PR pass both fetch the complete open-PR list; targeted
# refreshes (ingest:prs) touch only named PRs and don't count.
_PR_INGEST_PHASES = frozenset({"ingest", "ingest:new"})
_ISSUE_INGEST_PHASES = frozenset({"ingest"})


def _latest_finished(runs: list[storekit.RunRecord], phases: frozenset[str]) -> str | None:
    best: str | None = None
    for rec in runs:
        if not isinstance(rec, storekit.PhaseRun) or rec.phase not in phases:
            continue
        finished = rec.finished or rec.started
        if finished and (best is None or finished > best):
            best = finished
    return best


def ingest_as_of(pr_runs: list[storekit.RunRecord],
                 issue_runs: list[storekit.RunRecord]) -> dict[str, str | None]:
    """When each corpus was last refreshed from upstream: the finished-at stamp
    of the newest PR and issue ingest runs, for the dashboard to mark charts
    and counts built from ingested data. The ledger records a run when it
    completes, so the newest entry is the last successful one. ``None`` where
    a corpus has never been ingested."""
    return {
        "ingest_as_of": _latest_finished(pr_runs, _PR_INGEST_PHASES),
        "issue_ingest_as_of": _latest_finished(issue_runs, _ISSUE_INGEST_PHASES),
    }


def _latest_landed_state_action(events: list[dict]) -> dict[int, dict]:
    """The latest landed state-changing action (close / merge / reopen) per PR,
    from a newest-first event list — the first such event seen for each PR wins."""
    latest: dict[int, dict] = {}
    for ev in events:
        if not is_landed(ev) or ev.get("kind") not in ("close", "merge", "reopen"):
            continue
        pr_n = ev.get("pr")
        if pr_n is not None:
            latest.setdefault(int(pr_n), ev)
    return latest


def closed_by_us_prs(events: list[dict] | None = None) -> list[int]:
    """PRs whose latest landed action was a close — the candidates for an upstream
    reopen. The live sweep re-checks these on top of the store-open set, so a reopen
    lands back in the store even though a closed PR is otherwise off the sweep's
    radar."""
    events = all_events() if events is None else events
    return sorted(n for n, ev in _latest_landed_state_action(events).items()
                  if ev.get("kind") == "close")


def progress(prs: dict[int, Pr], events: list[dict] | None = None) -> dict:
    """Backlog progress (#27): how far through the PR backlog we've gotten.

    Acting on a PR flips its store state out of "open", so the *done* set (PRs
    whose latest landed action is a merge/close) and the *still-open* set are
    disjoint. The universe — the denominator — is their union, so progress climbs
    toward 100% instead of the denominator shrinking as we work. Pairs landed
    live actions (from the log; a reopen returns a PR to the backlog) against the
    store's open PRs. Dry-runs never count toward "done". Returns merged/closed
    splits, a close-reason breakdown, the still-open remainder, the universe, and
    a percentage."""
    events = all_events() if events is None else events
    open_ids = {n for n, r in prs.items() if r.state == "open"}
    seen: dict[int, dict] = {}
    for ev in events:  # newest-first; first landed action per PR wins
        pr = ev.get("pr")
        if pr is None or not is_landed(ev):
            continue
        pr = int(pr)
        if pr not in seen:
            seen[pr] = ev
    merged = closed = 0
    by_reason: dict[str, int] = {}
    actioned_ids: set[int] = set()
    for pr, ev in seen.items():
        if ev.get("kind") == "merge":
            merged += 1
            actioned_ids.add(pr)
        elif ev.get("kind") == "close":
            closed += 1
            actioned_ids.add(pr)
            r = ev.get("reason") or "manual"
            by_reason[r] = by_reason.get(r, 0) + 1
        # latest action is a reopen → PR is back in the backlog, not "done"
    actioned = merged + closed
    # Union, so a not-yet-reconciled PR sitting in both sets is counted once.
    universe = len(open_ids | actioned_ids)
    return {
        "open_total": len(open_ids),
        "universe": universe,
        "actioned": actioned,
        "remaining": len(open_ids - actioned_ids),
        "merged": merged,
        "closed": closed,
        "by_reason": by_reason,
        "pct": round(100 * actioned / universe, 1) if universe else 0.0,
    }


def issue_close_reason(ev: dict) -> str:
    action = ev.get("action")
    if action == "CLOSE_ISSUE_DUP":
        return "duplicate"
    if action == "CLOSE_ISSUE_FIXED":
        return "already-fixed"
    if action == "CLOSE_ISSUE_OBSOLETE":
        return "obsolete"
    return ev.get("reason") or "manual"


def issue_progress(issues: dict[int, Issue], events: list[dict] | None = None) -> dict:
    """Backlog progress for issues closed through the app.

    The denominator is the union of issues still open in the store and issues
    whose latest landed state action is an issue close. A later issue reopen
    returns the issue to the backlog. Dry-runs and failed actions do not count.
    Returns the same done/remaining shape as ``progress``, with issue close
    reasons in place of the PR merge/close split.
    """
    events = all_events() if events is None else events
    open_ids = {n for n, issue in issues.items() if issue.state == "open"}
    seen: dict[int, dict] = {}
    for ev in events:  # newest-first; first landed state action per issue wins
        issue = ev.get("issue")
        if issue is None or not is_landed(ev) or ev.get("kind") not in ("issue-close", "issue-reopen"):
            continue
        issue = int(issue)
        if issue not in seen:
            seen[issue] = ev

    by_reason: dict[str, int] = {}
    actioned_ids: set[int] = set()
    for issue, ev in seen.items():
        if ev.get("kind") != "issue-close":
            continue
        actioned_ids.add(issue)
        reason = issue_close_reason(ev)
        by_reason[reason] = by_reason.get(reason, 0) + 1

    actioned = len(actioned_ids)
    universe = len(open_ids | actioned_ids)
    return {
        "open_total": len(open_ids),
        "universe": universe,
        "actioned": actioned,
        "remaining": len(open_ids - actioned_ids),
        "closed": actioned,
        "by_reason": by_reason,
        "pct": round(100 * actioned / universe, 1) if universe else 0.0,
    }


def issue_action_counts(events: list[dict] | None = None) -> dict[str, int]:
    """Count issue-close events from the activity log by action type.

    Returns a dict mapping action strings (e.g. ``CLOSE_ISSUE_DUP``) to
    their total landed counts — or an empty dict when no issue actions have
    been recorded yet."""
    if events is None:
        events = all_events()
    counts: dict[str, int] = {}
    for ev in events:
        if ev.get("kind") == "issue-close" and is_landed(ev):
            action = ev.get("action") or "other"
            counts[action] = counts.get(action, 0) + 1
    return counts


def operators_with_login(events: list[dict] | None = None) -> list[dict]:
    """Operators from the activity log with their display name and inferred GitHub login.

    The login is derived from the operator email prefix when present (e.g.
    ``octocat@example.com`` → ``octocat``). The resulting list is
    deduplicated by login so each person appears once."""
    if events is None:
        events = all_events()
    seen: dict[str, dict] = {}
    for ev in events:
        op = ev.get("operator")
        email = ev.get("operator_email") or ""
        if not op:
            continue
        login: str = email.split("@")[0] if "@" in email else op.lower().replace(" ", "")
        if login not in seen:
            seen[login] = {"display": op, "login": login}
    return list(seen.values())
