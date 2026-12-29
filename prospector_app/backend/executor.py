"""Upstream execution as the configured triage bot.

Acts on the configured repository as the configured bot: close + comment on
duplicates/already-fixed PRs, submit reviews (approve / request-changes / inline
comments), reopen, and squash-merge gate-clean PRs (merge_pr). Every write goes
out under the bot's installation token (`pipeline.bot_token`). When no token
can be minted, every execution — including merge — is forced to DRY-RUN, so
the app cannot post.

Merges are upstream squash-merges via merge_pr (gated by
gates.merge_eligibility), not fork cherry-picks. The disposition path here
(execute_pr) only closes/comments; merge has its own gated path.
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import tempfile
from pathlib import Path
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, NamedTuple

if TYPE_CHECKING:
    from pipeline.model import Pr

from prospector_app.backend import activity
from prospector_app.backend import data
from prospector_app.backend import decisions
from prospector_app.backend import merge_progress
from prospector_app.backend import models
from prospector_app.backend import safety_guard
from prospector_app.backend import service
from prospector_app.backend.safety_guard import bot_merge_run, bot_run
from pipeline import bot_token
from pipeline import ci_signal
from pipeline import design_comment
from pipeline import gh
from pipeline import live_prs
from pipeline import settings
from pipeline import freshness
from pipeline import reviewers
from pipeline import storekit

REPO_ROOT = Path(__file__).resolve().parents[2]

CLOSE_ACTIONS = {"CLOSE_DUP", "CLOSE_FIXED", "CLOSE", "CLOSE_STALE", "CLOSE_OVERSIZED",
                 "CLOSE_WONTFIX"}

logger = logging.getLogger(__name__)


def _public_exception_detail(context: str, error: Exception) -> str:
    """Log an unexpected exception without returning its internals to the API."""
    logger.error(context, exc_info=(type(error), error, error.__traceback__))
    return f"{context}; see server logs"


def _cluster_id(n: int) -> str | None:
    """The primary (lowest) cluster id for a PR, zero-padded to 3 digits, e.g.
    "042", or None for a PR not in any cluster. When a PR straddles multiple
    clusters the minimum id is used — a single grouping tag per activity event,
    since activity grouping is display, not policy."""
    cids = data.pr_to_clusters().get(int(n)) or []
    return f"{min(cids):03d}" if cids else None


_live_possible: bool | None = None
_bot_permissions: dict[str, str] | None = None
_bot_permissions_probed = False


def live_possible() -> bool:
    """Whether this machine can actually post upstream as the configured bot.

    The SINGLE source of truth for "live possible". It PROBES — mints a token
    once and caches the result — rather than inferring from the mere presence of
    a configured key path. A malformed key or revoked install therefore reports
    unavailable, instead of advertising a capability that every write would then
    refuse. Cached for the process's lifetime once probed — a fix made after
    that first probe (the key file appears, the app gets installed, a network
    blip clears) does not take effect until refresh_live() re-probes; the
    app's "retry live mode" action (POST /api/identities/refresh) is what
    calls it, since nothing else in the request path does."""
    global _live_possible
    if _live_possible is None:
        _live_possible = bot_token.available()
    return _live_possible


def bot_permissions() -> dict[str, str] | None:
    """Repository permissions granted to the current App installation."""
    global _bot_permissions, _bot_permissions_probed
    if _bot_permissions_probed:
        return _bot_permissions
    _bot_permissions_probed = True
    if not bot_token.GET_TOKEN.exists():
        return None
    try:
        result = subprocess.run(
            ["bash", str(bot_token.GET_TOKEN), "--permissions"],
            capture_output=True, text=True, timeout=30,
        )
        raw = json.loads((result.stdout or "").strip()) if result.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
        return None
    if not isinstance(raw, dict) or not all(
            isinstance(key, str) and isinstance(value, str)
            for key, value in raw.items()):
        return None
    _bot_permissions = raw
    return _bot_permissions


def refresh_live() -> None:
    global _live_possible, _bot_permissions, _bot_permissions_probed
    bot_token.forget()
    _live_possible = None
    _bot_permissions = None
    _bot_permissions_probed = False


def identities() -> dict:
    live = live_possible()
    error = None if live else bot_token.last_error()
    note = None if live else (f"no {settings.bot_login()} token on this machine — dry-run only"
                              + (f" ({error})" if error else ""))
    return {
        "identities": [
            {"id": settings.bot_login(), "label": f"{settings.bot_login()} (bot)", "available": live, "note": note},
        ],
        "live_possible": live,
        "live_error": error,
        # The second write identity: the contributor-push user that pushes to
        # PR head branches over its SSH key, with its own availability.
        "push": {"login": settings.push_login() or None,
                 "available": settings.push_identity_configured()},
    }


def _effective_action(a: models.CloseAction) -> str:
    return a.override_action or a.action or "UNKNOWN"


def _pr_live(n: int) -> dict | None:
    """Live {state, head, merged, mergeable_state} for a PR, or None if GitHub is
    unreachable. `mergeable_state` is "dirty" when the branch now conflicts."""
    pr = gh.fetch_pr(n, timeout=30)
    if pr is None:
        return None
    return {"state": pr.get("state"), "head": (pr.get("head") or {}).get("sha"),
            "merged": pr.get("merged"), "mergeable_state": pr.get("mergeable_state")}


def _html_url(stdout: str | None) -> str | None:
    """The `html_url` from a `gh api` JSON response (e.g. a posted comment), or
    None — used to deep-link an action to the exact GitHub event it created."""
    try:
        return (json.loads(stdout or "").get("html_url") or "").strip() or None
    except (ValueError, AttributeError):
        return None


def _reflect_state(n: int, *, state: str | None, merged: bool = False) -> None:
    """Record our action's effect on a PR's upstream state — open/closed/merged —
    durably in the shared store (meta.state via record_live_state, so every operator
    sees it without waiting for the next live sweep or INGEST) and refresh this
    app's snapshot so it reflects the change instantly. A merge outranks a raw
    state, matching GitHub's own merged→closed. A no-op write when the PR has no
    store row — a brand-new PR we closed without ever ingesting has nothing to
    update."""
    effective = "merged" if merged else state
    if effective and (rec := _store_row(n)) is not None:
        rec.record_live_state(state=effective)
    data.refresh()


def _record_observed_head(n: int, head: str) -> None:
    """Persist a head observed at write time into the shared store, so a push the
    pipeline has not ingested reads stale for every operator rather than only in
    the request that noticed it. A no-op when the PR has no store row."""
    if (rec := _store_row(n)) is not None:
        rec.record_live_state(live_head_sha=head)
    data.refresh()


def _store_row(n: int) -> Pr | None:
    try:
        return data.store().edit_pr(n)
    except KeyError:
        return None


def _live_ci_block(n: int, head: str | None) -> str | None:
    """Read and persist CI at the pinned head; every unconfirmed read blocks."""
    facts, _ = live_prs.fetch([n])
    live = facts.get(n)
    if live is None or live["head"] != head:
        return "could not confirm CI at the pinned head — retry the merge"
    if live["ci"] == "passing":
        return None
    ci = live["ci"] or "unknown"
    if (rec := _store_row(n)) is not None:
        rec.record_live_state(ci=ci, ci_failures=live.get("ci_failures"))
    data.refresh()
    if ci == "awaiting-approval":
        from pipeline import gates
        return f"CI never ran at this head: {gates.CI_AWAITING_APPROVAL}"
    if live["unreported"]:
        return (f"GitHub requires {', '.join(live['unreported'])}, which never ran at this "
                "head — update the branch so CI runs them")
    stale = ci_signal.stale_failures(live.get("ci_failures")) if ci == "failing" else []
    if stale:
        from pipeline import gates
        return gates.ci_stale_reason(stale)
    return ("could not read all CI checks and branch requirements — retry the merge"
            if ci == "unknown" else f"CI is {ci} at this head")


class Preflight(NamedTuple):
    """The live re-check's verdict. `kind` names which check failed —
    `merged | state | head | conflicts | ci | unconfirmed` — so a caller can tell
    stale evidence, which an operator may override, from a PR that is gone,
    which nobody may. `observed_head` is the head the check read, carried so a
    caller can describe the drift without fetching it again."""
    ok: bool
    message: str = ""
    kind: str | None = None
    observed_head: str | None = None


def _preflight(n: int, rec: Pr | None, *, check_head: bool,
               check_mergeable: bool = False,
               fail_closed: bool = False) -> Preflight:
    """Re-check the PR's live state right before a write (#11). The app acts
    on snapshotted data; by now the PR may have been merged, closed, its head
    moved, or (for a merge) developed conflicts.

    When GitHub is unreachable (`live is None`), the default is ok=True
    (fail-open) — a transient read failure shouldn't block a comment/close, and
    the write has its own errors. A caller that gates an IRREVERSIBLE action on
    the live head (merge) passes `fail_closed=True`: an unconfirmable head must
    block, because merging blind would defeat the head-match check entirely.

    A moved head is recorded on the way out, so every reader sees the PR's facts
    as stale and not just this request."""
    live = _pr_live(n)
    if live is None:
        if fail_closed:
            return Preflight(False, "couldn't confirm the PR's live state upstream — "
                                    "refusing to merge without re-checking the head",
                             "unconfirmed")
        return Preflight(True)
    if live.get("merged"):
        _reflect_state(n, state=live.get("state"), merged=True)
        return Preflight(False, "already merged upstream — your action is no longer needed",
                         "merged")
    state = live.get("state")
    if state and state != "open":
        _reflect_state(n, state=state)
        return Preflight(False, f"PR is {state} upstream — no longer open", "state")
    if check_head and rec:
        stored = rec.head_sha
        head = live.get("head")
        if stored and head and head != stored:
            _record_observed_head(n, head)
            return Preflight(False, f"head moved since analysis (was {stored[:7]}, "
                                    f"now {head[:7]}) — re-ingest and re-analyze first",
                             "head", head)
    # A merge into a conflicting branch can't succeed — refuse it here even when
    # the stored gate was clean at analysis (#189).
    if check_mergeable and live.get("mergeable_state") == "dirty":
        return Preflight(False, "PR now has merge conflicts — needs a rebase before it can merge",
                         "conflicts")
    if check_mergeable:
        ci_block = _live_ci_block(n, live.get("head"))
        if ci_block is not None:
            return Preflight(False, ci_block, "ci")
    return Preflight(True)


def _stale_gate(n: int, base: dict, *, override: bool) -> tuple[dict | None, bool]:
    """Hold an evidence-quoting write to the PR's live head. Returns
    (refusal, overridden): a refusal dict to return as-is, else None to proceed,
    and whether the caller is proceeding over a stale-evidence block.

    A stale head refuses with status "stale" and a payload naming what moved and
    which facts it invalidated, so the UI can offer a specific confirm.
    `override` waves that through — and only that: every other block (merged,
    closed, new conflicts) refuses regardless, because no confirmation makes a
    write to a departed PR sensible."""
    rec = data.prs().get(int(n))
    pf = _preflight(n, rec, check_head=True)
    if pf.ok:
        return None, False
    if pf.kind != "head":
        return {**base, "status": "skipped", "detail": f"pre-flight: {pf.message}"}, False
    if override:
        return None, True
    sections = [{"section": s, "checked_at": (rec.section(s) or {}).get("checked_at")}
                for s in freshness.SHA_BOUND if rec is not None and rec.section(s)]
    return {**base, "status": "stale", "detail": pf.message,
            "stale": {"was": rec.head_sha if rec else None, "now": pf.observed_head,
                      "sections": sections}}, False


def _is_bot_login(login: str | None) -> bool:
    """True when `login` identifies the configured bot. The REST API reports a
    GitHub App's actions under the `[bot]`-suffixed login (`triagebot[bot]`),
    while TRIAGE_BOT_LOGIN is the bare App slug — accept either form, on either
    side."""
    return bool(login) and login.removesuffix("[bot]") == settings.bot_login().removesuffix("[bot]")


def _has_bot_comment(n: int, contains: str | None = None) -> bool:
    """True when the configured bot has already commented on issue/PR `n`. With
    `contains`, only comments whose body includes that substring count, scoping the
    idempotency check to comments about this specific action (a close-fixed comment
    references its fixing PR; a close-dup comment references its canonical). Every
    page of comments is read, so a long thread's older bot comment still counts."""
    bodies = [c.get("body") for c in gh.issue_comments(n) or []
              if _is_bot_login((c.get("user") or {}).get("login"))]
    if contains is None:
        return bool(bodies)
    return any(contains in (b or "") for b in bodies)


def _comment_marker(comment: str) -> str | None:
    """An idempotency key scoping `_has_bot_comment` to this comment's own text: the
    first 40 chars of its first line, verbatim, so it is a genuine substring of the
    body once posted. None when the comment is blank."""
    first = comment.strip().split("\n", 1)[0] if comment else ""
    marker = first[:40].strip()
    return marker or None


def _note_bookkeeping_failure(res: dict, what: str, e: Exception) -> None:
    """Append a local bookkeeping failure to the result's `bookkeeping_error`
    (and its human-readable `detail`) without touching `status` — the status
    reports the upstream write, and local bookkeeping never changes it."""
    note = _public_exception_detail(what, e)
    prior = res.get("bookkeeping_error")
    res["bookkeeping_error"] = f"{prior}; {note}" if prior else note
    detail = res.get("detail") or ""
    res["detail"] = f"{detail}; {note}" if detail else note


def _log(kind: str, res: dict, *, dry_run: bool, **fields: object) -> dict:
    """Append `res` to the activity log as `kind`, with `fields` beside it, and
    return it. A failed append is carried on the result as `bookkeeping_error`
    and never raises, so it cannot mask the write the entry reports."""
    try:
        activity.record(kind, identity=settings.bot_login(), dry_run=dry_run, **fields, **res)
    except Exception as e:
        _note_bookkeeping_failure(res, "activity log write failed", e)
    return res


def _dry_run(kind: str, base: Mapping[str, object], detail: str, *,
             dry_run: bool, **fields: object) -> dict:
    """The logged dry-run result of a write. `forced` marks a dry-run the
    missing token imposed on a caller that asked for a live one."""
    res = {**base, "status": "dry-run", "detail": detail, "forced": not dry_run}
    return _log(kind, res, dry_run=True, **fields)


def _bot_write(kind: str, base: Mapping[str, object], *, dry_run: bool,
               preview: str, attempt: Callable[[], dict[str, object]], failure: str,
               on_success: Callable[[dict], None] | None = None,
               **fields: object) -> dict:
    """Run one upstream write and log its outcome as activity `kind`.

    Without a token, or on `dry_run`, the result is a dry-run whose detail is
    `preview`. Otherwise `attempt()` makes the write through its own
    runner and returns the result's `status` and `detail` (and any extra
    fields); an exception it raises becomes an error result whose detail names
    `failure`. After a non-error attempt `on_success` (store bookkeeping) runs
    on the result. Every exit is logged, with `fields` on the entry; once the
    write has landed, a failure in the bookkeeping or the log append is carried
    on the result as `bookkeeping_error` and the status stands."""
    if dry_run or not bot_token.available():
        return _dry_run(kind, base, preview, dry_run=dry_run, **fields)
    try:
        res = {**base, **attempt()}
    except Exception as e:  # WriteAttemptBlocked or subprocess error
        res = {**base, "status": "error", "detail": _public_exception_detail(failure, e)}
    if res["status"] != "error" and on_success is not None:
        try:
            on_success(res)
        except Exception as e:
            _note_bookkeeping_failure(res, "post-write bookkeeping failed", e)
    return _log(kind, res, dry_run=False, **fields)


def _comment_then_close(n: int, *, base: dict, idempotency_key: str | None,
                        comment_argv: list[str], close_argv: list[str],
                        log_verb: str, capture_event_url: bool = False,
                        stale_override: bool = False,
                        on_success: Callable[[], None] | None = None) -> dict:
    """Post a comment (skipped when the configured bot already left one matching
    `idempotency_key`), then close. `idempotency_key` is required and scopes the
    check to this action's own comment: an unscoped check would let any earlier bot
    comment — a re-triggered Greptile review, a prior close comment — suppress this
    one, closing the PR or issue with no explanation. Every exit attempts an
    activity-log record, so a failed upstream write is never silent. Once the
    close has landed upstream the returned status stays "executed": `on_success`
    (store bookkeeping) and the activity append are each best-effort, and a
    failure in either is carried on the result as `bookkeeping_error`."""
    def _fail(detail: str) -> dict:
        return _log(log_verb, {**base, "status": "error", "detail": detail},
                    dry_run=False, stale_override=stale_override)

    steps: list[str] = []
    event_url = None  # deep-link to the comment, when we post one
    try:
        if not _has_bot_comment(n, idempotency_key):
            cr = bot_run(comment_argv)
            if cr.returncode != 0:
                return _fail(f"comment failed: {cr.stderr.strip()[:160]}")
            if capture_event_url:
                event_url = (cr.stdout or "").strip() or None  # gh prints the new comment's URL
            steps.append("commented")
        else:
            steps.append("comment-exists")
        clr = bot_run(close_argv)
        if clr.returncode != 0:
            return _fail(f"close failed: {clr.stderr.strip()[:160]}")
        steps.append("closed")
    except Exception as e:  # WriteAttemptBlocked or subprocess error
        return _fail(_public_exception_detail("upstream action failed unexpectedly", e))

    res = {**base, "status": "executed", "detail": " + ".join(steps)}
    if capture_event_url and event_url:
        res["event_url"] = event_url
    if on_success is not None:
        try:
            on_success()
        except Exception as e:
            _note_bookkeeping_failure(res, "post-close bookkeeping failed", e)
    return _log(log_verb, res, dry_run=False, stale_override=stale_override)


def _backfill_refs(n: int, action: models.CloseAction) -> models.CloseAction:
    """Return `action` with its CLOSE_DUP canonical / CLOSE_FIXED upstream refs /
    CLOSE_WONTFIX scope rule backfilled from the PR's stored analysis when the
    caller didn't supply them.

    A close fired without explicit refs — e.g. a bulk close that carried no
    canonical — would otherwise fall back to the neutral "duplicate during triage"
    wording, dropping the link to the PR it's a dup of even though the store knows
    one (#195). An explicit ref always wins; nothing is invented when the store
    has none."""
    eff = _effective_action(action)
    if eff not in ("CLOSE_DUP", "CLOSE_FIXED", "CLOSE_WONTFIX"):
        return action
    rec = data.prs().get(int(n))
    if rec is None:
        return action
    updates: dict[str, int | str] = {}
    if eff == "CLOSE_DUP" and not action.canonical and rec.canonical:
        updates["canonical"] = rec.canonical
    if eff == "CLOSE_FIXED":
        if not action.upstream_pr and rec.upstream_pr:
            updates["upstream_pr"] = rec.upstream_pr
        if not action.upstream_commit and rec.upstream_commit:
            updates["upstream_commit"] = rec.upstream_commit
        if not action.upstream_date and rec.upstream_date:
            updates["upstream_date"] = rec.upstream_date
    if eff == "CLOSE_WONTFIX" and not action.scope_rule and rec.scope_rule:
        updates["scope_rule"] = rec.scope_rule
    return action.model_copy(update=updates) if updates else action


def execute_pr(n: int, action: models.CloseAction, *, dry_run: bool) -> dict:
    """Execute one PR's disposition. Returns a result record."""
    eff = _effective_action(action)
    base = {"pr": int(n), "cluster_id": _cluster_id(n), "action": eff}

    if eff not in CLOSE_ACTIONS:
        reason = "merge runs through the gated merge_pr path, not the disposition executor" if eff == "MERGE" else "no upstream action"
        return {**base, "status": "skipped", "detail": reason}

    comment = action.comment or decisions.default_comment(_backfill_refs(n, action))
    plan = [f'comment: "{comment[:80]}…"', f"close #{n}"]

    # live pre-flight: don't act on a PR that's already merged/closed, and don't
    # state a disposition derived from a diff the author has moved past (#11)
    refusal, overridden = _stale_gate(n, base, override=action.override_stale)
    if refusal is not None:
        return refusal

    # forced dry-run when no token
    if dry_run or not bot_token.available():
        return _dry_run("execute", base, "; ".join(plan), dry_run=dry_run,
                        stale_override=overridden)

    return _comment_then_close(
        n, base=base, idempotency_key=_comment_marker(comment),
        comment_argv=["gh", "pr", "comment", str(n), "--repo", settings.repo(), "--body", comment],
        close_argv=["gh", "pr", "close", str(n), "--repo", settings.repo()],
        log_verb="execute", capture_event_url=True,
        stale_override=overridden,
        on_success=lambda: _reflect_state(n, state="closed"))


def _bot_comment_ids(n: int) -> list[int]:
    return [int(c["id"]) for c in gh.issue_comments(n) or []
            if _is_bot_login((c.get("user") or {}).get("login")) and isinstance(c.get("id"), int)]


def _bot_change_request_ids(n: int) -> list[int]:
    """IDs of the configured bot's PR reviews still standing as CHANGES_REQUESTED.

    A request-changes is a PR *review* (pulls/{n}/reviews), not an issue
    comment, so deleting issue comments on reopen leaves its "here's what to
    fix" body visible — the cause of #70. These get dismissed on reopen."""
    return [int(r["id"]) for r in gh.pr_reviews(n) or []
            if _is_bot_login((r.get("user") or {}).get("login"))
            and r.get("state") == "CHANGES_REQUESTED" and isinstance(r.get("id"), int)]


def reopen_pr(n: int, *, dry_run: bool) -> dict:
    """Undo: reopen a PR, delete the configured bot's closing comment(s), and
    dismiss any standing bot request-changes review so the PR doesn't
    reopen still showing the bot's "things to fix" block (#70)."""
    def attempt() -> dict[str, object]:
        rr = bot_run(["gh", "pr", "reopen", str(n), "--repo", settings.repo()])
        if rr.returncode != 0:
            return {"status": "error", "detail": f"reopen failed: {rr.stderr.strip()[:160]}"}
        removed = 0
        for cid in _bot_comment_ids(n):
            dr = bot_run(["gh", "api", "--method", "DELETE", f"repos/{settings.repo()}/issues/comments/{cid}"])
            if dr.returncode == 0:
                removed += 1
        # withdraw any standing request-changes so reopening leaves a clean slate
        dismissed = 0
        for rid in _bot_change_request_ids(n):
            dn = bot_run(["gh", "api", "--method", "PUT",
                          f"repos/{settings.repo()}/pulls/{n}/reviews/{rid}/dismissals",
                          "-f", "message=Reopened during triage — earlier change request withdrawn.",
                          "-f", "event=DISMISS"])
            if dn.returncode == 0:
                dismissed += 1
        detail = f"reopened + removed {removed} bot comment(s)"
        if dismissed:
            detail += f" + dismissed {dismissed} request-changes review(s)"
        return {"status": "reopened", "detail": detail}

    return _bot_write(
        "reopen", {"pr": int(n), "cluster_id": _cluster_id(n), "action": "REOPEN"},
        dry_run=dry_run,
        preview="would reopen + remove bot comment(s) + dismiss any request-changes review",
        attempt=attempt, failure="reopen failed unexpectedly",
        on_success=lambda _: _reflect_state(n, state="open"))


def reopen_issue(n: int, *, dry_run: bool) -> dict:
    """Undo an issue close: reopen the issue and delete the configured bot's closing
    comment(s), as the bot. Reflects the reopened state back into the shared
    store so the Issues view restores the issue at once — the inverse of the
    write-back the close paths do (#192). Records as the disjoint ``issue-reopen``
    kind, so it never counts toward PR-reopen velocity."""
    from prospector_app.backend import issues as issues_mod

    def attempt() -> dict[str, object]:
        rr = bot_run(["gh", "issue", "reopen", str(n), "--repo", settings.repo()])
        if rr.returncode != 0:
            return {"status": "error", "detail": f"reopen failed: {rr.stderr.strip()[:160]}"}
        removed = 0
        for cid in _bot_comment_ids(n):
            dr = bot_run(["gh", "api", "--method", "DELETE", f"repos/{settings.repo()}/issues/comments/{cid}"])
            if dr.returncode == 0:
                removed += 1
        return {"status": "reopened", "detail": f"reopened + removed {removed} bot comment(s)"}

    return _bot_write(
        "issue-reopen", {"issue": int(n), "action": "REOPEN_ISSUE"},
        dry_run=dry_run, preview="would reopen + remove bot comment(s)",
        attempt=attempt, failure="issue reopen failed unexpectedly",
        on_success=lambda _: issues_mod.reflect_issue_state(n, "open"))


def comment_issue(n: int, action: models.IssueCommentBody, *, dry_run: bool) -> dict:
    """Post a comment on a GitHub issue as the configured bot, without closing it.
    Reversible (the bot can delete its own comment). Shares the issues/comments
    endpoint with the close paths, so the same bot-write gate applies."""
    base = {"issue": int(n), "action": "COMMENT_ISSUE"}
    comment = (action.comment or "").strip()
    if not comment:
        return _log("issue-comment", {**base, "status": "error", "detail": "comment is empty"},
                    dry_run=dry_run)

    def attempt() -> dict[str, object]:
        r = bot_run(["gh", "issue", "comment", str(n), "--repo", settings.repo(), "--body", comment])
        if r.returncode != 0:
            return {"status": "error", "detail": f"comment failed: {r.stderr.strip()[:160]}"}
        return {"status": "executed", "detail": "comment posted"}

    return _bot_write("issue-comment", base, dry_run=dry_run,
                      preview=f'comment: "{comment[:80]}…"', attempt=attempt,
                      failure="issue comment failed unexpectedly")


_REVIEW_FLAG = {"approve": "--approve", "request-changes": "--request-changes", "comment": "--comment"}
# Human-readable effect of each review event — what state the PR lands in. All
# three leave the PR open and write nothing to the store (disposition is owned by
# ANALYZE); they differ only in the review state GitHub records.
_REVIEW_EFFECT = {"approve": "an APPROVE review", "request-changes": "a CHANGES_REQUESTED review",
                  "comment": "a review comment"}


def _latest_bot_review_url(n: int) -> str | None:
    """html_url of the configured bot's most recent review on a PR — the deep-link
    anchor for a review that carries a body (request-changes / comment). `gh pr
    review` prints no URL, so we read it back from the reviews API."""
    urls = [r["html_url"] for r in gh.pr_reviews(n) or []
            if _is_bot_login((r.get("user") or {}).get("login"))
            and isinstance(r.get("html_url"), str)]
    return urls[-1] if urls else None


def submit_review(n: int, event: str, body: str, *, dry_run: bool,
                  override_stale: bool = False) -> dict:
    """Submit a PR review (approve / request-changes / comment) as the configured bot.

    A review states a verdict on the diff, so it is held to the PR's live head;
    `override_stale` posts over that block and marks the activity entry."""
    flag = _REVIEW_FLAG.get(event)
    base = {"pr": int(n), "cluster_id": _cluster_id(n), "action": f"REVIEW:{event}"}
    if not flag:
        return {**base, "status": "error", "detail": f"unknown review event: {event}"}
    if event in ("comment", "request-changes") and not body.strip():
        return {**base, "status": "error", "detail": "a comment body is required for this review type"}
    refusal, overridden = _stale_gate(n, base, override=override_stale)
    if refusal is not None:
        return refusal
    effect = _REVIEW_EFFECT.get(event, f"a {event} review")
    preview = (f"would submit {effect} on #{n} as {settings.bot_login()} — PR stays open, "
               f"nothing written to the store" + (f"; comment: “{body[:50]}…”" if body.strip() else ""))
    argv = ["gh", "pr", "review", str(n), "--repo", settings.repo(), flag]
    if body.strip():
        argv += ["--body", body]

    def attempt() -> dict[str, object]:
        r = bot_run(argv)
        if r.returncode != 0:
            return {"status": "error", "detail": r.stderr.strip()[:160]}
        res: dict[str, object] = {
            "status": "executed", "detail": f"submitted {_REVIEW_EFFECT.get(event, event)} — PR stays open"}
        if body.strip():  # a review with a body is a content anchor worth deep-linking
            url = _latest_bot_review_url(n)
            if url:
                res["event_url"] = url
        return res

    return _bot_write("review", base, dry_run=dry_run, preview=preview,
                      attempt=attempt, failure="review failed unexpectedly",
                      event=event, stale_override=overridden)


def comment_line(n: int, file: str, line: int, body: str, *, dry_run: bool,
                 override_stale: bool = False) -> dict:
    """Post an inline review comment on a specific diff line as the configured bot.

    The comment is anchored to a line of the diff, so it is held to the PR's live
    head; `override_stale` posts over that block."""
    base = {"pr": int(n), "cluster_id": _cluster_id(n), "action": "LINE_COMMENT", "detail": f"{file}:{line}"}
    if not body.strip():
        return {**base, "status": "error", "detail": "comment body required"}
    refusal, overridden = _stale_gate(n, base, override=override_stale)
    if refusal is not None:
        return refusal

    def attempt() -> dict[str, object]:
        head = ((gh.fetch_pr(n, timeout=30) or {}).get("head") or {}).get("sha") or ""
        if not head:
            return {"status": "error", "detail": "could not resolve head sha"}
        argv = ["gh", "api", "--method", "POST", f"repos/{settings.repo()}/pulls/{n}/comments",
                "-f", f"body={body}", "-f", f"commit_id={head}", "-f", f"path={file}",
                "-F", f"line={int(line)}", "-f", "side=RIGHT"]
        r = bot_run(argv)
        if r.returncode != 0:
            return {"status": "error", "detail": r.stderr.strip()[:160]}
        res: dict[str, object] = {"status": "executed", "detail": f"commented on {file}:{line}"}
        url = _html_url(r.stdout)  # deep-link to the inline comment
        if url:
            res["event_url"] = url
        return res

    return _bot_write("line_comment", base, dry_run=dry_run,
                      preview=f"would comment on {file}:{line}: “{body[:50]}…”",
                      attempt=attempt, failure="line comment failed unexpectedly",
                      stale_override=overridden)


def retrigger_review(n: int, reviewer_id: str, *, dry_run: bool,
                     initiator: str = "operator") -> dict:
    """Post the named reviewer's mention as a plain PR comment to re-trigger its
    review.

    The mention is the reviewer's manual-review trigger: it re-runs the review
    against the PR's current head with no new commit. Each call posts it again.
    Head-relative rather than evidence-quoting — a re-review is how a verdict
    that trails the code catches up — so a moved head is a reason to run it,
    not to hold it. ``initiator`` is the audit attribution on the activity
    entry: "worker" when the automation asks on its own (the re-review hunter,
    the post-push retrigger), "operator" for a person's click."""
    base = {"pr": int(n), "cluster_id": _cluster_id(n), "action": "REVIEW_RETRIGGER",
            "reviewer": reviewer_id, "initiator": initiator}
    reviewer = reviewers.REVIEWERS.get(reviewer_id)
    mention = reviewer.retrigger_mention if reviewer is not None else None
    if mention is None:
        return {**base, "status": "skipped",
                "detail": f"{reviewer.label if reviewer else reviewer_id} has no re-trigger action"}
    pf = _preflight(n, None, check_head=False)
    if not pf.ok:
        return {**base, "status": "skipped", "detail": f"pre-flight: {pf.message}"}

    def attempt() -> dict[str, object]:
        r = bot_run(["gh", "pr", "comment", str(n), "--repo", settings.repo(), "--body", mention])
        if r.returncode != 0:
            return {"status": "error", "detail": r.stderr.strip()[:160]}
        res: dict[str, object] = {
            "status": "executed",
            "detail": f"posted “{mention}” — {reviewer.label if reviewer else reviewer_id} will re-review"}
        url = (r.stdout or "").strip() or None  # gh prints the new comment's URL
        if url:
            res["event_url"] = url
        return res

    return _bot_write(
        "review_retrigger", base, dry_run=dry_run,
        preview=f"would comment “{mention}” on #{n} as {settings.bot_login()} to re-trigger the review",
        attempt=attempt, failure="review retrigger failed unexpectedly")


def _bot_comment_url(n: int, *markers: str, every: tuple[str, ...] = ()) -> str | None:
    """The URL of the bot's comment on `n` that carries any of `markers`, or,
    when its comments together carry `every` marker, of the newest one that
    carries any of them; None when neither. Raises when the comments cannot be
    read."""
    comments = gh.issue_comments(int(n))
    if comments is None:
        raise RuntimeError(f"the comments on #{n} could not be read")
    ours = [c for c in comments if _is_bot_login((c.get("user") or {}).get("login"))]
    hit = next((c.get("html_url") or "" for c in ours
                if any(m in (c.get("body") or "") for m in markers)), None)
    if hit is not None or not every:
        return hit
    bodies = "\n".join(c.get("body") or "" for c in ours)
    if not all(m in bodies for m in every):
        return None
    return next((c.get("html_url") or "" for c in reversed(ours)
                 if any(m in (c.get("body") or "") for m in every)), None)


def post_design_findings(n: int, *, dry_run: bool, initiator: str = "operator") -> dict:
    """Post the design findings holding PR `n`'s merge as a bot comment
    (`pipeline/design_comment.py`), unless the bot already posted these
    findings or this head's, and record the comment on the design review.
    Skipped outside `TRIAGE_DESIGN_COMMENT`'s audience, with no finding to
    post, or when the head moved past the review."""
    base = {"pr": int(n), "cluster_id": _cluster_id(n), "action": "DESIGN_FINDINGS",
            "initiator": initiator}
    rec = data.store().load_pr(n)
    if rec is None:
        return {**base, "status": "skipped", "detail": "no such PR in the store"}
    held = design_comment.audience_refusal(rec)
    found = design_comment.findings(rec)
    if held is None and not found:
        held = "no confirmed blocking or major design finding stands at this head"
    if held is None:
        pf = _preflight(n, rec, check_head=True)
        held = None if pf.ok else f"pre-flight: {pf.message}"
    if held is not None:
        return {**base, "status": "skipped", "detail": held}
    reviewed = str((rec.review_entry(reviewers.DESIGN.id) or {}).get("reviewed_sha") or "")
    fp = design_comment.fingerprint(found)
    text = design_comment.body(found, design_comment.minor(rec), reviewed)

    def attempt() -> dict[str, object]:
        url = _bot_comment_url(n, design_comment.head_marker(reviewed),
                               design_comment.findings_marker(fp),
                               every=tuple(design_comment.finding_marker(f) for f in found))
        if url is not None:
            return {"status": "exists", "detail": f"these findings are already posted on #{n}",
                    "event_url": url or None}
        r = bot_run(["gh", "pr", "comment", str(n), "--repo", settings.repo(), "--body", text])
        if r.returncode != 0:
            return {"status": "error", "detail": r.stderr.strip()[:160]}
        return {"status": "executed", "detail": f"posted the design findings on #{n}",
                "event_url": (r.stdout or "").strip() or None}  # gh prints the comment's URL

    def record(res: dict) -> None:
        if not data.store().note_design_comment(
                n, {"fingerprint": fp, "url": res.get("event_url"), "posted_at": storekit.now()},
                reviewed_sha=reviewed):
            raise RuntimeError("the design review changed before the comment was recorded")

    return _bot_write("design-findings", base, dry_run=dry_run,
                      preview=f"would post {len(found)} design finding(s) on #{n} as "
                              f"{settings.bot_login()}",
                      attempt=attempt, failure="posting the design findings failed unexpectedly",
                      on_success=record, fingerprint=fp)


def merge_pr(n: int, method: str = "squash", *, dry_run: bool, reason: str | None = None,
             compile_reason: str | None = None) -> dict:
    """Merge a PR upstream as the configured bot — ONLY when the human-merge
    gate passes (gates.merge_eligibility: gate-clean, security GREEN, not
    CODEOWNERS-gated). A current YELLOW verdict, or a head no security review
    has judged, blocks unless the operator supplies `reason`: for a YELLOW the
    reason is logged durably to the store as the verdict's override
    (Pr.log_security_override) before the merge executes, and for an unreviewed
    head it rides the merge's activity entry as `security_waiver`, so the pass
    is auditable either way. RED always blocks. With no configured bot key this is forced to
    dry-run (no token to mint), so the app cannot merge.

    Unless this machine switches it off, which the merge event records as
    `compile_preflight_skipped`, a live merge additionally passes the
    deterministic compile preflight:
    pipeline/compile_preflight.py runs the profile's verify.compile_cmd over
    (current default-branch HEAD + this PR's diff) in the sandbox, and
    gates.compile_preflight_gate blocks on anything but a clean pass — fail
    closed on a machine that cannot run the sandbox. A block that gives no
    verdict on the PR (gates.compile_preflight_waivable: no Docker, a base that
    will not build) is cleared by `compile_reason`, which rides the merge's
    activity entry as `compile_waiver`; a compile failure is never cleared. A
    run and its outcome land in the activity log either way: a block records
    its own event, a pass rides the merge event's compile_preflight payload.

    Every outcome lands in the activity log, refusals included, and a live
    merge records a `started` event before its compile preflight. While a live
    merge runs, merge_progress names the step it has reached; a second live
    merge of the same PR is refused until the first returns."""
    if dry_run:
        return _merge_pr(n, method, dry_run=True, reason=reason, compile_reason=None)
    rec = data.prs().get(int(n))
    if not merge_progress.start(int(n), rec.head_sha if rec else None):
        res = {"pr": int(n), "cluster_id": _cluster_id(n), "action": "MERGE",
               "status": "blocked", "detail": f"a merge of #{n} is already running"}
        activity.record("merge", identity=settings.bot_login(), dry_run=False, **res)
        return res
    try:
        return _merge_pr(n, method, dry_run=False, reason=reason,
                         compile_reason=(compile_reason or "").strip() or None)
    finally:
        merge_progress.finish(int(n))


def _threat_rescan(n: int) -> str | None:
    """Scan PR `n` again at its stored head — the head the merge pins — against
    the current signatures and actor blocklist. Returns why it must not merge
    (gates.threat_blocks on the fresh stamp, so a head the scan could not stamp
    fails closed), or None."""
    from pipeline import diff_cache, gates, threat_scan
    store = data.store()
    rec = store.load_pr(n)
    if rec is None:
        return "PR not in store"
    try:
        threat_scan.scan(store, {n: rec}, diff_cache.DIFFS)
    except Exception as e:
        return _public_exception_detail("the scan failed", e)
    after = store.load_pr(n)
    if after is None:
        return "PR not in store"
    blocks = gates.threat_blocks(after)
    return "; ".join(blocks) if blocks else None


def _merge_pr(n: int, method: str, *, dry_run: bool, reason: str | None,
              compile_reason: str | None) -> dict:
    base = {"pr": int(n), "cluster_id": _cluster_id(n), "action": "MERGE"}
    from pipeline import gates  # pipeline policy (path set up by data import)
    reason = (reason or "").strip() or None
    rec = data.prs().get(int(n))
    # Live changed-file list so the gate can refuse CODEOWNERS-gated PRs (#15/#26).
    # None on a failed fetch, never asserted as an empty list of paths.
    paths = service.live_changed_paths(n)
    ok, why = (gates.merge_eligibility(rec, changed_paths=paths, override_reason=reason)
               if rec else (False, "PR not in store"))
    if not ok:
        res = {**base, "status": "blocked", "detail": f"merge gate: {why}"}
        activity.record("merge", identity=settings.bot_login(), dry_run=dry_run, **res)
        return res
    threat_block = _threat_rescan(int(n))
    if threat_block is not None:
        res = {**base, "status": "blocked", "detail": f"threat rescan: {threat_block}"}
        activity.record("merge", identity=settings.bot_login(), dry_run=dry_run, **res)
        return res
    # Whether the gate passed on the strength of the operator's reason — that
    # override must land in the store before any live merge. Security (YELLOW)
    # and verify (escalate) are disambiguated by the overridable checks, so the
    # reason is logged to whichever section it actually cleared (never both from
    # one reason unless both blocks were present).
    override_pending = (reason is not None and rec is not None
                        and gates.security_overridable(rec, changed_paths=paths))
    verify_override_pending = (reason is not None and rec is not None
                               and gates.verify_overridable(rec, changed_paths=paths))
    if reason is not None and rec is not None and gates.security_waivable(rec, changed_paths=paths):
        base["security_waiver"] = reason
    if override_pending:
        base["security_override"] = reason
    if verify_override_pending:
        base["verify_override"] = reason
    # live pre-flight: refuse to merge a PR that's no longer open, whose head
    # moved since we analyzed it (#11), or that now has merge conflicts (#189).
    # fail_closed: an unconfirmable live head blocks — the merge below pins to
    # the verified head, and we won't merge blind if we can't re-check it.
    pf = _preflight(n, rec, check_head=True, check_mergeable=True,
                    fail_closed=True)
    if not pf.ok:
        res = {**base, "status": "blocked", "detail": f"pre-flight: {pf.message}"}
        activity.record("merge", identity=settings.bot_login(), dry_run=dry_run, **res)
        return res
    if method not in ("merge", "squash", "rebase"):
        method = "squash"
    if dry_run or not bot_token.available():
        detail = f"would merge #{n} (--{method}) as {settings.bot_login()}"
        if override_pending:
            detail += " after logging the security-YELLOW override"
        if "security_waiver" in base:
            detail += " without a security review, logging your reason"
        if verify_override_pending:
            detail += " after logging the verify-escalate override"
        res = {**base, "status": "dry-run", "detail": detail,
               "forced": not dry_run}
        activity.record("merge", identity=settings.bot_login(), dry_run=True, **res)
        _credit_merge_closed_issues(rec, n, dry_run=True)
        return res
    # Compile preflight, live path only: (current default-branch HEAD + this
    # PR's diff) must compile clean in the sandbox before the merge fires. The
    # dry-run branch above returns first — a preview never boots a container —
    # and this runs before the override logging below, so a blocked merge
    # writes no durable override. run_for_merge is None when the profile
    # configures no compile_cmd or this machine switches the preflight off;
    # every failure shape blocks via the gate.
    from pipeline import compile_preflight
    from pipeline import progress
    head = rec.head_sha if rec and rec.head_sha else ""
    activity.record("merge", identity=settings.bot_login(), dry_run=False,
                    **base, status="started", head_sha=head or None,
                    detail=f"merging #{n} (--{method}) at {head[:12] or 'an unknown head'}")
    with progress.reporting_steps(lambda what: merge_progress.step(int(n), what)):
        pf = compile_preflight.run_for_merge(int(n), head)
    if pf is None and not settings.merge_compile_preflight():
        base["compile_preflight_skipped"] = True
    if pf is not None:
        ok_cp, why_cp = gates.compile_preflight_gate(pf)
        base["compile_preflight"] = {**pf, "ok": ok_cp}
        waivable = not ok_cp and gates.compile_preflight_waivable(pf)
        if waivable and compile_reason:
            base["compile_waiver"] = compile_reason
        elif not ok_cp:
            res = {**base, "status": "blocked", "detail": f"compile preflight: {why_cp}",
                   "compile_waivable": waivable}
            activity.record("merge", identity=settings.bot_login(), dry_run=False, **res)
            return res
    if override_pending or verify_override_pending:
        from prospector_app.backend import caps  # deferred: caps imports executor
        assert reason is not None
        by = caps.capabilities().get("login")
        edit = data.store().edit_pr(int(n))
        if override_pending:
            edit.log_security_override(reason, by=by)
        if verify_override_pending:
            edit.log_verify_override(reason, by=by)
        data.refresh()
    # Pin the merge to the exact head the gate verified. GitHub's merge endpoint
    # refuses server-side when the live head no longer matches, closing the
    # window between the pre-flight head read above and this call — a force-push
    # in that window can't land unverified code.
    argv = ["gh", "pr", "merge", str(n), "--repo", settings.repo(), f"--{method}"]
    if rec is not None and rec.head_sha:
        argv += ["--match-head-commit", rec.head_sha]
    merge_progress.step(int(n), "merging upstream")
    try:
        r = bot_merge_run(argv)
        merged = f"merged (--{method})" + (
            " without a compile verdict, logging your reason" if "compile_waiver" in base else "")
        res = ({**base, "status": "merged", "detail": merged} if r.returncode == 0
               else {**base, "status": "error", "detail": r.stderr.strip()[:400]})
    except Exception as e:
        res = {**base, "status": "error",
               "detail": _public_exception_detail("merge failed unexpectedly", e)}
    if res["status"] == "merged":
        _reflect_state(n, state="closed", merged=True)
    activity.record("merge", identity=settings.bot_login(), dry_run=False, **res)
    if res["status"] == "merged":
        _credit_merge_closed_issues(rec, n, dry_run=False)
    return res


def _credit_merge_closed_issues(rec: Pr | None, pr: int, *, dry_run: bool) -> None:
    """Credit each issue GitHub auto-closes when PR `pr` merges. A PR body's
    Fixes/Closes #N (its "explicit" issue link) is exactly the set GitHub closes on
    merge, so a merge that lands a fix is the strongest issue action there is — it
    belongs in the issue bucket of the activity log even though GitHub, not our
    executor, runs the close. Records one issue-close per explicit-linked issue we
    don't already see closed (action CLOSE_ISSUE_FIXED, via="merge") and mirrors the
    close into the issue store. Makes no gh call of its own — a live merge closes the
    issue upstream as a side effect; a dry-run only records the preview entry."""
    if rec is None:
        return
    from prospector_app.backend import issues as issues_mod
    seen: set[int] = set()
    for link in rec.linked_issues:
        if link.get("how") != "explicit":
            continue
        m = int(link["issue"])
        if m in seen:
            continue
        seen.add(m)
        if issues_mod.issue_state(m) == "closed":
            continue  # already closed before the merge — our merge didn't close it
        base = {"issue": m, "action": "CLOSE_ISSUE_FIXED", "fixed_by": int(pr), "via": "merge"}
        if dry_run:
            res = {**base, "status": "dry-run", "detail": f"would close #{m} as fixed by merged #{pr}"}
            activity.record("issue-close", identity=settings.bot_login(), dry_run=True, **res)
            continue
        res = {**base, "status": "closed", "detail": f"closed by merge of #{pr}"}
        activity.record("issue-close", identity=settings.bot_login(), dry_run=False, **res)
        issues_mod.reflect_issue_state(m, "closed", "completed")


def _issue_close_argv(n: int, reason: str, canonical: int | None) -> list[str]:
    """The argv that closes issue `n` upstream with GitHub state_reason `reason`. A
    'duplicate' close carries --duplicate-of when the canonical is known, so GitHub
    records the marked_as_duplicate link on the canonical issue."""
    argv = ["gh", "issue", "close", str(n), "--repo", settings.repo(), "--reason", reason]
    if reason == "duplicate" and canonical is not None:
        argv += ["--duplicate-of", str(canonical)]
    return argv


def close_issue(n: int, action: models.IssueCloseDupBody, *, dry_run: bool) -> dict:
    """Close a GitHub issue as a duplicate, as the configured bot: post a comment
    pointing at the canonical issue, then close it `duplicate` — via --duplicate-of
    when a canonical is known, so GitHub records the marked_as_duplicate link on it
    (#192). Reversible (reopen + delete the comment). Shares the comment endpoint
    with PRs, so the same bot-write gate applies."""
    from prospector_app.backend import issues as issues_mod
    canonical = action.canonical
    base = {"issue": int(n), "action": "CLOSE_ISSUE_DUP", "canonical": canonical}
    # Gate: only a confirmed, eligible duplicate may be closed (the issue-side
    # analog of the merge path's gates.merge_eligibility). Live-checks upstream
    # that the dup itself is still open (#411), and blocks dry-runs too — so a
    # dry-run preview matches what a live run does. The canonical may be closed
    # with any resolution; that does not change the duplicate relationship.
    ok, reason = issues_mod.close_dup_gate(int(n))
    if not ok:
        return _log("issue-close", {**base, "status": "blocked", "detail": f"close-dup gate: {reason}"},
                    dry_run=dry_run)
    comment = action.comment or issues_mod.dup_issue_comment(canonical)
    plan = [f'comment: "{comment[:80]}…"', f"close issue #{n}"]

    if dry_run or not bot_token.available():
        return _dry_run("issue-close", base, "; ".join(plan), dry_run=dry_run)

    # issues and PRs share the issues/comments endpoint
    return _comment_then_close(
        n, base=base, idempotency_key=f"#{canonical}" if canonical else _comment_marker(comment),
        comment_argv=["gh", "issue", "comment", str(n), "--repo", settings.repo(), "--body", comment],
        close_argv=_issue_close_argv(n, "duplicate", canonical),
        log_verb="issue-close",
        on_success=lambda: issues_mod.reflect_issue_state(n, "closed", "duplicate"))


def close_issue_fixed(n: int, action: models.IssueCloseFixedBody, *, dry_run: bool) -> dict:
    """Close a GitHub issue as fixed by a merged PR, as the configured bot: post a comment
    pointing at the fixing PR, then close it `completed`. Reversible (reopen + delete
    the comment). Gated on issues.close_fixed_gate, which re-verifies live at write
    time that the fixing PR is merged and the issue still open."""
    from prospector_app.backend import issues as issues_mod
    fixed_by = int(action.fixed_by)
    base = {"issue": int(n), "action": "CLOSE_ISSUE_FIXED", "fixed_by": fixed_by}
    ok, reason = issues_mod.close_fixed_gate(int(n), fixed_by)
    if not ok:
        return _log("issue-close", {**base, "status": "blocked", "detail": f"close-fixed gate: {reason}"},
                    dry_run=dry_run)
    comment = action.comment or issues_mod.fixed_issue_comment(fixed_by)
    plan = [f'comment: "{comment[:80]}…"', f"close issue #{n} as fixed by #{fixed_by}"]

    if dry_run or not bot_token.available():
        return _dry_run("issue-close", base, "; ".join(plan), dry_run=dry_run)

    # issues and PRs share the issues/comments endpoint
    return _comment_then_close(
        n, base=base, idempotency_key=f"#{fixed_by}",
        comment_argv=["gh", "issue", "comment", str(n), "--repo", settings.repo(), "--body", comment],
        close_argv=_issue_close_argv(n, "completed", None),
        log_verb="issue-close",
        on_success=lambda: issues_mod.reflect_issue_state(n, "closed", "completed"))


# An operator-directed close disposition maps to the GitHub state_reason the issue
# closes with, the activity-log action it lands as (so fixed/dup attribute to their
# stat cards), and — for fixed/dup — the templated comment posted when the operator
# leaves the box empty.
_CLOSE_REASON = {"not-planned": "not planned", "completed": "completed",
                 "fixed": "completed", "dup": "duplicate", "obsolete": "not planned"}
_CLOSE_ACTION = {"not-planned": "CLOSE_ISSUE", "completed": "CLOSE_ISSUE",
                 "fixed": "CLOSE_ISSUE_FIXED", "dup": "CLOSE_ISSUE_DUP",
                 "obsolete": "CLOSE_ISSUE_OBSOLETE"}


def close_issue_with_comment(n: int, action: models.IssueCloseBody, *,
                             dry_run: bool) -> dict:
    """Close a GitHub issue as directed by the operator, as the configured bot: post a
    comment, then close it with the disposition's state_reason. Dispositions:
    not-planned / completed are plain closes (comment required); fixed closes
    'completed' as fixed by `action.fixed_by`; dup closes 'duplicate' of
    `action.canonical`; obsolete closes 'not planned' on find-fixed's verdict.
    fixed/dup/obsolete fall back to a templated comment when the operator leaves it
    empty, and land as their own `_CLOSE_ACTION` so they attribute to the activity
    stat cards. Operator-asserted (light live checks,
    no recorded-link requirement), gated on issues.close_gate, reversible."""
    from prospector_app.backend import issues as issues_mod
    disp = action.disposition
    reason = _CLOSE_REASON.get(disp, "not planned")
    base = {"issue": int(n), "action": _CLOSE_ACTION.get(disp, "CLOSE_ISSUE"), "reason": reason}
    if disp == "fixed":
        base["fixed_by"] = action.fixed_by
    elif disp == "dup":
        base["canonical"] = action.canonical
    ok, why = issues_mod.close_gate(int(n), disp, action.comment, action.fixed_by, action.canonical)
    if not ok:
        return _log("issue-close", {**base, "status": "blocked", "detail": f"close gate: {why}"},
                    dry_run=dry_run)
    comment = (action.comment or "").strip()
    if not comment and disp == "fixed" and action.fixed_by is not None:
        comment = issues_mod.fixed_issue_comment(int(action.fixed_by))
    elif not comment and disp == "dup":
        comment = issues_mod.dup_issue_comment(action.canonical)
    elif not comment and disp == "obsolete":
        comment = issues_mod.stored_obsolete_comment(int(n))
    plan = [f'comment: "{comment[:80]}…"', f"close issue #{n} ({reason})"]

    if dry_run or not bot_token.available():
        return _dry_run("issue-close", base, "; ".join(plan), dry_run=dry_run)

    return _comment_then_close(
        n, base=base, idempotency_key=_comment_marker(comment),
        comment_argv=["gh", "issue", "comment", str(n), "--repo", settings.repo(), "--body", comment],
        close_argv=_issue_close_argv(n, reason, action.canonical),
        log_verb="issue-close",
        on_success=lambda: issues_mod.reflect_issue_state(n, "closed", reason))


def dismiss_alert(source: str, number: int, reason: str, comment: str, *,
                  dry_run: bool) -> dict:
    """Dismiss/resolve a GitHub security alert upstream as the configured bot,
    gated by alert_gates.dismiss_eligibility and logged to Activity. Code
    scanning and Dependabot alerts PATCH to state=dismissed with a
    dismissed_reason; secret scanning PATCHes to state=resolved with a
    resolution. With no token every run is a dry-run."""
    from alert_triage import alert_gates
    from alert_triage.alert_store import alert_id
    from prospector_app.backend import alerts as alerts_mod
    from prospector_app.backend import alert_data
    from prospector_app.backend.safety_guard import alert_bot_run

    base = {"source": source, "alert": int(number), "action": "DISMISS_ALERT",
            "reason": reason}
    alerts_mod._sync_store_root()
    try:
        i = alert_id(source, int(number))
    except KeyError:
        return {**base, "status": "blocked", "detail": f"unknown alert source {source!r}"}
    alert = alert_data.alerts().get(i)
    if alert is None:
        return {**base, "status": "blocked", "detail": f"alert {source}#{number} not in store"}
    ok, why = alert_gates.dismiss_eligibility(alert, reason, comment)
    if not ok:
        return _log("alert-dismiss", {**base, "status": "blocked", "detail": f"dismiss gate: {why}"},
                    dry_run=dry_run)

    if source == "secret-scanning":
        fields = ["-f", "state=resolved", "-f", f"resolution={reason}"]
        if comment.strip():
            fields += ["-f", f"resolution_comment={comment.strip()}"]
        new_state, new_raw = ("fixed" if reason == "revoked" else "dismissed"), "resolved"
    else:
        fields = ["-f", "state=dismissed", "-f", f"dismissed_reason={reason}"]
        if comment.strip():
            fields += ["-f", f"dismissed_comment={comment.strip()}"]
        new_state, new_raw = "dismissed", "dismissed"
    argv = ["gh", "api", "-X", "PATCH",
            f"repos/{settings.repo()}/{source}/alerts/{int(number)}", *fields]

    def attempt() -> dict[str, object]:
        r = alert_bot_run(argv)
        if r.returncode != 0:
            return {"status": "error",
                    "detail": (r.stderr or "").strip()[-300:] or f"gh exited {r.returncode}"}
        return {"status": "executed", "detail": f"dismissed {source}#{number} ({reason})"}

    def reflect(_: dict) -> None:
        alert_data.store().edit_alert(i).record_live_state(new_state, raw_state=new_raw)
        alert_data.refresh()

    return _bot_write("alert-dismiss", base, dry_run=dry_run,
                      preview=f"would dismiss {source}#{number} ({reason})",
                      attempt=attempt, failure="alert dismiss failed unexpectedly",
                      on_success=reflect)


def _gh_api_error(r: subprocess.CompletedProcess) -> str:
    """Why a `gh api` call failed: GitHub's own messages from the response body
    `gh` prints, else the tail of its stderr."""
    try:
        doc = json.loads(r.stdout or "")
    except ValueError:
        doc = None
    if isinstance(doc, dict) and doc.get("message"):
        errors = [str(e.get("message") or e.get("code") or e)
                  for e in doc.get("errors") or [] if isinstance(e, dict)]
        return "; ".join([str(doc["message"]), *errors])[-300:]
    return (r.stderr or "").strip()[-300:]


def propose_issue_fix(issue: int, *, dry_run: bool = True) -> dict:
    """Open a pull request on TRIAGE_REPO carrying issue `issue`'s last lane
    fix, for a maintainer to review. The run must pass
    `issue_gates.propose_gate`, the pull requests that name the issue
    (`related_prs.search`) are listed in its body, and its rendering must pass
    `fix_pr_body.problems`; the
    push user pushes the lane branch to its fork (`propose.push_fix`) and the
    bot opens the pull request from it (`safety_guard.propose_bot_run`). Each
    author whose pull request's tests changed the fix is a co-author of the
    commit (`second_opinion.credit`). The report's lane branches are read in order (`propose.branch_ref`): an open
    pull request on one is reported, a merged one refuses, and a branch whose
    pull request was closed without merging passes the proposal on to the next
    one, so the first branch with no pull request carries it; a closed pull
    request is never reopened and its branch never overwritten. A dry-run does
    everything up to the push; with no token every run is one. Every outcome
    is logged to Activity."""
    from issue_triage import (
        fetch_issues,
        fix_lane,
        fix_pr_body,
        issue_gates,
        propose,
        related_prs,
        second_opinion,
    )
    from pipeline import describe_pr, diffpaths
    from pipeline.gh import gh_list
    from prospector_app.backend.safety_guard import propose_bot_run

    base_res = {"issue": int(issue), "action": "PROPOSE"}

    def done(status: str, detail: str, *, dry: bool, **extra: object) -> dict:
        return _log("issue-propose", {**base_res, "status": status, "detail": detail, **extra},
                    dry_run=dry)

    record = propose.load_result(issue)
    if record is None:
        return done("blocked", f"issue #{issue} has no lane result on this machine",
                    dry=dry_run)
    ok, why = issue_gates.propose_gate(record, fetch_issues.fetch_issue(issue),
                                       report_sha=fix_lane.report_sha)
    if not ok:
        return done("blocked", f"propose gate: {why}", dry=dry_run)

    result = record["result"]
    patch = str(result["patch"])
    closed: list[int] = []
    for attempt in range(1, propose.MAX_ATTEMPTS + 1):
        ref = propose.branch_ref(issue, record["report_sha"], attempt)
        head = f"{settings.push_login()}:{ref}"
        existing = gh_list(f"repos/{settings.repo()}/pulls?head={head}&state=all")
        if existing is None:
            return done("blocked", f"the pull requests from {ref} cannot be read", dry=dry_run)
        opened = [p for p in existing if p.get("state") == "open"]
        if opened:
            return done("exists", f"{ref} already has #{opened[0]['number']}", dry=dry_run,
                        pr=opened[0]["number"], url=opened[0].get("html_url"))
        merged = [p for p in existing if p.get("merged_at")]
        if merged:
            return done("blocked", f"#{merged[0]['number']} from {ref} already merged",
                        dry=dry_run)
        if not existing:
            break
        closed += [int(p["number"]) for p in existing]
    else:
        return done("blocked", f"the report's {propose.MAX_ATTEMPTS} lane branches each had a "
                               "pull request closed without merging: "
                               + ", ".join(f"#{n}" for n in closed), dry=dry_run)

    related = related_prs.search(issue)
    if related is None:
        return done("blocked", "the search for other pull requests on the issue did not "
                               "answer", dry=dry_run)

    summary = str(result.get("summary") or "")
    title_text = fix_pr_body.title(issue, summary)
    closes = issue_gates.fix_coverage(result.get("reviews"), result.get("claims")).closes
    message = fix_pr_body.commit_message(
        issue, summary, second_opinion.co_authors(result.get("second_opinion")), closes=closes)
    tests = [p for p in diffpaths.changed_paths(patch) if diffpaths.is_test_path(p)]
    body = fix_pr_body.render(
        issue=issue, result=result, tests=tests, base_sha=record["base_sha"],
        report_sha=record["report_sha"], models=list(record.get("models") or []),
        test_cmd=None, related=related, template=describe_pr.fetch_template())
    problems = fix_pr_body.problems(title_text, body, message, issue=issue, closes=closes)
    if problems:
        return done("blocked", "rendering: " + "; ".join(problems), dry=dry_run)

    live = not dry_run and bot_token.available()
    workdir = settings.verify_scratch() / "issue-fix" / f"issue-{issue}" / "propose"
    try:
        pushed = propose.push_fix(issue=issue, report_sha=record["report_sha"],
                                  base_sha=record["base_sha"], patch=patch, message=message,
                                  workdir=workdir, dry_run=not live, attempt=attempt)
    except RuntimeError as e:
        return done("blocked", f"push: {e}", dry=not live)
    if not live:
        return done("dry-run", f"would open {title_text!r} from {head}", dry=True,
                    forced=not dry_run, head_sha=pushed.head_sha)

    r = propose_bot_run({"title": title_text, "body": body, "head": head,
                         "base": settings.default_branch(), "maintainer_can_modify": False})
    if r.returncode != 0:
        detail = _gh_api_error(r) or f"gh exited {r.returncode}"
        return done("error", f"pushed {ref} but the pull request failed: {detail}", dry=False,
                    head_sha=pushed.head_sha)
    pr = json.loads(r.stdout)
    return done("executed", f"opened #{pr['number']} for issue #{issue}", dry=False,
                pr=pr["number"], url=pr.get("html_url"), head_sha=pushed.head_sha,
                reused=pushed.reused)


def update_issue_fix_proposal(issue: int, pr: int, *, push: bool,
                              dry_run: bool = True) -> dict:
    """Bring issue `issue`'s open pull request `pr` up to its last lane run: with
    `push`, the run's fix goes onto the lane branch as one more commit
    (`propose.push_revision`, leased on the head the pull request shows); either
    way the title and body are re-rendered from the run and posted as the bot
    when they differ. The run must pass `issue_gates.propose_gate` and the pull
    request must be open from one of the report's lane branches on the push
    user's fork. An operator's partial approval (`fix_review.approval`) keeps the
    title, body and commit from closing the issue. A dry-run does everything up to the writes; with no token
    every run is one. Every outcome is logged to Activity."""
    from issue_triage import (
        fetch_issues,
        fix_lane,
        fix_pr_body,
        fix_review,
        issue_gates,
        propose,
        related_prs,
        second_opinion,
    )
    from pipeline import describe_pr, diffpaths
    from prospector_app.backend import issue_data
    from pipeline.gh import gh_json

    base_res = {"issue": int(issue), "pr": int(pr), "action": "UPDATE"}

    def done(status: str, detail: str, *, dry: bool, **extra: object) -> dict:
        return _log("issue-propose", {**base_res, "status": status, "detail": detail, **extra},
                    dry_run=dry)

    record = propose.load_result(issue)
    if record is None:
        return done("blocked", f"issue #{issue} has no lane result on this machine",
                    dry=dry_run)
    ok, why = issue_gates.propose_gate(record, fetch_issues.fetch_issue(issue),
                                       report_sha=fix_lane.report_sha)
    if not ok:
        return done("blocked", f"propose gate: {why}", dry=dry_run)
    live_pr = gh_json(f"repos/{settings.repo()}/pulls/{int(pr)}")
    if not live_pr:
        return done("blocked", f"#{pr} cannot be read", dry=dry_run)
    head = live_pr.get("head") or {}
    if live_pr.get("state") != "open":
        return done("blocked", f"#{pr} is {live_pr.get('state')}", dry=dry_run)
    attempt = propose.attempt_of(str(head.get("ref") or ""), issue, record["report_sha"])
    if attempt is None or ((head.get("repo") or {}).get("owner") or {}).get(
            "login") != settings.push_login():
        return done("blocked", f"#{pr} is not open from a lane branch of "
                               f"{settings.push_login()} for issue #{issue}'s report",
                    dry=dry_run)

    result = record["result"]
    patch = str(result["patch"])
    summary = str(result.get("summary") or "")
    title_text = fix_pr_body.title(issue, summary)
    stored = issue_data.store().load_issue(issue)
    approved = (fix_review.approval(stored) if stored else None) or {}
    partial = bool(approved.get("partial"))
    closes = (issue_gates.fix_coverage(result.get("reviews"), result.get("claims")).closes
              and not partial)
    message = fix_pr_body.commit_message(
        issue, summary, second_opinion.co_authors(result.get("second_opinion")), closes=closes)
    tests = [p for p in diffpaths.changed_paths(patch) if diffpaths.is_test_path(p)]
    body = fix_pr_body.render(
        issue=issue, result=result, tests=tests, base_sha=record["base_sha"],
        report_sha=record["report_sha"], models=list(record.get("models") or []),
        test_cmd=None, related=related_prs.search(issue, exclude={int(pr)}),
        template=describe_pr.fetch_template(), partial=partial)
    problems = fix_pr_body.problems(title_text, body, message, issue=issue, closes=closes)
    if problems:
        return done("blocked", "rendering: " + "; ".join(problems), dry=dry_run)

    live = not dry_run and bot_token.available()
    pushed = None
    if push:
        workdir = settings.verify_scratch() / "issue-fix" / f"issue-{issue}" / "propose"
        try:
            pushed = propose.push_revision(
                issue=issue, report_sha=record["report_sha"], base_sha=record["base_sha"],
                patch=patch, message=message, expected_head=str(head.get("sha") or ""),
                workdir=workdir, dry_run=not live, attempt=attempt)
        except RuntimeError as e:
            return done("blocked", f"push: {e}", dry=not live)
    edit = (title_text != live_pr.get("title")
            or body.strip() != str(live_pr.get("body") or "").strip())
    did = [w for w, on in (("pushed a revision", pushed is not None and not pushed.reused),
                           ("rewrote the description", edit)) if on]
    if not did:
        return done("unchanged", f"#{pr} already carries this run", dry=not live)
    if not live:
        return done("dry-run", f"would have {' and '.join(did)} on #{pr}", dry=True,
                    forced=not dry_run,
                    head_sha=pushed.head_sha if pushed else head.get("sha"))
    if edit:
        with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False) as fh:
            fh.write(body)
            path = fh.name
        try:
            r = safety_guard.chat_bot_run(["gh", "pr", "edit", str(int(pr)), "--title",
                                           title_text, "--body-file", path, "--repo",
                                           settings.repo()])
        finally:
            os.unlink(path)
        if r.returncode != 0:
            detail = (r.stderr or r.stdout).strip()[:300]
            return done("error", f"the description edit failed: {detail}", dry=False,
                        head_sha=pushed.head_sha if pushed else head.get("sha"))
    return done("executed", f"{' and '.join(did)} on #{pr}".capitalize(), dry=False,
                head_sha=pushed.head_sha if pushed else head.get("sha"))


def rerun_issue_fix_checks(issue: int, pr: int, run_ids: list[int], *,
                           dry_run: bool = True) -> dict:
    """Re-run the failed jobs of workflow runs `run_ids` on issue `issue`'s pull
    request `pr`, as the bot. With no token every run is a dry-run. Logged to
    Activity."""
    def attempt() -> dict[str, object]:
        failed: list[str] = []
        for run_id in run_ids:
            r = safety_guard.chat_bot_run(["gh", "run", "rerun", str(int(run_id)), "--failed",
                                           "--repo", settings.repo()])
            if r.returncode != 0:
                failed.append(f"{run_id}: {(r.stderr or r.stdout).strip()[:200]}")
        if failed:
            return {"status": "error", "detail": "re-run refused: " + "; ".join(failed)}
        return {"status": "executed",
                "detail": f"re-ran the failed jobs of {len(run_ids)} workflow run(s) on #{pr}"}

    return _bot_write(
        "issue-propose",
        {"issue": int(issue), "pr": int(pr), "action": "RERUN", "runs": [int(r) for r in run_ids]},
        dry_run=dry_run,
        preview=f"would re-run the failed jobs of {len(run_ids)} workflow run(s) on #{pr}",
        attempt=attempt, failure="workflow re-run failed unexpectedly")


_FIX_LABELS_MADE: set[str] = set()


def _ensure_fix_label(label: str) -> str | None:
    """Create issue-fix status label `label` on TRIAGE_REPO when it is missing.
    Why it could not be, or None once it exists."""
    from urllib.parse import quote

    from pipeline.gh import gh_json

    if label in _FIX_LABELS_MADE:
        return None
    if gh_json(f"repos/{settings.repo()}/labels/{quote(label, safe='')}") is None:
        r = safety_guard.label_bot_run("create", label)
        if r.returncode != 0 and "already_exists" not in (r.stdout or "") + (r.stderr or ""):
            return f"creating the label {label!r} failed: {_gh_api_error(r)}"
    _FIX_LABELS_MADE.add(label)
    return None


def set_fix_label(number: int, *, add: str | None, remove: str | None, issue: int,
                  dry_run: bool = True) -> dict:
    """Swap issue or pull request `number`'s issue-fix status label from
    `remove` to `add` (either may be None) for issue `issue`'s public loop, as
    the bot through `safety_guard.label_bot_run`; a label created the first
    time it is used. A label already gone counts as removed. With no token
    every run is a dry-run. Logged to Activity."""
    base: dict = {"issue": int(issue), "action": "FIX_LABEL", "number": int(number),
                  "label": add, "removed": remove}
    if int(number) != int(issue):
        base["pr"] = int(number)

    def attempt() -> dict[str, object]:
        if remove and remove != add:
            r = safety_guard.label_bot_run("remove", remove, number=int(number))
            if r.returncode != 0 and "HTTP 404" not in (r.stderr or ""):
                return {"status": "error",
                        "detail": f"removing {remove!r} from #{number} failed: {_gh_api_error(r)}"}
        if add:
            missing = _ensure_fix_label(add)
            if missing:
                return {"status": "error", "detail": missing}
            r = safety_guard.label_bot_run("add", add, number=int(number))
            if r.returncode != 0:
                return {"status": "error",
                        "detail": f"labelling #{number} {add!r} failed: {_gh_api_error(r)}"}
        what = f"labelled #{number} {add!r}" if add else f"took {remove!r} off #{number}"
        return {"status": "executed", "detail": what}

    preview = (f"would label #{number} {add!r}" if add
               else f"would take {remove!r} off #{number}")
    return _bot_write("issue-fix-label", base, dry_run=dry_run, preview=preview,
                      attempt=attempt, failure="setting the status label failed unexpectedly")


def _bot_commented_with(number: int, marker: str) -> bool:
    """Whether the bot already posted a comment ending in `marker` on issue or
    pull request `number`, over every page of its comments."""
    comments = gh.issue_comments(int(number))
    if comments is None:
        raise RuntimeError(f"the comments on #{number} could not be read")
    return any(_is_bot_login((c.get("user") or {}).get("login"))
               and (c.get("body") or "").rstrip().endswith(marker) for c in comments)


def post_fix_comment(number: int, body: str, *, marker: str, issue: int, comment_kind: str,
                     dry_run: bool = True) -> dict:
    """Post issue `issue`'s public-loop comment `body` (kind `comment_kind`) on
    issue or pull request `number`, as the bot, unless a bot comment carrying
    `marker` is already there. With no token every run is a dry-run. Logged to
    Activity."""
    base: dict = {"issue": int(issue), "action": "FIX_COMMENT", "number": int(number),
                  "comment": comment_kind}
    if int(number) != int(issue):
        base["pr"] = int(number)

    def attempt() -> dict[str, object]:
        if _bot_commented_with(number, marker):
            return {"status": "exists", "detail": f"the {comment_kind} comment is on #{number}"}
        r = bot_run(["gh", "api", f"repos/{settings.repo()}/issues/{int(number)}/comments",
                     "-f", f"body={body}"])
        if r.returncode != 0:
            return {"status": "error", "detail": _gh_api_error(r) or f"gh exited {r.returncode}"}
        url = (json.loads(r.stdout or "{}") or {}).get("html_url")
        return {"status": "executed",
                "detail": f"posted the {comment_kind} comment on #{number}", "url": url}

    return _bot_write("issue-fix-comment", base, dry_run=dry_run,
                      preview=f"would post the {comment_kind} comment on #{number}",
                      attempt=attempt, failure="posting the comment failed unexpectedly")


def _subissue_with(parent: int, marker: str) -> int | None:
    """The number of the sub-issue of `parent` whose body ends in `marker`, or
    None. Raises when GitHub does not answer."""
    subs = gh.gh_list(f"repos/{settings.repo()}/issues/{int(parent)}/sub_issues?per_page=100",
                      paginate=True)
    if subs is None:
        raise RuntimeError(f"the sub-issues of #{parent} could not be read")
    return next((int(s["number"]) for s in subs
                 if (s.get("body") or "").rstrip().endswith(marker)), None)


def file_subissue(parent: int, title: str, body: str, *, marker: str,
                  dry_run: bool = True) -> dict:
    """File a follow-up issue as the bot and attach it as a sub-issue of
    `parent` (`safety_guard.subissue_bot_run`), unless one carrying `marker`
    is already there. An issue filed but not attached is `unattached`, not an
    error, so it is never filed twice. With no token every run is a dry-run.
    Logged to Activity."""
    base: dict = {"issue": int(parent), "action": "FILE_SUBISSUE", "title": title[:200]}

    def attempt() -> dict[str, object]:
        if (have := _subissue_with(parent, marker)) is not None:
            return {"status": "exists", "number": have,
                    "detail": f"#{have} is already filed under #{parent}"}
        made, linked = safety_guard.subissue_bot_run(parent, title, body)
        if made.returncode != 0:
            return {"status": "error", "detail": _gh_api_error(made) or f"gh exited {made.returncode}"}
        number = (json.loads(made.stdout or "{}") or {}).get("number")
        if linked is None or linked.returncode != 0:
            why = (_gh_api_error(linked) if linked else None) or "no issue id came back"
            return {"status": "unattached", "number": number,
                    "detail": f"filed #{number}, which links #{parent} but is not attached "
                              f"under it: {why}"}
        return {"status": "executed", "number": number,
                "detail": f"filed #{number} under #{parent}"}

    return _bot_write("issue-file", base, dry_run=dry_run,
                      preview=f"would file \"{title[:120]}\" under #{parent}",
                      attempt=attempt, failure="filing the follow-up issue failed unexpectedly")


UNANSWERED = "GitHub did not answer"


def auto_close_gate(n: int) -> str | None:
    """Why issue `n` may not be closed unattended, read live: it is a pull
    request, not open, a maintainer's (`gates.priority_author`), or GitHub
    does not answer (UNANSWERED). None when it may."""
    from pipeline import gates

    live = gh.gh_json(f"repos/{settings.repo()}/issues/{int(n)}")
    if live is None:
        return UNANSWERED
    if live.get("pull_request"):
        return "a pull request"
    if live.get("state") != "open":
        return "not open"
    if gates.priority_author((live.get("user") or {}).get("login"),
                             live.get("author_association")):
        return "a maintainer's issue"
    return None


def auto_close_issue(n: int, *, kind: str, reason: str, body: str, marker: str,
                     dry_run: bool) -> dict:
    """Close issue `n` unattended (`issue_triage.close_out`), as the bot: post
    `body` unless a bot comment ending in `marker` is there, then close it with
    `reason` through `safety_guard.close_bot_run`. Gated live, dry-runs too, on
    `auto_close_gate`: a refusal is `blocked`, an unanswered read an `error`.
    With no token every run is a dry-run. Logged to Activity as an issue close
    whose reason is the triage's `kind`."""
    from prospector_app.backend import issues as issues_mod

    base: dict = {"issue": int(n), "action": "CLOSE_ISSUE_AUTO", "reason": kind,
                  "state_reason": reason}
    held = auto_close_gate(n)
    if held:
        return _log("issue-close", {**base, "status": "error" if held == UNANSWERED else "blocked",
                                    "detail": f"auto-close gate: {held}"}, dry_run=dry_run)

    def attempt() -> dict[str, object]:
        if not _bot_commented_with(n, marker):
            r = bot_run(["gh", "api", f"repos/{settings.repo()}/issues/{int(n)}/comments",
                         "-f", f"body={body}"])
            if r.returncode != 0:
                return {"status": "error", "detail": "comment failed: "
                        + (_gh_api_error(r) or f"gh exited {r.returncode}")}
        r = safety_guard.close_bot_run(int(n), reason)
        if r.returncode != 0:
            return {"status": "error", "detail": "close failed: "
                    + (_gh_api_error(r) or f"gh exited {r.returncode}")}
        return {"status": "executed", "detail": f"commented and closed #{n} ({kind})"}

    return _bot_write("issue-close", base, dry_run=dry_run,
                      preview=f"would comment and close #{n} ({kind})", attempt=attempt,
                      failure="the unattended close failed unexpectedly",
                      on_success=lambda _res: issues_mod.reflect_issue_state(
                          n, "closed", reason.replace("_", " ")))


def hand_back_comment(n: int, body: str, *, marker: str,
                      dry_run: bool) -> dict:
    """Post an autofix hand-back `body` on PR `n` as the bot, unless a bot
    comment ending in `marker` is already there. Logged to Activity."""
    base: dict = {"pr": int(n), "action": "AUTOFIX_HANDBACK"}

    def attempt() -> dict[str, object]:
        if _bot_commented_with(n, marker):
            return {"status": "exists", "detail": f"the hand-back comment is on #{n}"}
        r = bot_run(["gh", "api", f"repos/{settings.repo()}/issues/{int(n)}/comments",
                     "-f", f"body={body}"])
        if r.returncode != 0:
            return {"status": "error", "detail": _gh_api_error(r) or f"gh exited {r.returncode}"}
        return {"status": "executed", "detail": f"asked the author of #{n} to take it",
                "event_url": _html_url(r.stdout)}

    return _bot_write("autofix-handback", base, dry_run=dry_run,
                      preview=f'would comment on #{n}: "{body[:80]}…"',
                      attempt=attempt, failure="posting the hand-back comment failed unexpectedly")


def ask_issue_question(issue: int, *, dry_run: bool = True) -> dict:
    """Ask issue `issue` the question its last lane run's dispute raised, as a
    bot comment. The run must pass `issue_gates.question_gate` and the rendered
    comment `dispute_question.problems`. The drafted question is kept beside the
    run's result, so a dry-run's draft is the one a live run posts; a question
    already posted is reported, never asked twice. With no token every run is a
    dry-run. Every outcome is logged to Activity."""
    from datetime import datetime, timezone

    from issue_triage import (
        dispute_question,
        fetch_issues,
        fix_lane,
        issue_gates,
        propose,
        public_loop,
    )
    base_res = {"issue": int(issue), "action": "QUESTION"}

    def done(status: str, detail: str, *, dry: bool, **extra: object) -> dict:
        return _log("issue-question", {**base_res, "status": status, "detail": detail, **extra},
                    dry_run=dry)

    record = propose.load_result(issue)
    if record is None:
        return done("blocked", f"issue #{issue} has no lane result on this machine",
                    dry=dry_run)
    live = fetch_issues.fetch_issue(issue)
    ok, why = issue_gates.question_gate(record, live, report_sha=fix_lane.report_sha)
    if not ok:
        return done("blocked", f"question gate: {why}", dry=dry_run)

    path = propose.result_dir(issue) / "question.json"
    saved = json.loads(path.read_text()) if path.exists() else {}
    if saved.get("report_sha") != record["report_sha"]:
        saved = {}
    if saved.get("posted"):
        return done("exists", f"already asked: {saved['posted'].get('url')}", dry=dry_run,
                    url=saved["posted"].get("url"))
    question = saved.get("question")
    if question is None:
        try:
            assert live is not None  # the gate read it
            question = dispute_question.draft(live.get("title") or "", live.get("body") or "",
                                              record["result"])
        except (RuntimeError, ValueError) as e:
            return done("error", f"drafting the question failed: {e}", dry=dry_run)
    saved = {"report_sha": record["report_sha"], "question": question}
    path.write_text(dispute_question.dumps(saved))
    if "no_question" in question:
        return done("blocked", f"no question to ask: {question['no_question']}", dry=dry_run)

    asked = datetime.now(timezone.utc)
    body = dispute_question.render(
        issue, question, report_sha=record["report_sha"],
        default_after=asked + dispute_question.ANSWER_WAIT,
        retry_on_reply=public_loop.author_in_scope((live or {}).get("author"),
                                                   (live or {}).get("author_association")))
    problems = dispute_question.problems(body)
    if problems:
        return done("blocked", "rendering: " + "; ".join(problems), dry=dry_run)
    preview = f"would ask: {question['question'][:200]}"
    if dry_run or not bot_token.available():
        return _dry_run("issue-question", {**base_res, "body": body}, preview,
                        dry_run=dry_run)

    def attempt() -> dict[str, object]:
        r = bot_run(["gh", "issue", "comment", str(issue), "--repo", settings.repo(),
                     "--body", body])
        if r.returncode != 0:
            return {"status": "error",
                    "detail": (r.stderr or "").strip()[-300:] or f"gh exited {r.returncode}"}
        url = (r.stdout or "").strip().splitlines()[-1] if (r.stdout or "").strip() else None
        return {"status": "executed",
                "detail": f"asked issue #{issue}: {question['question'][:200]}", "url": url}

    def remember(res: dict) -> None:
        saved["posted"] = {"url": res["url"], "asked_at": asked.isoformat(timespec="seconds")}
        path.write_text(dispute_question.dumps(saved))

    return _bot_write("issue-question", base_res, dry_run=dry_run, preview=preview,
                      attempt=attempt, failure="asking the question failed unexpectedly",
                      on_success=remember)
