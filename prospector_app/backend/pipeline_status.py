"""Pipeline status — last-run times per phase and PR/issue coverage stats.

Reads the runs ledgers (PR store + issue store) for phase timing, the PR store
for freshness-split PR coverage (current / stale / never per fact, plus how
many open PRs' diffs a threat scan run here fetches), and the issue store for
the issue-analysis backlog.
"""
from __future__ import annotations

import itertools
import statistics
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import TYPE_CHECKING

from pipeline import cluster_driver
from pipeline import diff_cache
from pipeline import freshness
from pipeline import gates
from pipeline import storekit
from pipeline import threat_scan
from prospector_app.backend import data

if TYPE_CHECKING:
    from pipeline.model import Pr
    from prospector_app.backend import jobs

# Canonical phase names → human label
PHASE_LABELS: dict[str, str] = {
    "ingest": "Ingest",
    "cluster": "Clustering",
    "analyze:commit": "Analysis",
    "threat-scan": "Threat scan",
    "security:commit": "Security review",
}

# The runs-ledger phases a card's freshness reads. A card names every ledger
# phase that keeps its fact current; a card absent here reads its own key.
PHASE_LEDGER: dict[str, tuple[str, ...]] = {
    "cluster": ("cluster:commit", "cluster:assign"),
    "threat-scan": ("threat-scan", "threat-scan:heads"),
}

# How many of the most recent samples an estimate reads: few enough to follow
# a changed pipeline, model or machine within two runs, enough for the middle
# one to ignore a single slow or lucky run.
_ESTIMATE_SAMPLES = 3
# The threat-scan estimate fits two rates to its sweeps, so it reads more.
_SWEEP_SAMPLES = 8

# Ledger phases whose records mix sweeps over every open PR with targeted
# reruns over a few (`threat_scan.py --only`, run by a reingest or a cluster
# triage), each with the stat counting the PRs a record covered. A record is a
# sweep when that count reaches _SWEEP_SHARE of the PRs open now; a targeted
# rerun's time is mostly startup and says nothing about a sweep's.
_SWEEP_STAT: dict[str, str] = {"threat-scan": "scanned"}
_SWEEP_SHARE = 0.25


def _last_runs(records: list[storekit.RunRecord]) -> dict[str, str]:
    """{phase: finished_at} for the most recent run of each phase in `records`."""
    latest: dict[str, str] = {}
    for rec in records:
        if not isinstance(rec, storekit.PhaseRun):
            continue
        finished = rec.finished or rec.started
        if finished and (rec.phase not in latest or finished > latest[rec.phase]):
            latest[rec.phase] = finished
    return latest


def _issue_runs() -> list[storekit.RunRecord]:
    """The issue pipeline's own runs ledger — a separate store from the PR
    store's, oldest first, served from the app's cached snapshot."""
    from prospector_app.backend import issues
    return issues.cached_runs()


def _elapsed_seconds(started: str | None, finished: str | None) -> float | None:
    start, end = storekit.parse_ts(started), storekit.parse_ts(finished)
    if start is None or end is None:
        return None
    seconds = (end - start).total_seconds()
    return seconds if seconds > 0 else None


def _typical(recent: Iterable[float]) -> float | None:
    """The middle of the first _ESTIMATE_SAMPLES values of `recent` (the higher
    of two), so always one of them; None when it yields none."""
    values = list(itertools.islice(recent, _ESTIMATE_SAMPLES))
    return statistics.median_high(values) if values else None


def _seconds_per_unit(records: list[storekit.RunRecord], phase: str, count_key: str) -> float | None:
    """Typical seconds-per-unit for `phase`, over its most recent runs that
    recorded a real elapsed duration alongside a positive `stats.<count_key>`
    (a run stamped `started == finished`, or missing the count, carries no
    rate information)."""
    def rates() -> Iterator[float]:
        for rec in reversed(records):
            if not isinstance(rec, storekit.PhaseRun) or rec.phase != phase:
                continue
            seconds = _elapsed_seconds(rec.started, rec.finished)
            n = rec.raw.get("stats", {}).get(count_key)
            if seconds is not None and isinstance(n, int) and n > 0:
                yield seconds / n
    return _typical(rates())


def _ledger_seconds(records: list[storekit.RunRecord], phases: tuple[str, ...],
                    open_prs: int) -> float | None:
    """Typical duration of a whole run over `phases`: each phase's typical
    timed sweep, summed. None while any phase has no timed sweep."""
    def sweeps(phase: str) -> Iterator[float]:
        for rec in reversed(records):
            if isinstance(rec, storekit.PhaseRun) and rec.phase == phase and _is_sweep(rec, open_prs):
                seconds = _elapsed_seconds(rec.started, rec.finished)
                if seconds is not None:
                    yield seconds
    per_phase = [_typical(sweeps(phase)) for phase in phases]
    return None if None in per_phase else sum(s for s in per_phase if s is not None)


def _is_sweep(rec: storekit.PhaseRun, open_prs: int) -> bool:
    stat = _SWEEP_STAT.get(rec.phase)
    if stat is None:
        return True
    n = rec.raw.get("stats", {}).get(stat)
    return isinstance(n, int) and n > 0 and n >= open_prs * _SWEEP_SHARE


def _count_stat(rec: storekit.PhaseRun, key: str) -> int:
    n = rec.raw.get("stats", {}).get(key)
    return n if isinstance(n, int) and n > 0 else 0


def _threat_scan_seconds(records: list[storekit.RunRecord], open_prs: int,
                         to_fetch: int) -> float | None:
    """Projected wall-clock of a threat-scan sweep over `open_prs` PRs that
    fetches `to_fetch` diffs, from the recent timed sweeps in `records`: a
    per-PR rate (the store load, the scan, the restamps), the median over
    sweeps that fetched nothing, plus a per-diff rate, the median over sweeps
    that fetched or failed to fetch diffs of their time beyond the per-PR part,
    per diff. With no fetch-free sweep, a fetching sweep's whole time is its
    fetches'. Medians, so one sweep on a slow store does not set a rate. None
    while the history cannot price the workload."""
    plain: list[float] = []
    fetching: list[tuple[float, int, int]] = []
    for rec in reversed(records):
        if (not isinstance(rec, storekit.PhaseRun) or rec.phase != "threat-scan"
                or not _is_sweep(rec, open_prs)):
            continue
        seconds = _elapsed_seconds(rec.started, rec.finished)
        if seconds is None:
            continue
        scanned = _count_stat(rec, "scanned")
        fetched = _count_stat(rec, "fetched") + _count_stat(rec, "fetch_failed")
        if fetched:
            if len(fetching) < _SWEEP_SAMPLES:
                fetching.append((seconds, scanned, fetched))
        elif len(plain) < _SWEEP_SAMPLES:
            plain.append(seconds / scanned)
    per_pr = statistics.median(plain) if plain else None
    if not to_fetch:
        return per_pr * open_prs if per_pr is not None else None
    if not fetching:
        return None
    base = per_pr or 0.0
    per_diff = statistics.median(max(seconds - base * scanned, 0.0) / fetched
                                 for seconds, scanned, fetched in fetching)
    return base * open_prs + per_diff * to_fetch


def _open_prs() -> int:
    return sum(1 for pr in data.prs().values() if pr.state == "open")


def _ledger_records(name: str) -> list[storekit.RunRecord]:
    """One named runs ledger, oldest first: the PR store's, the issue store's,
    or the alert store's."""
    if name == "pr":
        return data.runs()
    if name == "issue":
        return _issue_runs()
    from prospector_app.backend import alert_data
    return alert_data.runs()


def _job_history(kind: str) -> tuple[float, int | None, str] | None:
    """The typical one of this machine's most recent successful runs of job
    `kind`, as its duration and the count it was given (None for a job without
    one), with when the newest of them finished; None when it has none."""
    from prospector_app.backend import jobs
    samples: list[tuple[float, int | None, str]] = []
    for job in sorted(jobs.JOBS.values(), key=lambda j: j["id"], reverse=True):
        if job["kind"] != kind or job["status"] != "done" or job["finished"] is None:
            continue
        seconds = _elapsed_seconds(job["started"], job["finished"])
        if seconds is not None:
            samples.append((seconds, job["count"], job["finished"]))
        if len(samples) == _ESTIMATE_SAMPLES:
            break
    typical = _typical(seconds for seconds, _, _ in samples)
    if typical is None:
        return None
    return typical, next(count for seconds, count, _ in samples if seconds == typical), samples[0][2]


def _job_seconds(kind: str, records: list[storekit.RunRecord],
                 open_prs: int = 0) -> tuple[float | None, int | None]:
    """How long a run of job `kind` typically takes, and the count that run
    was given: from `_job_history`, else from `records`, the job's ledger."""
    from prospector_app.backend import jobs
    history = _job_history(kind)
    if history is not None:
        return history[:2]
    ledger = jobs.JOB_SPECS[kind].get("ledger")
    return (_ledger_seconds(records, ledger[1], open_prs) if ledger else None), None


def job_runtimes() -> dict[str, dict[str, str | float | None]]:
    """Per Control-tab job kind: when it last ran and how long a whole run
    typically takes. The duration is that of the typical one of this machine's
    recent successful runs of the job, with `typical_count` the count that run
    was given; without any, a job with a ledger mapping reads the ledger
    (`_job_seconds`). A phase in _SWEEP_STAT reads only its sweeps, for
    both the stamp and the duration.
    `failed_job` and `failed_at` name this machine's newest run of the job
    when it failed since `last_run`. A job with none of these is left out."""
    from prospector_app.backend import jobs
    ledgers: dict[str, list[storekit.RunRecord]] = {}
    out: dict[str, dict[str, str | float | None]] = {}
    for kind, spec in jobs.JOB_SPECS.items():
        ledger = spec.get("ledger")
        if ledger is None:
            history = _job_history(kind)
            if history is not None:
                out[kind] = {"last_run": history[2], "typical_seconds": history[0],
                             "typical_count": history[1]}
            continue
        name, phases = ledger
        if name not in ledgers:
            ledgers[name] = _ledger_records(name)
        records = ledgers[name]
        open_prs = _open_prs() if any(phase in _SWEEP_STAT for phase in phases) else 0
        stamps = [rec.finished or rec.started for rec in records
                  if isinstance(rec, storekit.PhaseRun) and rec.phase in phases
                  and _is_sweep(rec, open_prs)]
        last = max((stamp for stamp in stamps if stamp), default=None)
        typical, count = _job_seconds(kind, records, open_prs)
        out[kind] = {"last_run": last, "typical_seconds": typical, "typical_count": count}
    for kind, job in _failed_jobs(out).items():
        out.setdefault(kind, {"last_run": None, "typical_seconds": None,
                              "typical_count": None}).update(
            failed_job=job["id"], failed_at=job["finished"])
    return out


def _failed_jobs(runtimes: dict[str, dict[str, str | float | None]]) -> dict[str, jobs.Job]:
    """Per job kind, this machine's newest finished run when it failed after
    the kind's last recorded run."""
    from prospector_app.backend import jobs
    newest: dict[str, jobs.Job] = {}
    for job in jobs.JOBS.values():
        prior = newest.get(job["kind"])
        if job["status"] in ("done", "failed") and (prior is None or job["id"] > prior["id"]):
            newest[job["kind"]] = job
    out: dict[str, jobs.Job] = {}
    for kind, job in newest.items():
        last = runtimes.get(kind, {}).get("last_run")
        since = storekit.parse_ts(last) if isinstance(last, str) else None
        failed = storekit.parse_ts(job["finished"])
        if job["status"] == "failed" and (since is None or (failed is not None and failed > since)):
            out[kind] = job
    return out


def _issue_coverage() -> dict:
    """Issue coverage counts: how many open issues have a current analysis vs.
    are still pending — the same missing-or-stale selection
    issue_analyze_driver.pending uses. Computed over the app's cached light
    issue snapshot, so a request does no whole-store fetch."""
    from issue_triage import issue_analyze_driver
    from prospector_app.backend import issues
    all_issues = issues.cached_issues()
    open_issues = [i for i in all_issues.values() if i.state == "open"]
    states, _ = issues._store_pr_states()
    pending = sum(issue_analyze_driver.analysis_due(i, states) for i in open_issues)
    return {
        "total": len(all_issues),
        "open": len(open_issues),
        "analyzed": len(open_issues) - pending,
        "pending_analysis": pending,
    }


def _pr_coverage(all_prs: dict[int, Pr], diffs_dir: Path) -> dict:
    """PR coverage split by freshness over the open PRs — the population every
    phase acts on; `tracked` is the whole store, closed and merged included.
    For each per-PR fact, `current` counts stamps computed against the PR's
    present head, `stale` stamps outdated by a later push, and `never` PRs no
    run has stamped. Clustering, analysis and security review leave out the
    `exempt` dependency bumps (gates.bump_exempt). `blocked` counts the pending
    PRs a phase's job cannot reach until the phase before it runs: automation
    PRs clustering takes only once threat-scanned, and analysis's unclustered
    PRs. The threat scan reads diffs from this machine's local cache and first
    fetches the current-head diff of every open PR it holds none for, scanned
    or not, so `diff_uncached_here` counts the fetches the next scan run from
    this app makes (less the automation bumps it leaves unfetched) — a
    workload hint, not a coverage boundary."""
    tracked = len(all_prs)
    all_prs = {n: pr for n, pr in all_prs.items() if pr.state == "open"}
    total = len(all_prs)
    scoped = [pr for pr in all_prs.values() if not gates.bump_exempt(pr)]

    def split(section: str) -> dict[str, int]:
        current = sum(1 for pr in scoped if freshness.is_current(pr, section))
        present = sum(1 for pr in scoped if pr.section(section))
        return {"current": current, "stale": present - current, "never": len(scoped) - present}

    threat = {"current": 0, "stale": 0, "never": 0, "diff_uncached_here": 0}
    for pr in all_prs.values():
        if pr.head_sha and not (diffs_dir / f"{pr.head_sha}.diff").exists():
            threat["diff_uncached_here"] += 1
        if threat_scan.stamped_at_head(pr):
            threat["current"] += 1
        else:
            threat["stale" if pr.section("threat") else "never"] += 1

    unclustered = [pr for pr in scoped if not pr.section("cluster")]
    cluster = {"current": len(scoped) - len(unclustered), "stale": 0, "never": len(unclustered),
               "blocked": sum(1 for pr in unclustered
                              if not (freshness.is_current(pr, "summary")
                                      or cluster_driver.summarizable(pr)))}
    analysis = {**split("analysis"),
                "blocked": sum(1 for pr in unclustered if not freshness.is_current(pr, "analysis"))}
    return {
        "tracked": tracked,
        "total": total,
        "exempt": total - len(scoped),
        "cluster": cluster,
        "analysis": analysis,
        "security": split("security"),
        "threat": threat,
    }


def status() -> dict:
    """Return pipeline phase timing + PR and issue coverage stats."""
    pr_runs = data.runs()
    last_runs = _last_runs(pr_runs)

    phases = []
    for phase_key, label in PHASE_LABELS.items():
        ledger = PHASE_LEDGER.get(phase_key, (phase_key,))
        phases.append({
            "phase": phase_key,
            "label": label,
            "last_run": max((last_runs[k] for k in ledger if k in last_runs), default=None),
        })
    issue_runs = _issue_runs()
    last_issue_runs = _last_runs(issue_runs)
    phases.append({
        "phase": "issue-ingest",
        "label": "Issue ingest",
        "last_run": last_issue_runs.get("ingest"),
    })
    phases.append({
        "phase": "issue-analyze",
        "label": "Issue analysis",
        "last_run": last_issue_runs.get("analyze"),
    })

    coverage = _pr_coverage(data.prs(), diff_cache.DIFFS)
    return {
        "phases": phases,
        "coverage": coverage,
        "issue_coverage": _issue_coverage(),
        # Rough durations from recent history: the Ingest job, a whole threat
        # scan over this machine's open PRs and diff fetches, and per-unit
        # rates for the Control tab to project onto however many clusters or
        # issues a job is about to run over. None where the history holds no
        # timed run to sample from.
        "estimates": {
            "ingest_seconds": _job_seconds("ingest", pr_runs)[0],
            "threat_scan_seconds": _threat_scan_seconds(
                pr_runs, coverage["total"], coverage["threat"]["diff_uncached_here"]),
            "analyze_clusters_seconds_per_cluster": _seconds_per_unit(pr_runs, "analyze:commit", "attempted"),
            "issue_analyze_seconds_per_issue": _seconds_per_unit(issue_runs, "analyze", "attempted"),
        },
    }
