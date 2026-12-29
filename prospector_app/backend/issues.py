"""GitHub Issues, folded into the app (#192).

A read-only projection over the issue store (issue_triage/store/): the migrated
issues, their dedup clusters, pain, repro grades, and the issue<->PR links.
Assembles the rows + the curated close-as-dup worklist the Issues view shows, and
cross-links each issue to the PRs that may address it through
issue_links.linked_prs over the stored links and an index of the app's PR
snapshot.

Writes (close-as-dup) go through the app executor as the configured bot, gated by
issue_gates.close_dup_eligibility (via close_dup_gate) and logged like every other
upstream write (executor.close_issue).
"""
from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from issue_triage import feature_screen, fix_review
from issue_triage import issue_display
from issue_triage import issue_links
from issue_triage import issue_model
from issue_triage import pr_index
from issue_triage import fix_choice, fixability, trust_boundary
from pipeline import gates
from pipeline import gh
from pipeline import settings
from pipeline import profile
from pipeline import storekit
from prospector_app.backend import author_returns
from prospector_app.backend import data
from prospector_app.backend import issue_data
from prospector_app.backend.filters import num_cmp

if TYPE_CHECKING:
    from issue_triage.issue_model import Issue, IssueCluster

_log = logging.getLogger(__name__)

# The issue store root. None resolves the shared store (TRIAGE_STORE_URL), the
# same source the rest of the app reads; tests override it with a seeded tmp
# path, which an explicit root maps to a local SQLite file.
STORE_ROOT: Path | None = None
_synced_store_root: Path | None = None


def _store():
    _sync_store_root()
    return issue_data.store()


def cached_issues() -> dict[int, Issue]:
    """Every issue in the store from the app's cached light snapshot
    (candidate PR links and mockups omitted) — for whole-store scans that need
    neither."""
    _sync_store_root()
    return issue_data.issues()


def cached_runs() -> list[storekit.RunRecord]:
    """The issue pipeline's runs ledger, oldest first, from the app's
    cached snapshot."""
    _sync_store_root()
    return issue_data.runs()


def _sync_store_root() -> None:
    global _synced_store_root, _dup_groups_cache
    normalized = Path(STORE_ROOT) if STORE_ROOT is not None else None
    if normalized != _synced_store_root:
        issue_data.set_store_root(normalized)
        _dup_groups_cache = None
        _synced_store_root = normalized


def reflect_issue_state(n: int, state: str, state_reason: str | None = None) -> None:
    """Record our own issue state change and its reason into the shared issue store
    and mark this app's snapshot stale, so the next read of the Issues view or
    close-as-dup worklist reflects it. The issue-side analog of the PR executor's
    _reflect_state. A no-op when the issue has no store row."""
    try:
        rec = _store().edit_issue(int(n))
    except KeyError:
        rec = None
    if rec is not None:
        rec.record_live_state(state, state_reason)
    issue_data.mark_stale()


def issue_state(n: int) -> str | None:
    """The issue's last-known state in our store (``open``/``closed``), or None
    when we have no row for it."""
    iss = _store().load_issue(int(n))
    return iss.state if iss is not None else None


def issue_states(numbers: list[int]) -> dict[int, tuple[str, str | None]]:
    """Each stored issue's `(state, state_reason)` among `numbers`, read in one
    projected query; an issue with no row is absent."""
    if not numbers:
        return {}
    return {row["issue"]: (row["state"], row["state_reason"])
            for row, _ in _store().issue_rows([], numbers=numbers)}


def _store_pr_states() -> tuple[dict[int, str], bool]:
    """PR number -> state (open/merged/closed) for every PR in the app's PR
    store, plus True while that snapshot is still cold-loading — the load runs
    on a background thread and the states come back empty in the meantime, so
    an issues read never pins a request thread on the full PR corpus. The store
    keeps merged/closed PRs it once saw open, so most resolve here;
    a candidate PR is absent only when it merged/closed before any ingest captured
    it open, and its /api/prs/{n} detail would then 404. The one seam tests stub to
    stay off the real PR snapshot."""
    if data.snapshot_loading():
        return {}, True
    return {n: pr.state for n, pr in data.prs().items() if pr.state}, False


_STATE_TTL = 300.0
_STATE_BATCH = 100
_pr_state_cache: dict[int, tuple[float, str]] = {}


def _live_pr_states(numbers: list[int]) -> dict[int, str]:
    """open/merged/closed for each PR via batched GraphQL reads (operator gh login —
    a read), TTL-cached in-process. Resolves the real state of candidate PRs the store
    doesn't have (they resolved before ingest saw them open), so the Issues view can
    label a merged fixer as merged instead of guessing. Chunked so a single bad number
    or a node-limit error fails only its own batch, not every PR on the tab; a PR that
    can't be resolved is simply omitted."""
    now = time.time()
    # Each entry is read once: a concurrent gate may evict it at any moment.
    states: dict[int, str] = {}
    want: list[int] = []
    for n in sorted(set(numbers)):
        hit = _pr_state_cache.get(n)
        if hit:
            states[n] = hit[1]
        if not hit or now - hit[0] >= _STATE_TTL:
            want.append(n)
    for i in range(0, len(want), _STATE_BATCH):
        batch = want[i:i + _STATE_BATCH]
        fields = " ".join(f"p{n}: pullRequest(number: {n}) {{ state }}" for n in batch)
        query = (f'query {{ repository(owner: "{settings.repo_owner()}", '
                 f'name: "{settings.repo_name()}") {{ {fields} }} }}')
        body = gh.gh_graphql(query, timeout=20) or {}
        repo = (body.get("data") or {}).get("repository") or {}
        for n in batch:
            node = repo.get(f"p{n}")
            if node and node.get("state"):
                states[n] = node["state"].lower()
                _pr_state_cache[n] = (now, states[n])
    return states


# Within one evidence kind — issue_links.HOW_RANK orders those, explicit and
# GitHub's own closing reference leading — a merged PR (likely resolved) sorts
# first, a closed (abandoned) one next, open/unknown last. Ties break by PR
# number.
_STATE_RANK = {"merged": 0, "closed": 1}

# The link kinds that claim the PR fixes the issue, so close-as-fixed can act on
# them: the PR body's own Fixes/Closes/Resolves, GitHub's closing reference, and
# a merged fixer the already-fixed detector attributed by symptom.
_FIXER_KINDS = ("explicit", "github", "fix-found")

_pr_links_cache: tuple[int, dict[int, list[pr_index.PrLink]]] | None = None


def _pr_links() -> dict[int, list[pr_index.PrLink]] | None:
    """Issue number -> the PRs whose own bodies link it, inverted from the app's
    PR snapshot and cached on that snapshot's generation — the snapshot's
    identity. None while the snapshot cold-loads: the accessor takes any list as
    authoritative, so the stored links stand until the index is real."""
    global _pr_links_cache
    if data.snapshot_loading():
        return None
    generation = data.generation()
    if _pr_links_cache is None or _pr_links_cache[0] != generation:
        _pr_links_cache = (generation, pr_index.build(data.prs().values()))
    return _pr_links_cache[1]


def _links_for(iss: Issue) -> list[dict]:
    """The issue's linked PRs, one entry per PR under its strongest evidence,
    read through the ONE accessor over its stored links and the PR index."""
    index = _pr_links()
    return issue_links.linked_prs(iss, None if index is None else index.get(iss.number, []))


def _link_state(cand: dict, store_states: dict[int, str]) -> str | None:
    """A link's PR state: the app's PR snapshot, else what the link's own source
    knows — GitHub's closing reference carries the state of a PR no ingest has
    captured. That fallback state is the one the issue ingest saw, and it moves
    only when the issue's own facts do, so a referenced PR that merged since
    reads open until the next ingest of that issue."""
    return store_states.get(cand["pr"], cand.get("state"))


def _ordered_links(links: list[dict], *, limit: int | None = None) -> list[dict]:
    """`links` ordered by evidence kind (issue_links.HOW_RANK) and then
    most-resolved first (merged, closed, then open/unknown). Trimming to `limit`
    happens after the sort, so a trim never drops the strongest fix evidence."""
    if limit == 0:
        return []
    return sorted(links, key=lambda c: (issue_links.how_rank(c),
                                        _STATE_RANK.get(c.get("state") or "", 2),
                                        c["pr"]))[:limit]


def _cluster_linked_prs(members: list[int], issues: dict[int, Issue],
                        store_states: dict[int, str],
                        live_states: dict[int, str] | None = None) -> list[dict]:
    """Union of linked PRs across every issue in the cluster, deduped by PR
    number, each stamped with its real `state` (open/merged/closed) and `in_store`,
    ordered by evidence kind (issue_links.HOW_RANK) and then most-resolved first.
    A subsystem match landing on a duplicate (not the canonical) is the common
    case, so a cluster's fixing PRs must be gathered across all members, not read
    off the canonical alone. The strongest evidence kind wins when members link
    the same PR differently."""
    by_pr: dict[int, dict] = {}
    for n in members:
        iss = issues.get(n)
        if not iss:
            continue
        for cand in _links_for(iss):
            existing = by_pr.get(cand["pr"])
            if existing is None or issue_links.how_rank(cand) < issue_links.how_rank(existing):
                by_pr[cand["pr"]] = cand
    terminal = {"merged", "closed"}
    # A terminal store state (merged/closed) is authoritative and needs no live
    # fetch; any other PR is resolved live, since a store snapshot marked 'open'
    # can lag an upstream merge.
    live = (live_states if live_states is not None
            else _live_pr_states([pr for pr in by_pr if store_states.get(pr) not in terminal]))

    def _state(cand: dict) -> str | None:
        stored = store_states.get(cand["pr"])
        if stored in terminal:
            return stored
        return live.get(cand["pr"]) or _link_state(cand, store_states)

    return _ordered_links([{**cand, "in_store": pr in store_states, "state": _state(cand)}
                           for pr, cand in by_pr.items()])


def _age_days(created_at: str | None) -> int | None:
    at = storekit.parse_ts(created_at)
    return None if at is None else (datetime.now(timezone.utc) - at).days


def _row(iss: Issue, clusters_by_id: dict[int, IssueCluster], store_states: dict[int, str] | None,
         *, link_limit: int | None = None, snapshot_loading: bool = False) -> dict:
    cid = iss.cluster_id
    cl = clusters_by_id.get(cid) if cid is not None else None
    members = cl.members if cl else [iss.number]
    canonical = cl.canonical if cl else iss.canonical
    # Each link's state is resolved once here, so the chip and the merged-fixer
    # count can never read the same link differently.
    links = _links_for(iss)
    fix = fix_review.fix_status(iss)
    if store_states is not None:
        links = [{**c, "in_store": c["pr"] in store_states,
                  "state": _link_state(c, store_states)} for c in links]
    return {
        "number": iss.number,
        "title": iss.title,
        "author": iss.author,
        # Author stats read the same PR snapshot, so they are withheld while it
        # cold-loads.
        "author_stats": None if snapshot_loading else data.author_stats(iss.author),
        "trusted_author": iss.author in profile.active().trusted_authors,
        "maintainer": gates.priority_author(iss.author, iss.author_association),
        "labels": iss.labels,
        "comments": iss.comments,
        "reactions": iss.reactions_total,
        "thumbs_up": iss.thumbs_up,
        "created_at": iss.created_at,
        "age_days": _age_days(iss.created_at),
        "updated_at": iss.updated_at,
        "state": iss.state,
        "url": iss.url or f"https://github.com/{settings.repo()}/issues/{iss.number}",
        "subsystem": iss.subsystem or (cl.subsystem if cl else None),
        "repro_grade": iss.repro_grade,
        "repro_score": iss.repro_score,
        "pain": cl.pain if cl else None,
        "cluster": cid,
        "cluster_size": len(members),
        "canonical": canonical,
        "is_dup": bool(canonical and iss.number != canonical and len(members) > 1),
        "duplicates": [m for m in members if m != iss.number],
        "disposition": iss.disposition,
        "fixed_by": iss.fixed_by if iss.disposition == "close-fixed" else None,
        "linked_prs": _ordered_links(links, limit=link_limit),
        "linked_pr_count": len(links),
        "referenced_pr_count": sum(1 for c in links if issue_links.referenced(c)),
        # Merged reference-backed fixers — the "likely fixed" signal the prs sort
        # leads with.
        "referenced_merged_count": 0 if store_states is None else sum(
            1 for c in links
            if issue_links.referenced(c) and c.get("state") == "merged"),
        "fix_status": fix[0] if fix else None,
        "fix_reason": fix[1] if fix else None,
        "fix_partial": fix_review.partial(iss) is not None,
        "status_line": fix_review.status_line(iss),
        "author_return": author_returns.latest(iss),
    }


def list_issues() -> tuple[list[dict], bool]:
    """Every issue in the store, enriched with its dedup cluster, pain, repro
    grade, and the PRs that may address it — plus whether the PR-state hydration
    of link chips and author stats is still pending behind the cold PR-snapshot
    load."""
    _sync_store_root()
    issues = issue_data.full_issues()
    clusters = issue_data.clusters()
    store_states, pr_states_loading = _store_pr_states()
    return ([_row(i, clusters, store_states, snapshot_loading=pr_states_loading)
             for i in issues.values()], pr_states_loading)


def get_issue(n: int) -> dict | None:
    """One issue's detail: its table row plus body, the full analysis section
    (disposition, gist, rationale, asks, canonical), its cluster's curated
    label, and its fix attempt — what the issue flyout renders. The issue is
    read from its own row, so it is current and costs one read. While the PR
    snapshot is still cold-loading, the linked-PR chips and author stats are
    served unhydrated."""
    _sync_store_root()
    i = issue_data.load_full_issues([int(n)]).get(int(n))
    if i is None:
        return None
    clusters = issue_data.clusters()
    store_states, pr_states_loading = _store_pr_states()
    row = _row(i, clusters, store_states, snapshot_loading=pr_states_loading)
    row["body"] = i.body
    row["display"] = issue_display.current(i)
    story = issue_display.current_story(i)
    broke = fix_review.machine_fault(i)
    row["story"] = {"text": story["text"]} if story else None
    row["prospector_fault"] = (
        {"text": broke, "certain": True} if broke
        else {"text": story["prospector_fault"], "certain": False}
        if story and story.get("prospector_fault") else None)
    # The effective verdict, matching row["disposition"]: a fix scan that routes to
    # a close supplies the rationale and the gist too.
    # A request-changes read off the triage alone leaves the issue unanalyzed.
    row["analysis"] = None if i.disposition is None or (
        i.disposition == "request-changes" and i.section("analysis") is None) else {
        "disposition": i.disposition,
        "gist": i.gist,
        "rationale": i.rationale,
        "asks": i.asks,
        "canonical": i.canonical,
        "fixed_by": i.fixed_by,
        "checked_at": i.rationale_checked_at,
    }
    fixer, canon = i.fixed_by, i.canonical
    row["fixed_comment"] = fixed_issue_comment(int(fixer)) if fixer else None
    row["dup_comment"] = dup_issue_comment(int(canon)) if canon else None
    row["obsolete_comment"] = (obsolete_issue_comment((i.fix_scan or {})["explanation"])
                               if i.disposition == "close-stale" else None)
    cl = clusters.get(i.cluster_id) if i.cluster_id else None
    row["cluster_label"] = (cl.curation or {}).get("label") if cl else None
    row["fix_request"] = i.fix_request
    row["fix_request_replaceable"] = fix_review.replaceable(i.fix_request)
    row["fix_run"] = i.fix_run
    row["fix_thread"] = i.fix_thread
    row["fix_followup"] = i.fix_followup
    row["fix_pr"] = fix_review.open_pr(i)
    row["fix_approved"] = fix_review.approval(i)
    row["fix_holds"] = trust_boundary.holds(i)
    row["fix_coverage"] = fix_review.coverage(i)
    row["fix_choice"] = i.fix_choice if fix_choice.chosen(i) is not None else None
    screen = feature_screen.current(i)
    row["feature_screen"] = (None if screen is None else
                             {**{k: v for k, v in screen.items() if k != "mockup"},
                              "has_mockup": bool(screen.get("mockup"))})
    row["feature_decision"] = i.feature_decision
    row["is_feature_request"] = feature_screen.is_feature_request(i)
    tri = i.fix_triage
    row["fix_closed"] = i.fix_public.get("closed")
    row["fix_triage"] = tri and {
        **{k: tri.get(k) for k in ("verdict", "kind", "gaps", "readings", "approach",
                                   "reason", "asked")},
        "current": fixability.current(i) is not None}
    return row


_SIZE_RANK = {"small": 0, "medium": 1, "large": 2}


_SCREEN_FIELDS = ("verdict", "why", "size", "precedents", "checked_at", "against_updated_at",
                  "schema_version")
_FEATURE_PATHS = [("meta", "content_updated_at"), ("feature_decision",),
                  *(("feature_screen", f) for f in _SCREEN_FIELDS)]


def feature_requests() -> dict:
    """The shortlist: open issues whose current screen says `consider` and that
    no maintainer has decided, smallest first, then newest screened. Reads only
    the projected screen fields of open issues, never a mockup."""
    rows: list[dict] = []
    for row, (content_at, decision, *fields, has_mockup) in _store().issue_rows(
            _FEATURE_PATHS, states=["open"], present=[("feature_screen", "mockup")]):
        screen = dict(zip(_SCREEN_FIELDS, fields))
        if screen["verdict"] != "consider" or decision is not None:
            continue
        n = row["issue"]
        view = issue_model.Issue(None, {"issue": n, "feature_screen": screen, "meta": {
            "updated_at": row["updated_at"], "content_updated_at": content_at}})
        if feature_screen.current(view) is None:
            continue
        rows.append({"issue": n, "title": row["title"],
                     "url": f"https://github.com/{settings.repo()}/issues/{n}",
                     "why": screen["why"], "size": screen["size"],
                     "precedents": screen["precedents"] or [], "has_mockup": has_mockup,
                     "screened_at": screen["checked_at"]})
    rows.sort(key=lambda r: r["screened_at"] or "", reverse=True)
    rows.sort(key=lambda r: _SIZE_RANK.get(r["size"], len(_SIZE_RANK)))
    return {"items": rows, "count": len(rows)}


def feature_mockup(n: int) -> str | None:
    """The current screen's mockup page for issue `n`, or None."""
    _sync_store_root()
    i = issue_data.load_full_issues([int(n)]).get(int(n))
    screen = feature_screen.current(i) if i is not None else None
    return (screen or {}).get("mockup") or None


_REPRO_RANK = {"A": 5, "B": 4, "C": 3, "D": 2, "E": 1, "F": 0}
# Most actionable first; unanalyzed issues have no rank and always sort last.
_DISP_RANK = {"close-disputed": -1, "link-pr": 0, "close-dup": 1, "close-fixed": 2,
              "close-stale": 3, "request-changes": 4, "request-repro": 5, "needs-human": 6}
_ISSUE_SORT_KEYS = {
    "number": lambda r: r["number"],
    "title": lambda r: (r["title"] or "").lower(),
    "author": lambda r: (r["author"] or "").lower(),
    "pain": lambda r: r["pain"],
    "repro": lambda r: _REPRO_RANK.get(r["repro_grade"] or ""),
    "dups": lambda r: len(r["duplicates"]),
    # Fix evidence first: merged referenced fixers, then referenced PRs, then volume.
    "prs": lambda r: (r["referenced_merged_count"], r["referenced_pr_count"], r["linked_pr_count"]),
    "disposition": lambda r: _DISP_RANK.get(r["disposition"] or ""),
    "subsystem": lambda r: (r["subsystem"] or "").lower(),
    "age": lambda r: r["age_days"],
    # The operator's moves first, in fix_review.STATUSES order.
    "fix": lambda r: (None if r["fix_status"] is None
                      else fix_review.STATUSES.index(r["fix_status"])),
}
_ISSUE_DEFAULT_DESC = {"number", "pain", "repro", "dups", "prs", "age"}


def _sort_rows(rows: list[dict], sort: str | None, direction: str | None) -> None:
    key = _ISSUE_SORT_KEYS.get(sort or "", _ISSUE_SORT_KEYS["pain"])
    reverse = direction == "desc" if direction in ("asc", "desc") else (sort or "pain") in _ISSUE_DEFAULT_DESC
    present = [r for r in rows if key(r) is not None]
    missing = [r for r in rows if key(r) is None]
    present.sort(key=lambda r: (key(r), r["number"]), reverse=reverse)
    missing.sort(key=lambda r: r["number"])
    rows[:] = present + missing


def _collapse_dup_members(rows: list[dict]) -> list[dict]:
    """One row per dup group: each member row whose canonical row is also in
    the set folds under it as `dup_rows` (lowest number first). A member whose
    canonical the filters removed stays a top-level row."""
    present = {r["number"] for r in rows}
    folded: dict[int, list[dict]] = {}
    kept: list[dict] = []
    for r in rows:
        if r["is_dup"] and r["canonical"] in present:
            folded.setdefault(r["canonical"], []).append(r)
        else:
            kept.append(r)
    for r in kept:
        members = folded.get(r["number"], [])
        members.sort(key=lambda m: m["number"])
        r["dup_rows"] = members
    return kept


def _hydrate(light: dict, iss: Issue | None, clusters: dict[int, IssueCluster],
             store_states: dict[int, str], snapshot_loading: bool) -> dict:
    """The page row for `light` built from its full record `iss`. The light row
    stands when there is no full record or building one raises, and the failure
    is logged under the issue's number, so one malformed record leaves the rest
    of the page intact."""
    if iss is None:
        return light
    try:
        return _row(iss, clusters, store_states, link_limit=6, snapshot_loading=snapshot_loading)
    except Exception:
        _log.exception("issue #%s: building its full row failed; serving the light row",
                       light["number"])
        return light


def query_issues(q: str = "", sort: str | None = None, direction: str | None = None,
                 disposition: str | None = None, state: str | None = None,
                 author: str | None = None, pain: dict | None = None,
                 repro_grade: str | list[str] | None = None,
                 subsystem: str | None = None,
                 dups: dict | None = None, linked_prs: dict | None = None,
                 labels: str | None = None, collapse_dups: bool = False,
                 fix_status: str | list[str] | None = None,
                 maintainer: bool | None = None,
                 author_return: bool = False,
                 numbers: list[int] | None = None,
                 offset: int = 0, limit: int = 50) -> dict:
    """Paginated issue-table query. Uses the light cached snapshot for filtering
    and sorting, then hydrates only the returned page with full candidate PR data.
    Sorting by linked PRs, or filtering by `linked_prs`, needs every issue's
    candidate links (sorting also needs store PR states, to rank merged fixers),
    so either builds from the full snapshot instead.
    `disposition` filters to one triage disposition; "none" selects unanalyzed
    issues. `state` filters by GitHub lifecycle state ("open"/"closed"); "all" or
    None returns both. `collapse_dups` folds each dup group's members under
    their canonical row, so a group counts and pages as one row. `author` is a case-insensitive starts-with match; `subsystem`
    and `labels` are case-insensitive substring matches (`labels` against any of
    the issue's labels); `repro_grade` accepts one value or a list (OR'd); `pain`,
    `dups` (duplicate count), and `linked_prs` (linked-PR count) are `{op, value}`
    numeric compares — see filters.num_cmp — and a missing row value never matches
    one. `fix_status` accepts one fix_review status or a list (OR'd); "any"
    selects every issue with a fix attempt and "none" those without.
    `maintainer` keeps the issues whose author is (True) or is not (False) a
    `gates.priority_author`. `author_return` keeps the open issues an author
    reopened after we closed them or opened as a follow-up to our close
    (author_returns). `numbers` keeps only those issues (a deep-search overlay).
    `match_ids` lists every matching issue in table order, folded members after
    their canonical. While the PR snapshot is still cold-loading, the result carries
    `pr_states_loading` true and answers immediately with unhydrated linked-PR
    chips, no author stats, and (for sort=prs) no merged-fixer ranking — the
    view refetches until the flag clears."""
    _sync_store_root()
    need_full = sort == "prs" or linked_prs is not None
    issues = issue_data.full_issues() if need_full else issue_data.issues()
    clusters = issue_data.clusters()
    store_states, pr_states_loading = _store_pr_states()
    sort_states = store_states if sort == "prs" else None
    rows = [_row(i, clusters, sort_states, link_limit=0, snapshot_loading=pr_states_loading)
            for i in issues.values()]
    if disposition:
        rows = [r for r in rows if (r["disposition"] or "none") == disposition]
    if state and state != "all":
        rows = [r for r in rows if r["state"] == state]
    if author:
        needle_author = author.strip().lower()
        if needle_author:
            rows = [r for r in rows if (r["author"] or "").lower().startswith(needle_author)]
    if pain is not None:
        rows = [r for r in rows if num_cmp(r["pain"], pain)]
    if repro_grade:
        wanted = repro_grade if isinstance(repro_grade, list) else [repro_grade]
        rows = [r for r in rows if r["repro_grade"] in wanted]
    if subsystem:
        needle_subsystem = subsystem.strip().lower()
        if needle_subsystem:
            rows = [r for r in rows if needle_subsystem in (r["subsystem"] or "").lower()]
    if dups is not None:
        rows = [r for r in rows if num_cmp(len(r["duplicates"]), dups)]
    if linked_prs is not None:
        rows = [r for r in rows if num_cmp(r["linked_pr_count"], linked_prs)]
    if fix_status:
        wanted_fix = fix_status if isinstance(fix_status, list) else [fix_status]
        rows = [r for r in rows
                if ("any" in wanted_fix and r["fix_status"] is not None)
                or ("none" in wanted_fix and r["fix_status"] is None)
                or r["fix_status"] in wanted_fix]
    if maintainer is not None:
        rows = [r for r in rows if r["maintainer"] == maintainer]
    if author_return:
        rows = [r for r in rows if r["author_return"] is not None]
    if numbers is not None:
        wanted_numbers = set(numbers)
        rows = [r for r in rows if r["number"] in wanted_numbers]
    if labels:
        needle_label = labels.strip().lower()
        if needle_label:
            rows = [r for r in rows if any(needle_label in (lbl or "").lower() for lbl in r["labels"])]
    needle = q.strip().lower()
    if needle:
        rows = [
            r for r in rows
            if needle == str(r["number"])
            or needle in (r["title"] or "").lower()
            or needle in (r["author"] or "").lower()
            or needle in (r["subsystem"] or "").lower()
        ]
    if collapse_dups:
        rows = _collapse_dup_members(rows)
    _sort_rows(rows, sort, direction)
    total = len(rows)
    match_ids = [n for r in rows for n in (r["number"], *(d["number"] for d in r.get("dup_rows", [])))]
    page = rows[offset:offset + limit]
    full = issue_data.load_full_issues([r["number"] for r in page])
    hydrated = []
    for r in page:
        row = _hydrate(r, full.get(r["number"]), clusters, store_states, pr_states_loading)
        if collapse_dups and row is not r:
            row["dup_rows"] = r["dup_rows"]
        hydrated.append(row)
    return {"items": hydrated, "total": total, "offset": offset, "limit": limit,
            "match_ids": match_ids, "pr_states_loading": pr_states_loading}


_dup_groups_cache: tuple[tuple[str | None, str | None, int], list[dict]] | None = None


def duplicate_groups() -> list[dict]:
    """The curated close-as-dup worklist, grouped by canonical issue: each group is
    a set of confirmed duplicate issues to close against one canonical, with the
    linked PRs from every member cross-linked. Most painful first (#192).
    The cache key carries the PR snapshot's generation beside the issue
    watermarks, because a group's links and its fixer come from the PR index too.
    While the PR snapshot is still cold-loading, every linked PR's state is
    resolved live and `in_store` reads false; that result is served but never
    cached, so the first read after the load hydrates from the store."""
    global _dup_groups_cache
    _sync_store_root()
    key = (*issue_data.watermarks(), data.generation())
    if _dup_groups_cache is not None and _dup_groups_cache[0] == key:
        return _dup_groups_cache[1]
    issues = issue_data.full_issues()
    clusters = issue_data.clusters()
    from issue_triage import issue_gates
    store_states, pr_states_loading = _store_pr_states()
    pending: list[tuple[IssueCluster, list[dict], Issue | None]] = []
    for cl in clusters.values():
        canon = cl.canonical
        if canon is None:
            continue
        dups = []
        for n in cl.members:
            iss = issues.get(n)
            if not iss or n == canon:
                continue
            ok, _ = issue_gates.close_dup_allowed(iss, cl)
            if ok:
                dups.append({"number": n, "title": iss.title, "author": iss.author,
                             "trusted_author": iss.author in profile.active().trusted_authors,
                             "repro_grade": iss.repro_grade,
                             "url": f"https://github.com/{settings.repo()}/issues/{n}"})
        if not dups:
            continue
        canon_iss = issues.get(canon)
        pending.append((cl, dups, canon_iss))

    terminal = {"merged", "closed"}
    pr_numbers = {
        cand["pr"]
        for cl, _, _ in pending
        for n in cl.members if issues.get(n)
        for cand in _links_for(issues[n])
        if store_states.get(cand["pr"]) not in terminal
    }
    live_states = _live_pr_states(sorted(pr_numbers))
    groups: list[dict] = []
    for cl, dups, canon_iss in pending:
        canon = cl.canonical
        linked = _cluster_linked_prs(cl.members, issues, store_states, live_states)
        # The merged PR that fixes a cluster member — one of the kinds
        # close_fixed_gate accepts — offered as the card's "close as fixed"
        # fixer. `linked` is rank-sorted, so the strongest claim wins.
        fixer = next((lp["pr"] for lp in linked
                      if lp.get("how") in _FIXER_KINDS and lp.get("state") == "merged"), None)
        groups.append({
            "canonical": canon,
            "canonical_title": canon_iss.title if canon_iss else None,
            "canonical_url": f"https://github.com/{settings.repo()}/issues/{canon}",
            "cluster": cl.id,
            "label": (cl.curation or {}).get("label"),
            "pain": cl.pain,
            "subsystem": cl.subsystem,
            "linked_prs": linked,
            "dups": dups,
            # The exact default notes the executor would post, so the card prefills
            # the editable box with them rather than paraphrasing in a placeholder.
            "dup_comment": dup_issue_comment(canon),
            # The fixer the card closes against, beside the note naming it — one
            # pick, so the button and the note cannot cite different PRs.
            "fixed_by": fixer,
            "fixed_comment": fixed_issue_comment(fixer) if fixer is not None else None,
        })
    groups = sorted(groups, key=lambda g: -(g.get("pain") or 0))
    if not pr_states_loading:
        _dup_groups_cache = (key, groups)
    return groups


def already_fixed() -> dict[str, list[dict]]:
    """The find-fixed worklist. `fixed` = tier-1 open issues with a close-fixed
    disposition, a current fix_scan, and a fixer that a live check shows merged —
    each prefilled with the bot comment, pain-sorted. `likely_fixed` = tier-2 open
    issues (fix_scan.status == "likely-fixed") for human review. `obsolete` = open
    issues whose premise a product change removed (close-stale), with the evidence
    and the prefilled comment. `not-fixed` issues appear in none."""
    _sync_store_root()
    issues = issue_data.full_issues()
    clusters = issue_data.clusters()
    from issue_triage.issue_freshness import is_current

    def pain_of(iss: Issue) -> float:
        cl = clusters.get(iss.cluster_id) if iss.cluster_id else None
        return (cl.pain if cl else 0.0) or 0.0

    fixed_candidates: list[tuple[int, int, dict]] = []
    likely: list[dict] = []
    obsolete: list[dict] = []
    for n, iss in issues.items():
        if iss.state != "open":
            continue
        scan = iss.fix_scan or {}
        status = scan.get("status")
        if status == "fixed" and iss.disposition == "close-fixed" \
                and is_current(iss, "fix_scan") and iss.fixed_by is not None:
            fixed_candidates.append((n, int(iss.fixed_by), scan))
        elif status == "likely-fixed" and is_current(iss, "fix_scan"):
            likely.append({"number": n, "title": iss.title,
                           "gist": scan.get("gist"), "rationale": scan.get("rationale"),
                           "pain": pain_of(iss),
                           "url": f"https://github.com/{settings.repo()}/issues/{n}"})
        elif iss.disposition == "close-stale":
            obsolete.append({"number": n, "title": iss.title,
                             "gist": scan.get("gist"), "rationale": scan.get("rationale"),
                             "evidence": scan["evidence"], "pain": pain_of(iss),
                             "comment": obsolete_issue_comment(scan["explanation"]),
                             "url": f"https://github.com/{settings.repo()}/issues/{n}"})
    fixer_states = _live_pr_states(sorted({pr for _, pr, _ in fixed_candidates}))
    fixed: list[dict] = []
    for n, pr, scan in fixed_candidates:
        if fixer_states.get(pr) != "merged":
            continue
        iss = issues[n]
        fixed.append({"number": n, "title": iss.title, "fixed_by": pr,
                      "gist": scan.get("gist"), "rationale": scan.get("rationale"),
                      "upstream_date": scan.get("upstream_date"),
                      "pain": pain_of(iss),
                      "comment": fixed_issue_comment(pr),
                      "url": f"https://github.com/{settings.repo()}/issues/{n}",
                      "fixer_url": f"https://github.com/{settings.repo()}/pull/{pr}"})
    for lane in (fixed, likely, obsolete):
        lane.sort(key=lambda g: -(g.get("pain") or 0))
    return {"fixed": fixed, "likely_fixed": likely, "obsolete": obsolete}


def _live_state(n: int) -> str | None:
    """Issue `n`'s current upstream state ("open"/"closed") fetched live from
    GitHub, or None when the fetch fails."""
    state = (gh.gh_json(f"repos/{settings.repo()}/issues/{int(n)}", timeout=30) or {}).get("state")
    return state if isinstance(state, str) and state else None


def close_fixed_gate(n: int, fixed_by: int) -> tuple[bool, str]:
    """The executor's pre-write gate for closing issue `n` as fixed by PR `fixed_by`.
    `fixed_by` must claim to fix the issue or one of its cluster siblings — an
    explicit Fixes/Closes/Resolves reference, GitHub's own closing reference, or a
    detector-found (`fix-found`) fixer — read fresh through the same accessor the
    card surfaces, so neither an arbitrary merged PR nor a mere subsystem tag-match
    can close an issue; and it must be currently merged, re-verified live at write
    time (the render-warmed cache entry is evicted first, never trusting a stored
    snapshot — the staleness that motivates this path). The issue's own state is
    resolved live too, so an already-closed issue is blocked at this gate. See
    issue_gates.close_fixed_eligibility."""
    st = _store()
    iss = st.load_issue(int(n))
    if iss is None:
        return False, "issue not in store"
    members = [int(n)]
    if iss.cluster_id:
        cl = st.load_issue_cluster(iss.cluster_id)
        if cl:
            members = cl.members
    issues = {**st.load_issues([m for m in members if m != int(n)]), int(n): iss}
    candidates = {c["pr"] for m in members if issues.get(m)
                  for c in _links_for(issues[m]) if c.get("how") in _FIXER_KINDS}
    if int(fixed_by) not in candidates:
        return False, f"#{fixed_by} is not a fix candidate of issue #{n}"
    from issue_triage import issue_gates
    _pr_state_cache.pop(int(fixed_by), None)  # the write-time merge check must be live, not render-warmed
    state = _live_pr_states([int(fixed_by)]).get(int(fixed_by))
    return issue_gates.close_fixed_eligibility(iss, state, _live_state(int(n)))


def fixed_issue_comment(pr: int) -> str:
    """The comment the configured bot posts when closing an issue as fixed by a merged
    PR — points the reporter at the PR that resolved it."""
    return (f"Thanks for filing this! This looks resolved by #{pr}, which has merged. Closing as "
            "fixed — please reopen if you still hit it on a build that includes that change.")


def obsolete_issue_comment(explanation: str) -> str:
    """The comment the configured bot posts when closing an obsolete report:
    find-fixed's `explanation` of the product change, made inert."""
    from issue_triage import public_comments
    return (f"{public_comments.quiet(explanation)}. This report no longer applies to the current product, "
            "so we're closing it. Thanks for filing it! If you still see the problem, please reply here "
            "with the details and we'll take another look.")


def stored_obsolete_comment(n: int) -> str:
    iss = _store().load_issue(n)
    return obsolete_issue_comment(((iss.fix_scan if iss else None) or {})["explanation"])


def _as_upstream(iss: Issue) -> Issue | None:
    """`iss` with the state and content time GitHub reports now, None when it
    cannot be read."""
    from issue_triage import fetch_issues, issue_model
    live = next(iter(fetch_issues.fetch_numbers([iss.number]) or []), None)
    if live is None:
        return None
    fresh = {k: live.get(k) for k in ("state", "updated_at", "content_updated_at")}
    return issue_model.Issue(None, {**iss.raw, "meta": {**iss.raw["meta"], **fresh}})


def close_dup_gate(n: int) -> tuple[bool, str]:
    """The executor's pre-write gate for closing issue `n` as a duplicate — the
    issue-side analog of gates.merge_eligibility. Loads the issue + its cluster
    from the store and applies issue_gates.close_dup_eligibility, live-checking
    upstream that the duplicate itself is still open. The canonical's state and
    resolution do not affect whether the duplicate relationship is valid."""
    st = _store()
    iss = st.load_issue(int(n))
    if iss is None:
        return False, "issue not in store"
    from issue_triage import issue_gates
    cl = st.load_issue_cluster(iss.cluster_id) if iss.cluster_id else None
    return issue_gates.close_dup_eligibility(iss, cl, live_state=_live_state)


def close_gate(n: int, disposition: str, comment: str | None,
               fixed_by: int | None, canonical: int | None) -> tuple[bool, str]:
    """The executor's pre-write gate for an operator-directed issue close.
    `disposition` is one of 'not-planned' | 'completed' | 'fixed' | 'dup' |
    'obsolete'. An obsolete close must pass issue_gates.close_obsolete_eligibility
    against the issue as GitHub reports it now. Every other
    disposition requires the issue in the store and still open upstream (live-checked
    via _live_state, fail-open when GitHub is unreachable). A plain close
    (not-planned/completed) also requires a non-empty comment. 'fixed' requires a
    `fixed_by` PR that a live check does not show unmerged; 'dup' requires a
    `canonical` issue. Operator-asserted: it does not require the fixer/dup link to
    be one the pipeline already recorded, and the canonical's state or resolution
    does not affect whether the duplicate relationship is valid."""
    if disposition not in ("not-planned", "completed", "fixed", "dup", "obsolete"):
        return False, f"invalid disposition {disposition!r}"
    if disposition == "fixed" and not fixed_by:
        return False, "a fixer PR is required"
    if disposition == "dup" and not canonical:
        return False, "a canonical issue is required"
    if disposition in ("not-planned", "completed") and not (comment or "").strip():
        return False, "a comment is required"
    st = _store()
    iss = st.load_issue(int(n))
    if iss is None:
        return False, "issue not in store"
    if disposition == "obsolete":
        from issue_triage import issue_gates
        return issue_gates.close_obsolete_eligibility(_as_upstream(iss))
    if _live_state(int(n)) == "closed":
        return False, "issue already closed"
    if disposition == "fixed" and fixed_by is not None:
        _pr_state_cache.pop(int(fixed_by), None)  # the merged check must be live, not render-warmed
        state = _live_pr_states([int(fixed_by)]).get(int(fixed_by))
        if state is not None and state != "merged":
            return False, f"#{fixed_by} is not merged"
    return True, "ok"


def dup_issue_comment(canonical: int | None) -> str:
    """The comment the configured bot posts when closing an issue as a duplicate —
    points the reporter at the canonical issue so the thread isn't lost (#192)."""
    if canonical:
        return (f"Thanks for filing this! It looks like a duplicate of #{canonical}, which tracks the same "
                "problem. Closing this in favor of that one — please follow along there, and add anything new "
                "(repro steps, environment, logs) as a comment on it if it helps.")
    return "Thanks for filing this! Closing as a duplicate during triage — please reopen if that's not right."
