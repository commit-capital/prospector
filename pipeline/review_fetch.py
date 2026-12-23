"""GitHub's on-PR bot feed: every review, review thread, issue comment and head
check run, fetched for a batch of PRs in one GraphQL call each and handed to
`pipeline.reviewers` to parse per bot."""
from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass, field

from pipeline import ci_signal, progress, settings
from pipeline.gh import RateLimited, ReadBudget, complete_pr_checks, gh_graphql, required_checks

_log = logging.getLogger(__name__)


@dataclass
class PrFeed:
    """One PR's raw bot-relevant activity. `conversation` is False when only the
    head's check runs were fetched (the PR's conversation is unchanged since the
    stored entry) — adapters then keep the stored conversation fields."""
    pr: int
    head_sha: str | None
    updated_at: str | None
    reviews: list[dict] = field(default_factory=list)     # {id, login, association, state, commit, body, at, url}
    threads: list[dict] = field(default_factory=list)     # {id, login, association, path, line, body, commit, original_commit, resolved, outdated, at, url}
    comments: list[dict] = field(default_factory=list)    # {id, login, association, body, at, updated_at, url}
    check_runs: list[dict] = field(default_factory=list)  # {app, name, status, conclusion, started_at, title, summary, url}
    statuses: list[dict] = field(default_factory=list)    # {context, state}
    required: list[str] | None = field(default_factory=list)  # contexts the base branch requires; None unread
    awaiting_approval: bool = False                       # a head workflow run waits on approval
    body_edited_at: str | None = None                     # the description's last edit
    conversation: bool = True


CHUNK_SIZE = 10

_FIELDS = (
    "number headRefOid updatedAt "
    "reviews(last: 40) { nodes { databaseId author { login __typename } authorAssociation "
    "state commit { oid } body submittedAt url } } "
    "reviewThreads(last: 100) { nodes { isResolved isOutdated comments(first: 1) { nodes { "
    "databaseId author { login } authorAssociation body path line originalLine commit { oid } "
    "originalCommit { oid } createdAt updatedAt url } } } } "
    "comments(last: 40) { nodes { databaseId author { login __typename } authorAssociation "
    "body createdAt updatedAt url } } "
    + ci_signal.PR_FIELDS)


def feed_query(numbers: list[int]) -> str:
    aliases = " ".join(f"p{i}: pullRequest(number: {int(n)}) {{ {_FIELDS} }}"
                       for i, n in enumerate(numbers))
    return (f'query {{ repository(owner: "{settings.repo_owner()}", '
            f'name: "{settings.repo_name()}") {{ {aliases} }} }}')


def _login(node: dict | None) -> str | None:
    return ((node or {}).get("author") or {}).get("login")


def feed_from_node(n: int, node: dict) -> PrFeed:
    """One PR's GraphQL node → its feed."""
    reviews = [{"id": r.get("databaseId"), "login": _login(r),
                "association": r.get("authorAssociation"), "state": r.get("state"),
                "commit": (r.get("commit") or {}).get("oid"), "body": r.get("body"),
                "at": r.get("submittedAt"), "url": r.get("url")}
               for r in ((node.get("reviews") or {}).get("nodes") or []) if isinstance(r, dict)]
    threads: list[dict] = []
    for t in ((node.get("reviewThreads") or {}).get("nodes") or []):
        if not isinstance(t, dict):
            continue
        firsts = ((t.get("comments") or {}).get("nodes") or [None])
        first = firsts[0] if firsts else None
        if not isinstance(first, dict):
            continue
        threads.append({"id": first.get("databaseId"), "login": _login(first),
                        "association": first.get("authorAssociation"),
                        "path": first.get("path"),
                        "line": first.get("line") or first.get("originalLine"),
                        "body": first.get("body"),
                        "commit": (first.get("commit") or {}).get("oid"),
                        "original_commit": (first.get("originalCommit") or {}).get("oid"),
                        "resolved": bool(t.get("isResolved")), "outdated": bool(t.get("isOutdated")),
                        "at": first.get("createdAt"), "url": first.get("url")})
    comments = [{"id": c.get("databaseId"), "login": _login(c),
                 "association": c.get("authorAssociation"), "body": c.get("body"),
                 "at": c.get("createdAt"), "updated_at": c.get("updatedAt"), "url": c.get("url")}
                for c in ((node.get("comments") or {}).get("nodes") or []) if isinstance(c, dict)]
    runs, statuses = ci_signal.from_graphql_pr(node)
    return PrFeed(pr=int(n), head_sha=node.get("headRefOid"), updated_at=node.get("updatedAt"),
                  reviews=reviews, threads=threads, comments=comments, check_runs=runs,
                  statuses=statuses, awaiting_approval=ci_signal.awaiting_approval(node),
                  body_edited_at=node.get("lastEditedAt"), conversation=True)


def fetch_feeds(numbers: list[int], *, budget: ReadBudget | None = None,
                retry_waits: Sequence[float] = ()) -> dict[int, PrFeed]:
    """Feeds for `numbers`, keyed by PR. A PR missing from the result failed to
    fetch (transient) and keeps its stored entry."""
    out: dict[int, PrFeed] = {}
    required_by_base: dict[str, list[str] | None] = {}
    # Reported only in a job, and only across several requests: the app server
    # makes this fetch for its own reads.
    report = (progress.Progress("fetching reviews and comments for", len(numbers), "PRs")
              if progress.enabled() and len(numbers) > CHUNK_SIZE else None)
    try:
        for i in range(0, len(numbers), CHUNK_SIZE):
            chunk = [int(n) for n in numbers[i:i + CHUNK_SIZE]]
            payload = gh_graphql(feed_query(chunk), timeout=120,
                                 retry_waits=retry_waits, raise_on_rate_limit=True)
            if report is not None:
                report.advance(len(chunk))
            if payload is None:
                _log.warning("review feed fetch failed for PRs %s-%s", chunk[0], chunk[-1])
                continue
            repo = (payload.get("data") or {}).get("repository") or {}
            for j, n in enumerate(chunk):
                node = repo.get(f"p{j}")
                if isinstance(node, dict):
                    complete = complete_pr_checks(node, retry_waits=retry_waits)
                    feed = feed_from_node(n, node)
                    feed.required = (required_checks(node.get("baseRefName"), required_by_base,
                                                     retry_waits=retry_waits) if complete else None)
                    out[n] = feed
    except RateLimited as exc:
        if budget is not None:
            budget.rate_limited = True
        _log.warning("review feed fetch stopped: GitHub rate limit (%s)", exc)
    if report is not None:
        missing = len(numbers) - len(out)
        report.finish(f"{len(out):,} read" + (f", {missing:,} missing" if missing else ""))
    return out
