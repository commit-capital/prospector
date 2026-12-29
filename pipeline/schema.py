"""Physical schema for the SQL backing store — SQLAlchemy table definitions plus
the per-table mirror functions that project a record's hot fields into indexed
columns. The full record always lives in the portable `data` JSON column (JSONB
on Postgres, JSON/TEXT on SQLite); the mirror columns exist only so the store can
be queried without parsing JSON. Keep mirror columns in sync with the record:
each is read from the record on every save."""
from __future__ import annotations

from sqlalchemy import (JSON, BigInteger, Boolean, Column, Integer, LargeBinary, MetaData,
                        String, Table)
from sqlalchemy.dialects.postgresql import JSONB

METADATA = MetaData()

# JSON on SQLite, JSONB on Postgres — one declaration, portable.
_JSON = JSON().with_variant(JSONB, "postgresql")

# Version of the store's record shapes, shared by every table in the database
# (PR and issue families alike). Stamped into the `registries` row named
# "schema" on the store's first write; storekit's write guard compares it to
# this constant so a checkout behind the store's stamp refuses to write. Bump
# it in any PR that changes record shape in a way older code mishandles.
# 3 — verify_base carries the captured regress baseline.
# 4 — verify_request gains the waiting-for-base status.
# 5 — issues gain the close-fixed disposition and the fix_scan section.
# 6 — verify gains the agent-verified outcome and the authored_test signal.
# 7 — analysis.disposition holds ANALYZE's verdict verbatim; a stored `merge`
#     may coexist with a blocking security/verify fact (the route derives on
#     read), which older validators refuse to save.
# 8 — the verify_worker registry keys per-host heartbeat records under `hosts`
#     (older writers clobber the map with a flat single-host record);
#     verify_request records the claiming `host`.
# 9 — a transiently failed verify_request re-queues with an `attempts` count
#     and may carry the fetch-error error_kind (older validators refuse to
#     save a record carrying that kind).
# 10 — PRs carry a fix_request section (the autofix queue), which older
#     validators drop as an unknown section rather than round-tripping.
# 11 — the alerts table (GitHub code-scanning / dependabot / secret-scanning
#     alert family) plus the "alert" runs-ledger kind.
# 12 — fix_request.action gains "resolve" (an agent-resolved base merge),
#     which older validators refuse to save.
# 13 — fix_request carries operator `guidance` for an agent-authored fix. An
#     older worker claims the request, ignores the instruction, and authors
#     against its own default goal instead.
# 15 — an issue's close-fixed route derives from its fix_scan; the find-fixed
#      scan no longer stamps a close-fixed analysis (older readers see only the
#      ANALYZE verdict and miss the fix).
# 16 — the verify_base registry is keyed by hostname (`{hosts: {<host>: pin}}`),
#      one pin per verification machine (an older reader finds no `base_sha` at
#      the top level and reports no pinned base, so it verifies nothing), and a
#      PR carries a `security_run` claim (an older hunter ignores it and can
#      spend a second agent review on a PR another machine is already reviewing).
# 17 — verify_request.source gains "auto-resweep", the hunter lane that re-runs
#      a concluded verification whose independent repro the harness broke (older
#      validators refuse to save a record carrying that source, and older
#      readers mistake it for an operator pick — skipping the security-clearance
#      precondition and jumping the operator-first queue order).
# 18 — the advisories table (GitHub repository security advisories, keyed by
#      the base-21 integer of the GHSA id), projected by the Alerts tab's
#      Advisories sub-view; older code has no accessor for it.
# 19 — PR records carry a `reviews` section (every automated reviewer's and
#      scanner's normalized feedback, keyed by reviewer id) and the `reviewers`
#      registry records each bot's latest activity; an older reader finds no
#      Greptile score in `signals` and judges every PR un-reviewed.
# 20 — verify_request error_kind gains "agent-unavailable" (older validators
#      refuse to save a record carrying it), and each worker's lane health lives
#      in its own `worker_health:<worker id>` registry row, which older code has
#      no accessor for.
# 21 — verify_request error_kind gains "base-lane", the ending for a lane command
#      the pristine base fails too; older validators refuse to save it.
# 22 — fix_request carries an `objection` (the machine judgment a continuation
#      authors from) and the "objection" source; an older validator refuses the
#      source and an older worker drops the objection when it writes the record
#      back.
# 23 — an issue's links section carries sibling keys beside candidates (github
#      closing references); an older ingest or find-fixed write replaces the
#      section whole and drops them.
# 24 — a close-dup analysis carries its coverage map (`concerns`) and the
#      computed `sanity_trips`; an older writer's reconcile rewrites the
#      analysis section from a fixed key list and drops both.
# 25 — the claims registry (which operator is working each PR/issue, one shared
#      row every instance reads and the action bars warn from); older code has
#      no accessor for it.
# 26 — issues carry the issue-fix review sections (`fix_request`, `fix_run`,
#      `fix_thread`); an older issue validator warns on them as unknown and an
#      older reader has no accessor.
# 27 — issues carry `fix_followup` (the follow-up on a proposed pull request)
#      and fix requests the "followup" source; an older issue validator refuses
#      the source.
# 28 — issues carry `fix_public` (what the issue-fix public loop has set and
#      posted on GitHub) and fix requests the "public" source; an older issue
#      validator refuses the source.
# 29 — an issue's `fix_run` carries `superseded` (someone else's pull request
#      that took the issue up); an older worker reads past it and goes on to
#      ask, answer, retry and propose on that attempt.
# 30 — the threat_evidence table (an append-only capture of each PR the threat
#      scan flags malicious); an older threat scan flags a malicious PR without
#      preserving its evidence.
# 31 — PR records carry `reviews.design` (the Prospector-run design review) and
#      a `design_run` claim; an older ingest rebuilds `reviews` from GitHub alone
#      and drops the design review.
# 32 — an analysis may carry the `close-wontfix` disposition; an older validator
#      refuses it.
# 33 — a PR's `display` section carries no `why`; an older validator refuses it.
# 34 — issues carry `fix_triage` (whether an issue is worth a fix attempt); an
#      older issue validator warns on it as unknown and an older hunter queues
#      the issues it skips.
# 35 — PR and issue records carry `responses` (how the author answered our last
#      action) and PRs `response_ack` (an operator marked it seen), replacing
#      the `responses` and `response_acks` registries an older app reads.
# 36 — open PRs and issues carry `author_return` (the closes their author came
#      back to, recorded by the responses sweep); an older app computes them
#      itself and never reads the section.
# 37 — an issue's `fix_followup` carries `approved` (an operator approved the
#      pull request as it stands, perhaps as a partial fix) and hand-backs mark
#      `judged.outside`; an older worker reads past both, keeps re-handing the
#      pull request back, and re-renders a partial approval as "Fixes #N".
# 38 — the review_verdicts table (one append-only row per run of Prospector's
#      own reviewers); an older checkout's reviewers would run without recording.
# 39 — an issue's `fix_choice` names another author's pull request an operator
#      chose as its fix, and that PR carries `backing`; an older worker reads
#      past both and fixes and proposes the issue again.
# 40 — an issue fix's review coverage may carry the "out-of-scope" status and its
#      claims a `ruling`; an older validator drops a review carrying the status,
#      reads the fix as unchecked or partial, and proposes it without "Fixes #N".
# 41 — an issue's `fix_followup` counts its `revisions` when one finishes, up to
#      six, and `revision_faults` apart; an older worker counts them when queued
#      and hands the pull request back after two.
# 42 — retry counters that end a lane's retries at one head: a PR's fix_request
#      `failures` (and `result.review_failures`), a released `security_run` /
#      `design_run` that keeps its `failures`, an issue's `fix_triage.fails` and
#      fix request `requeues`. An older worker's writes drop them, so its
#      retries of that head never end, and an older hunter reads a failed
#      triage as a standing skip.
# 43 — an issue's `fix_request` may carry `feature` and the issue a
#      `feature_decision` / `feature_screen`; an older worker builds an approved
#      feature as a defect fix without its spec and ends it `not-a-defect`.
# 44 — a PR's verify signals carry `e2e` (the in-app regression leg) and a pin
#      its `e2e_baseline`; an older judge re-run ignores a confirmed e2e
#      regression and writes verified-fix.
# 45 — a PR's verify signals carry no `regress` and a pin no
#      `baseline_failing`; an older judge holds a red->green with no
#      regress leg as an incomplete run, and an older verify refuses the pin.
# 46 — a PR's design review may carry an operator's `override`, which passes
#      its bar; an older checkout reads the approved PR as design-blocked and
#      its autofix aims at the approved findings.
# 47 — a PR's `responses` may be measured from the blocking feedback on its
#      head (`our_action.kind` "head-feedback"); an older sweep rebuilds every
#      section without it, so the two sweeps rewrite each other's sections.
# 48 — a PR may carry `rebase_ask` (we asked its author to rebase that head),
#      blocking feedback an abandoned close weighs; an older lane closes a PR
#      held only by CI on an old base, and an older backlog sweep asks without
#      stamping it.
# 49 — a PR's `signals.ci_failures` carries the `basis` its verdict was judged
#      from, which lets ingest skip the full read; an older sweep rewrites it
#      without one on every PR, so every ingest reads the corpus in full.
# 50 — an issue's `fix_triage` names its `primary` request under report bar 2,
#      which re-judges split-only asks, and `fix_followup` carries `subissues`;
#      an older worker reads a bar-2 `go` as stale and asks the author to split
#      the report again.
# 51 — PRs carry `product_fit` (whether a standalone PR belongs in core, per
#      the profile's scope rules) and an analysis may carry `scope_rule` and
#      `source`; an older orphan pass re-dispositions a screened PR as merge,
#      and an older reconcile drops the rule its close comment cites.
# 52 — an issue's fix_scan may be `obsolete`, with its `evidence` and
#      `explanation`, and names the `criteria` it was judged under; an older
#      validator refuses the status, and an older find-fixed drops `criteria`.
STORE_SCHEMA_VERSION = 52

# saved_at is a microsecond-resolution ISO timestamp stamped on every save — when
# the store row was last written (distinct from `updated_at`, which mirrors the
# upstream entity's own timestamp). A cached reader keeps the max saved_at it has
# seen and refetches only rows with `saved_at > watermark`, so the database does
# the change-filtering. ISO text compares chronologically, so the filter is a
# plain string comparison.
prs = Table(
    "prs", METADATA,
    Column("pr", Integer, primary_key=True),
    Column("data", _JSON, nullable=False),
    Column("disposition", String, index=True),
    Column("state", String, index=True),
    Column("security_verdict", String, index=True),
    Column("head_sha", String),
    Column("updated_at", String),
    Column("saved_at", String, index=True),
)

clusters = Table(
    "clusters", METADATA,
    Column("id", Integer, primary_key=True),
    Column("data", _JSON, nullable=False),
    Column("outcome", String, index=True),
    Column("deleted", Boolean, index=True),  # soft-delete tombstone; reaped out of band
    Column("updated_at", String),
    Column("saved_at", String, index=True),
)

issues = Table(
    "issues", METADATA,
    Column("issue", Integer, primary_key=True),
    Column("data", _JSON, nullable=False),
    Column("disposition", String, index=True),
    Column("state", String, index=True),
    Column("updated_at", String),
    Column("saved_at", String, index=True),
)

issue_clusters = Table(
    "issue_clusters", METADATA,
    Column("id", Integer, primary_key=True),
    Column("data", _JSON, nullable=False),
    Column("canonical", Integer),
    Column("updated_at", String),
    Column("saved_at", String, index=True),
)

# GitHub repository security alerts (code scanning / Dependabot / secret
# scanning), one row per alert. `id` is the stable synthetic key
# alert_store.alert_id(source, number); the per-source alert number rides in
# the `number` mirror column.
alerts = Table(
    "alerts", METADATA,
    Column("id", Integer, primary_key=True),
    Column("data", _JSON, nullable=False),
    Column("source", String, index=True),
    Column("number", Integer, index=True),
    Column("state", String, index=True),
    Column("severity", String, index=True),
    Column("updated_at", String),
    Column("saved_at", String, index=True),
)

# GitHub repository security advisories, one row per GHSA id. `id` is
# advisory_store.advisory_id(ghsa_id): the twelve GHSA symbols read as one
# base-21 integer, so the key decodes back to the id it came from.
advisories = Table(
    "advisories", METADATA,
    Column("id", BigInteger, primary_key=True),
    Column("data", _JSON, nullable=False),
    Column("ghsa_id", String, index=True),
    Column("state", String, index=True),
    Column("severity", String, index=True),
    Column("updated_at", String),
    Column("saved_at", String, index=True),
)

activity = Table(
    "activity", METADATA,
    Column("rowid", Integer, primary_key=True, autoincrement=True),
    Column("at", String, index=True),
    Column("kind", String, index=True),
    Column("operator", String, index=True),
    Column("pr", Integer, index=True),
    Column("dry_run", Boolean, index=True),
    Column("data", _JSON, nullable=False),
)

chat_messages = Table(
    "chat_messages", METADATA,
    Column("rowid", Integer, primary_key=True, autoincrement=True),
    Column("operator", String, index=True),
    Column("ctx_id", String, index=True),
    Column("role", String),
    Column("text", String),
    Column("at", String),
)

runs = Table(
    "runs", METADATA,
    Column("rowid", Integer, primary_key=True, autoincrement=True),
    Column("kind", String, index=True),  # "pr", "issue", or "alert" ledger
    Column("data", _JSON, nullable=False),
    Column("ts", String, index=True),
)

registries = Table(
    "registries", METADATA,
    # "threats" | "action_items" | "schema" | "repo"
    #   | "schema_fingerprint"
    Column("name", String, primary_key=True),
    Column("data", _JSON, nullable=False),
)

# Shared cache of fetched PR diffs, one row per PR head. A head's diff never
# changes, so rows are immutable once written; `body` is the same
# MAX_DIFF_BYTES-capped text the machine-local file cache holds (diff_cache.py
# is the writer and owns the cap). `pr` labels the row for inspection and may
# be NULL when the head no longer maps to a known PR.
diffs = Table(
    "diffs", METADATA,
    Column("head_sha", String, primary_key=True),
    Column("pr", Integer, index=True),
    Column("body", String, nullable=False),
    Column("fetched_at", String),
)

# Evidence of each PR the threat scan flagged malicious, one row per capture of a
# flagged head (pipeline/threat_evidence.py is the writer). Rows are insert-only.
# The diffs live gzip-compressed in the binary columns; `data` is the capture's
# record and holds no diff text, so nothing reading the table as text sees a
# payload.
threat_evidence = Table(
    "threat_evidence", METADATA,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("pr", Integer, index=True),
    Column("head_sha", String, index=True),
    Column("author", String, index=True),
    Column("captured_at", String, index=True),
    Column("complete", Boolean),
    Column("data", _JSON, nullable=False),
    Column("diff_gz", LargeBinary),
    Column("prior_gz", LargeBinary),
)

agent_memory = Table(
    "agent_memory", METADATA,
    Column("rowid", Integer, primary_key=True, autoincrement=True),
    Column("id", String, unique=True),
    Column("at", String, index=True),
    Column("author", String),
    Column("text", String),
    Column("why", String),
    Column("tags", _JSON),
)

training_decisions = Table(
    "training_decisions", METADATA,
    Column("rowid", Integer, primary_key=True, autoincrement=True),
    Column("at", String, index=True),
    Column("pr", Integer, index=True),
    Column("decision", String, index=True),
    Column("by", String, index=True),
    Column("dry_run", Boolean, index=True),
    Column("data", _JSON, nullable=False),
)

# One row per run of a Prospector-run reviewer (pipeline/verdict_log.py is the
# writer). Rows are append-only but for `label`, the one field a person sets
# later. `inputs_gz` holds the run's filled inputs gzip-compressed; `data` is the
# reviewer's output, which may quote them.
review_verdicts = Table(
    "review_verdicts", METADATA,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("at", String, index=True),
    Column("reviewer", String, index=True),
    Column("subject_kind", String, index=True),
    Column("subject", Integer, index=True),
    Column("head_sha", String),
    Column("base_sha", String),
    Column("prompt_sha", String, index=True),
    Column("model", String),
    Column("verdict", String, index=True),
    Column("data", _JSON, nullable=False),
    Column("inputs_gz", LargeBinary),
    Column("label", _JSON),
)


def activity_row(event: dict) -> dict:
    """Project an activity event into the activity table's hot columns + full
    `data`. `pr` is coerced to int (or None); `dry_run` to bool."""
    pr = event.get("pr")
    pr = pr if isinstance(pr, int) else (int(pr) if isinstance(pr, str) and pr.isdigit() else None)
    return {
        "at": event.get("at"),
        "kind": event.get("kind"),
        "operator": event.get("operator"),
        "pr": pr,
        "dry_run": bool(event.get("dry_run")),
        "data": event,
    }


def training_decision_row(rec: dict) -> dict:
    """Project a captured human decision into the training_decisions table's hot
    columns + full `data`. `pr` is coerced to int (or None); `dry_run` to bool."""
    pr = rec.get("pr")
    pr = pr if isinstance(pr, int) else (int(pr) if isinstance(pr, str) and pr.isdigit() else None)
    return {
        "at": rec.get("at"),
        "pr": pr,
        "decision": rec.get("decision"),
        "by": rec.get("by"),
        "dry_run": bool(rec.get("dry_run")),
        "data": rec,
    }


def mirror_pr(rec: dict) -> dict:
    meta = rec.get("meta") or {}
    analysis = rec.get("analysis") or {}
    security = rec.get("security") or {}
    return {
        "pr": rec["pr"],
        "disposition": analysis.get("disposition"),
        "state": meta.get("state"),
        "security_verdict": security.get("verdict"),
        "head_sha": meta.get("head_sha"),
        "updated_at": meta.get("updated_at"),
    }


def mirror_cluster(rec: dict) -> dict:
    return {
        "id": rec["id"],
        "outcome": rec.get("outcome"),
        "deleted": bool(rec.get("deleted")),
        "updated_at": rec.get("checked_at"),
    }


def mirror_issue(rec: dict) -> dict:
    meta = rec.get("meta") or {}
    analysis = rec.get("analysis") or {}
    return {
        "issue": rec["issue"],
        "disposition": analysis.get("disposition"),
        "state": meta.get("state"),
        "updated_at": meta.get("updated_at"),
    }


def mirror_issue_cluster(rec: dict) -> dict:
    return {
        "id": rec["id"],
        "canonical": rec.get("canonical"),
        "updated_at": rec.get("checked_at"),
    }


def mirror_alert(rec: dict) -> dict:
    meta = rec.get("meta") or {}
    return {
        "id": rec["id"],
        "source": meta.get("source"),
        "number": meta.get("number"),
        "state": meta.get("state"),
        "severity": meta.get("severity"),
        "updated_at": meta.get("updated_at"),
    }


def mirror_advisory(rec: dict) -> dict:
    meta = rec.get("meta") or {}
    return {
        "id": rec["id"],
        "ghsa_id": meta.get("ghsa_id"),
        "state": meta.get("state"),
        "severity": meta.get("severity"),
        "updated_at": meta.get("updated_at"),
    }
