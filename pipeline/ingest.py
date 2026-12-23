"""Phase 0 — INGEST (deterministic, cheap, run anytime).

Fetches open PRs (including drafts) from upstream (read-only gh) and issue links
from issue_triage; upserts them into the store. Facts are stamped against
head_sha by the store, so a moved head automatically stales analysis/security
without any explicit invalidation here.

Closed/merged PRs already in the store get their meta.state updated (the
record is history, not deleted). Brand-new closed PRs are not ingested —
they're dupe/already-fixed *evidence*, consulted live during ANALYZE.

Every automated reviewer's and scanner's feedback (pipeline.reviewers) is read
alongside: the head's check runs arrive with the live facts whenever its check
basis moved (`live_prs`), and a PR's conversation (reviews, review threads,
comments) is re-read only when GitHub's updatedAt or the head moved past the
stored `reviews` section. The run ends by
recomputing the `reviewers` registry of each bot's latest activity, which
`review_policy` auto-detection reads.

A full run reconciles the whole open corpus (and the closed-state sweep), then
chains the issue ingest. `--new` fetches that corpus and upserts only PRs
absent from the store, while `--prs` fetches each named PR directly and
reconciles its live CI and reviewer signals. Both skip the closed-state sweep
and the issue-ingest chain. Targeted refreshes write each PR as it is
completed; corpus refreshes stage the records and persist bounded chunks.
A GraphQL rate limit that outlasts retries ends the corpus run's GitHub reads.
The run saves the facts collected and records `rate_limited` in its stats.

Usage:
  uv run python pipeline/ingest.py [--max N] [--store DIR]
  uv run python pipeline/ingest.py --new          # only new arrivals
  uv run python pipeline/ingest.py --prs 51,52,53 # only these PRs
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from typing import TYPE_CHECKING, NamedTuple, TypedDict

from pipeline import ci_signal
from pipeline import diffpaths
from pipeline import live_prs
from pipeline import model
from pipeline import progress
from pipeline import review_fetch
from pipeline import reviewers
from pipeline import settings
from pipeline.gh import RATE_LIMIT_BACKOFF, ReadBudget, fetch_pr, gh_list, operator_env
from pipeline.review_fetch import PrFeed
from pipeline.store import Store
from pipeline.storekit import now as _now

if TYPE_CHECKING:
    from issue_triage.issue_store import IssueStore
    from pipeline.model import Pr


_UPSERT_BATCH_SIZE = 250
_LIVE_MERGEABLE = {"MERGEABLE": True, "CONFLICTING": False}


class _UpsertStats(TypedDict):
    upserted: int
    drafts: int
    open_ids: set[int]
    staged: list[Pr]


# ---------------------------------------------------------------------------
# Pure transforms (tested)
# ---------------------------------------------------------------------------
def meta_from_gh(pr: dict) -> dict:
    state = "merged" if pr.get("merged_at") else pr.get("state", "open")
    reactions = pr.get("reactions") or {}
    can_modify = pr.get("maintainer_can_modify")
    return {
        "title": pr.get("title") or "(untitled)",
        "body": (pr.get("body") or "")[:20000] or None,
        "author": (pr.get("user") or {}).get("login"),
        "author_association": pr.get("author_association"),
        "state": state,
        "draft": bool(pr.get("draft")),
        "head_sha": (pr.get("head") or {}).get("sha"),
        "base": (pr.get("base") or {}).get("ref"),
        "head_ref": (pr.get("head") or {}).get("ref"),
        "head_repo": ((pr.get("head") or {}).get("repo") or {}).get("full_name"),
        "url": pr.get("html_url"),
        "created_at": pr.get("created_at"),
        "updated_at": pr.get("updated_at"),
        "comments": pr.get("comments"),
        "reactions_total": reactions.get("total_count"),
        # None when GitHub's answer was not read (the REST listing omits it).
        "maintainer_can_modify": can_modify if isinstance(can_modify, bool) else None,
    }


def open_link_row(pr: dict) -> dict:
    """An open PR from the REST listing as `Store.link_rows` projects it."""
    meta = meta_from_gh(pr)
    return {"number": int(pr["number"]), "state": "open", "head_sha": meta["head_sha"],
            "title": meta["title"], "body": meta["body"] or ""}


def drift_from_signals(signals: dict) -> dict:
    """Mechanical drift only. 'already-fixed' is a semantic judgment made by
    ANALYZE (with evidence); ingest can only see mergeability."""
    return {"state": "applicable" if signals.get("mergeable", True) else "conflicts"}


def issues_by_pr(links: list[dict]) -> dict[int, list[dict]]:
    """Invert a list of per-issue link records ({issue, pain, candidates}) into the
    PR → linked-issues map. Each candidate carries how the PR was matched
    ('explicit' | 'body-ref' | 'issue-ref' | 'subsystem'); downstream credits
    pain only for 'explicit'."""
    out: dict[int, list[dict]] = {}
    for link in links:
        for cand in link.get("candidates", []) or []:
            out.setdefault(int(cand["pr"]), []).append({
                "issue": link["issue"],
                "pain": link.get("pain"),
                "how": cand.get("how"),
            })
    return out


def _build_signals(*, existing_signals: dict | None, ci_override: str | None,
                   ci_failures_override: dict | None = None,
                   mergeable_override: bool | None = None,
                   diffstat_override: dict | None = None,
                   has_tests_override: bool | None = None,
                   head: str | None = None) -> dict | None:
    """The PR's signals section for an upsert at `head`, or None when there's
    nothing to write. Built when a refresh supplied a live override: a copy of
    the PR's existing signals with those facts overlaid. Existing facts are
    carried only when they were stamped at `head`, since the section is
    restamped there. `ci_failures` is written with `ci`, and removed when the
    caller has no failure facts for that verdict."""
    has_override = (ci_override is not None or mergeable_override is not None
                    or diffstat_override is not None
                    or has_tests_override is not None)
    if not has_override:
        return None
    sig = dict(existing_signals or {})
    if sig.get("against_head_sha") != head:
        for key in ("ci", "ci_failures", "mergeable", "diffstat", "has_tests"):
            sig.pop(key, None)
    if ci_override is not None:
        sig["ci"] = ci_override
        if ci_failures_override is None:
            sig.pop("ci_failures", None)
        else:
            sig["ci_failures"] = ci_failures_override
    if mergeable_override is not None:
        sig["mergeable"] = mergeable_override
    if diffstat_override is not None:
        sig["diffstat"] = diffstat_override
    if has_tests_override is not None:
        sig["has_tests"] = has_tests_override
    return sig


def _diffstat_from_gh(gh_pr: dict) -> dict | None:
    """The REST PR's exact aggregate diffstat, or None when incomplete."""
    values = (gh_pr.get("additions"), gh_pr.get("deletions"), gh_pr.get("changed_files"))
    if not all(isinstance(v, int) and not isinstance(v, bool) for v in values):
        return None
    return {"additions": values[0], "deletions": values[1], "changed_files": values[2]}


def needs_conversation(existing: Pr | None, head_sha: str | None,
                       live_updated_at: str | None) -> bool:
    """Whether the PR's conversation must be re-read: no stored reviews, a moved
    head, or GitHub's updatedAt past the one the stored section was read at."""
    if existing is None or existing.reviews is None:
        return True
    stored = existing.reviews
    if stored.get("against_head_sha") != head_sha:
        return True
    return stored.get("pr_updated_at") != live_updated_at


def stage_reviews(existing: Pr | None, feed: PrFeed, head_sha: str | None) -> dict:
    """The PR's `reviews` section from its feed: every registry reviewer's entry,
    plus the updatedAt the conversation was read at."""
    previous = existing.reviews if existing is not None else None
    entries = reviewers.parse_all(feed, head_sha, previous)
    return {**entries, "pr_updated_at": feed.updated_at}


def _stage_pr(store: Store, gh_pr: dict, existing: Pr | None,
              issues: list[dict] | None = None, *,
              ci_override: str | None = None,
              ci_failures_override: dict | None = None,
              mergeable_override: bool | None = None,
              diffstat_override: dict | None = None,
              has_tests_override: bool | None = None,
              reviews_override: dict | None = None) -> Pr:
    """Merge GitHub facts into a new or existing PR without writing it."""
    n = int(gh_pr["number"])
    meta = meta_from_gh(gh_pr)
    if meta["maintainer_can_modify"] is None and existing is not None:
        meta["maintainer_can_modify"] = existing.maintainer_can_modify
    sig = _build_signals(
        existing_signals=existing.signals if existing is not None else None,
        ci_override=ci_override, ci_failures_override=ci_failures_override,
        mergeable_override=mergeable_override,
        diffstat_override=diffstat_override, has_tests_override=has_tests_override,
        head=meta.get("head_sha"))
    drift = drift_from_signals(sig) if sig is not None else None
    pr = existing if existing is not None else model.Pr(store, {"pr": n})
    pr.stage_facts(meta, signals=sig, drift=drift, issues=issues, reviews=reviews_override)
    return pr


def upsert_pr(store: Store, gh_pr: dict,
              issues: list[dict] | None = None,
              *, ci_override: str | None = None,
              ci_failures_override: dict | None = None,
              mergeable_override: bool | None = None,
              diffstat_override: dict | None = None,
              has_tests_override: bool | None = None,
              reviews_override: dict | None = None) -> Pr:
    """Upsert one PR's meta (+signals/drift/issues/reviews). Returns the Pr.
    `ci_override` is GitHub's authoritative CI verdict when the caller has
    fetched one (the single-PR refresh path). `reviews_override` is the parsed
    reviewer section for the fetched head. The diff overrides are derived
    together from the fetched head and prevent old-head values from inheriting
    its section stamp."""
    existing = store.load_pr(int(gh_pr["number"]))
    pr = _stage_pr(
        store, gh_pr, existing, issues,
        ci_override=ci_override, ci_failures_override=ci_failures_override,
        mergeable_override=mergeable_override,
        diffstat_override=diffstat_override, has_tests_override=has_tests_override,
        reviews_override=reviews_override)
    store.save_pr(pr)
    return pr


def refresh_prs(store: Store, numbers: list[int]) -> list[dict]:
    """Refresh specific PRs from live gh + issue links (used by the
    single-cluster re-run). Returns one {pr, moved, old_sha, new_sha} per PR.
    CI, every reviewer's feed, diffstat, and test presence are reconciled before
    the signals and reviews sections are stamped. A moved head auto-stales
    summary/analysis/security via the store's against_head_sha stamping — no
    explicit invalidation here."""
    out: list[dict] = []
    # The issue side of the links is read once for the whole batch, not per PR.
    index: IssueLinkIndex | None = None
    for n in numbers:
        n = int(n)
        before = store.load_pr(n)
        old_sha = before.head_sha if before else None
        gh_pr = fetch_pr(n)
        if gh_pr is None:
            raise RuntimeError(f"gh api pulls/{n} failed or returned no PR")
        if index is None:
            index = issue_link_index()
        issue_links = load_issue_links(prs=[gh_pr], index=index)
        # GitHub is the source of truth for CI and reviewer feedback: the feed
        # carries this exact head's check runs and the PR's conversation, so a
        # stale 'failing' can't false-block and every bot's verdict is current.
        head_sha = (gh_pr.get("head") or {}).get("sha")
        feed = review_fetch.fetch_feeds([n]).get(n)
        ci_failures = None
        if feed is not None:
            ci = ci_signal.verdict(feed.check_runs, feed.statuses, required=feed.required,
                                   awaiting_approval=feed.awaiting_approval)
            ci_failures = ci_signal.failure_facts(feed.check_runs, feed.statuses,
                                                  feed.body_edited_at)
        else:
            ci = "unknown"
        raw_mergeable = gh_pr.get("mergeable")
        mergeable = raw_mergeable if isinstance(raw_mergeable, bool) else None
        diffstat = _diffstat_from_gh(gh_pr)
        has_tests = None
        if head_sha:
            # Targeted refreshes already need this exact diff for their
            # summarize/analyze tail. Derive the signal before the atomic
            # signals write so the section's new head stamp is truthful.
            from pipeline import diff_cache
            paths = diff_cache.fetch_diff_paths(n, head_sha, store=store)
            if paths is not None:
                has_tests = diffpaths.has_tests(paths)
        reviews = stage_reviews(before, feed, head_sha) if feed is not None else None
        rec = upsert_pr(store, gh_pr, issue_links.get(n, []),
                        ci_override=ci, ci_failures_override=ci_failures,
                        mergeable_override=mergeable,
                        diffstat_override=diffstat, has_tests_override=has_tests,
                        reviews_override=reviews)
        new_sha = rec.head_sha
        out.append({"pr": n, "moved": old_sha != new_sha,
                    "old_sha": old_sha, "new_sha": new_sha})
    return out


# ---------------------------------------------------------------------------
# Network helpers (thin, untested)
# ---------------------------------------------------------------------------
def fetch_open_prs(max_n: int | None = None) -> list[dict]:
    """All open PRs via gh (read-only, the operator's local gh login). Paginated REST."""
    out: list[dict] = []
    page = 1
    while True:
        res = subprocess.run(
            ["gh", "api", f"repos/{settings.repo()}/pulls?state=open&per_page=100&page={page}"],
            capture_output=True, text=True, timeout=120, env=operator_env())
        if res.returncode != 0:
            raise RuntimeError(f"gh api failed: {res.stderr.strip()[:300]}")
        batch = json.loads(res.stdout)
        out.extend(batch)
        print(f"  page {page}: {len(batch)} PRs (total {len(out)})", flush=True)
        if len(batch) < 100 or (max_n and len(out) >= max_n):
            break
        page += 1
    return out[:max_n] if max_n else out


class IssueLinkIndex(NamedTuple):
    """The issue store's side of PR ↔ issue linking: each issue's cluster pain
    (None when unclustered), keyed by every issue number, and its stored
    candidate PRs inverted into PR → linked issues."""
    pain: dict[int, float | None]
    by_pr: dict[int, list[dict]]


def issue_link_index(iss_store: IssueStore | None = None) -> IssueLinkIndex:
    """Read the issue store's side of the links: every issue's cluster and
    candidate PRs (projected server-side, `IssueStore.link_rows`) and the
    clusters' pain."""
    from issue_triage.issue_store import IssueStore
    st = iss_store or IssueStore()
    pain_by_cluster = {cid: cl.pain for cid, cl in st.all_issue_clusters().items()}
    rows = st.link_rows()
    pain = {n: pain_by_cluster.get(cid) if cid is not None else None
            for n, (cid, _) in rows.items()}
    by_pr = issues_by_pr([{"issue": n, "pain": pain[n], "candidates": cands}
                          for n, (_, cands) in rows.items() if cands])
    return IssueLinkIndex(pain, by_pr)


def load_issue_links(iss_store: IssueStore | None = None,
                     prs: list[dict] | None = None,
                     index: IssueLinkIndex | None = None) -> dict[int, list[dict]]:
    """PR → linked issues, read from the SQL issue store. Each issue carries its
    candidate PRs (stamped by issue_ingest via set_links) and belongs to a cluster
    whose pain applies to it; invert that issue→PRs mapping into the PR→issues map
    the ingest attaches to each PR. When live PRs are supplied, their current
    bodies authoritatively refresh direct explicit/body-ref evidence. A caller
    linking PRs one at a time passes one `index` (`issue_link_index`) to all of
    them rather than re-reading the issue store each time."""
    idx = index or issue_link_index(iss_store)
    issue_pain = idx.pain
    out = dict(idx.by_pr)

    # The issue store's candidate snapshot is refreshed when the issue changes,
    # but a newly opened or newly edited PR must not wait for that unrelated
    # event. Parse the live PR bodies too, validate #N against the issue corpus,
    # and overlay stronger direct evidence over a weak subsystem match.
    from issue_triage import link_prs
    for pr in prs or []:
        n = int(pr["number"])
        by_issue = {entry["issue"]: entry for entry in out.get(n, [])
                    if entry.get("how") not in ("explicit", "body-ref")}
        refs = link_prs.classify_issue_refs(pr.get("body"))
        for issue_n in sorted(refs.keys() & issue_pain.keys()):
            how = refs[issue_n]
            by_issue[issue_n] = {"issue": issue_n, "pain": issue_pain[issue_n], "how": how}
        if by_issue:
            out[n] = list(by_issue.values())
        else:
            out.pop(n, None)
    return out


def fetch_updated_prs(since: str) -> list[dict]:
    """Every PR, open or not, GitHub reports updated at or after `since` (ISO),
    newest first: the REST listing sorted by update time, read a page at a
    time until a page reaches back past `since`."""
    out: list[dict] = []
    page = 1
    while True:
        batch = gh_list(f"repos/{settings.repo()}/pulls?state=all&sort=updated"
                        f"&direction=desc&per_page=100&page={page}")
        if batch is None:
            raise RuntimeError(f"gh api pulls (page {page}) failed")
        out.extend(pr for pr in batch if str(pr.get("updated_at") or "") >= since)
        if len(batch) < 100 or str(batch[-1].get("updated_at") or "") < since:
            return out
        page += 1


class Changed(NamedTuple):
    upsert: list[dict]
    closed: list[dict]


def select_changed(listed: list[dict], stored: dict[int, Pr]) -> Changed:
    """Split a GitHub listing against the store, in listing order: an open PR
    the store lacks, holds at another head, or holds as not open goes to
    `upsert`; a closed or merged PR the store holds open goes to `closed`."""
    upsert: list[dict] = []
    closed: list[dict] = []
    for gh_pr in listed:
        rec = stored.get(int(gh_pr["number"]))
        if gh_pr.get("state") == "open":
            head = (gh_pr.get("head") or {}).get("sha")
            if rec is None or rec.head_sha != head or rec.state != "open":
                upsert.append(gh_pr)
        elif rec is not None and rec.state == "open":
            closed.append(gh_pr)
    return Changed(upsert, closed)


def upsert_listed(store: Store, gh_prs: list[dict]) -> _UpsertStats:
    """Upsert these open PRs from a listing, with their issue links, live CI
    and reviewer facts — what `--new` does for its new arrivals."""
    issue_links = load_issue_links(prs=gh_prs)
    budget = ReadBudget()
    live, _ = live_prs.fetch([int(pr["number"]) for pr in gh_prs],
                             budget=budget, retry_waits=RATE_LIMIT_BACKOFF)
    existing = {int(pr["number"]): rec for pr in gh_prs
                if (rec := store.load_pr(int(pr["number"]))) is not None}
    with store.batch():
        return _upsert_all(store, gh_prs, issue_links, existing, live_facts=live, budget=budget)


def record_closed(store: Store, gh_prs: list[dict]) -> int:
    """Record each listed PR's closed or merged state on its stored record.
    Returns how many were recorded."""
    recorded = 0
    for gh_pr in gh_prs:
        rec = store.load_pr(int(gh_pr["number"]))
        if rec is not None:
            rec.set_meta(meta_from_gh(gh_pr))
            recorded += 1
    return recorded


def _parse_pr_ids(spec: str) -> set[int]:
    """Parse a comma-separated `--prs` spec into a set of PR numbers."""
    return {int(p) for p in spec.split(",") if p.strip()}


def _select_new_prs(gh_prs: list[dict], existing_ids: set[int]) -> list[dict]:
    """Open PRs that are absent from the store."""
    return [pr for pr in gh_prs if int(pr["number"]) not in existing_ids]


def _upsert_all(store: Store, prs: list[dict], issue_links: dict[int, list[dict]],
                existing_prs: dict[int, Pr], *,
                live_facts: dict[int, dict] | None = None, budget: ReadBudget | None = None,
                batch_size: int = _UPSERT_BATCH_SIZE) -> _UpsertStats:
    """Stage and bulk-upsert `prs`, returning counts plus their open IDs.

    `existing_prs` is the caller's corpus snapshot. Each committed chunk stays
    durable if a long ingest is interrupted.
    """
    staged: list[Pr] = []
    drafts = 0
    open_ids: set[int] = set()
    facts = live_facts or {}
    # A PR's conversation is re-read only when it moved past the stored reviews
    # section; every other PR's reviewers see just the head's check runs, which
    # the live facts already carry.
    conv_numbers = [int(gh_pr["number"]) for gh_pr in prs
                    if needs_conversation(existing_prs.get(int(gh_pr["number"])),
                                          (gh_pr.get("head") or {}).get("sha"),
                                          (facts.get(int(gh_pr["number"])) or {}).get("updated_at"))]
    if prs:
        progress.say(f"{len(conv_numbers):,} of {len(prs):,} PRs are new or updated since "
                     "their reviews and comments were last read")
    feeds = (review_fetch.fetch_feeds(conv_numbers, budget=budget, retry_waits=RATE_LIMIT_BACKOFF)
             if conv_numbers and not (budget and budget.rate_limited) else {})
    # Only a conversation we read can advance its freshness stamp.
    unread = set(conv_numbers).difference(feeds)
    staging = progress.Progress("staging", len(prs), "PRs", one="PR")
    for gh_pr in prs:
        n = int(gh_pr["number"])
        live = facts.get(n) or {}
        head_sha = (gh_pr.get("head") or {}).get("sha")
        current = live if live.get("head") == head_sha else {}
        live_mergeable = _LIVE_MERGEABLE.get(current.get("mergeable") or "")
        existing = existing_prs.get(n)
        feed = feeds.get(n)
        if feed is None and n not in unread and "check_runs" in current:
            feed = PrFeed(pr=n, head_sha=head_sha, updated_at=current.get("updated_at"),
                          check_runs=current.get("check_runs") or [],
                          statuses=current.get("statuses") or [], conversation=False)
        reviews = stage_reviews(existing, feed, head_sha) if feed is not None else None
        if isinstance(live.get("maintainer_can_modify"), bool):
            gh_pr = {**gh_pr, "maintainer_can_modify": live["maintainer_can_modify"]}
        rec = _stage_pr(
            store, gh_pr, existing, issue_links.get(n, []),
            ci_override=current.get("ci"), ci_failures_override=current.get("ci_failures"),
            mergeable_override=live_mergeable,
            diffstat_override=current.get("diffstat"),
            has_tests_override=current.get("has_tests"),
            reviews_override=reviews)
        staged.append(rec)
        open_ids.add(n)
        if rec.draft:
            drafts += 1
        staging.advance()
    staging.finish(f"{drafts:,} drafts")

    saving = progress.Progress("saving", len(staged), "PRs to the store",
                               one="PR to the store")
    for start in range(0, len(staged), batch_size):
        chunk = staged[start:start + batch_size]
        store.save_prs_many(chunk)
        saving.advance(len(chunk))
    saving.finish()

    return {"upserted": len(staged), "drafts": drafts, "open_ids": open_ids, "staged": staged}


def _targeted_ingest(store: Store, args: argparse.Namespace, started: str) -> int:
    """Upsert only new (`--new`) or named (`--prs`) PRs, without reconciling
    closed-PR state across the full store."""
    if args.prs:
        requested = sorted(_parse_pr_ids(args.prs))
        if args.new:
            existing_ids = store.pr_ids()
            requested = [n for n in requested if n not in existing_ids]
        print(f"refreshing {len(requested)} requested PRs…", flush=True)
        refreshed = refresh_prs(store, requested)
        drafts = sum(1 for n in requested
                     if (pr := store.load_pr(n)) is not None and pr.draft)
        stats = {"targeted": len(requested), "upserted": len(refreshed), "drafts": drafts}
        mode = "new" if args.new else "prs"
        store.append_run({"phase": f"ingest:{mode}", "started": started,
                          "finished": _now(), "stats": stats})
        print(f"done: {stats}")
        return 0

    print("fetching open PRs…", flush=True)
    gh_prs = fetch_open_prs(args.max)
    print("loading every stored PR to find the new arrivals…", flush=True)
    existing_prs = store.all_prs()
    targets = _select_new_prs(gh_prs, set(existing_prs))
    print("loading issue links from the issue store…", flush=True)
    issue_links = load_issue_links(prs=targets)
    print(f"open PRs: {len(gh_prs)} | targeting: {len(targets)}")
    budget = ReadBudget()
    live, _ = live_prs.fetch([int(pr["number"]) for pr in targets],
                              budget=budget, retry_waits=RATE_LIMIT_BACKOFF)
    with store.batch():
        counts = _upsert_all(store, targets, issue_links, existing_prs, live_facts=live, budget=budget)
    upserted, drafts = counts["upserted"], counts["drafts"]

    stats = {"open_fetched": len(gh_prs), "targeted": len(targets),
             "upserted": upserted, "drafts": drafts,
             "rate_limited": budget.rate_limited,
             "live_facts_fetched": len(live), "live_facts_missing": len(targets) - len(live)}
    store.append_run({"phase": "ingest:new", "started": started,
                      "finished": _now(), "stats": stats})
    print(f"done: {stats}")
    return 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--store", default=None, help="store root override (tests)")
    ap.add_argument("--max", type=int, default=None, help="cap PRs fetched (smoke runs)")
    ap.add_argument("--new", action="store_true",
                    help="upsert only open PRs not already in the store (new arrivals); "
                         "reuses the cheap bulk fetch, skips the closed-state sweep")
    ap.add_argument("--prs", default=None,
                    help="refresh only these comma-separated PR numbers directly, including "
                         "live CI and reviewer signals; skips the closed-state sweep")
    ap.add_argument("--skip-issues", action="store_true",
                    help="skip the issue ingest (issue_triage/issue_ingest.py) that a "
                         "full ingest chains after the PR sweep, so one refresh covers "
                         "both corpora")
    args = ap.parse_args(argv)

    store = Store(args.store) if args.store else Store()
    started = _now()

    if args.new or args.prs:
        return _targeted_ingest(store, args, started)

    print("fetching open PRs…", flush=True)
    gh_prs = fetch_open_prs(args.max)
    numbers = [int(pr["number"]) for pr in gh_prs]
    print("loading the stored open and listed PRs to probe the fetch against…", flush=True)
    stored, watermark = store.reconciled_prs(numbers)
    budget = ReadBudget()
    live, _ = live_prs.fetch(numbers, stored=stored, budget=budget, retry_waits=RATE_LIMIT_BACKOFF)
    print("loading issue links from the issue store…", flush=True)
    issue_links = load_issue_links(prs=gh_prs)
    print(f"open PRs: {len(gh_prs)} | PRs with issue links: {len(issue_links)}")

    transitions = 0
    with store.batch():
        # A bulk save replaces whole rows, so the rows written during the fetch
        # are re-read before staging onto them.
        existing_prs = {**stored, **store.prs_since(watermark)[0]}
        counts = _upsert_all(store, gh_prs, issue_links, existing_prs, live_facts=live, budget=budget)
        upserted, drafts, open_now = counts["upserted"], counts["drafts"], counts["open_ids"]
        staged_ids = {p.number for p in counts["staged"]}
        corpus = counts["staged"] + [p for n, p in existing_prs.items() if n not in staged_ids]
        print("recording each automated reviewer's latest activity…", flush=True)
        store.save_reviewers(reviewers.seen_summary(corpus))

        # PRs in the store that are no longer in the open list → closed or merged;
        # refresh their meta so state transitions are recorded. The pre-upsert
        # snapshot is also the closure-candidate corpus.
        if budget.rate_limited:
            progress.say("GitHub rate limit reached. Skipping the closed PR check and issue ingest.")
        departed = [] if budget.rate_limited else [
            (n, rec) for n, rec in existing_prs.items() if n not in open_now and rec.state == "open"]
        sweep = progress.Progress("checking", len(departed), "stored PRs that left the open list",
                                  one="stored PR that left the open list")
        still_open: list[dict] = []
        for n, rec in departed:
            gh_pr = fetch_pr(n)
            if gh_pr is not None:
                rec.set_meta(meta_from_gh(gh_pr))
                transitions += 1
                if rec.state == "open":
                    still_open.append(gh_pr)
            sweep.advance()
        unreachable = len(departed) - transitions
        sweep.finish(f"{transitions:,} refreshed"
                     + (f", {unreachable:,} unreachable" if unreachable else ""))

    stats = {"open_fetched": len(gh_prs), "upserted": upserted,
             "drafts": drafts, "state_transitions": transitions,
             "rate_limited": budget.rate_limited,
             "live_facts_fetched": len(live), "live_facts_missing": len(gh_prs) - len(live)}
    store.append_run({"phase": "ingest", "started": started, "finished": _now(), "stats": stats})
    print(f"done: {stats}")

    # A full ingest refreshes both corpora: chain the issue ingest (its own run
    # ledger entry, its own store rows) so issue state can't silently drift while
    # PRs stay fresh (#412). Targeted modes (--new/--prs) return above.
    if not args.skip_issues and not budget.rate_limited:
        print("running issue ingest…", flush=True)
        from issue_triage import issue_ingest
        # The listing is the open corpus only when uncapped and every stored-open
        # PR it missed was read back.
        complete = not args.max and not unreachable
        issue_ingest.main([], open_prs=[open_link_row(pr) for pr in gh_prs + still_open]
                          if complete else None)
    return 0


if __name__ == "__main__":
    sys.exit(main())
