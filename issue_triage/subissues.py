"""The ONE policy for filing a report's other requests once its fix merges.

The fixability triage (`fixability`) holds a report of several requests to its
`primary`, and the hunter tells the fix to leave the rest. `sweep` finds each
issue whose issue-fix pull request merged (`fix_followup.closed_as`) while its
triage named other requests, and files each of them as a sub-issue of the
report through the executor (`executor.file_subissue`), crediting the report's
author. The request text is the triage's reading of the author's report, so
nothing a third party wrote is filed. A maintainer's issue is left to them.

`fix_followup.subissues` records, for the merged pull request, what came of
each request under a key from its text, so a re-triage that reorders them
files none twice. A request is done once filed (attached under the report or
not) or refused by `public_comments.problems`; one whose write fails is tried
again up to MAX_TRIES passes.

It runs in the public loop's mode for the issue (`public_loop.issue_mode`,
`settings.issue_fix_public`, out of scope is off), held further by
`settings.issue_subissues`: `off` files nothing, and `dry-run` notes once on
the report's thread what it would file, so a later `live` pass still files it.
"""
from __future__ import annotations

import hashlib
from typing import TYPE_CHECKING

from issue_triage import public_comments, public_loop
from pipeline import gates, settings, storekit

if TYPE_CHECKING:
    from issue_triage.issue_model import Issue
    from issue_triage.issue_store import IssueStore

# Follow-up issues filed for one report at most.
MAX_PER_ISSUE = 5
# Passes a request whose write fails is tried on.
MAX_TRIES = 3
DONE = ("executed", "exists", "unattached", "refused")
_ORDER = {"off": 0, "dry-run": 1, "live": 2}


def mode_for(issue: Issue) -> str:
    """The stricter of the public loop's mode for `issue` and
    `settings.issue_subissues`."""
    public = settings.issue_fix_public()
    if public == "off" or not public_loop.in_scope(issue):
        return "off"
    return min(public_loop.issue_mode(issue, public), settings.issue_subissues(),
               key=_ORDER.__getitem__)


def _key(request: str) -> str:
    return hashlib.sha256(request.encode()).hexdigest()[:10]


def leftovers(issue: Issue, mode: str) -> list[str]:
    """The requests of issue `issue`'s triage other than its `primary` still to
    file under `mode`, once its fix pull request merged."""
    fu = issue.fix_followup or {}
    tri = issue.fix_triage or {}
    if (mode == "off" or fu.get("state") != "done" or fu.get("closed_as") != "merged"
            or not tri.get("primary")
            or gates.priority_author(issue.author, issue.author_association)):
        return []
    rec = fu.get("subissues") or {}
    if rec.get("pr") != fu.get("pr"):
        rec = {}
    if mode == "dry-run" and rec.get("dry"):
        return []
    seen = rec.get("requests") or {}
    rest = [r for r in tri.get("requests") or [] if r != tri["primary"]][:MAX_PER_ISSUE]
    return [r for r in rest if (s := seen.get(_key(r)) or {}).get("status") not in DONE
            and int(s.get("tries") or 0) < MAX_TRIES]


def file_for(store: IssueStore, issue: Issue, *, mode: str) -> bool:
    """File issue `issue`'s leftover requests under it. Whether it wrote, or in
    dry-run noted, anything."""
    from prospector_app.backend import executor

    rest = leftovers(issue, mode)
    if not rest:
        return False
    n, fu = issue.number, dict(issue.fix_followup or {})
    pr = int(fu["pr"])
    held: dict = fu.get("subissues") or {}
    rec: dict = {**held, "pr": pr} if held.get("pr") == pr else {"pr": pr}
    if mode == "dry-run":
        store.edit_issue(n).append_fix_thread({
            "at": storekit.now(), "by": "subissues", "kind": "note",
            "text": "Dry run: would file " + "; ".join(
                f"\"{public_comments.subissue_title(r)}\"" for r in rest)
                    + f" as sub-issues, after #{pr} merged."})
        fu["subissues"] = {**rec, "dry": True}
        store.set_issue_section(n, "fix_followup", fu)
        return True
    seen: dict[str, dict] = dict(rec.get("requests") or {})
    others = [r for r in (issue.fix_triage or {}).get("requests") or []
              if r != (issue.fix_triage or {}).get("primary")]
    for request in rest:
        key = _key(request)
        marker_key = f"subissue-{pr}-{key}"
        title = public_comments.subissue_title(request)
        body = public_comments.subissue_body(n, marker_key, issue.author or "", pr, request,
                                             [o for o in others if o != request])
        if public_comments.problems(body) or public_comments.problems(title):
            res: dict = {"status": "refused"}
        else:
            res = executor.file_subissue(n, title, body,
                                         marker=public_comments.marker(n, marker_key),
                                         dry_run=False)
        prior = seen.get(key) or {}
        seen[key] = {"request": request[:300], "status": res.get("status"),
                     "number": res.get("number"),
                     "tries": int(prior.get("tries") or 0) + 1}
    fu["subissues"] = {**rec, "at": storekit.now(), "requests": seen}
    store.set_issue_section(n, "fix_followup", fu)
    return True


def sweep(store: IssueStore, issues: dict[int, Issue]) -> int:
    """`file_for` on each of `issues` whose fix merged with requests left. Returns
    how many it acted on."""
    if settings.issue_subissues() == "off":
        return 0
    return sum(file_for(store, issue, mode=mode)
               for issue in issues.values()
               if leftovers(issue, mode := mode_for(issue)))
