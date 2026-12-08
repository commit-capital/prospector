"""The autofix worker: drains queued fix_requests by acting on contributor PR
head branches, one PR at a time, inside the app backend process.

It runs ONLY where TRIAGE_FIX_WORKER=1 is set — the machine holding the machine
user's SSH key. Every other app backend serves the same queue/approve API and
starts no worker; the queue lives in the shared store, so a click anywhere
reaches the runner here within one poll tick.

All git mechanics go through prospector_app/agent/resubmit, which owns the push
identity, the "Allow edits from maintainers" preflight, the pinned lease, and
the fence that refuses any ref that is not the open PR's head. The worker
decides *which* PR gets *which* action and whether the result may be pushed; it
never runs git itself.

Every action is probed before it is pushed: the mechanics run in full, the
resulting tree goes through the compile preflight, and the request parks as
`awaiting-review` with its evidence unless TRIAGE_FIX_AUTOPUSH names the action.
So the hunter can be left on against a repository it never touches.

A mechanical rebase that pauses on real conflicts escalates, for
operator-clicked requests only, to an agent-authored merge resolution that
parks as a `resolve` request for review. A queued `resolve` goes straight to
that merge, and becomes an `update` when the base merges cleanly.

A parked mechanical request keeps no worktree — push_approved re-derives it
against whatever base is current then, which is what stops a browsable backlog
from accumulating clones or pushing a result proven against a base that has
since moved. An agent-authored `fix` or `resolve` is not reproducible, so it
keeps its tree and pushes the reviewed change verbatim.

With TRIAGE_FIX_AUTOHUNT=1 an empty queue turns the drain loop into a hunter: it
queues the eligible PRs whose gates an autofix could plausibly clear — every
action one unattended attempt per head, so a refused run rests until the
author pushes. With TRIAGE_FIX_HUNT_FIX=1 on top, the hunter also queues
agent-authored `fix` actions — at most TRIAGE_FIX_HUNT_LIMIT in flight — for
mergeable, CI-passing PRs scored below the review bar. An operator-queued
request always wins the next pick.
"""
from __future__ import annotations

import json
import os
import stat
import re
import subprocess
import tempfile
import threading
import time
import traceback
from contextlib import AbstractContextManager, nullcontext
from datetime import datetime, timezone
from pathlib import Path
from collections.abc import Callable
from typing import TYPE_CHECKING, NamedTuple, Protocol

from pipeline import bot_token
from pipeline import (author_fix, blob_pins, capacity, ci_signal, compile_preflight, describe_pr, diffpaths, freshness,
                      gates, gh, headless_agent, objections, profile, resolve_conflicts,
                      resolve_evidence, review_fix, review_policy, review_resolve,
                      reviewers, risktier, settings, storekit, verify_driver)
from pipeline.storekit import now as _now
from prospector_app.backend import (activity, data, executor, fix_queue, handback, lane_health,
                                    lane_pause, profile_gate, review_refresh, safety_guard,
                                    sandbox_check, schema_gate, service,
                                    verify_worker, worker_log, worker_selftest)
from prospector_app.backend.resubmit_identity import unattended_env, worker_env

if TYPE_CHECKING:
    from pipeline.model import Pr
    from pipeline.store import Store

POLL_SECONDS = 15.0

# Largest authored patch the queue will carry. The approve path re-applies these
# exact bytes on whichever machine pushes, so a patch is stored whole or not at
# all — a truncated one would neither apply nor show the operator what they are
# approving. A change this large is past what an unattended agent should be
# writing, so exceeding the cap refuses the request rather than trimming it.
PATCH_CHARS = 200_000

# Captured resubmit output kept on a request the worker has to mark failed.
TAIL_CHARS = 4000


def _shown_patch(patch: str) -> dict[str, str | bool]:
    """The parked change the operator reviews, whole up to PATCH_CHARS, with a
    flag when it was cut there."""
    if len(patch) <= PATCH_CHARS:
        return {"patch": patch}
    return {"patch": patch[:PATCH_CHARS], "patch_truncated": True}

# resubmit exits that describe a world that moved rather than a decision:
# a git/network failure or a git/gh call that timed out (4), refs that shifted
# under the pin (6), and a push the remote rejected (7). Retrying re-reads the
# live PR and re-pins, which is exactly the remedy. Every other exit resubmit
# returns is a judgment — the PR is closed, the merge conflicts, the fence
# refused the ref — and repeating it changes nothing. An exception resubmit
# does not catch is this machine's fault: the interpreter prints a traceback
# and exits 1, and `_fail_if_crashed` fails the request.
TRANSIENT_EXITS = {4, 6, 7}

# The line Python prints above an uncaught exception's traceback.
TRACEBACK_HEADER = "Traceback (most recent call last):"

# How many times a transient failure is re-queued before it is left for a human.
MAX_ATTEMPTS = 3

# What resubmit says when a PR's history holds merge commits it will not
# flatten; a hunted rebase reads it and takes a base merge instead.
MERGE_COMMITS_MARK = "contains merge commits"

# How often an idle worker looks for runs and parked resolves a worker that
# went offline left behind.
RECLAIM_SECONDS = 300.0

# How long a re-queued request rests before pickup, so a moving base or a
# flaking remote gets time to settle instead of burning the attempt cap in one
# minute.
TRANSIENT_RETRY_SECONDS = 300.0

REPO_ROOT = Path(__file__).resolve().parents[2]
RESUBMIT = REPO_ROOT / "prospector_app" / "agent" / "resubmit"

# The PR the drain loop is currently acting on (None when idle) — read by the
# heartbeat thread; `stop` ends both loops (tests set it).
state: dict[str, int | None] = {"current_pr": None}
stop = threading.Event()


# This backend's live worker threads. A restart reads them to tell a running
# worker from a stopped one, so a flag toggled twice never leaves two drain
# loops racing each other for pickups.
_threads: list[threading.Thread] = []

# How long shutdown waits for the loops to notice. A loop resting between polls
# ends at once; one inside a run finishes it first, so a caller that times out
# has signalled a stop, not failed to.
SHUTDOWN_TIMEOUT = 5.0


def running() -> bool:
    """Whether this backend's worker threads are alive."""
    return any(t.is_alive() for t in _threads)


def shutdown(timeout: float = SHUTDOWN_TIMEOUT) -> bool:
    """Signal the loops to end and wait up to `timeout` for them. Returns
    whether they are stopped — False means the stop is signalled and the work in
    flight is still finishing, which is not a failure."""
    if not running():
        _threads.clear()
        _clear_heartbeat()
        return True
    stop.set()
    for t in _threads:
        t.join(timeout=timeout)
    if running():
        return False
    _threads.clear()
    _clear_heartbeat()
    return True


def _clear_heartbeat() -> None:
    """Drop this worker's heartbeat on a clean stop, so a worker switched off
    on purpose is not escalated as one that went dark. Best-effort."""
    try:
        data.store().clear_fix_worker(settings.worker_id())
    except Exception:
        traceback.print_exc()


def enabled() -> bool:
    """Whether THIS backend is the autofix runner. Deliberately an exact opt-in:
    a machine says so in its own .env."""
    return settings.fix_worker_enabled()


def enabled_autohunt() -> bool:
    """Whether the idle auto-hunt runs on this backend. An exact opt-in like
    enabled(), and meaningful only alongside it."""
    return settings.fix_autohunt()


def key_safety_failure() -> str | None:
    """Why this machine must not run the worker, or None when it may.

    The push key is a passphrase-less credential that can write to contributor
    branches, and this is also the machine that runs untrusted contributor code
    in the verify sandbox. So the key must exist, be readable by its owner
    alone, and live outside the sandbox scratch root — properties asserted at
    startup rather than assumed."""
    if not settings.push_identity_configured():
        return ("no contributor-push identity is configured: set one up on the "
                "Setup tab, or TRIAGE_PUSH_LOGIN, TRIAGE_PUSH_EMAIL and "
                "TRIAGE_PUSH_SSH_KEY_FILE in .env")
    key = settings.push_ssh_key_file()
    assert key is not None  # push_identity_configured() proved it
    try:
        mode = key.stat().st_mode
    except OSError as e:
        return f"TRIAGE_PUSH_SSH_KEY_FILE is unreadable ({key}): {e}"
    if not stat.S_ISREG(mode):
        return f"TRIAGE_PUSH_SSH_KEY_FILE is not a regular file: {key}"
    if mode & (stat.S_IRWXG | stat.S_IRWXO):
        return (f"TRIAGE_PUSH_SSH_KEY_FILE is group/world-accessible: {key} "
                f"(chmod 600 it)")
    scratch = settings.verify_scratch().resolve()
    resolved = key.resolve()
    if resolved == scratch or scratch in resolved.parents:
        return (f"TRIAGE_PUSH_SSH_KEY_FILE lives under the sandbox scratch root "
                f"({scratch}) — move the key outside anything the sandbox can reach")
    return None


def beat() -> None:
    """Write this worker's liveness, autohunt opt-in, and today's continuation
    budget into the shared store."""
    st = data.store()
    st.save_fix_worker({
        "host": settings.worker_id(), "pid": os.getpid(),
        "last_beat": _now(), "current_pr": state["current_pr"],
        "autohunt": enabled_autohunt(),
        "objection_budget": {"used": _budget_used(st),
                             "limit": settings.fix_objection_budget()}})


# The heartbeat's view of today's continuation count, re-read from the ledger
# once a minute so the beat itself costs no ledger query.
_budget_cache: tuple[float, int] = (0.0, 0)


def _budget_used(st: Store) -> int:
    global _budget_cache
    at, used = _budget_cache
    if time.monotonic() - at >= 60.0:
        used = objections.used_today(st, settings.worker_id())
        _budget_cache = (time.monotonic(), used)
    return used


def recover_orphans() -> list[int]:
    """Mark failed the `running`/`pushing` requests no worker will finish: this
    host's own (an action does not survive the worker's process, so such a
    status claimed here is a restart's leftover) and any host's whose
    heartbeat has been silent past worker_health.OFFLINE_AFTER_SECONDS. A
    request a live host claimed is its run, never touched from here. Returns
    the PRs marked. A `failed` ending is what the hunter retries after its
    cooldown, so the work comes back around on whichever machine is up.

    A `pushing` orphan is reported as indeterminate: the push may or may not
    have gone out before the process died, so the operator re-reads the PR
    rather than the worker guessing."""
    marked: list[int] = []
    me = settings.worker_id()
    st = data.store()
    registry = st.load_fix_worker()
    with st.batch():
        in_flight = st.prs_matching(("fix_request", "status"), ["running", "pushing"])
        for n, rec in sorted(in_flight.items()):
            req = rec.fix_request or {}
            status = req.get("status")
            host = req.get("host")
            mine = host in (None, me)
            if not mine and not verify_worker.worker_offline(
                    str(host), registry, req.get("started_at") or req.get("queued_at")):
                continue
            who = ("the autofix worker restarted" if mine
                   else f"the autofix worker on {host} went offline")
            note = (f"{who} mid-run — nothing was pushed; it retries"
                    if status == "running" else
                    f"{who} mid-push — re-read the PR to see whether "
                    "the push landed before re-queueing")
            st.edit_pr(n).record_fix_request(
                "failed", req.get("action", "fix"), queued_at=req.get("queued_at"),
                started_at=req.get("started_at"), finished_at=_now(), error=note,
                source=req.get("source"), guidance=req.get("guidance"),
                objection=req.get("objection"), host=me,
                failures=int(req.get("failures") or 0) + 1,
                head_sha=req.get("against_head_sha"))
            marked.append(n)
    return marked


# How long a parked `resolve` waits for the worker that authored it before
# another worker gives the head back to the hunter. Only that worker can push
# the kept merge commit; past this its silence costs more than re-authoring.
RESOLVE_STRANDED_SECONDS = 24 * 3600.0


STALE_RESOLVE_REASON = ("the resolution no longer applies onto the current default branch "
                        "(it was authored against an older base); the head is handed back "
                        "to the hunter for a fresh resolve")


def _stale_resolve(req: dict) -> bool:
    """Whether a parked resolve's related-tests run found its patch no longer
    applies onto the current default branch."""
    run = (((req.get("result") or {}).get("auto_review") or {}).get("tests") or {}).get("run") or {}
    return run.get("exit") == gates.SENTINEL_PATCH_CONFLICT


def reclaim_stranded_resolves() -> list[int]:
    """Cancel the parked `resolve` requests no one can usefully push: this
    worker's own whose resolution no longer applies onto the current default
    branch, and any whose authoring worker has been offline longer than
    RESOLVE_STRANDED_SECONDS, since an approval only that worker can carry out
    waits on nothing. Either way the hunter re-authors them on a machine that
    is up. The cancel is stamped `reclaimed`, which is what re-arms the head
    for the hunter, and keeps any auto-review so a reviewer's rejection stays
    readable. Returns the PRs cancelled."""
    me = settings.worker_id()
    st = data.store()
    registry = st.load_fix_worker()
    now = datetime.now(timezone.utc)
    cancelled: list[int] = []
    for n, rec in sorted(data.prs().items()):
        req = rec.fix_request or {}
        if req.get("status") != "awaiting-review" or req.get("action") != "resolve":
            continue
        host = req.get("host")
        if host == me and _stale_resolve(req):
            _resubmit(n, "abort")
            _cancel(n, req, STALE_RESOLVE_REASON,
                    result={"reclaimed": {"from": me, "at": _now(), "stale": True}})
            cancelled.append(n)
            continue
        if not host or host == me:
            continue
        beat = ((registry.get("hosts") or {}).get(host) or {}).get("last_beat")
        since = storekit.seconds_since(beat, now)
        if since is None:
            since = float("inf")
        if since < RESOLVE_STRANDED_SECONDS:
            continue
        auto = (req.get("result") or {}).get("auto_review")
        _cancel(n, req, f"the worker that authored this resolution ({host}) has been "
                        f"offline for {since / 3600:.0f} hours and only it can push the "
                        f"kept merge; the head is handed back to the hunter",
                result={"reclaimed": {"from": host, "at": _now()},
                        **({"auto_review": auto} if auto else {})})
        cancelled.append(n)
    return cancelled


AUTO_SOURCES = fix_queue.AUTO_SOURCES
# The actions an agent carries out.
AGENT_ACTIONS = ("fix", "resolve", "describe")


def _unattended_agent(req: dict) -> bool:
    return req.get("source") in AUTO_SOURCES and req.get("action") in AGENT_ACTIONS


def _metering(n: int) -> AbstractContextManager[None]:
    """Book PR `n`'s request's agent spend as the fix lane's unattended work
    when the automation queued it."""
    rec = data.prs().get(n)
    req = (rec.fix_request or {}) if rec is not None else {}
    return capacity.metered("fix") if req.get("source") in AUTO_SOURCES else nullcontext()


def next_queued() -> int | None:
    """The best runnable PR, or None: every `queued` request, ranked operator
    picks before auto-picks and, within each group, oldest queued_at first — so
    an operator click never waits behind an earlier auto-queued request. Reads
    the backend's incremental store snapshot, so the scan costs no store
    round-trip.

    An agent action the automation queued waits while this machine's AI
    capacity gate is closed (lane_health.capacity_open), asked only when such a
    request leads; a mechanical one behind it still runs."""
    n = _oldest("queued")
    rec = data.prs().get(n) if n is not None else None
    if (rec is None or not _unattended_agent(rec.fix_request or {})
            or lane_health.capacity_open("fix")):
        return n
    return _oldest("queued", hold=_unattended_agent)


def next_approved() -> int | None:
    """The oldest request an operator approved for pushing, or None.

    A `resolve` is skipped unless this machine authored it: the merge commit
    being approved lives in that machine's worktree, and no other can rebuild
    it. Every other action re-derives from the store, so any machine may push
    one."""
    return _oldest("approved", mine_only=("resolve",))


# PRs whose auto-review last ended as a machine failure (a crashed or timed-out
# reviewer, a git error), by the monotonic time it happened. Held in memory so a
# restart — a recovered machine — retries immediately, while a live worker waits
# TRANSIENT_RETRY_SECONDS between attempts instead of spinning on one PR. The
# request's `result.review_failures` counts them; at MAX_ATTEMPTS the resolve
# waits for an operator.
_review_backoff: dict[int, float] = {}


def next_reviewable() -> int | None:
    """The oldest parked `resolve` this machine may auto-review, or None.

    Only when the deployment names `resolve` in TRIAGE_FIX_AUTOPUSH; only ones
    stamped with this host's name, because the kept merge worktree is the thing
    being judged (a record naming no host keeps its worktree on an unknown
    machine, and judging it here could only cancel work another can still
    push); only ones no auto-review has stamped (`_review_stands`), or whose
    stamped rejection is owed a continuation (`_continuation_owed`) that the
    profile and today's objection budget allow, an owed one the budget refuses
    resting so the budget is read once per rest; none whose review failed as
    a machine MAX_ATTEMPTS times; and none resting in
    _review_backoff."""
    if "resolve" not in settings.fix_autopush():
        return None
    me = settings.worker_id()
    may_continue: bool | None = None
    best_n: int | None = None
    best_key: str | None = None
    for n, rec in data.prs().items():
        req = rec.fix_request or {}
        if req.get("status") != "awaiting-review" or req.get("action") != "resolve":
            continue
        if req.get("host") != me:
            continue
        result = req.get("result") or {}
        if _review_stands(result.get("auto_review")) and not _continuation_owed(result):
            continue
        if int(result.get("review_failures") or 0) >= MAX_ATTEMPTS:
            continue
        rested_at = _review_backoff.get(n)
        if rested_at is not None and (time.monotonic() - rested_at
                                      < TRANSIENT_RETRY_SECONDS):
            continue
        if _continuation_owed(result):
            if may_continue is None:
                may_continue = ("objection" in profile.active().autofix.fixable_gates
                                and objections.budget_left(data.store(), me) > 0)
            if not may_continue:
                _review_backoff[n] = time.monotonic()
                continue
        key = str(req.get("queued_at") or "")
        if best_key is None or key < best_key:
            best_n, best_key = n, key
    return best_n


def _review_stands(auto: dict | None) -> bool:
    """Whether a stamped auto-review stands. A tier-0 stamp with no reviews
    holds no evidence for the operator, so it is judged again."""
    if auto is None:
        return False
    return bool(auto.get("reviews")) or (auto.get("tier") or {}).get("tier") != 0


def _judged_rejection(review: dict) -> bool:
    return review.get("verdict") != "safe" and not review.get("failed")


def _rejection_objection(review: dict) -> dict:
    """A reviewer's judged rejection of a resolve, as the objection a
    continuation answers."""
    return objections.build(
        "resolve-review",
        f"{review.get('lens')}-lens: {review.get('reason')}\n"
        + "\n".join(str(c) for c in review.get("concerns") or []),
        origin={"lens": review.get("lens"), "concerns": list(review.get("concerns") or [])})


def _continuation_owed(result: dict) -> bool:
    """Whether a stamped rejection outside tier 0 never had a continuation
    round answer it. The continuation starts from that rejection; the
    reviewers are not asked again."""
    auto = result.get("auto_review") or {}
    rejected = any(isinstance(r, dict) and _judged_rejection(r) for r in auto.get("reviews") or [])
    return rejected and (auto.get("tier") or {}).get("tier") != 0 and not result.get("rounds")


def _oldest(status: str, mine_only: tuple[str, ...] = (),
            hold: Callable[[dict], bool] | None = None) -> int | None:
    """The best PR at `status`: an operator's priority (queue_order, higher
    first), then operator picks before auto-picks and, within
    each, a maintainer's PR (gates.priority_author) first, then oldest. An action named in `mine_only` is passed over unless this
    machine recorded it (or the record names none, from before hosts were
    stamped) — it depends on state only that machine holds. A request `hold`
    names is passed over."""
    me = settings.worker_id()
    best_n: int | None = None
    best_key: tuple[float, bool, int, str] | None = None
    for n, rec in data.prs().items():
        req = rec.fix_request or {}
        if req.get("status") != status:
            continue
        if req.get("action") in mine_only and req.get("host") not in (None, me):
            continue
        if hold is not None and hold(req):
            continue
        if req.get("attempts") and not _rested(req, TRANSIENT_RETRY_SECONDS):
            continue
        key = fix_queue.run_order(rec, req)
        if best_key is None or key < best_key:
            best_n, best_key = n, key
    return best_n


def _resubmit(pr: int, *args: str, stdin: str | None = None,
              unattended: bool = False) -> subprocess.CompletedProcess[str]:
    """Run the resubmit helper, which owns every git mechanic and the push
    identity. The worker opts into its machine user here; interactive invocations
    of the same helper retain the operator identity. `stdin` feeds a patch to
    `apply` down the pipe, so the reviewed bytes never land on disk.
    `unattended` marks a push made on the automation's own judgment — no person
    approved the exact change — which the resubmit's activity-log entry records
    as ``initiator="worker"`` for the Home "Done on its own" feed."""
    return subprocess.run([str(RESUBMIT), str(pr), *args], cwd=str(REPO_ROOT),
                          input=stdin, capture_output=True, text=True, timeout=1800,
                          env=unattended_env() if unattended else worker_env())


# What each resubmit exit means, in the words an operator would use. The raw
# stderr is kept alongside for anyone debugging, but it is never the headline:
# a stack trace or a docker argv tells an operator nothing about what to do.
_PLAIN_EXITS: dict[int, str] = {
    3: "This PR can't be pushed to — it's closed, or the author turned off "
       "\"Allow edits from maintainers\".",
    4: "A git command failed talking to GitHub. Usually a network blip; it retries.",
    5: "There was nothing to push — no change was produced.",
    6: "The author pushed to this branch while we were working, so the change no "
       "longer applies. It retries against their new commit.",
    7: "GitHub rejected the push. Usually the branch moved underneath us; it retries.",
    8: "The base branch conflicts with this PR, so it can't be merged in "
       "automatically. Try \"Resolve merge conflicts\", or ask the author to update.",
    9: "The rebase couldn't be completed automatically.",
    11: "The rebase confirmation didn't match the author's current commit.",
    12: "Refused: the push would have targeted a branch other than this PR's own.",
}


def crash_line(output: str) -> str | None:
    """The exception a crashed Python process ended on, read off the traceback
    in its output, or None when the output carries no traceback. A chained
    traceback ends on the exception that propagated, so the last header is the
    one read; its frames are indented, and the exception is the first line
    after them back at the margin."""
    lines = output.splitlines()
    headers = [i for i, ln in enumerate(lines) if ln.strip() == TRACEBACK_HEADER]
    if not headers:
        return None
    return next((ln.strip() for ln in lines[headers[-1] + 1:]
                 if ln.strip() and not ln[0].isspace()), "an uncaught exception")


def plain_reason(rc: int, output: str) -> str:
    """A one-line explanation of a failed run for the operator, with the raw
    output kept out of it. A crash names the exception it ended on; an unmapped
    exit falls back to the first line of what the command actually said."""
    crash = crash_line(output)
    if crash is not None:
        return ("The resubmit helper crashed on the worker machine. This is a "
                f"problem with the worker, not with the PR: {crash[:400]}")
    mapped = _PLAIN_EXITS.get(rc)
    first = next((ln.strip() for ln in output.splitlines() if ln.strip()), "")
    if rc == 9 and first.startswith("resubmit: "):
        # Exit 9 covers every way a rebase can stop short — merge commits in the
        # history, a missing base, a paused replay — and the command's own
        # sentence names which. Only its own sentence rides along: anything else
        # on the first line is command noise.
        return f"{mapped} {first.removeprefix('resubmit: ')}"
    if mapped:
        return mapped
    first = first.removeprefix("resubmit: ")
    return first or f"The {rc and 'action failed' or 'action failed'} (exit {rc})."


def plain_preflight(pf: dict) -> str:
    """Why the compile preflight did not clear the change, in plain words.

    A refusal is a policy decision and already reads as a sentence. An `error`
    is the sandbox's own account of why it could not run, kept because it is
    what distinguishes a dead daemon from a missing image from an incoherent
    mount when the worker is a machine nobody is sitting at."""
    if pf.get("refused"):
        return f"The change wasn't compile-checked: {pf['refused']}"
    if pf.get("error"):
        return ("The build check couldn't run on the worker machine — nothing was "
                "pushed. This is a problem with the worker, not with the PR: "
                f"{str(pf['error'])[:400]}")
    if pf.get("exit") == gates.SENTINEL_PATCH_CONFLICT:
        return ("The change did not apply cleanly onto the current base, so nothing "
                "was pushed.")
    if pf.get("exit") not in (0, None):
        return "The project didn't compile with this change applied, so nothing was pushed."
    return "The build check did not pass."


def _rested(req: dict, seconds: float) -> bool:
    """Whether a re-queued request's last attempt (its checked_at write stamp) is
    at least `seconds` old. A missing or unparseable stamp reads as rested, so a
    malformed record cannot wait forever."""
    age = storekit.seconds_since(req.get("checked_at"))
    return age is None or age >= seconds


def _settle(n: int, req: dict, rc: int, output: str) -> None:
    """Record a failed resubmit run: re-queue it when the exit says the world
    moved and attempts remain, fail it when the helper crashed, otherwise
    refuse it for a human to look at."""
    attempts = int(req.get("attempts") or 0) + 1
    if rc in TRANSIENT_EXITS and attempts < MAX_ATTEMPTS:
        data.store().edit_pr(n).record_fix_request(
            "queued", req.get("action", "fix"), queued_at=req.get("queued_at"),
            attempts=attempts, source=req.get("source"), host=settings.worker_id(),
            guidance=req.get("guidance"), objection=req.get("objection"),
            error=f"attempt {attempts} did not stick, retrying: {output[-TAIL_CHARS:]}")
        data.refresh()
        print(f"[fix-worker] PR #{n} exited {rc}; re-queued (attempt {attempts}"
              f"/{MAX_ATTEMPTS})", flush=True)
        return
    if _fail_if_crashed(n, req, rc, output):
        return
    reason = plain_reason(rc, output)
    if rc in TRANSIENT_EXITS:
        reason = f"{reason} Gave up after {attempts} attempts."
    _decline(n, req, reason, result={"output": output[-TAIL_CHARS:]})


def _fail_if_crashed(n: int, req: dict, rc: int, output: str,
                     result: dict | None = None) -> bool:
    """End the request `failed` when a resubmit run's `output` carries a
    traceback, with the raw output tail kept beside `result`. Returns whether
    it did."""
    if crash_line(output) is None:
        return False
    _fail(n, req, plain_reason(rc, output),
          result={**(result or {}), "output": output[-TAIL_CHARS:]}, kind="helper-crash")
    return True


def _log_run(n: int, req: dict, status: str, detail: str | None = None,
             host: str | None = None, *, kind: str = "run-failed",
             judged: bool | None = None) -> None:
    """Append this run's ending to the runs ledger, and book it on the fix
    lane's health: a `failed` ending is the machine's (counted under `kind`,
    which its ledger entry carries; an agent outage trips every agent lane at
    once), every other ending is the PR's and ends the failure run. A PR
    carries one fix_request, which the next queue click overwrites — the
    ledger is where an action's outcome survives that, and what the app's fix
    history reads. `judged` rides a refusal or cancel into the entry for the
    trust ladder.

    Best-effort: a ledger append that fails must not cost the operator the
    terminal status the caller has already written."""
    entry = fix_queue.ledger_entry(
        n, req, status, detail, host or settings.worker_id(), _now(),
        trigger="autohunt" if req.get("source") in AUTO_SOURCES else None, judged=judged,
        kind=kind)
    signature = (req.get("objection") or {}).get("signature")
    if signature:
        entry["stats"]["objection"] = signature
    try:
        data.store().append_run(entry)
    except Exception:
        traceback.print_exc()
    if status != "failed":
        lane_health.note_success("fix")
    elif kind == capacity.PAUSED_KIND:
        pass  # a deferral until the AI capacity opens, not this machine's fault
    elif kind == "agent-unavailable":
        lane_health.trip_agent_lanes(detail or "the agent CLI could not run")
    else:
        lane_health.note_failure("fix", kind=kind, reason=detail or "", pr=n)


# Failure kinds that ran nothing for the PR, so they do not count toward
# HUNT_MAX_FAILURES.
_NOTHING_RAN_KINDS = (capacity.PAUSED_KIND, "agent-unavailable")


def _agent_kind(e: Exception) -> str:
    """The failure category of an agent run that raised `e`: its edit grant
    never reached it, the service was overloaded, the AI capacity paused it (a
    deferral, not a failure), or it answered with nothing usable."""
    if isinstance(e, headless_agent.EditsBlockedError):
        return "agent-edits"
    if isinstance(e, headless_agent.AgentTransient):
        return "agent-overloaded"
    if isinstance(e, capacity.CapacityPaused):
        return capacity.PAUSED_KIND
    return "agent-answer"


def _fail(n: int, req: dict, message: str, result: dict | None = None, *,
          kind: str = "run-failed") -> None:
    failures = int(req.get("failures") or 0) + (kind not in _NOTHING_RAN_KINDS)
    data.store().edit_pr(n).record_fix_request(
        "failed", req.get("action", "fix"), queued_at=req.get("queued_at"),
        started_at=req.get("started_at"), finished_at=_now(),
        error=message[-TAIL_CHARS:], result=result, source=req.get("source"),
        guidance=req.get("guidance"), objection=req.get("objection"), host=settings.worker_id(),
        failures=failures or None, head_sha=req.get("against_head_sha"))
    data.refresh()
    _log_run(n, req, "failed", message[-TAIL_CHARS:], kind=kind)


def _refuse(n: int, req: dict, reason: str, result: dict | None = None, *,
            judged: bool = True) -> None:
    """End the request `refused`: a verdict on the PR that rests its head from
    the hunter. `judged` is whether a gate or reviewer refused a change the
    automation prepared, which the trust ladder counts as a reversal; a
    refusal with nothing to judge goes through `_decline`."""
    data.store().edit_pr(n).record_fix_request(
        "refused", req.get("action", "fix"), queued_at=req.get("queued_at"),
        started_at=req.get("started_at"), finished_at=_now(),
        refused_reason=reason[-TAIL_CHARS:], result=result,
        source=req.get("source"), guidance=req.get("guidance"), objection=req.get("objection"),
        host=settings.worker_id(), head_sha=req.get("against_head_sha"))
    data.refresh()
    _log_run(n, req, "refused", reason[-TAIL_CHARS:], judged=judged)


def _decline(n: int, req: dict, reason: str, result: dict | None = None) -> None:
    """Refuse the request for a reason that is no verdict on a prepared change:
    no change was produced to judge (the PR conflicts, left the store, gave the
    agent nothing to aim at, or the agent declined), or the world moved under
    one (a push rejected, a base that no longer takes it)."""
    _refuse(n, req, reason, result, judged=False)


def _hand_back(n: int, req: dict, reason: str, result: dict | None = None, *,
               kind: str, judged: bool = True) -> None:
    """End the request `refused` as `_refuse` does and, when the hunter queued
    it, hand the PR back to its author on GitHub (`handback.deliver`): a
    comment asking them to fix `kind`, or a close when they have gone
    silent."""
    rec = data.store().load_pr(n)
    if rec is not None and handback.active(req):
        paths = [str(p) for p in ((result or {}).get("conflict_paths") or [])]
        try:
            outcome = handback.deliver(rec, req, kind, paths)
        except Exception as e:
            traceback.print_exc()
            outcome = {"do": "skip", "why": f"the hand-back crashed: {e}"}
        result = {**(result or {}), "handed_back": outcome}
        reason = f"{reason} {handback.summary(outcome)}"
    _refuse(n, req, reason, result, judged=judged)


def recheck_eligibility(n: int, action: str,
                        paths: list[str] | None = None) -> tuple[bool, str]:
    """Re-run the autofix gate against the record as it stands now. A request
    can sit in the queue while a threat scan or security review lands, so the
    gate that allowed the queue click is re-asked before the worker acts.

    `paths` overrides the PR's own changed paths with the content the agent
    authored — a `resolve`'s conflicted paths, a `fix`'s finished patch — which
    is the set that has to clear the gate for those actions. The stored
    guidance carries the operator's mandate, so this asks exactly what the
    queue click asked."""
    rec = data.store().load_pr(n)
    if rec is None:
        return False, f"PR #{n} left the store"
    req = rec.fix_request or {}
    return gates.fix_eligibility(rec, action,
                                 paths if paths is not None else service.changed_paths(rec),
                                 guided=bool(req.get("guidance")),
                                 objection=bool(req.get("objection")))


def _end_on_preflight(n: int, claimed: dict, pf: dict, result: dict, *,
                      hand_back: str | None = None) -> None:
    """Write the ending for a compile preflight that did not clear, after
    discarding the worktree. An `error` is the sandbox failing to run at all —
    this machine's problem, a `failed` the hunter retries once it cools —
    while a refusal or a compile that exits non-zero is a verdict on the PR.
    Only a compile that ran and failed judges the change itself, and only
    that one is handed back to the author as `hand_back` names."""
    _resubmit(n, "abort")
    if pf.get("error"):
        _fail(n, claimed, plain_preflight(pf), result=result,
              kind=str(pf.get("error_kind") or "sandbox"))
        return
    reason = str(result.get("detail") or plain_preflight(pf))
    if pf.get("exit") == gates.SENTINEL_TEST_FAIL and hand_back is not None:
        _hand_back(n, claimed, reason, result, kind=hand_back)
    else:
        _refuse(n, claimed, reason, result=result,
                judged=pf.get("exit") == gates.SENTINEL_TEST_FAIL)


def _compile_objection(n: int, claimed: dict, pf: dict) -> dict | None:
    """The compile objection a hunted mechanical action's failed preflight
    hands to a follow-up fix, or None when the failure is the machine's, the
    request is an operator's, or a continuation may not start."""
    if (claimed.get("source") != "auto" or pf.get("error")
            or pf.get("exit") != gates.SENTINEL_TEST_FAIL):
        return None
    rec = data.store().load_pr(n)
    if rec is None:
        return None
    objection = objections.build(
        "compile", str(pf.get("error_excerpt") or "the compile command failed"),
        origin={"base_sha": pf.get("base_sha")})
    return objection if _may_continue(rec, objection) else None


def run_one(n: int) -> None:
    """Act on one claimed PR. Every exit writes a terminal status, so a request
    never sits `running` after this returns."""
    host = settings.worker_id()
    claimed = data.store().claim_fix_request(n, host=host)
    if claimed is None:
        return  # another worker got there first, or the request moved on
    action = claimed.get("action") or "fix"
    ok, why = recheck_eligibility(n, action)
    if not ok:
        _decline(n, claimed, f"no longer eligible for {action}: {why}")
        return

    try:
        if action == "fix":
            _author_fix(n, claimed)
            return
        if action == "describe":
            _describe(n, claimed)
            return
        patch = _probe_resolve(n, claimed) if action == "resolve" else _probe(n, claimed, action)
        if patch is None:
            return  # the probe wrote the terminal status
        action = str(claimed.get("action") or action)
        _running_step(n, claimed, "compile preflight", action=action)
        pf = _preflight(n, patch)
        if pf is not None:
            pf_ok, pf_why = gates.compile_preflight_gate(pf)
            if not pf_ok:
                result = {**_shown_patch(patch), "compile_preflight": pf,
                          "detail": pf_why}
                followup = _compile_objection(n, claimed, pf)
                if followup is not None:
                    result["detail"] = f"{pf_why} A fix is queued from the compile error."
                _end_on_preflight(n, claimed, pf, result,
                                  hand_back="build" if followup is None else None)
                if followup is not None:
                    try:
                        fix_queue.queue_pr(n, "fix", objection=followup)
                    except ValueError as e:
                        print(f"[fix-worker] PR #{n}: the compile follow-up was not queued: {e}",
                              flush=True)
                return
        result = {**_shown_patch(patch), "compile_preflight": pf,
                  "message": _commit_message(action)}
        if action not in settings.fix_autopush():
            _park(n, claimed, action, result, host)
            return
        # An autopushed action skips the parking approval, so the push is the
        # automation's own call whoever queued the request.
        _push(n, claimed, action, result, unattended=True)
    except Exception:
        _resubmit(n, "abort")
        raise


def _probe(n: int, claimed: dict, action: str) -> str | None:
    """The change `action` would push, without pushing it, or None when the probe
    ended the request instead. The patch is the PR's whole change relative to
    current base, which is what compile_preflight.run_for_patch applies over
    default-branch HEAD — so the tree it measures is the tree a push would
    produce."""
    if action == "update":
        # A base merge is one atomic resubmit command, so its probe is the same
        # command stopped before the push rather than a prepare/diff pair.
        _running_step(n, claimed, "merging base in", action=action)
        r = _resubmit(n, "update", "--probe")
        if r.returncode != 0:
            _settle(n, claimed, r.returncode, (r.stderr or r.stdout).strip())
            return None
        patch = _diff_text(r)
    else:
        _running_step(n, claimed, "rebasing onto base", action=action)
        prepared = _resubmit(n, "prepare", "--rebase")
        if prepared.returncode != 0:
            output = (prepared.stderr or prepared.stdout).strip()
            if (action == "rebase" and claimed.get("source") == "auto"
                    and prepared.returncode == 9 and MERGE_COMMITS_MARK in output):
                # A history the rebase refuses to flatten still takes a base
                # merge; the hunted request becomes an `update` and carries on.
                print(f"[fix-worker] PR #{n} has merge commits; the hunted rebase "
                      f"becomes an update", flush=True)
                claimed["action"] = "update"
                return _probe(n, claimed, "update")
            _settle(n, claimed, prepared.returncode, output)
            return None
        # `prepare --rebase` exits 0 both when the rebase finished and when it
        # PAUSED on conflicts git could not resolve. A paused rebase leaves
        # conflict markers in the tree, so anything read from it is not a change
        # — it is an unfinished merge. Nothing downstream may treat it as one.
        paused = _conflicted_state(n)
        if paused is not None:
            _agent_resolve(n, claimed, paused)
            return None
        diff = _resubmit(n, "diff", "--whole")
        if diff.returncode != 0:
            _fail(n, claimed, (diff.stderr or diff.stdout).strip(), kind="git")
            return None
        patch = _diff_text(diff)
    if not patch:
        _resubmit(n, "abort")
        _decline(n, claimed, f"the {action} produced no change to push")
        return None
    return patch


DEFAULT_FIX_GOAL = ("Clear the failing gates on this pull request that a change "
                    "to its code can clear.")

# The reviewers' summaries as handed to the agent, bounded because they are
# contributor-adjacent prose that rides into a prompt.
REVIEW_SUMMARY_CHARS = 6000


class _FixBrief(NamedTuple):
    goal: str
    findings: list[dict]
    checks: list[str]
    review_summary: str


def _review_summary(rec: Pr) -> str:
    """Every active GitHub review reviewer's own prose on this PR whose bar
    fails at the current head, or "". A reviewer's summary explains its verdict and names the
    defects it weighed, so a sub-bar PR with no inline finding still hands the
    agent something concrete."""
    parts: list[str] = []
    for r in review_policy.active_reviewers(reviewers.REVIEW):
        entry = rec.review_entry(r.id)
        if (entry and entry.get("summary") and r.source == reviewers.GITHUB
                and review_policy.bar(rec, r).status == reviewers.FAIL):
            parts.append(f"## {r.label}\n{entry['summary']}")
    return "\n\n".join(parts)[:REVIEW_SUMMARY_CHARS]


def _fix_goal(rec: Pr, claimed: dict) -> _FixBrief:
    """What the authoring agent is being asked to do, and the evidence it works
    from: the goal, the review findings, the failing check names, and the
    reviewers' summaries.

    Operator guidance is the goal when it is present. Otherwise the goal is the
    profile's fixable gates, described from the outstanding findings, the
    reviewers' summaries and the failing checks — what the store and the reviews
    can say is wrong with the code.

    Findings and summaries come only from active GitHub review reviewers whose
    bar fails at the current head, plus — when the profile names `design` — the
    design review's blocking and major findings when its own bar fails there.
    A stale or pending verdict describes a head the author has moved past (or
    none yet), so it would send the agent after defects that may already be
    fixed."""
    objection = claimed.get("objection")
    if objection:
        # A ci objection carries the failing check names, which the author
        # reads the logs of through the gh read tool.
        checks = [str(c) for c in ((objection.get("from") or {}).get("checks") or [])]
        return _FixBrief(objections.goal_text(objection), [], checks, "")
    read = rec.greptile_review if freshness.is_current(rec, "greptile_review") else None
    findings: list[dict] = []
    for r in review_policy.active_reviewers(reviewers.REVIEW):
        if r.source == reviewers.GITHUB and review_policy.bar(rec, r).status == reviewers.FAIL:
            findings.extend(reviewers.findings_for_fix(r, rec.review_entry(r.id), rec.head_sha, read))
    fixable = profile.active().autofix.fixable_gates
    design: list[dict] = []
    if "design" in fixable and review_policy.own_bar(rec, reviewers.DESIGN).status == reviewers.FAIL:
        design = reviewers.findings_for_fix(reviewers.DESIGN, rec.review_entry(reviewers.DESIGN.id),
                                            rec.head_sha, None)
    findings += design
    guidance = claimed.get("guidance")
    summary = _review_summary(rec) if ("review" in fixable or guidance) else ""
    checks: list[str] = []
    if rec.ci == "failing" and ("ci" in fixable or guidance):
        checks = [str(c.get("name")) for c in gh.check_runs(rec.head_sha or "")
                  if c.get("conclusion") == "failure" and c.get("name")]
    if guidance:
        return _FixBrief(str(guidance), findings, checks, summary)
    goals = []
    if "review" in fixable and findings:
        goals.append("Fix the outstanding review findings listed below.")
    if "review" in fixable and summary:
        goals.append("Address the defects the review summary below describes.")
    if design:
        goals.append("Fix the design review findings listed below.")
    if "ci" in fixable and checks:
        goals.append("Make the failing CI checks listed below pass.")
    return _FixBrief("\n".join(goals) or DEFAULT_FIX_GOAL, findings, checks, summary)


def _withheld_targets(claimed: dict, findings: list[dict], checks: list[str]) -> list[str]:
    """The findings' paths when every one of them is withheld from agent
    authoring and nothing else aims the fix, so the re-gate over the finished
    patch refuses any change that meets the goal. Empty otherwise.

    Operator guidance or an objection is its own goal, a failing check is a
    target without a path, and a finding with no path points somewhere the
    store cannot see; each leaves the question to the agent, which is told the
    withheld patterns in its prompt."""
    if claimed.get("guidance") or claimed.get("objection") or checks or not findings:
        return []
    paths = [str(f.get("path") or "") for f in findings]
    if not all(paths):
        return []
    withheld = gates.fix_withheld_paths(paths)
    return list(dict.fromkeys(withheld)) if len(withheld) == len(paths) else []


def _over_pr(pr_patch: Path, authored: str) -> str:
    """The authored change as the sandbox must see it: the pull request's own
    diff with the agent's edits appended, so the compile runs over the tree the
    edits were written against."""
    text = pr_patch.read_text()
    if not text.endswith("\n"):
        text += "\n"
    return text + authored


def _prepared_worktree(n: int) -> str | None:
    """The path of the worktree `prepare` just cloned, or None when the state
    cannot be read."""
    r = _resubmit(n, "state")
    if r.returncode != 0:
        return None
    try:
        return json.loads(r.stdout or "{}").get("worktree")
    except ValueError:
        return None


def _author_fix(n: int, claimed: dict) -> None:
    """Author a change against this PR's gates with an agent, review it with a
    second one, and park the result for an operator to approve — or push it
    directly when TRIAGE_FIX_AUTOPUSH names `fix`.

    The agent writes inside a clone of the contributor's branch, the finished
    patch is held to the files the agent reported, re-gated on the paths it
    really touched, refuted by a reviewer that did not write it, compiled, and
    held to the repository's lint — and only then does it park or push. Every
    exit writes a terminal status; the worktree survives only on the parked
    path, because an agent's edits cannot be re-derived at approval time."""
    rec = data.store().load_pr(n)
    if rec is None:
        _decline(n, claimed, f"PR #{n} left the store")
        return
    goal, findings, checks, review_summary = _fix_goal(rec, claimed)
    if not (claimed.get("guidance") or claimed.get("objection") or findings
            or checks or review_summary):
        _decline(n, claimed, "Nothing to aim a fix at: the review left no findings "
                             "and no summary for this head, and no check is failing.")
        return
    withheld = _withheld_targets(claimed, findings, checks)
    if withheld:
        _decline(n, claimed, "Every path the review findings point at is one the bot "
                             "may not author on (CODEOWNERS-gated or withheld by the "
                             f"profile): {', '.join(withheld[:5])}. A change there "
                             "needs a person.")
        return
    if not rec.head_sha:
        _fail(n, claimed, "the PR has no recorded head SHA", kind="record")
        return
    try:
        pr_patch = verify_driver.fetch_patch(n, rec.head_sha)
    except verify_driver.FetchFailure as e:
        _fail(n, claimed, f"the pull request's diff could not be fetched: {e}", kind="github")
        return

    prepared = _resubmit(n, "prepare")
    if prepared.returncode != 0:
        _settle(n, claimed, prepared.returncode,
                (prepared.stderr or prepared.stdout).strip())
        return
    worktree = _prepared_worktree(n)
    if not worktree:
        _resubmit(n, "abort")
        _fail(n, claimed, "the prepared worktree could not be read", kind="git")
        return

    authored = _author_and_review(n, claimed, rec, worktree, goal, findings, checks,
                                  review_summary, pr_patch)
    if authored is None:
        return
    verdict, patch, review = authored
    rounds: list[dict] = []
    if review["verdict"] != "safe":
        concerns = [str(c) for c in review.get("concerns") or []]
        objection = objections.build("fix-review", "\n".join(
            [str(review.get("reason") or "")] + [f"- {c}" for c in concerns]),
            origin={"concerns": concerns})
        if not _may_continue(rec, objection):
            _resubmit(n, "abort")
            _hand_back(n, claimed, f"The reviewing agent rejected the change: "
                                   f"{review['reason']}",
                       result={"patch": patch, "changes": verdict["changes"],
                               "review_verdict": review, **_checks_only(verdict["checks"])},
                       kind="fix")
            return
        # The request keeps the objection it was queued for; the retry's own
        # objection lives in its round, where `spent` also reads.
        claimed = {**claimed, "objection": claimed.get("objection") or objection}
        rounds = [{"objection": objection, "review": review}]
        retried = _author_and_review(n, claimed, rec, worktree,
                                     goal + "\n\n" + objections.goal_text(objection),
                                     findings, checks, review_summary, pr_patch,
                                     step="retrying after the reviewer's objection",
                                     prior_changes=list(verdict["changes"]))
        if retried is None:
            return
        verdict2, patch2, review2 = retried
        all_checks = list(verdict["checks"]) + list(verdict2["checks"])
        if review2["verdict"] != "safe":
            _resubmit(n, "abort")
            _hand_back(n, claimed, "The reviewing agent rejected the change twice: "
                                   f"{review['reason']}; then {review2['reason']}",
                       result={"patch": patch2, "changes": verdict2["changes"],
                               "review_verdict": review2,
                               "rounds": rounds + [{"objection": objection, "review": review2}],
                               **_checks_only(all_checks)},
                       kind="fix")
            return
        verdict = {**verdict2, "changes": list(verdict["changes"]) + list(verdict2["changes"]),
                   "checks": all_checks}
        patch, review = patch2, review2
    paths = diffpaths.changed_paths(patch)
    evidence = {"patch": patch, "changes": verdict["changes"], "review_verdict": review,
                **_checks_only(verdict["checks"])}
    if rounds:
        evidence["rounds"] = rounds

    _running_step(n, claimed, "compile preflight", action="fix")
    pf = _preflight(n, _over_pr(pr_patch, patch))
    if pf is not None:
        pf_ok, pf_why = gates.compile_preflight_gate(pf)
        if not pf_ok:
            _end_on_preflight(n, claimed, pf,
                              {**evidence, "compile_preflight": pf, "detail": pf_why},
                              hand_back="fix")
            return
    evidence["compile_preflight"] = pf

    lint_cmd = profile.active().verify.lint_cmd
    if lint_cmd is not None:
        _running_step(n, claimed, "lint", action="fix")
        lint = _lint(n, pr_patch, patch, lint_cmd)
        evidence["lint"] = lint
        block = gates.lint_block(lint, "the fix")
        if block:
            _resubmit(n, "abort")
            if lint.get("error"):
                _fail(n, claimed, "The lint check couldn't run on the worker machine — "
                                  "nothing was pushed. This is a problem with the worker, "
                                  f"not with the PR: {str(lint['error'])[:400]}",
                      result=evidence, kind=str(lint.get("error_kind") or "sandbox"))
            else:
                _hand_back(n, claimed, block[:1].upper() + block[1:], result=evidence,
                           kind="fix")
            return

    result = {**evidence, "message": verdict["summary"] or _commit_message("fix")}
    if "fix" in settings.fix_autopush():
        # The bar's last piece of evidence: the test files related to what the
        # agent touched, run over the same composed tree the preflight measured.
        # A sandbox that could not run is the machine's failure, so the request
        # ends `failed` and the hunter retries it; a verdict parks or pushes.
        _running_step(n, claimed, "related tests", action="fix")
        related = resolve_evidence.related_tests(worktree, paths)
        result["tests"] = _related_tests_run(n, rec.head_sha or "",
                                             _over_pr(pr_patch, patch), related)
        run = (result["tests"] or {}).get("run") or {}
        if run.get("error"):
            _resubmit(n, "abort")
            _fail(n, claimed, f"the related-tests sandbox could not run: {run['error']}",
                  result=result, kind=str(run.get("error_kind") or "sandbox"))
            return
        ok, why = gates.fix_autopush_bar(result, paths)
        result["autopush_bar"] = {"ok": ok, "reason": why}
        if ok:
            _push(n, claimed, "fix", result, unattended=True)
            return
        if handback.active(claimed) and handback.evidence_judged({"tests": result["tests"]}):
            _resubmit(n, "abort")
            _hand_back(n, claimed, why[:1].upper() + why[1:], result, kind="fix")
            return
    _park(n, claimed, "fix", result, settings.worker_id())


def _author_and_review(n: int, claimed: dict, rec: Pr, worktree: str, goal: str,
                       findings: list[dict], checks: list[str], review_summary: str,
                       pr_patch: Path, *, step: str = "agent authoring the fix",
                       prior_changes: list[author_fix.Change] | None = None
                       ) -> tuple[dict, str, dict] | None:
    """One author-and-review round in the prepared worktree: the agent writes
    against `goal`, the diff is held to the files it reported (plus
    `prior_changes`, an earlier round's files still in the tree) and re-gated
    on the paths it touched, and the refuting reviewer judges it. Returns
    (verdict, patch, review) for the caller to act on — the verdict carrying
    the sandbox runs the agent made under `checks` — or None after writing
    the request's ending itself."""
    _running_step(n, claimed, step, action="fix")
    sandbox_check.discard_checks(n)
    try:
        verdict = author_fix.author(worktree, pr=n, title=rec.title or "",
                                    body=rec.body or "", goal=goal,
                                    findings=findings, ci_failures=checks,
                                    review_summary=review_summary,
                                    diff_path=str(pr_patch), head_sha=rec.head_sha or "",
                                    withheld_globs=gates.fix_withheld_globs())
    except headless_agent.AgentUnavailable as e:
        _resubmit(n, "abort")
        _fail(n, claimed, f"The agent could not run on {settings.worker_id()}: {e}",
              result=_checks_only(sandbox_check.collect_checks(n)) or None,
              kind="agent-unavailable")
        return None
    except headless_agent.AgentDeclined:
        _resubmit(n, "abort")
        _decline(n, claimed, "The model's safeguards declined this PR's text, so "
                             "nothing was authored.")
        return None
    except (RuntimeError, ValueError) as e:
        _resubmit(n, "abort")
        _fail(n, claimed, f"The agent attempt did not land: {e}",
              result=_checks_only(sandbox_check.collect_checks(n)) or None, kind=_agent_kind(e))
        return None
    # The sandbox runs the agent made are its own evidence of whether the
    # change was exercised; they ride on every ending from here.
    verdict["checks"] = sandbox_check.collect_checks(n)
    if "give_up" in verdict:
        _resubmit(n, "abort")
        _hand_back(n, claimed, f"The agent declined to write a change: "
                               f"{verdict['give_up']}",
                   result=_checks_only(verdict["checks"]) or None, kind="fix", judged=False)
        return None
    pinned = _refreshed_pins(worktree)
    if isinstance(pinned, str):
        _resubmit(n, "abort")
        _fail(n, claimed, pinned, kind="git")
        return None
    verdict["changes"] = _with_pins(verdict["changes"], pinned)

    diff = _resubmit(n, "diff")
    if diff.returncode != 0:
        _resubmit(n, "abort")
        _fail(n, claimed, f"reading the authored diff failed: "
                          f"{(diff.stderr or diff.stdout).strip()[:500]}", kind="git")
        return None
    patch = _diff_text(diff)
    if not patch.startswith("diff "):
        _resubmit(n, "abort")
        _decline(n, claimed, "The agent reported changes, but the worktree holds "
                             "none — nothing was written.")
        return None
    if len(patch) > PATCH_CHARS:
        _resubmit(n, "abort")
        _hand_back(n, claimed, f"The agent wrote {len(patch)} characters of diff, past "
                               f"the {PATCH_CHARS} the queue carries. A change this "
                               f"large belongs to a person, not an unattended fix.",
                   result=_checks_only(verdict["checks"]) or None, kind="fix")
        return None
    if "\nBinary files " in patch or patch.startswith("Binary files "):
        # A textual diff names a binary change without carrying it, so the
        # reviewed bytes could not be re-applied at approval time.
        _resubmit(n, "abort")
        _refuse(n, claimed, "The agent changed a binary file, which the reviewed "
                            "patch cannot carry.", result=_checks_only(verdict["checks"]) or None)
        return None
    paths = diffpaths.changed_paths(patch)
    try:
        author_fix.assert_disclosed(list(verdict["changes"]) + list(prior_changes or []), paths)
    except ValueError as e:
        _resubmit(n, "abort")
        _hand_back(n, claimed, f"The authored change was not trusted: {e}",
                   result={"patch": patch, **_checks_only(verdict["checks"])}, kind="fix")
        return None
    ok, why = recheck_eligibility(n, "fix", paths)
    if not ok:
        _resubmit(n, "abort")
        _refuse(n, claimed, f"The change the agent wrote is not one the bot may "
                            f"push: {why}", result={"patch": patch, **_checks_only(verdict["checks"])})
        return None

    review = review_fix.review(worktree, patch, pr=n, goal=goal, findings=findings,
                               review_summary=review_summary,
                               on_step=lambda step: _running_step(n, claimed, step, action="fix"))
    if review.get("failed"):
        _resubmit(n, "abort")
        _fail(n, claimed, f"The reviewing agent did not reach a verdict: "
                          f"{review['reason']}",
              result={"patch": patch, "changes": verdict["changes"], "review_verdict": review,
                      **_checks_only(verdict["checks"])}, kind="agent-answer")
        return None
    return verdict, patch, review


def _refreshed_pins(worktree: str) -> list[str] | str:
    """The profile's blob-pin manifests rewritten over `worktree`'s authored
    files, or why git could not read the tree."""
    try:
        return blob_pins.refresh(worktree)
    except (subprocess.SubprocessError, OSError) as e:
        return f"refreshing the blob pins failed: {e}"


def _with_pins(changes: list[author_fix.Change], pinned: list[str]) -> list[author_fix.Change]:
    """`changes` with each refreshed manifest disclosed as the host's own."""
    told = {c["path"] for c in changes}
    return [*changes, *(author_fix.Change(path=m, rationale=blob_pins.RATIONALE)
                        for m in pinned if m not in told)]


def _checks_only(checks: list[dict]) -> dict:
    """A result carrying the agent's sandbox runs and nothing else; empty when
    it made none, so an ending without evidence records no key."""
    return {"checks": checks} if checks else {}


def _conflict_refusal(paused: list[str]) -> str:
    files = ", ".join(paused[:5])
    more = f" (and {len(paused) - 5} more)" if len(paused) > 5 else ""
    return (f"This PR's changes and the current base both edit the same lines "
            f"in {len(paused)} file(s), and git can't combine them on its own: "
            f"{files}{more}. Resolving that needs a person who knows which "
            f"version is right — ask the author to rebase.")


def _running_step(n: int, claimed: dict, step: str, action: str = "resolve") -> None:
    data.store().edit_pr(n).record_fix_request(
        "running", action, queued_at=claimed.get("queued_at"),
        started_at=claimed.get("started_at"), step=step,
        source=claimed.get("source"), guidance=claimed.get("guidance"), objection=claimed.get("objection"),
        host=settings.worker_id(), head_sha=claimed.get("against_head_sha"))
    data.refresh()


def _agent_resolve(n: int, claimed: dict, paused: list[str]) -> None:
    """Escalate a rebase that paused on conflicts to an agent-authored merge
    resolution (`_merge_resolve`). Every exit path writes a terminal status and
    leaves no paused git state behind; the one worktree that survives is the
    parked resolution's, kept because an agent's edits are not mechanically
    re-derivable."""
    merge_diff = _conflict_diff(n)
    _resubmit(n, "abort")
    _merge_resolve(n, claimed, paused, merge_diff)


def _conflict_evidence(paused: list[str], merge_diff: str | None) -> dict | None:
    return {"merge_diff": merge_diff, "conflict_paths": paused} if merge_diff else None


def _merge_state(n: int) -> dict | None:
    r = _resubmit(n, "state")
    try:
        st = json.loads(r.stdout or "{}") if r.returncode == 0 else None
    except ValueError:
        return None
    return st if isinstance(st, dict) else None


def _probe_resolve(n: int, claimed: dict) -> str | None:
    """A queued `resolve`: merge current base into the PR's head, which, unlike
    a rebase, takes a head that holds merge commits. A merge that pauses goes to
    an agent in that same worktree, which ends the request; a clean one is an
    `update`, and its patch is returned. None when the request has ended."""
    _running_step(n, claimed, "merging base in")
    prepared = _resubmit(n, "prepare", "--merge")
    if prepared.returncode != 0:
        _settle(n, claimed, prepared.returncode, (prepared.stderr or prepared.stdout).strip())
        return None
    st = _merge_state(n)
    if st is None:
        _resubmit(n, "abort")
        _fail(n, claimed, "reading the prepared merge's state failed", kind="git")
        return None
    paused = [str(c) for c in (st.get("conflicts") or [])]
    if paused:
        _merge_resolve(n, claimed, paused, _conflict_diff(n), st)
        return None
    claimed["action"] = "update"
    diff = _resubmit(n, "diff")
    _resubmit(n, "abort")
    if diff.returncode != 0:
        _fail(n, claimed, f"reading the merged diff failed: "
                          f"{(diff.stderr or diff.stdout).strip()[:500]}", kind="git")
        return None
    patch = _diff_text(diff)
    if not patch:
        _decline(n, claimed, "the update produced no change to push")
        return None
    return patch


def _merge_resolve(n: int, claimed: dict, paused: list[str], merge_diff: str | None,
                   st: dict | None = None) -> None:
    """Have an agent resolve a merge of current base into the PR's head that
    pauses on `paused`, parking the result as a `resolve` request. `st` is the
    state of a merge already prepared and paused; without it the merge is
    prepared here. An operator's request escalates; the hunter's only under
    TRIAGE_FIX_HUNT_RESOLVE, so unattended agent time on a merge nobody asked
    for is its own opt-in."""
    evidence = _conflict_evidence(paused, merge_diff)

    def withheld() -> None:
        if st is not None:
            _resubmit(n, "abort")

    if claimed.get("source") == "auto" and not settings.fix_hunt_resolve():
        withheld()
        _hand_back(n, claimed, _conflict_refusal(paused),
                   result=evidence or {"conflict_paths": paused}, kind="conflicts", judged=False)
        return
    rec = data.store().load_pr(n)
    if rec is None:
        withheld()
        _decline(n, claimed, f"PR #{n} left the store")
        return
    ok, why = gates.fix_eligibility(rec, "resolve", paused)
    if not ok:
        withheld()
        _decline(n, claimed,
                 f"{_conflict_refusal(paused)} An agent resolution was withheld: {why}.",
                 result=evidence)
        return
    if claimed.get("source") in AUTO_SOURCES and not lane_health.capacity_open("fix"):
        withheld()
        # The conflicted paths ride the ending whatever the merge diff held:
        # they are what tells the hunter this head now waits for an agent.
        _fail(n, claimed, f"{_conflict_refusal(paused)} Resolving them needs an agent, and "
                          f"this machine's AI capacity is paused; the hunter tries again "
                          f"once it opens.",
              result=evidence or {"conflict_paths": paused}, kind=capacity.PAUSED_KIND)
        return

    if st is None:
        prepared = _resubmit(n, "prepare", "--merge")
        if prepared.returncode != 0:
            _settle(n, claimed, prepared.returncode,
                    (prepared.stderr or prepared.stdout).strip())
            return
        st = _merge_state(n) or {}
    worktree = st.get("worktree")
    conflicts = [str(c) for c in (st.get("conflicts") or [])]
    if not worktree or not conflicts:
        # The merge did not pause where the rebase did; nothing to resolve here.
        _resubmit(n, "abort")
        _decline(n, claimed, _conflict_refusal(paused), result=evidence)
        return

    # Every ending from here on is the agent's, so it records as a `resolve`.
    claimed = {**claimed, "action": "resolve"}
    _running_step(n, claimed, "agent resolving conflicts")
    try:
        verdict = resolve_conflicts.resolve(
            worktree, conflicts, pr=n, title=rec.title or "",
            body=rec.body or "", base_branch=str(st.get("base_branch") or ""))
    except headless_agent.AgentUnavailable as e:
        _resubmit(n, "abort")
        _fail(n, claimed, f"The agent could not run on {settings.worker_id()}: {e}",
              kind="agent-unavailable")
        return
    except headless_agent.EditsBlockedError as e:
        # The edit grant never reached the agent — this machine's fault, so the
        # ending is retryable rather than a verdict that rests the head.
        _resubmit(n, "abort")
        _fail(n, claimed, f"The agent attempt did not land: {e}.", kind="agent-edits")
        return
    except (RuntimeError, ValueError) as e:
        _resubmit(n, "abort")
        _decline(n, claimed,
                 f"{_conflict_refusal(paused)} The agent attempt did not land: {e}.",
                 result=evidence)
        return
    if "give_up" in verdict:
        _resubmit(n, "abort")
        _hand_back(n, claimed,
                   f"{_conflict_refusal(paused)} The agent declined to guess: "
                   f"{verdict['give_up']}",
                   result=evidence or {"conflict_paths": paused}, kind="conflicts",
                   judged=False)
        return

    cont = _resubmit(n, "continue")
    if cont.returncode != 0:
        _resubmit(n, "abort")
        output = (cont.stderr or cont.stdout).strip()
        if _fail_if_crashed(n, claimed, cont.returncode, output, evidence):
            return
        _hand_back(n, claimed,
                   f"{_conflict_refusal(paused)} The agent's resolution did not pass the "
                   f"merge checks: {output[:500]}",
                   result=evidence or {"conflict_paths": paused}, kind="conflicts")
        return
    diff = _resubmit(n, "diff")
    if diff.returncode != 0:
        _resubmit(n, "abort")
        _fail(n, claimed, f"reading the resolved diff failed: "
                          f"{(diff.stderr or diff.stdout).strip()[:500]}", kind="git")
        return
    if not (diff.stdout or "").strip():
        # The resolved merge equals the base: the PR's change is already there,
        # or the resolution kept none of it. Either way it is the PR's to answer.
        _resubmit(n, "abort")
        _decline(n, claimed, f"{_conflict_refusal(paused)} The resolved merge leaves no "
                             f"change against the base, so the PR's change may already be "
                             f"on it.", result=evidence)
        return
    patch = _diff_text(diff)

    _running_step(n, claimed, "compile preflight")
    pf = _preflight(n, patch)
    result = {**_shown_patch(patch), "compile_preflight": pf,
              "resolutions": verdict["resolutions"], "conflict_paths": paused,
              "merge_diff": merge_diff,
              "message": "Merge current base, conflicts agent-resolved"}
    if pf is not None:
        pf_ok, pf_why = gates.compile_preflight_gate(pf)
        if not pf_ok:
            followup = _compile_objection(n, claimed, pf)
            if followup is not None:
                stamp = {"against_head_sha": claimed.get("against_head_sha"),
                         "base_sha": claimed.get("base_sha"), "host": settings.worker_id(),
                         "at": _now(), "tier": risktier.tier_facet(paused),
                         "reviews": [], "tests": None, "compile_preflight": pf}
                _continue_resolve(n, rec, claimed, str(claimed.get("against_head_sha") or ""),
                                  worktree, result, stamp, followup)
                return
            _end_on_preflight(n, claimed, pf, {**result, "detail": pf_why},
                              hand_back="conflicts")
            return
    _park(n, claimed, "resolve", result, settings.worker_id())


def _describe(n: int, claimed: dict) -> None:
    """Have an agent rewrite this PR's description to the repository's template
    and park the body for an operator to approve — or post it directly when
    TRIAGE_FIX_AUTOPUSH names `describe`. No worktree, no push: the post is
    the bot's `pr edit`, run at approval."""
    rec = data.store().load_pr(n)
    if rec is None:
        _decline(n, claimed, f"PR #{n} left the store")
        return
    if not rec.head_sha:
        _fail(n, claimed, "the PR has no recorded head SHA", kind="record")
        return
    template = describe_pr.fetch_template()
    if template is None:
        _decline(n, claimed, f"the repository has no {describe_pr.TEMPLATE_PATH} to follow")
        return
    live = gh.fetch_pr(n) or {}
    title = str(live.get("title") or rec.title or "")
    body = str(live.get("body") or rec.body or "")
    try:
        diff = verify_driver.fetch_patch(n, rec.head_sha).read_text()
    except verify_driver.FetchFailure as e:
        _fail(n, claimed, f"the pull request's diff could not be fetched: {e}", kind="github")
        return
    findings = [f for r in review_policy.active_reviewers(reviewers.REVIEW)
                for f in reviewers.open_findings(rec.review_entry(r.id))
                if describe_pr.is_description_nit(f)]
    _running_step(n, claimed, "agent writing the description", action="describe")
    try:
        verdict = describe_pr.describe(pr=n, title=title, body=body, diff=diff,
                                       template=template, findings=findings,
                                       required=describe_pr.required_sections())
    except headless_agent.AgentUnavailable as e:
        _fail(n, claimed, f"The agent could not run on {settings.worker_id()}: {e}",
              kind="agent-unavailable")
        return
    except headless_agent.AgentDeclined:
        _decline(n, claimed, "The model's safeguards declined this PR's text, so no "
                             "description was written.")
        return
    except (RuntimeError, ValueError) as e:
        _fail(n, claimed, f"The agent attempt did not land: {e}", kind=_agent_kind(e))
        return
    if "give_up" in verdict:
        _decline(n, claimed, f"The agent declined to write a description: {verdict['give_up']}")
        return
    result = {"body": verdict["body"], "previous_body": body,
              "message": "Rewrite the description to follow the PR template"}
    if "describe" not in settings.fix_autopush():
        _park(n, claimed, "describe", result, settings.worker_id())
        return
    _post_description(n, claimed, result)


def _post_description(n: int, req: dict, result: dict) -> None:
    """Post a parked description as the bot through the curated `pr edit`
    write, Activity-logged. A machine that cannot mint the bot token fails the
    request rather than posting as anyone else."""
    if not bot_token.available():
        _fail(n, req, "this machine cannot mint the bot token, so it cannot post the "
                      "description — approve again from a machine that can, or re-queue",
              kind="credentials")
        return
    body = str(result.get("body") or "")
    with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False) as fh:
        fh.write(body)
        path = fh.name
    try:
        r = safety_guard.chat_bot_run(
            ["gh", "pr", "edit", str(n), "--body-file", path, "--repo", settings.repo()])
    finally:
        os.unlink(path)
    if r.returncode != 0:
        _fail(n, req, f"GitHub did not accept the new description: "
                      f"{(r.stderr or r.stdout).strip()[:300]}", kind="github")
        return
    activity.record("pr-edit", identity=settings.bot_login(), dry_run=False, pr=n,
                    action="DESCRIBE", status="executed",
                    detail="rewrote the description to follow the PR template")
    _finish_pushed(n, req, (r.stdout or "").strip(), result=result)


def _park(n: int, claimed: dict, action: str, result: dict, host: str) -> None:
    """Record a proven change for an operator to approve, pushing nothing.

    The worktree is discarded for every action push_approved can rebuild: a
    mechanical one re-derives against whatever base is current then, and a `fix`
    re-applies its reviewed patch to a fresh clone. Holding a clone would only
    accumulate them on one machine while a browsable backlog sits unreviewed —
    and would tie the approval to the machine that authored it. A `resolve` keeps
    its tree, because the merge commit it holds is the thing being approved.

    `result.autopush` records whether this worker's TRIAGE_FIX_AUTOPUSH named
    the action, so every reader says why it parked as the worker saw it."""
    if action not in ("resolve", "describe"):
        _resubmit(n, "abort")
    result = {**result, "autopush": action in settings.fix_autopush()}
    data.store().edit_pr(n).record_fix_request(
        "awaiting-review", action, queued_at=claimed.get("queued_at"),
        started_at=claimed.get("started_at"), result=result,
        source=claimed.get("source"), guidance=claimed.get("guidance"), objection=claimed.get("objection"),
        host=host, base_sha=_base_sha(),
        head_sha=claimed.get("against_head_sha"))
    data.refresh()
    _log_run(n, {**claimed, "action": action}, "awaiting-review",
             result.get("message"), host=host)


def _base_sha() -> str | None:
    """Upstream's default-branch HEAD, or None when it cannot be read. It stamps
    which base a parked result was proven against, so the app can say when that
    proof has aged. Advisory only — the approve path re-proves regardless, so a
    failure here must not cost the operator the parked result."""
    try:
        return verify_driver.resolve_base_sha()
    except Exception:
        return None


def _conflicted_state(n: int) -> list[str] | None:
    """The conflicted paths when the prepared rebase is paused on them, else
    None. Reads `resubmit state` rather than the exit code, which cannot tell a
    resumable pause from a finished rebase."""
    r = _resubmit(n, "state")
    if r.returncode != 0:
        return None
    try:
        state = json.loads(r.stdout or "{}")
    except ValueError:
        return None
    conflicts = state.get("conflicts") or []
    if state.get("phase") == "conflicted" or conflicts:
        return [str(c) for c in conflicts] or ["(unnamed)"]
    return None


# A conflict diff is kept whole up to this cap so the app can render every
# conflicted hunk; the cap keeps a pathological merge from bloating the store.
MERGE_DIFF_CHARS = 200_000


def _conflict_diff(n: int) -> str | None:
    """The paused rebase's or merge's conflict diff (`resubmit diff` over the paused
    worktree), or None when no diff can be read. Captured before the abort
    discards the worktree; the app's diff panel shows it beside the refusal.
    Output that is not a git diff — resubmit's own status chatter — is
    discarded rather than stored as one."""
    r = _resubmit(n, "diff")
    if r.returncode != 0:
        return None
    out = (r.stdout or "").strip()
    if not out.startswith("diff "):
        return None
    return out[:MERGE_DIFF_CHARS]


def _diff_text(r: subprocess.CompletedProcess[str]) -> str:
    """A captured git diff with only its line ends trimmed, or "" when the
    output is not a diff (resubmit's own status chatter). A diff's last line
    may be a lone space (an unchanged blank line kept as context), and a patch
    missing that line is corrupt, so no other whitespace is stripped."""
    text = r.stdout or ""
    return text.rstrip("\r\n") if text.startswith("diff ") else ""


def _scratch_patch(n: int, name: str, patch: str) -> Path:
    """`patch` written where the sandbox driver reads it from, so a change is
    measured before it ever reaches the contributor's branch."""
    scratch = settings.verify_scratch() / "autofix"
    scratch.mkdir(parents=True, exist_ok=True)
    path = scratch / f"pr-{n}.{name}"
    path.write_text(patch + "\n")
    return path


def _head_sha(n: int) -> str:
    rec = data.store().load_pr(n)
    return (rec.head_sha if rec else "") or ""


def _preflight(n: int, patch: str) -> dict | None:
    """The compile-preflight record for the authored tree, or None when the
    profile configures no compile command."""
    return compile_preflight.run_for_patch(n, _head_sha(n), _scratch_patch(n, "patch", patch))


def _lint(n: int, pr_patch: Path, authored: str, cmd: str) -> dict:
    """The lint command `cmd` over the pull request with the authored change
    applied. A failure the pull request's own tree fails too carries
    `tree_fails`: the contributor's, not the agent's."""
    head = _head_sha(n)
    lint = compile_preflight.run_command_for_patch(
        n, head, _scratch_patch(n, "lint.patch", _over_pr(pr_patch, authored)), cmd, lane="lint")
    if lint.get("exit") == gates.SENTINEL_TEST_FAIL and not lint.get("error"):
        alone = compile_preflight.run_command_for_patch(n, head, pr_patch, cmd, lane="lint")
        if alone.get("exit") == gates.SENTINEL_TEST_FAIL:
            lint["tree_fails"] = True
    return lint


def _commit_message(action: str) -> str:
    return ("Rebase onto current base" if action == "rebase"
            else "Address review and CI feedback")


def _cancel(n: int, req: dict, reason: str, result: dict | None = None) -> None:
    """End the request `cancelled` on the worker's own call — a head that moved,
    a base it no longer applies to, an authoring worker gone offline — which
    re-arms the PR and judges nothing about the change."""
    data.store().edit_pr(n).record_fix_request(
        "cancelled", req.get("action", "fix"), queued_at=req.get("queued_at"),
        started_at=req.get("started_at"), finished_at=_now(),
        refused_reason=reason[-TAIL_CHARS:], result=result, source=req.get("source"),
        guidance=req.get("guidance"), objection=req.get("objection"), host=settings.worker_id(),
        head_sha=req.get("against_head_sha"))
    data.refresh()
    _log_run(n, req, "cancelled", reason[-TAIL_CHARS:], judged=False)


def _related_tests_run(n: int, head: str, patch: str,
                       related: list[str]) -> dict | None:
    """The sandbox record for the `related` test files, run over current
    default-branch HEAD with `patch` applied — a resolve's merge diff, or a
    fix's pull-request diff with the authored change appended. None when no
    related tests exist or the profile configures no test lane."""
    if not related:
        return None
    cmd, _why = sandbox_check.lane_command(["test", *related])
    if cmd is None:
        return None
    scratch = settings.verify_scratch() / "autofix"
    scratch.mkdir(parents=True, exist_ok=True)
    path = scratch / f"pr-{n}.related-tests.patch"
    path.write_text(patch + "\n")
    return {"files": related,
            "run": compile_preflight.run_command_for_patch(n, head, path, cmd,
                                                           runs_tests=True)}


def review_parked_resolve(n: int) -> None:
    """Judge this host's parked `resolve` for unattended pushing.

    The request is claimed to `running` for the duration (the same CAS every
    worker transition uses), so an operator's cancel or approval can never be
    overwritten by a verdict landing later. The judged change is the kept
    worktree's own diff, read fresh — the stored patch is a display tail.

    Two refuting reviewers and a related-tests sandbox run are recorded into
    the request's `result.auto_review`, and `gates.resolve_autopush_bar` over
    that evidence decides. Pass → the request becomes `approved`, and the drain
    loop pushes it through `push_approved` like an operator's approval. Fail →
    it returns to `awaiting-review` with the verdict for the operator to read,
    and the stamp keeps it from being judged again. A stamped rejection no
    continuation answered skips the reviewers and continues from it. A machine
    failure — a crashed or timed-out reviewer with no judged rejection beside
    it, a git or evidence error, a related-tests sandbox that errored instead
    of running — restores the request unstamped and rests the PR in
    _review_backoff, so a live worker retries later and a restarted one
    immediately, up to MAX_ATTEMPTS times."""
    rec = data.store().load_pr(n)
    if rec is None:
        return
    req = rec.fix_request or {}
    if req.get("status") != "awaiting-review" or req.get("action") != "resolve":
        return
    head = str(req.get("against_head_sha") or rec.head_sha or "")
    if rec.head_sha != (req.get("against_head_sha") or rec.head_sha):
        _resubmit(n, "abort")
        _cancel(n, req, "the PR's head moved before the auto-review ran; "
                        "a fresh resolve applies to the author's latest head")
        return
    state_r = _resubmit(n, "state")
    try:
        st = json.loads(state_r.stdout or "{}")
    except ValueError:
        st = {}
    worktree = st.get("worktree")
    if not worktree:
        _cancel(n, req, "the kept merge worktree is gone, so there is nothing "
                        "to judge or push — re-queue the rebase")
        return
    claimed = data.store().claim_fix_request(n, host=settings.worker_id(),
                                             statuses=("awaiting-review",))
    if claimed is None:
        return

    def restore(reason: str, *, ran: bool = True) -> None:
        _review_backoff[n] = time.monotonic()
        result = dict(claimed.get("result") or {})
        if ran:
            result["review_failures"] = int(result.get("review_failures") or 0) + 1
        data.store().edit_pr(n).record_fix_request(
            "awaiting-review", "resolve", queued_at=claimed.get("queued_at"),
            started_at=req.get("started_at"), result=result,
            source=claimed.get("source"), host=settings.worker_id(),
            base_sha=claimed.get("base_sha"), head_sha=head)
        data.refresh()
        print(f"[fix-worker] resolve auto-review for PR #{n}: {reason}; "
              f"resting it to retry", flush=True)

    try:
        _judge_claimed_resolve(n, rec, claimed, head, str(worktree), restore)
    except (headless_agent.AgentUnavailable, capacity.CapacityPaused) as e:
        restore(f"no reviewer could run: {e}", ran=False)
    except Exception:
        traceback.print_exc()
        restore("the review crashed")


class _Restore(Protocol):
    """Puts a claimed resolve back unjudged; `ran` is whether any reviewer ran."""

    def __call__(self, reason: str, *, ran: bool = True) -> None: ...


def _resolution_diff(n: int) -> str | None:
    """The kept merge's conflict resolution alone, or None when it cannot be read."""
    r = _resubmit(n, "diff", "--resolution")
    text = _diff_text(r)
    return text if r.returncode == 0 and text.startswith("diff ") else None


def _judge_claimed_resolve(n: int, rec: Pr, claimed: dict, head: str,
                           worktree: str,
                           restore: _Restore) -> None:
    result = dict(claimed.get("result") or {})
    if _continuation_owed(result):
        prior = dict(result["auto_review"])
        objection = _rejection_objection(next(r for r in prior["reviews"] if _judged_rejection(r)))
        if not _may_continue(rec, objection):
            restore("no continuation may start yet", ran=False)
            return
        _continue_resolve(n, rec, claimed, head, worktree, result, prior, objection)
        return
    paths = [str(p) for p in (result.get("conflict_paths") or [])]
    diff_r = _resubmit(n, "diff")
    patch = _diff_text(diff_r)
    if diff_r.returncode != 0 or not patch.startswith("diff "):
        restore("the kept worktree's diff could not be read")
        return
    resolution = _resolution_diff(n)
    if resolution is None:
        restore("the merge commit's resolution could not be read")
        return
    stamp: dict = {"against_head_sha": head, "base_sha": claimed.get("base_sha"),
                   "host": settings.worker_id(), "at": _now(),
                   "tier": risktier.tier_facet(paths),
                   "reviews": [], "tests": None}
    # Tier 0 is reviewed and tested as evidence for the operator, though the
    # bar never lets it push unattended and no continuation reworks it.
    tier = stamp["tier"]["tier"]
    if tier is not None:
        history = resolve_evidence.history(worktree, paths)
        context = resolve_evidence.store_context(rec)
        related = resolve_evidence.related_tests(worktree, paths)
        reviews: list[dict] = []
        for lens in ("behavior", "history"):
            verdict = review_resolve.review(
                worktree, pr=n, title=rec.title or "",
                merge_diff=str(result.get("merge_diff") or ""),
                resolution=resolution,
                resolutions=list(result.get("resolutions") or []),
                history=history, store_context=context, lens=lens)
            reviews.append({"lens": lens, **verdict})
            if verdict.get("verdict") != "safe" and not verdict.get("failed"):
                break
        judged_rejection = next((r for r in reviews if _judged_rejection(r)), None)
        if any(r.get("failed") for r in reviews) and judged_rejection is None:
            restore("a reviewer failed as a machine, with no judged rejection "
                    "beside it")
            return
        stamp["reviews"] = reviews
        if judged_rejection is not None:
            objection = _rejection_objection(judged_rejection)
            if tier != 0 and _may_continue(rec, objection):
                _continue_resolve(n, rec, claimed, head, worktree, result, stamp, objection)
                return
        if all(r.get("verdict") == "safe" for r in reviews) and len(reviews) == 2:
            stamp["tests"] = _related_tests_run(n, head, patch, related)
            run = (stamp["tests"] or {}).get("run") or {}
            # An errored sandbox is the machine's failure, so the request stays
            # unstamped and retryable; a `refused` run is deterministic and
            # stamps, with the bar carrying the refusal for the operator.
            if run.get("error"):
                restore("the related-tests sandbox could not run: "
                        f"{run['error']}")
                return
            if run.get("exit") == gates.SENTINEL_PATCH_CONFLICT:
                # The resolution was authored against a base the default branch
                # has since left behind; only a fresh resolve can apply.
                _resubmit(n, "abort")
                _cancel(n, claimed, STALE_RESOLVE_REASON,
                        result={"reclaimed": {"from": settings.worker_id(),
                                              "at": _now(), "stale": True}})
                return
    result["auto_review"] = stamp
    ok, why = gates.resolve_autopush_bar(result)
    stamp["bar"] = {"ok": ok, "reason": why, "judged": _resolve_judged(ok, stamp)}
    if stamp["bar"]["judged"] and handback.active(claimed):
        _resubmit(n, "abort")
        _hand_back(n, claimed, f"The agents did not clear the conflict resolution: {why}",
                   result, kind="conflicts")
        return
    data.store().edit_pr(n).record_fix_request(
        "approved" if ok else "awaiting-review", "resolve",
        queued_at=claimed.get("queued_at"), started_at=claimed.get("started_at"),
        result=result, source=claimed.get("source"), host=settings.worker_id(),
        base_sha=claimed.get("base_sha"), head_sha=head)
    data.refresh()
    print(f"[fix-worker] resolve auto-review for PR #{n}: "
          f"{'cleared for push' if ok else why}", flush=True)


def _resolve_judged(ok: bool, stamp: dict) -> bool:
    """Whether a resolve bar that did not pass is the agents' judgment on the
    change rather than a risk-tier hold, which stays with an operator."""
    tier = (stamp.get("tier") or {}).get("tier")
    return not ok and tier not in (None, 0) and handback.evidence_judged(stamp)


# Hand-backs one backlog pass makes, so a switch to live spreads its writes.
HANDBACK_PER_PASS = 10


def hand_back_backlog() -> list[int]:
    """Under a live TRIAGE_FIX_HANDBACK, make the hand-backs
    `handback.candidates` names: a parked resolve the agents judged (this
    host's, since its kept worktree is removed here) and a refusal whose
    hand-back was only a dry-run. Returns the PRs handed back."""
    if settings.fix_handback() != "live":
        return []
    done: list[int] = []
    for rec, req, kind, paths in handback.candidates():
        if len(done) >= HANDBACK_PER_PASS:
            break
        n = rec.number
        if req.get("status") == "awaiting-review":
            if req.get("host") not in (None, settings.worker_id()):
                continue
            claimed = data.store().claim_fix_request(n, host=settings.worker_id(),
                                                     statuses=("awaiting-review",))
            if claimed is None:
                continue
            _resubmit(n, "abort")
            result = dict(claimed.get("result") or {})
            bar = (result.get("auto_review") or {}).get("bar") or {}
            _hand_back(n, claimed, "The agents did not clear the conflict resolution: "
                                   f"{bar.get('reason') or 'no reason recorded'}",
                       result, kind=kind)
        else:
            prior = (req.get("result") or {}).get("handed_back") or {}
            outcome = handback.deliver(rec, req, kind, paths)
            reason = str(req.get("refused_reason") or "").removesuffix(
                " " + handback.summary(prior))
            data.store().edit_pr(n).record_fix_request(
                "refused", req.get("action", "fix"), queued_at=req.get("queued_at"),
                started_at=req.get("started_at"), finished_at=req.get("finished_at"),
                refused_reason=f"{reason} {handback.summary(outcome)}"[-TAIL_CHARS:],
                result={**(req.get("result") or {}), "handed_back": outcome},
                source=req.get("source"), guidance=req.get("guidance"),
                objection=req.get("objection"), host=req.get("host"),
                head_sha=req.get("against_head_sha"))
            data.refresh()
        done.append(n)
    return done


def _may_continue(rec: Pr, objection: dict) -> bool:
    """Whether a continuation may start: the profile opted in, this head has
    not answered this objection, and today's budget is not spent."""
    if "objection" not in profile.active().autofix.fixable_gates:
        return False
    if objections.spent(rec, objection["signature"]):
        return False
    return objections.budget_left(data.store(), settings.worker_id()) > 0


def _continue_resolve(n: int, rec: Pr, claimed: dict, head: str, worktree: str,
                      result: dict, stamp: dict, objection: dict) -> None:
    """Author the objection inside the kept merge worktree, commit it on top
    of the merge, and judge the combined change again: the follow-up's own
    paths are held to what the agent reported and re-gated, the combined
    change is compile-checked, both lenses review it, and the resolve bar
    decides. Both rounds stay on the request. A continuation that does not
    get that far is discarded, so the merge underneath stays approvable."""
    first = {**stamp, "objection": objection}
    paths = [str(p) for p in (result.get("conflict_paths") or [])]
    claimed = {**claimed, "objection": objection}
    _running_step(n, claimed, "continuing after the reviewer's objection")
    checks: list[dict] = []

    def park(detail: str, *, judged: bool = False) -> None:
        """Park the merge underneath for the operator, or, when the agents
        judged the continuation and the hunter queued it, hand it back."""
        res = {**result, "rounds": [first], **_checks_only(checks),
               "auto_review": {**first, "bar": {"ok": False, "reason": detail,
                                                "judged": judged}}}
        if judged and handback.active(claimed):
            _resubmit(n, "abort")
            _hand_back(n, claimed, f"The agents did not clear the conflict resolution: "
                                   f"{detail}", res, kind="conflicts")
            return
        _resubmit(n, "discard")
        data.store().edit_pr(n).record_fix_request(
            "awaiting-review", "resolve", queued_at=claimed.get("queued_at"),
            started_at=claimed.get("started_at"), result=res, source=claimed.get("source"),
            host=settings.worker_id(), base_sha=claimed.get("base_sha"), head_sha=head,
            objection=objection)
        data.refresh()
        _log_run(n, claimed, "awaiting-review", detail)

    sandbox_check.discard_checks(n)
    try:
        pr_patch = verify_driver.fetch_patch(n, rec.head_sha or "")
        verdict = author_fix.author(
            worktree, pr=n, title=rec.title or "", body=rec.body or "",
            goal=objections.goal_text(objection), findings=[], ci_failures=[],
            diff_path=str(pr_patch), head_sha=rec.head_sha or "",
            withheld_globs=gates.fix_withheld_globs())
    except headless_agent.AgentUnavailable as e:
        park(f"the agent could not run on {settings.worker_id()}: {e}")
        lane_health.trip_agent_lanes(str(e))
        return
    except (RuntimeError, ValueError, verify_driver.FetchFailure) as e:
        park(f"the continuation did not land: {e}")
        return
    checks = sandbox_check.collect_checks(n)
    if "give_up" in verdict:
        park(f"the continuation agent declined: {verdict['give_up']}", judged=True)
        return
    pinned = _refreshed_pins(worktree)
    if isinstance(pinned, str):
        park(pinned)
        return
    verdict["changes"] = _with_pins(verdict["changes"], pinned)
    committed = _resubmit(n, "commit", "-m",
                          verdict.get("summary") or "Address the reviewer's objection")
    if committed.returncode == 5:
        park("the continuation changed nothing", judged=True)
        return
    if committed.returncode != 0:
        park(f"committing the continuation failed: "
             f"{(committed.stderr or committed.stdout).strip()[:500]}")
        return
    last = _resubmit(n, "diff", "--last")
    follow_up = _diff_text(last)
    if last.returncode != 0 or not follow_up.startswith("diff "):
        park("the follow-up's diff could not be read")
        return
    touched = diffpaths.changed_paths(follow_up)
    try:
        author_fix.assert_disclosed(verdict["changes"], touched)
    except ValueError as e:
        park(f"the continuation was not trusted: {e}", judged=True)
        return
    all_paths = sorted(set(touched) | set(paths))
    ok, why = recheck_eligibility(n, "resolve", all_paths)
    if not ok:
        park(f"the continuation is not one the bot may push: {why}")
        return
    combined_r = _resubmit(n, "diff")
    patch = _diff_text(combined_r)
    if combined_r.returncode != 0 or not patch.startswith("diff "):
        park("the continued worktree's diff could not be read")
        return
    _running_step(n, claimed, "compile preflight after the continuation")
    pf = _preflight(n, patch)
    if pf is not None:
        pf_ok, pf_why = gates.compile_preflight_gate(pf)
        if not pf_ok:
            park(f"the continuation did not clear the compile preflight: {pf_why}",
                 judged=pf.get("exit") == gates.SENTINEL_TEST_FAIL)
            return
    second: dict = {"against_head_sha": head, "base_sha": claimed.get("base_sha"),
                    "host": settings.worker_id(), "at": _now(),
                    "tier": risktier.tier_facet(all_paths), "compile_preflight": pf,
                    "reviews": [], "tests": None, "objection": objection}
    resolution = _resolution_diff(n)
    if resolution is None:
        park("the merge commit's resolution could not be read")
        return
    history = resolve_evidence.history(worktree, paths)
    context = resolve_evidence.store_context(rec)
    related = resolve_evidence.related_tests(worktree, all_paths)
    for lens in ("behavior", "history"):
        v = review_resolve.review(worktree, pr=n, title=rec.title or "",
                                  merge_diff=str(result.get("merge_diff") or ""),
                                  resolution=resolution, follow_up=follow_up,
                                  resolutions=list(result.get("resolutions") or []),
                                  history=history, store_context=context, lens=lens)
        second["reviews"].append({"lens": lens, **v})
        if v.get("verdict") != "safe" and not v.get("failed"):
            break
    if all(r.get("verdict") == "safe" for r in second["reviews"]) and len(second["reviews"]) == 2:
        second["tests"] = _related_tests_run(n, head, patch, related)
    res = {**result, **_shown_patch(patch), "compile_preflight": pf,
           "touched_paths": all_paths, "rounds": [first, second], "auto_review": second,
           **_checks_only(checks)}
    ok, why = gates.resolve_autopush_bar(res)
    second["bar"] = {"ok": ok, "reason": why, "judged": _resolve_judged(ok, second)}
    if second["bar"]["judged"] and handback.active(claimed):
        _resubmit(n, "abort")
        _hand_back(n, claimed, f"The agents did not clear the conflict resolution: {why}",
                   res, kind="conflicts")
        return
    data.store().edit_pr(n).record_fix_request(
        "approved" if ok else "awaiting-review", "resolve",
        queued_at=claimed.get("queued_at"), started_at=claimed.get("started_at"),
        result=res, source=claimed.get("source"), host=settings.worker_id(),
        base_sha=claimed.get("base_sha"), head_sha=head, objection=objection)
    data.refresh()
    _log_run(n, claimed, "approved" if ok else "awaiting-review", why)
    print(f"[fix-worker] resolve continuation for PR #{n}: "
          f"{'cleared for push' if ok else why}", flush=True)


def push_approved(n: int) -> None:
    """Push a request an operator approved, rebuilding its worktree first.

    A mechanical change is re-derived against current base: the stored result
    proves it applied to the base it was measured against, which an active
    repository moves past continuously, so re-running the merge or rebase is what
    makes the approval mean "push this against main as it stands now". A `fix`
    re-applies the exact reviewed patch to a fresh clone of the head — the same
    bytes a person approved, never a fresh agent attempt. Both fail loudly, as a
    refusal naming what no longer fits, when the rebuild is not possible.

    Any machine can push either one, so an approval is not held hostage by the
    machine that authored it. A `resolve` is the exception: the merge commit in
    its worktree is the artifact being approved, so its own machine pushes it."""
    host = settings.worker_id()
    claimed = data.store().claim_fix_request(n, host=host, statuses=("approved",),
                                             to_status="pushing")
    if claimed is None:
        return
    action = claimed.get("action") or "fix"
    authored: list[str] | None = None
    result = claimed.get("result") or {}
    if action == "describe":
        ok, why = recheck_eligibility(n, action)
        if not ok:
            _decline(n, claimed, f"no longer eligible for {action}: {why}")
            return
        _post_description(n, claimed, result)
        return
    if action == "resolve":
        raw_paths = result.get("touched_paths") or result.get("conflict_paths")
        authored = [str(p) for p in raw_paths] if raw_paths else []
    elif action == "fix":
        # The agent's own paths, not the contributor's: the gate judges what
        # this push would add to the branch.
        authored = [str(c.get("path")) for c in (result.get("changes") or [])
                    if c.get("path")]
    ok, why = recheck_eligibility(n, action, authored)
    if not ok:
        _resubmit(n, "abort")
        _decline(n, claimed, f"no longer eligible for {action}: {why}")
        return
    if action == "rebase":
        # `update` re-derives inside its own push command; a rebase needs the
        # worktree back before push can rewrite anything.
        prepared = _resubmit(n, "prepare", "--rebase")
        if prepared.returncode != 0:
            _settle(n, claimed, prepared.returncode,
                    (prepared.stderr or prepared.stdout).strip())
            return
        paused = _conflicted_state(n)
        if paused is not None:
            _resubmit(n, "abort")
            _decline(n, claimed,
                     f"The base moved since this rebase was proven, and it now "
                     f"conflicts on {len(paused)} file(s): {', '.join(paused[:5])}. "
                     f"Nothing was pushed.")
            return
    elif action == "fix" and not _rebuild_fix(n, claimed, result):
        return
    # A resolve the auto-review bar cleared was approved by the machine, not a
    # person, so its push is the automation's own; every other approval here is
    # an operator's click.
    machine_approved = bool(((result.get("auto_review") or {}).get("bar") or {}).get("ok"))
    _push(n, claimed, action, claimed.get("result") or {}, unattended=machine_approved)


def _rebuild_fix(n: int, claimed: dict, result: dict) -> bool:
    """Clone the contributor's head and re-apply the reviewed patch, so this
    machine holds the tree `_push` commits. Returns whether it stands ready.

    The patch is the one a person approved, applied verbatim — no agent runs
    here. `git apply` lands whole or not at all, so a refusal leaves nothing
    half-written on the branch."""
    patch = result.get("patch")
    if not isinstance(patch, str) or not patch.startswith("diff "):
        _decline(n, claimed, "The reviewed patch is missing from this request, so "
                             "there is nothing to push — re-queue the fix.")
        return False
    prepared = _resubmit(n, "prepare")
    if prepared.returncode != 0:
        _settle(n, claimed, prepared.returncode,
                (prepared.stderr or prepared.stdout).strip())
        return False
    # A stored patch is a captured diff with its final newline trimmed
    # (_diff_text), and git apply rejects a patch that ends mid-line.
    applied = _resubmit(n, "apply", stdin=patch if patch.endswith("\n") else patch + "\n")
    if applied.returncode != 0:
        _resubmit(n, "abort")
        output = (applied.stderr or applied.stdout).strip()
        if _fail_if_crashed(n, claimed, applied.returncode, output, result):
            return False
        _decline(n, claimed,
                 f"The reviewed change no longer applies to PR #{n}'s head. "
                 f"Nothing was pushed — re-queue the fix to author it again.",
                 result={**result, "output": output[-TAIL_CHARS:]})
        return False
    return True


def _push(n: int, req: dict, action: str, result: dict, unattended: bool = False) -> None:
    # `update` merges against current base and pushes in one command, so it is
    # its own re-derivation; the other actions push a tree already prepared. A
    # `resolve` worktree already holds its merge commit, so its push is flagless.
    args = (["update"] if action == "update" else
            ["push"] if action == "resolve" else
            ["push", "--confirm-rewrite", str(req.get("against_head_sha") or "")]
            if action == "rebase" else
            ["push", "-m", str(result.get("message") or _commit_message(action))])
    r = _resubmit(n, *args, unattended=unattended)
    if r.returncode != 0:
        _resubmit(n, "abort")
        _settle(n, req, r.returncode, (r.stderr or r.stdout).strip())
        return
    _finish_pushed(n, req, (r.stdout or "").strip(), result=result)


_PUSHED_HEAD_RE = re.compile(r"head is now ([0-9a-f]{40})")


def _finish_pushed(n: int, req: dict, output: str, result: dict | None = None) -> None:
    merged = dict(result or {})
    merged["output"] = output[-TAIL_CHARS:]
    pushed = _PUSHED_HEAD_RE.search(output)
    if pushed:
        # The head this push created, which is how the hunter later knows a
        # CI failure at the PR's head is one this bot introduced.
        merged["pushed_head_sha"] = pushed.group(1)
    data.store().edit_pr(n).record_fix_request(
        "pushed", req.get("action", "fix"), queued_at=req.get("queued_at"),
        started_at=req.get("started_at"), finished_at=_now(), result=merged,
        source=req.get("source"), guidance=req.get("guidance"), objection=req.get("objection"),
        host=settings.worker_id(), head_sha=req.get("against_head_sha"))
    data.refresh()
    _log_run(n, req, "pushed", merged.get("message"))
    if req.get("action") in ("fix", "describe"):
        try:
            _retrigger_review(n)
        except Exception:
            traceback.print_exc()


def _retrigger_review(n: int) -> None:
    """Ask every active review reviewer with a mention for a fresh verdict on the
    head a fix just pushed, and start the backend wait that ingests it. The
    verdict is what stands between the pushed fix and the merge bar, so the push
    is what asks. Best-effort: no mintable token forces the executor's dry-run,
    and the PR waits for the next scheduled ingest instead."""
    live = bot_token.available()
    for r in review_policy.active_reviewers(reviewers.REVIEW):
        if not r.retrigger_mention:
            continue
        baseline = review_refresh.capture(n, r.id) if live else None
        res = executor.retrigger_review(n, r.id, dry_run=not live,
                                        initiator="worker")
        if res.get("status") == "executed" and baseline is not None:
            review_refresh.schedule(n, r.id, baseline)
        print(f"[fix-worker] {r.label} retrigger for PR #{n}: {res.get('status')}",
              flush=True)


# Terminal fix_request statuses. A cancelled request counts as an attempt: an
# operator saying no to this head is not an invitation to try it again.
# The endings that are a verdict on a head: the action pushed, was refused on
# the code or the policy, or an operator cancelled it. These rest the PR until
# the author pushes.
_VERDICT_ENDINGS = ("pushed", "refused", "cancelled")

# A `failed` ending is the machine's, not the PR's — a diff GitHub did not
# answer, a worker restart mid-run, an agent that never finished, a sandbox
# that could not run, a resubmit that crashed. The hunter may try that head
# again once the failure is this old, so a machine that recovers picks the PR
# back up on its own, until the head has failed HUNT_MAX_FAILURES times.
FAILED_RETRY_COOLDOWN_SECONDS = 3600
HUNT_MAX_FAILURES = 3


def _cooled_down(finished_at: str | None) -> bool:
    """Whether a failed ending stamped `finished_at` is old enough to retry. An
    absent or unreadable stamp reads as cooled."""
    age = storekit.seconds_since(finished_at)
    return age is None or age >= FAILED_RETRY_COOLDOWN_SECONDS


def _hunt_attempted(pr: Pr, action: str) -> bool:
    """Whether this PR's current head is resting from the hunter at `action`.
    A verdict ending rests it until the author pushes — a refused rebase
    re-run every sweep would pin the hunter to the same few conflicted PRs. A
    failed ending rests it for FAILED_RETRY_COOLDOWN_SECONDS only: it says
    nothing about the code, so the PR is not rested on it, until the head has
    failed HUNT_MAX_FAILURES times. The stamp a moved
    head no longer matches re-arms the PR either way. A hunted rebase ends
    under the action it turned into — `resolve` when it paused on conflicts,
    `update` when its history holds merge commits — so either ending rests
    the rebase hunt the same way. An operator's click is not bound by any of
    this. A cancel stamped `reclaimed` is a resolve taken back from a
    worker that went offline, and re-arms the head."""
    req = pr.fix_request or {}
    done = {action, "resolve", "update"} if action == "rebase" else {action}
    if not (req.get("action") in done and pr.head_sha is not None
            and req.get("against_head_sha") == pr.head_sha):
        return False
    status = req.get("status")
    if status == "cancelled" and (req.get("result") or {}).get("reclaimed"):
        return False
    if status in _VERDICT_ENDINGS:
        return True
    if status == "failed":
        return (int(req.get("failures") or 0) >= HUNT_MAX_FAILURES
                or not _cooled_down(req.get("finished_at")))
    return False


def _needs_resolve(pr: Pr) -> bool:
    """Whether the hunter's next rebase of this head goes straight to an agent:
    its last rebase paused on conflicts at this head and failed short of a
    verdict (a closed capacity gate, a sandbox that could not run), and
    TRIAGE_FIX_HUNT_RESOLVE sends a hunted conflict to an agent."""
    req = pr.fix_request or {}
    return (settings.fix_hunt_resolve() and req.get("status") == "failed"
            and req.get("action") == "rebase" and pr.head_sha is not None
            and req.get("against_head_sha") == pr.head_sha
            and bool((req.get("result") or {}).get("conflict_paths")))


def _auto_in_flight(action: str) -> int:
    """How many hunter-queued requests for `action` — auto picks and objection
    continuations alike — sit anywhere between queued and pushing.
    Operator-queued ones are not counted against the hunter's cap."""
    count = 0
    for rec in data.prs().values():
        req = rec.fix_request or {}
        if (req.get("source") in AUTO_SOURCES and req.get("action") == action
                and req.get("status") in fix_queue.IN_FLIGHT):
            count += 1
    return count


def _auto_fixes_in_flight() -> int:
    return _auto_in_flight("fix")


def auto_fixable(pr: Pr, *, budget_ok: bool = True) -> tuple[str, dict | None] | None:
    """The action the idle hunter would queue for this PR with the objection it
    answers (None for every action but a security continuation), or None.

    A PR GitHub reports unmergeable needs its history replayed on current base,
    which is `rebase`; a PR whose drift scan says the base moved out from under
    it needs `update`, and so does one whose head never ran the checks the
    base branch requires (CI `unreported`), since merging base in re-runs CI
    under the names it requires now. A PR clean on all three whose reviewer objects only to its
    description takes a `describe`; one the reviewer fails on the code may take
    an agent-authored `fix`; one carrying a current YELLOW security verdict
    takes a `fix` from that finding under TRIAGE_FIX_HUNT_SECURITY. The agent
    actions need the deployment's opt-in (TRIAGE_FIX_HUNT_FIX) and a head that
    has not already burned its one unattended attempt; a security continuation
    also needs today's budget (`budget_ok`) and an objection this head has not
    answered, and otherwise the PR takes the ordinary pick, which the same
    head's spent attempt rests in turn. A head this bot pushed whose CI fails
    takes a `fix` from that failure first (`_ci_objection`), under the same
    budget. Anything else is left alone.

    gates.fix_huntable is the bar, not fix_eligibility: unprompted sandbox time
    goes only where a stored quality signal argues the spend is worth it."""
    if (pr.fix_request or {}).get("status") in fix_queue.IN_FLIGHT:
        return None
    objection: dict | None = None
    if pr.mergeable is False:
        action = "rebase"
    elif pr.drift_state == "conflicts" or pr.ci == "unreported":
        action = "update"
    elif settings.fix_hunt_fix():
        broke = _ci_objection(pr) if budget_ok else None
        yellow = (_yellow_objection(pr)
                  if budget_ok and settings.fix_hunt_security() else None)
        if broke is not None and not objections.spent(pr, broke["signature"]):
            action, objection = "fix", broke
        elif yellow is not None and not objections.spent(pr, yellow["signature"]):
            action, objection = "fix", yellow
        else:
            action = "describe" if describe_pr.only_description_nits(pr) else "fix"
    else:
        return None
    if _hunt_attempted(pr, action):
        return None
    ok, _ = gates.fix_huntable(pr, action, service.changed_paths(pr),
                               objection=str(objection["kind"]) if objection else False)
    return (action, objection) if ok else None


def _ci_objection(pr: Pr) -> dict | None:
    """The ci objection for a PR whose current head is one this bot pushed and
    whose CI fails there: the failing checks, the reviewers' own excluded.
    None when the head is the author's, CI is not failing at it, the signals
    are stale, or no failing check is left once the reviewers' are set aside."""
    req = pr.fix_request or {}
    pushed = str((req.get("result") or {}).get("pushed_head_sha") or "")
    if (req.get("status") != "pushed" or not pushed or pushed != pr.head_sha
            or pr.ci != "failing" or not freshness.is_current(pr, "signals")):
        return None
    apps = reviewers.app_slugs()
    failing = sorted({str(c.get("name")) for c in gh.check_runs(pr.head_sha or "")
                      if c.get("name") and c.get("app") not in apps
                      and c.get("conclusion") in ci_signal.FAIL_CONCLUSIONS})
    if not failing:
        return None
    text = "\n".join(f"- {name}" for name in failing)
    return objections.build("ci", text, origin={"pushed_head_sha": pushed, "checks": failing})


def _yellow_objection(pr: Pr) -> dict | None:
    """The security objection for a PR whose current verdict is YELLOW: every
    confirmed finding's title and detail, or None when there is no current
    YELLOW, an operator has logged an override on it, or it carries no
    findings."""
    if (pr.security_verdict != "YELLOW" or pr.security_override
            or not freshness.is_current(pr, "security")):
        return None
    findings = [f for f in ((pr.section("security") or {}).get("findings") or [])
                if isinstance(f, dict)]
    if not findings:
        return None
    text = "\n".join(f"- {f.get('title')}: {f.get('detail')}" for f in findings)
    return objections.build("security", text, origin={"findings": len(findings)})


def _hunt_key(rec: Pr, action: str, n: int) -> tuple[int, int, int, float, int]:
    """Hunt priority within an action kind (ascending), a maintainer's PR then
    one Prospector backs (gates.queue_rank) first. Mechanical actions then order by PR number. Fixes order by how little they ask of the agent — a
    nits-only review, then a Greptile score one point below the bar, then the
    rest — and by community pain (descending) within a tier."""
    later = gates.queue_rank(rec)
    if action != "fix":
        return (later, 0, 0, 0.0, n)
    read = rec.greptile_review if freshness.is_current(rec, "greptile_review") else None
    sevs = {reviewers.severity(r, rec.review_entry(r.id), read)
            for r in review_policy.active_reviewers(reviewers.REVIEW)}
    nits_only = "nits" in sevs and "defects" not in sevs
    tier = (1 if nits_only
            else 2 if rec.greptile == review_policy.greptile_threshold() - 1 else 3)
    pain = float(service.pr_pain(rec).get("score") or 0.0)
    return (later, 1, tier, -pain, n)


def next_auto() -> tuple[str, int, dict | None] | None:
    """The idle hunter's next (action, PR, objection), or None when nothing is
    eligible; the objection is set only for a security continuation.

    A `fix` leads while one of the TRIAGE_FIX_HUNT_LIMIT slots is free, so the
    agent lane stays filled while the mechanical backlog drains around it; a
    parked fix holds its slot until someone decides on it, which is what bounds
    the unattended spend. A `describe` has its own slots of the same size and
    comes next: one read-only agent, no sandbox. With the slots full the
    mechanical pool runs. A rebase whose head already paused on conflicts
    (`_needs_resolve`) is an agent pick, ahead of the mechanical pool. A
    maintainer's PR (gates.priority_author) in any of them goes ahead of all
    of them. While this machine's AI capacity gate is closed
    (lane_health.capacity_open, asked only when an agent pick leads) only the
    mechanical pool runs."""
    ranked = _ranked_picks()
    if ranked and ranked[0][1] != "mechanical" and not lane_health.capacity_open("fix"):
        ranked = [r for r in ranked if r[1] == "mechanical"]
    if not ranked:
        return None
    _, _, action, n, objection = ranked[0]
    return (action, n, objection)


_HUNT_LANES = ("fix", "describe", "resolve", "mechanical")


def _ranked_picks() -> list[tuple[tuple[int, int, int, float, int], str, str, int, dict | None]]:
    """Every PR the hunter could take now as (key, lane, action, PR, objection),
    in the order it takes them: a maintainer's PR first, then by lane in
    _HUNT_LANES order, then by hunt priority; an agent lane whose slots are all
    taken is left out."""
    limit = settings.fix_hunt_limit()
    slots = {"fix": limit - _auto_in_flight("fix"),
             "describe": limit - _auto_in_flight("describe")}
    budget_ok = (not settings.fix_hunt_security()
                 or _budget_used(data.store()) < settings.fix_objection_budget())
    ranked: list[tuple[tuple[int, int, int, float, int], str, str, int, dict | None]] = []
    for n, rec in data.prs().items():
        pick = auto_fixable(rec, budget_ok=budget_ok)
        if pick is None:
            continue
        action, objection = pick
        lane = (action if action in slots
                else "resolve" if action == "rebase" and _needs_resolve(rec)
                else "mechanical")
        if lane in slots and slots[lane] <= 0:
            continue
        ranked.append((_hunt_key(rec, action, n), lane, action, n, objection))
    ranked.sort(key=lambda r: (r[0][0], _HUNT_LANES.index(r[1]), r[0]))
    return ranked


def pushes_open(fix_open: bool) -> bool:
    """Whether this machine may push what an operator approved. An approved
    push needs the sandbox and no agent, so a lane tripped on the agent alone
    still pushes; every other trip, and an operator's pause, holds it."""
    if fix_open:
        return True
    if lane_pause.paused(settings.worker_id(), "fix"):
        return False
    return lane_health.trip_kind("fix") in worker_selftest.AGENT_KINDS


def hunt_candidates(limit: int = 5) -> list[tuple[str, int]]:
    """The hunter's next `limit` (action, PR) picks in the order `next_auto`
    takes them, read without picking; the AI capacity gate is not asked."""
    return [(action, n) for _, _, action, n, _ in _ranked_picks()[:limit]]


def _beat_loop() -> None:
    while not stop.is_set():
        try:
            if not schema_gate.paused("fix-worker"):
                beat()
        except Exception:
            traceback.print_exc()
        stop.wait(POLL_SECONDS)


def _drain_loop() -> None:
    # A phase container the previous process left running holds the VM's
    # memory; it goes before this process can launch a phase beside it.
    try:
        verify_driver.stop_orphaned_sandboxes()
    except Exception:
        traceback.print_exc()
    try:
        marked = recover_orphans()
        if marked:
            print(f"[fix-worker] marked failed after restart: {marked}", flush=True)
    except Exception:
        traceback.print_exc()
    last_reclaim = time.monotonic()
    while not stop.is_set():
        if schema_gate.paused("fix-worker") or profile_gate.paused("fix-worker"):
            stop.wait(POLL_SECONDS)
            continue
        try:
            if time.monotonic() - last_reclaim >= RECLAIM_SECONDS:
                last_reclaim = time.monotonic()
                marked = recover_orphans()
                stranded = reclaim_stranded_resolves()
                if marked or stranded:
                    print(f"[fix-worker] reclaimed from an offline worker: "
                          f"failed {marked}, re-armed {stranded}", flush=True)
                handed = hand_back_backlog()
                if handed:
                    print(f"[fix-worker] handed back to their authors: {handed}", flush=True)
            fix_open = lane_health.open_or_retest("fix")
            n = next_approved() if pushes_open(fix_open) else None
            if n is not None:
                state["current_pr"] = n
                beat()
                print(f"[fix-worker] pushing approved fix for PR #{n}", flush=True)
                push_approved(n)
                continue
            if not fix_open:
                stop.wait(POLL_SECONDS)
                continue
            n = next_queued()
            if n is not None:
                state["current_pr"] = n
                beat()
                print(f"[fix-worker] picking up PR #{n}", flush=True)
                with _metering(n):
                    run_one(n)
                continue
            n = next_reviewable()
            # The auto-review's reviewers are agents the automation starts,
            # whoever queued the resolve.
            if n is not None and lane_health.capacity_open("fix"):
                state["current_pr"] = n
                beat()
                print(f"[fix-worker] auto-reviewing parked resolve for PR #{n}",
                      flush=True)
                with capacity.metered("fix"):
                    review_parked_resolve(n)
                continue
            pick = next_auto() if enabled_autohunt() else None
            if pick is None:
                stop.wait(POLL_SECONDS)
                continue
            action, n, objection = pick
            print(f"[autofix-hunt] queueing {action} for PR #{n}"
                  + (f" from a {objection['kind']} objection" if objection else ""), flush=True)
            fix_queue.queue_pr(n, action, source="auto", objection=objection)
        except Exception:
            traceback.print_exc()
            stop.wait(POLL_SECONDS)
        finally:
            state["current_pr"] = None


def startup() -> bool:
    """Start the heartbeat + drain threads when this backend is the runner.
    Returns whether the worker is running afterwards, so calling it on a live
    worker is a no-op rather than a second pair of loops. A machine that opts in
    but cannot hold the push credential safely refuses to start and says why —
    the queue API keeps serving, so the refusal never takes the app down with
    it."""
    if not enabled():
        return False
    failure = key_safety_failure()
    if failure is not None:
        print(f"[fix-worker] NOT started: {failure}", flush=True)
        return False
    if running():
        return True
    stop.clear()
    worker_log.install()
    _threads[:] = [
        threading.Thread(target=_beat_loop, daemon=True, name="fix-worker-beat"),
        threading.Thread(target=_drain_loop, daemon=True, name="fix-worker"),
    ]
    for t in _threads:
        t.start()
    print(f"[fix-worker] enabled on {settings.worker_id()} as {settings.push_login()} "
          f"(poll every {POLL_SECONDS:.0f}s)", flush=True)
    return True
