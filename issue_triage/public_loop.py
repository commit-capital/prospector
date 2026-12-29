"""The ONE policy for the issue-fix public loop: what GitHub shows of an issue's
fix attempt when the issue is in scope, and the writes that bring it there.

The store stays the state machine. `label_for` derives the one status label an
issue carries from `fix_review.fix_status`,
the attempt and the follow-up; `comments_due` names the comments the attempt
calls for; `sync` compares both with what the issue's `fix_public` section
records as set and posted, and makes only the missing writes through the
executor, as the bot, Activity-logged. Nothing here reads a label back from
GitHub. In scope (`in_scope`) are the issues a maintainer filed
(`gates.priority_author`), or every issue under
`TRIAGE_ISSUE_FIX_PUBLIC_SCOPE=all`.

`sync` also starts what an operator's click starts in the app: a fixed attempt
with no pull request queues `propose`, and a drafted question queues
`ask-reporter`, once per attempt, with source `public`. A fixed attempt on an
issue out of scope still opens its pull request when nothing holds it
(`trust_boundary.held`), and gets no label or comment. Another author's pull
request on the issue never holds the proposal; `second_opinion` measures the
fix against its tests. `refresh` ingests the
in-scope issues GitHub reports as updated since its last pass, so a new one
reaches the store, and the hunter, without a full ingest; it reads them through
the full ingest's GraphQL selection, so the bot's own labels and comments leave
their facts current.

An attempt that ends without a fix gets no label and no comment, since the
fault may be the pipeline's rather than the report's; `couldn't fix` stays in
LABELS only so a label set earlier can be taken off.

`answer_replies` reads back what people wrote on an issue the attempt concluded
on (a question asked, or no fix): the comments since the attempt started by
the issue's author or a maintainer, never the bot's. A letter answer to the
question is `issue_fix_worker.poll_replies`' to take; the rest go to
`reply_router`, and words it reads as actionable start another attempt —
`answer` with them as the written answer to a question, else `solve`. A
maintainer's words go as the request's guidance; the issue author's go as its
notes, which the fix agent weighs as data like the report itself. An edit to
the report after the attempt starts one the same way,
carrying any replies. An attempt that concluded more than REPLY_MAX_AGE before
the loop first read it starts from that read, so older replies stay where they
are. Replies start at most MAX_REATTEMPTS attempts per issue; past that the issue
gets one comment saying it is left to a maintainer. Replies the router reads as
asking nothing, that the API's safeguards refused, or that it could not read
MAX_ROUTE_MISSES times running are marked handled with a note.

A request the loop queued (or the hunter did) that a machine fault ended is
queued again after RETRY_COOLDOWN, at most MAX_RETRIES times per issue, and the
issue reads `fix in progress` meanwhile. An attempt that
finished more than QUEUE_MAX_AGE ago starts nothing on its own. An issue that
leaves scope has the labels recorded for it taken off, and only a clean fix's
pull request opens.

A label another worker set on the issue from the facts this one reads
(`label_facts`) is never reverted while the issue is in scope: the two disagree only when they run
different code or settings, and fighting would flip the label every pass. The issue's thread notes the
disagreement once per set of facts.

Under `TRIAGE_ISSUE_FIX_PUBLIC=dry-run` each write is logged as a dry-run and
noted once on the issue's thread, and the record of what it would have written
(`fix_public.dry`) is kept apart from the live one. A pass holds a short lease
on each issue it writes for, so two workers never write for one issue at once.
"""
from __future__ import annotations

import copy
import hashlib
import json
import traceback
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING

from pipeline import bot_token
from issue_triage import (
    fetch_issues,
    fix_review,
    issue_ingest,
    public_comments,
    reply_router,
    trust_boundary,
)
from pipeline import gates, gh, headless_agent, settings, storekit

if TYPE_CHECKING:
    from issue_triage.issue_model import Issue
    from issue_triage.issue_store import IssueStore

IN_PROGRESS = "fix in progress"
NEEDS_ANSWER = "needs answer"
ITERATING = "iterating on PR"
READY = "ready for review"
COULDNT_FIX = "couldn't fix"
# Each status label, with the color and description it is created with.
LABELS: dict[str, tuple[str, str]] = {
    IN_PROGRESS: ("fbca04", "An automated fix attempt is running"),
    NEEDS_ANSWER: ("d876e3", "The automated fix pipeline asked a question here"),
    ITERATING: ("1d76db", "The automated fix pipeline is revising its pull request"),
    READY: ("0e8a16", "An automated fix is ready for a maintainer's review"),
    COULDNT_FIX: ("bfd4f2", "The automated fix pipeline could not fix this"),
}
# Replies to an attempt that concluded longer ago than this before the loop
# first read it are left where they are; the request it starts on its own
# starts only within QUEUE_MAX_AGE.
REPLY_MAX_AGE = timedelta(days=1)
QUEUE_MAX_AGE = timedelta(days=14)
RETRY_COOLDOWN = timedelta(hours=1)
MAX_RETRIES = 3
LEASE = timedelta(minutes=5)
ERROR_BACKOFF = timedelta(minutes=30)
REFRESH_LOOKBACK = timedelta(days=1)
REFRESH_OVERLAP = timedelta(minutes=1)
REFRESH_PAGE = 100
REFRESH_MAX_PAGES = 10
SWAP_ATTEMPTS = 3
# Attempts replies (or report edits) may start on one issue.
MAX_REATTEMPTS = 3
# Questions the fixability triage may ask on one issue before it is left to a
# maintainer.
MAX_ASKS = 2
MAX_ROUTE_MISSES = 3
CAP_KEY = "reattempts:capped"

_refreshed: dict[str, str] = {}


@dataclass(frozen=True)
class Queued:
    """A request the attempt starts on its own, recorded under `key`."""
    action: str
    key: str
    guidance: str | None = None
    answer: dict | None = None
    notes: str | None = None


@dataclass(frozen=True)
class Due:
    """A comment the attempt calls for: posted under `key` on `number` (the
    issue, or the pull request it proposed)."""
    key: str
    number: int
    kind: str
    body: str


def author_in_scope(author: str | None, association: str | None) -> bool:
    """Whether an issue by `author` (with GitHub's `association`) is one the
    public loop serves."""
    if settings.issue_fix_public_scope() != "maintainers":
        return True
    return gates.priority_author(author, association)


def in_scope(issue: Issue) -> bool:
    return author_in_scope(issue.author, issue.author_association)


def issue_mode(issue: Issue, mode: str) -> str:
    """`mode` for `issue`: a live loop runs an issue a maintainer did not file
    as dry-run under `TRIAGE_ISSUE_FIX_PUBLIC_SCOPE=all-dry-run`."""
    if (mode == "live" and settings.issue_fix_public_scope() == "all-dry-run"
            and not gates.priority_author(issue.author, issue.author_association)):
        return "dry-run"
    return mode


def attempt_key(run: dict) -> str:
    """The attempt a `fix_run` section records, as the key its writes go under."""
    return str(run.get("finished") or run.get("started") or "attempt")


def _proposed_pr(run: dict) -> int | None:
    pr = (run.get("proposal") or {}).get("pr")
    try:
        return int(pr) if pr is not None else None
    except (TypeError, ValueError):
        return None


def label_for(issue: Issue) -> str | None:
    """The status label issue `issue` carries, or None for none."""
    if issue.state != "open":
        return None
    status = fix_review.fix_status(issue)
    if status is None or status[0] == "chosen":
        return None
    run = issue.fix_run or {}
    kind = status[0]
    if (pr := _proposed_pr(run)) is not None:
        state = fix_review.followup_for(issue.fix_followup, pr).get("state")
        if state == "done":
            return None
        if kind != "running" and state in ("ready", "handed-back"):
            return READY
        return ITERATING
    if kind in ("running", "question"):
        return IN_PROGRESS
    if kind == "review":
        if run.get("ending") != "fixed":
            return None
        return READY if trust_boundary.held(issue) else IN_PROGRESS
    if kind == "reporter":
        return NEEDS_ANSWER
    if kind == "failed" and _retry_of(issue, issue.fix_public) is not None:
        return IN_PROGRESS
    return None


def label_facts(issue: Issue) -> str:
    """A fingerprint of the sections `label_for` derives the label from."""
    facts = [issue.state, issue.author, issue.author_association, issue.fix_request,
             issue.fix_run, issue.fix_followup]
    return hashlib.sha256(json.dumps(facts, sort_keys=True, default=str).encode()).hexdigest()[:16]


def _when(at: object) -> datetime | None:
    try:
        when = datetime.fromisoformat(str(at))
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def comments_due(issue: Issue, now: datetime, view: dict | None = None) -> list[Due]:
    """The comments issue `issue`'s attempt calls for, whether or not they were
    posted: the pull request it opened (on the issue), the follow-up's ready or
    hand-back (on the pull request, once per head), and — once `view` (its `fix_public` record) says replies reached MAX_REATTEMPTS —
    that it is left to a maintainer."""
    run = issue.fix_run or {}
    if issue.state != "open" or not run:
        return []
    out = _proposal_comments(issue, run)
    if (view or {}).get("capped_at"):
        n = issue.number
        out.append(Due(CAP_KEY, n, "capped", public_comments.capped(n, CAP_KEY, MAX_REATTEMPTS)))
    return out


def _proposal_comments(issue: Issue, run: dict) -> list[Due]:
    n = issue.number
    pr = _proposed_pr(run)
    if pr is None:
        return []
    fu = fix_review.followup_for(issue.fix_followup, pr)
    if fu.get("state") == "done":
        return []
    key = f"pr{pr}:opened"
    out = [Due(key, n, "opened", public_comments.opened(n, key, pr, run.get("summary")))]
    judged = fu.get("judged") or {}
    head = str(judged.get("head_sha") or "")[:12]
    if head and fu.get("state") == "ready":
        key = f"pr{pr}:{head}:ready"
        out.append(Due(key, pr, "ready", public_comments.ready(n, key)))
    elif head and fu.get("state") == "handed-back":
        key = f"pr{pr}:{head}:handed-back"
        out.append(Due(key, pr, "handed-back",
                       public_comments.handed_back(n, key, judged.get("reason"))))
    return out


def _retry_of(issue: Issue, view: dict) -> Queued | None:
    """The request to queue again when the last one the loop or the hunter
    queued ended in a machine fault (the request failed, or its run faulted),
    while the issue has retries left; its key numbers the retry."""
    req = issue.fix_request or {}
    run = issue.fix_run or {}
    if req.get("source") not in ("public", "hunter"):
        return None
    if not (req.get("status") == "failed"
            or (req.get("status") == "done" and run.get("fault"))):
        return None
    action = str(req.get("action") or "")
    tries = sum(1 for k in (view.get("queued") or {}) if k.startswith("retry:"))
    if tries >= MAX_RETRIES:
        return None
    return Queued(action, f"retry:{tries + 1}:{action}", guidance=req.get("guidance"),
                  answer=req.get("answer"), notes=req.get("notes"))


def queue_due(issue: Issue, now: datetime, view: dict | None = None) -> Queued | None:
    """The request the attempt starts on its own, or None: a fixed attempt with
    no pull request opens one; a drafted question is asked; a request a machine
    fault ended runs again after RETRY_COOLDOWN. Nothing for an attempt that
    finished more than QUEUE_MAX_AGE ago."""
    if issue.state != "open":
        return None
    status = fix_review.fix_status(issue)
    run = issue.fix_run or {}
    if status is None or status[0] == "chosen":
        return None
    retry = _retry_of(issue, view or {})
    if retry is not None:
        failed_at = _when((issue.fix_request or {}).get("finished_at"))
        return retry if failed_at is not None and now - failed_at >= RETRY_COOLDOWN else None
    finished = _when(run.get("finished"))
    if finished is None or now - finished > QUEUE_MAX_AGE:
        return None
    if (status[0] == "review" and run.get("ending") == "fixed" and _proposed_pr(run) is None
            and not trust_boundary.held(issue)):
        return Queued("propose", f"{attempt_key(run)}:propose")
    if status[0] == "question":
        return Queued("ask-reporter", f"{attempt_key(run)}:ask-reporter")
    return None


def mode_view(pub: dict, mode: str) -> dict:
    """The part of a `fix_public` section `mode` reads and writes."""
    return (pub.get("dry") or {}) if mode == "dry-run" else pub


def edit_mode_view(pub: dict, mode: str) -> dict:
    if mode == "dry-run":
        return pub.setdefault("dry", {})
    return pub


@dataclass
class _Work:
    labels: dict[int, tuple[str | None, str | None]]  # number -> (add, remove)
    comments: list[Due]
    queue: Queued | None
    # number -> (the host whose label stands, the label this host reads), not yet noted
    disputes: dict[int, tuple[str, str | None]] = field(default_factory=dict)

    def __bool__(self) -> bool:
        return bool(self.labels or self.comments or self.queue or self.disputes)


def work_for(issue: Issue, mode: str, now: datetime, host: str) -> _Work:
    """What `sync` on `host` would write for `issue` in `mode`, against its
    record. An issue out of scope only has the labels recorded for it taken
    off."""
    view = mode_view(issue.fix_public, mode)
    have = {int(k): v for k, v in (view.get("labels") or {}).items()}
    scoped = in_scope(issue)
    # A label on a pull request would start a CI run the repository's workflow
    # may skip, and GitHub would then read its required checks as missing.
    want: dict[int, str | None] = {issue.number: label_for(issue)} if scoped else {}
    for number in have:
        want.setdefault(number, None)
    facts = label_facts(issue)
    labels: dict[int, tuple[str | None, str | None]] = {}
    disputes: dict[int, tuple[str, str | None]] = {}
    for number, label in want.items():
        if have.get(number) == label:
            continue
        by = (view.get("label_by") or {}).get(str(number))
        if scoped and number == issue.number and by and by.get("facts") == facts:
            # A standing label other than the one `by` set came from a worker
            # that records no `label_by`.
            writer = by.get("host") if by.get("label") == have.get(number) else "another worker"
            if writer != host:
                if (view.get("label_disputes") or {}).get(str(number)) != facts:
                    disputes[number] = (str(writer), label)
                continue
        labels[number] = (label, have.get(number))
    queue = queue_due(issue, now, view)
    if not scoped:
        # Out of scope, a clean fix still opens its pull request; nothing else.
        queue = queue if queue and queue.action == "propose" else None
        if queue and _queued(view, queue.key):
            queue = None
        return _Work(labels=labels, comments=[], queue=queue, disputes=disputes)
    posted = view.get("posted") or {}
    comments = [d for d in comments_due(issue, now, view) if d.key not in posted]
    if queue and _queued(view, queue.key):
        queue = None
    return _Work(labels=labels, comments=comments, queue=queue, disputes=disputes)


def _queued(view: dict, key: str) -> bool:
    """Whether `view` records the request `key` as queued. A proposal recorded
    as left for an operator over another author's pull request is not."""
    got = (view.get("queued") or {}).get(key)
    return got is not None and not (isinstance(got, dict) and got.get("left"))


def _iso(when: datetime) -> str:
    return when.isoformat(timespec="seconds")


def _backing_off(issue: Issue, now: datetime) -> bool:
    err = issue.fix_public.get("error") or {}
    try:
        at = datetime.fromisoformat(str(err.get("at")))
    except ValueError:
        return False
    return now - at < ERROR_BACKOFF


def _update(store: IssueStore, n: int, change: Callable[[dict], None]) -> bool:
    """Apply `change` to issue `n`'s `fix_public` under a compare-and-swap,
    re-reading on a lost swap. Whether it landed."""
    for _ in range(SWAP_ATTEMPTS):
        got = store.stamped_issue(n)
        if got is None:
            return False
        issue, stamp = got
        pub = copy.deepcopy(issue.fix_public)
        change(pub)
        issue.stage_fix_public(pub)
        if store.save_issue_if(issue, stamp):
            return True
    return False


def _record(store: IssueStore, n: int, mode: str, field: str, key: str,
            value: object) -> None:
    """Record under `fix_public` (its dry-run part in dry-run) that `field`
    `key` is now `value`."""
    def change(pub: dict) -> None:
        edit_mode_view(pub, mode).setdefault(field, {})[key] = value
    _update(store, n, change)


def _record_label(store: IssueStore, n: int, mode: str, number: int, by: dict) -> None:
    """Record that `by["host"]` set `number`'s label to `by["label"]`."""
    def change(pub: dict) -> None:
        view = edit_mode_view(pub, mode)
        view.setdefault("labels", {})[str(number)] = by["label"]
        view.setdefault("label_by", {})[str(number)] = by
    _update(store, n, change)


def take_lease(store: IssueStore, n: int, host: str, now: datetime,
               hold: timedelta = LEASE) -> Issue | None:
    """Lease issue `n` to `host` for `hold`; the issue as the lease found it, or
    None when another worker holds it or the swap was lost."""
    got = store.stamped_issue(n)
    if got is None:
        return None
    issue, stamp = got
    pub = copy.deepcopy(issue.fix_public)
    lease = pub.get("lease") or {}
    if lease.get("host") not in (None, host) and str(lease.get("until") or "") > _iso(now):
        return None
    pub["lease"] = {"host": host, "until": _iso(now + hold)}
    issue.stage_fix_public(pub)
    return issue if store.save_issue_if(issue, stamp) else None


def _note(store: IssueStore, n: int, text: str) -> None:
    store.edit_issue(n).append_fix_thread({"at": storekit.now(), "by": "public",
                                           "kind": "note", "text": text})


def _first_line(body: str) -> str:
    return body.strip().splitlines()[0][:160] if body.strip() else ""


def ask_triage(issue: Issue, record: dict) -> str:
    """Post the fixability triage's question (`record`, verdict `ask`) on
    issue `issue` as the bot, under `settings.issue_fix_public` and the scope
    it serves, at most MAX_ASKS times an issue. What became of it: `posted`,
    `dry-run`, `out-of-scope`, `capped`, `refused` (the rendered comment fails
    `public_comments.problems`) or `error`."""
    from prospector_app.backend import executor

    asks = int((issue.fix_triage or {}).get("asks") or 0)
    if asks >= MAX_ASKS:
        return "capped"
    mode = settings.issue_fix_public()
    if mode == "off" or not in_scope(issue):
        return "out-of-scope"
    mode = issue_mode(issue, mode)
    key = f"triage-{asks + 1}"
    body = public_comments.triage_question(issue.number, key, record.get("question"),
                                           list(record.get("readings") or []),
                                           gaps=record.get("gaps"))
    if public_comments.problems(body):
        return "refused"
    res = executor.post_fix_comment(issue.number, body,
                                    marker=public_comments.marker(issue.number, key),
                                    issue=issue.number, comment_kind="triage-question",
                                    dry_run=mode != "live")
    status = res.get("status")
    return ("posted" if status in ("executed", "exists")
            else "dry-run" if status == "dry-run" else "error")


def withdraw_split(issue: Issue, record: dict) -> str | None:
    """Tell issue `issue`'s author, as the bot, that the split this pipeline
    asked of the report is no longer needed, once its new triage `record` is
    a `go`. None when the last triage posted no split-only ask; otherwise
    what became of the comment, as `ask_triage` says."""
    from issue_triage import fixability
    from prospector_app.backend import executor

    prior = issue.fix_triage or {}
    if (record.get("verdict") != "go" or prior.get("asked") != "posted"
            or not fixability.split_only(prior)):
        return None
    mode = settings.issue_fix_public()
    if mode == "off" or not in_scope(issue):
        return "out-of-scope"
    key = "split-withdrawn"
    body = public_comments.split_withdrawn(issue.number, key, record.get("primary"))
    if public_comments.problems(body):
        return "refused"
    res = executor.post_fix_comment(issue.number, body,
                                    marker=public_comments.marker(issue.number, key),
                                    issue=issue.number, comment_kind="split-withdrawn",
                                    dry_run=issue_mode(issue, mode) != "live")
    status = res.get("status")
    return ("posted" if status in ("executed", "exists")
            else "dry-run" if status == "dry-run" else "error")


def sync_issue(store: IssueStore, issue: Issue, *, mode: str, host: str,
               now: datetime) -> bool:
    """Bring GitHub in line with issue `issue`'s attempt. Whether it wrote, or
    in dry-run noted, anything."""
    from prospector_app.backend import executor

    if not work_for(issue, mode, now, host) or _backing_off(issue, now):
        return False
    n = issue.number
    leased = take_lease(store, n, host, now)
    if leased is None:
        return False
    work = work_for(leased, mode, now, host)
    facts = label_facts(leased)
    dry = mode == "dry-run"
    failed: str | None = None
    try:
        for number, (by, ours) in sorted(work.disputes.items()):
            _record(store, n, mode, "label_disputes", str(number), facts)
            what = f"label #{number} {ours!r}" if ours else f"take the label off #{number}"
            _note(store, n, f"Did not {what}: {by} set it otherwise from the same facts, "
                            "so the two likely run different code or settings.")
        for number, (add, remove) in sorted(work.labels.items()):
            res = executor.set_fix_label(number, add=add, remove=remove, issue=n,
                                         dry_run=dry)
            if res.get("status") not in ("executed", "dry-run"):
                failed = str(res.get("detail") or "the label write failed")
                break
            _record_label(store, n, mode, number,
                          {"host": host, "label": add, "facts": facts})
            if dry:
                what = f"label #{number} {add!r}" if add else f"take {remove!r} off #{number}"
                _note(store, n, f"Dry run: would {what}.")
        for due in [] if failed else work.comments:
            problems = public_comments.problems(due.body)
            if problems:
                _record(store, n, mode, "posted", due.key,
                        {"number": due.number, "blocked": problems})
                _note(store, n, f"Did not post the {due.kind} comment: {'; '.join(problems)}.")
                continue
            res = executor.post_fix_comment(
                due.number, due.body, marker=public_comments.marker(n, due.key), issue=n,
                comment_kind=due.kind, dry_run=dry)
            if res.get("status") not in ("executed", "exists", "dry-run"):
                failed = str(res.get("detail") or "the comment failed")
                break
            _record(store, n, mode, "posted", due.key,
                    {"number": due.number, "url": res.get("url"), "at": _iso(now)})
            _note(store, n, (f"Dry run: would post on #{due.number}: "
                             if dry else f"Posted on #{due.number}: ")
                  + _first_line(due.body))
        if work.queue and not failed:
            q = work.queue
            if dry:
                _note(store, n, f"Dry run: would queue {q.action}.")
                _record(store, n, mode, "queued", q.key, _iso(now))
            else:
                ok, why = fix_review.queue(store, n, q.action, by="public", source="public",
                                           guidance=q.guidance, answer=q.answer, notes=q.notes)
                if ok:
                    _record(store, n, mode, "queued", q.key, _iso(now))
                else:
                    _note(store, n, f"Could not queue {q.action}: {why}.")
    finally:
        def unlease(pub: dict) -> None:
            pub.pop("lease", None)
            if failed:
                pub["error"] = {"at": _iso(now), "detail": failed[:300]}
            else:
                pub.pop("error", None)
        _update(store, n, unlease)
    if failed:
        _note(store, n, f"GitHub write failed, retrying later: {failed[:300]}")
    return True


def sync(store: IssueStore, issues: dict[int, Issue], *, mode: str | None = None,
         now: datetime | None = None) -> int:
    """Bring GitHub in line with the attempt of each in-scope issue of `issues`,
    as `settings.issue_fix_public` allows. Returns how many it acted on."""
    mode = mode or settings.issue_fix_public()
    if mode == "off":
        return 0
    now = now or datetime.now(timezone.utc)
    if mode == "live" and not bot_token.available():
        return 0
    host = settings.worker_id()
    acted = 0
    for issue in issues.values():
        if not (issue.fix_run or issue.fix_request or issue.fix_public):
            continue
        if (not in_scope(issue) and not any((issue.fix_public.get("labels") or {}).values())
                and (issue.fix_run or {}).get("ending") != "fixed"):
            continue
        try:
            acted += sync_issue(store, issue, mode=issue_mode(issue, mode), host=host, now=now)
        except Exception:
            traceback.print_exc()
    return acted


def _is_bot(login: str) -> bool:
    bot = settings.bot_login().removesuffix("[bot]")
    return bool(bot) and login.removesuffix("[bot]") == bot


def edited_report(issue: Issue) -> str | None:
    """The report's fingerprint when its title or body changed after the
    attempt read them, else None."""
    from issue_triage import fix_lane

    stored = (issue.fix_run or {}).get("report_sha")
    current = fix_lane.report_sha(issue.title or "", issue.body or "")
    return current if stored and stored != current else None


def replies_after(issue: Issue, view: dict) -> datetime | None:
    """The instant after which comments on the issue are replies to its
    attempt: the later of its start and the newest reply already handled."""
    run = issue.fix_run or {}
    times = [t for t in (_when(run.get("started")), _when(view.get("replies_seen")))
             if t is not None]
    return max(times) if times else None


def read_replies(issue: Issue, after: datetime) -> list[reply_router.Reply] | None:
    """The comments on the issue created after `after` by its author or a
    maintainer, oldest first; never the bot's or the push user's. None when
    GitHub does not answer."""
    rows = gh.gh_list(f"repos/{settings.repo()}/issues/{issue.number}/comments"
                      f"?since={_stamp(after)}&per_page=100", paginate=True)
    if rows is None:
        return None
    out = []
    for c in rows:
        login = str((c.get("user") or {}).get("login") or "")
        at = _when(c.get("created_at"))
        if (at is None or at <= after or not login or _is_bot(login)
                or login == settings.push_login()):
            continue
        maintainer = gates.priority_author(login, c.get("author_association"))
        if login != issue.author and not maintainer:
            continue
        out.append(reply_router.Reply(id=c.get("id"), login=login, body=str(c.get("body") or ""),
                                      at=str(c.get("created_at")), maintainer=maintainer))
    return sorted(out, key=lambda r: r.at)


def _context(issue: Issue) -> str:
    run = issue.fix_run or {}
    question = (run.get("question") or {}).get("question")
    if question and (run.get("question") or {}).get("asked"):
        return f"it could not settle the intended behavior and asked: {question}"
    return (f"its attempt on the issue ended {run.get('ending')}"
            + (f" ({run.get('detail')})" if run.get("detail") else "")
            + ", without a fix.")


def _reattempt_words(issue: Issue, replies: list[reply_router.Reply], edited: bool,
                     who: str) -> str | None:
    if not replies:
        return None
    run = issue.fix_run or {}
    return (f"After the last attempt ended {run.get('ending')}"
            + (f" ({run.get('detail')})" if run.get("detail") else "")
            + (", the report was edited, and" if edited else ",")
            + f" {who} replied on the issue. Their words are quoted below.\n\n"
            + reply_router.quoted(replies))


def _answerable(issue: Issue) -> bool:
    """Whether the attempt concluded in a way replies can restart: a question
    asked, or an ending without a fix that was not refused."""
    run = issue.fix_run or {}
    if (issue.state != "open" or not run or _proposed_pr(run) is not None
            or (issue.fix_request or {}).get("status") in fix_review.IN_FLIGHT):
        return False
    kind = (fix_review.fix_status(issue) or ("",))[0]
    ending = run.get("ending")
    if kind == "chosen":
        return False
    return kind == "reporter" or ending == "cancelled" or (
        kind == "declined" and ending != "refused")


def _plural(count: int) -> str:
    return f"{count} new repl{'y' if count == 1 else 'ies'}"


def respond(store: IssueStore, issue: Issue, *, mode: str, now: datetime,
            may_route: Callable[[], bool] = lambda: True) -> bool:
    """Start another attempt on issue `issue` when its report was edited or a
    reply carries something to act on. Whether it queued, noted, or recorded
    anything."""
    if not _answerable(issue):
        return False
    n = issue.number
    view = mode_view(issue.fix_public, mode)
    if view.get("capped_at"):
        return False
    run = issue.fix_run or {}
    edited = edited_report(issue)
    if edited and view.get("report_seen") == edited:
        edited = None
    if not edited and (view.get("replies_read_at") or "") >= (issue.updated_at or "~"):
        return False
    finished = _when(run.get("finished"))
    if "replies_seen" not in view and (finished is None or now - finished > REPLY_MAX_AGE):
        record_view(store, n, mode, replies_seen=_iso(now), report_seen=edited or "",
                     replies_read_at=issue.updated_at or "")
        return False
    after = replies_after(issue, view)
    replies: list[reply_router.Reply] = []
    if after is not None:
        got = read_replies(issue, after)
        if got is None:
            return False
        question = run.get("question") or {}
        if question.get("asked"):
            from issue_triage import dispute_question
            labels = [o["label"] for o in question.get("options") or []]
            got = [r for r in got if dispute_question.parse_answer(r.body, labels) is None]
        replies = got
    read = {"replies_read_at": issue.updated_at or "",
            "replies_seen": replies[-1].at if replies else (_iso(after) if after else None)}
    if not edited and not replies:
        record_view(store, n, mode, **read)
        return False
    if int(view.get("reattempts") or 0) >= MAX_REATTEMPTS:
        record_view(store, n, mode, capped_at=_iso(now), report_seen=edited, **read)
        return True
    if not edited:
        if mode == "dry-run":
            _note(store, n, f"Dry run: would route {_plural(len(replies))}.")
            record_view(store, n, mode, **read)
            return True
        if not may_route():
            return False
        verdict = reply_router.route(_context(issue), replies)
        if verdict is None:
            misses = int(view.get("route_misses") or 0) + 1
            if misses < MAX_ROUTE_MISSES:
                record_view(store, n, mode, route_misses=misses)
                return False
            record_view(store, n, mode, route_misses=0, **read)
            _note(store, n, f"Could not read {_plural(len(replies))} after {misses} tries; "
                            "leaving them for a person.")
            return True
        if verdict in ("none", "declined"):
            record_view(store, n, mode, route_misses=0, **read)
            _note(store, n, f"Read {_plural(len(replies))}: nothing to act on."
                  if verdict == "none" else
                  f"The agent declined to read {_plural(len(replies))}; a person should look.")
            return True
    leased = take_lease(store, n, settings.worker_id(), now)
    if leased is None:
        return False
    try:
        if not _answerable(leased):
            return False
        if mode == "dry-run":
            _note(store, n, "Dry run: would start another attempt"
                            + ("; the report was edited." if edited else "."))
            ok = True
        else:
            by = replies[-1].login if replies else "public"
            maintainers = [r for r in replies if r.maintainer]
            reporter = [r for r in replies if not r.maintainer]
            if replies and not edited and (run.get("question") or {}).get("asked"):
                ok, why = fix_review.queue(
                    store, n, "answer", by=by, source="public",
                    answer={"text": reply_router.quoted(maintainers)} if maintainers else None,
                    notes=reply_router.quoted(reporter) or None)
            else:
                ok, why = fix_review.queue(
                    store, n, "solve", by=by, source="public",
                    guidance=_reattempt_words(issue, maintainers, bool(edited), "a maintainer"),
                    notes=_reattempt_words(issue, reporter, bool(edited), "the issue's author"))
            if not ok:
                _note(store, n, f"Could not start another attempt: {why}.")
            elif edited:
                _note(store, n, "The report was edited; starting another attempt.")
        if ok:
            record_view(store, n, mode, reattempts=int(view.get("reattempts") or 0) + 1,
                         report_seen=edited, route_misses=0, **read)
    finally:
        release(store, n)
    return True


def release(store: IssueStore, n: int) -> None:
    """Give up the lease `take_lease` took on issue `n`."""
    _update(store, n, lambda pub: pub.pop("lease", None))


def record_view(store: IssueStore, n: int, mode: str, **fields: object) -> None:
    """Set `fields` (the ones not None) on issue `n`'s `fix_public` record, its
    dry-run part in dry-run."""
    def change(pub: dict) -> None:
        view = edit_mode_view(pub, mode)
        view.update({k: v for k, v in fields.items() if v is not None})
    _update(store, n, change)


def answer_replies(store: IssueStore, issues: dict[int, Issue], *,
                   mode: str | None = None, now: datetime | None = None,
                   may_route: Callable[[], bool] = lambda: True) -> int:
    """Read back the replies and report edits of each in-scope issue of `issues`,
    as `settings.issue_fix_public` allows. Returns how many it acted on. An
    agent outage propagates. While `may_route` says no — the AI capacity is
    paused — replies that need the routing agent wait unread."""
    mode = mode or settings.issue_fix_public()
    if mode == "off":
        return 0
    now = now or datetime.now(timezone.utc)
    acted = 0
    for issue in issues.values():
        if not issue.fix_run or not in_scope(issue):
            continue
        try:
            acted += respond(store, issue, mode=issue_mode(issue, mode), now=now,
                             may_route=may_route)
        except headless_agent.AgentUnavailable:
            raise
        except Exception:
            traceback.print_exc()
    return acted


def _raw_in_scope(raw: dict) -> bool:
    return author_in_scope((raw.get("user") or {}).get("login"), raw.get("author_association"))


def _stamp(when: datetime) -> str:
    return when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _redirect_tracked(store: IssueStore, raws: list[dict]) -> set[int]:
    """The issues among `raws` the redirect sweep (`issue_redirect`) reads:
    those that mention a rule's terms, and those it judged or closed."""
    from issue_triage import issue_redirect

    if settings.issue_redirect() == "off":
        return set()
    out = {int(r["number"]) for r in raws
           if issue_redirect.rule_in(str(r.get("title") or ""), str(r.get("body") or ""))}
    rest = [int(r["number"]) for r in raws if int(r["number"]) not in out]
    if rest:
        paths = [("fix_public", "closed"), ("fix_public", "redirect_check"),
                 ("fix_public", "dry", "redirect_check")]
        out |= {row["issue"] for row, values in store.issue_rows(paths, numbers=rest)
                if any(values)}
    return out


def refresh(store: IssueStore, *, now: datetime | None = None) -> int:
    """Ingest the in-scope issues GitHub reports as updated since the last pass
    (REFRESH_LOOKBACK back on the first), each re-read through
    fetch_issues.fetch_numbers so its content time tells the bot's comments from
    a person's. The issues the redirect sweep reads are refreshed too, under
    `settings.issue_redirect` alone. Their stored candidate links stay as they
    are. Returns how many it wrote; an unanswered read writes nothing and the
    next pass reads the same window again."""
    public = settings.issue_fix_public() != "off"
    if not public and settings.issue_redirect() == "off":
        return 0
    now = now or datetime.now(timezone.utc)
    since = _refreshed.get("since") or _stamp(now - REFRESH_LOOKBACK)
    raws: list[dict] = []
    for page in range(1, REFRESH_MAX_PAGES + 1):
        batch = gh.gh_list(f"repos/{settings.repo()}/issues?state=all&sort=updated"
                           f"&direction=asc&since={since}&per_page={REFRESH_PAGE}&page={page}")
        if batch is None:
            return 0
        raws += batch
        if len(batch) < REFRESH_PAGE:
            break
    raws = [r for r in raws if not fetch_issues.is_pull_request(r)]
    numbers = sorted({int(r["number"]) for r in raws if public and _raw_in_scope(r)}
                     | _redirect_tracked(store, raws))
    keep = fetch_issues.fetch_numbers(numbers)
    if keep is None:
        return 0
    written = issue_ingest.ingest_records(store, keep, None).written if keep else 0
    _refreshed["since"] = _stamp(now - REFRESH_OVERLAP)
    return written
