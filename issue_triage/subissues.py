"""The ONE policy for filing a report's other requests once its fix merges.

The fixability triage (`fixability`) holds a report of several requests to its
`primary`, and the hunter tells the fix to leave the rest. `sweep` finds each
issue whose issue-fix pull request merged (`fix_followup.closed_as`) while its
triage named other requests, and files each of them as a sub-issue of the
report through the executor (`executor.file_subissue`), crediting the report's
author. A body `public_comments.problems` refuses is not filed. The request text is the triage's reading of the author's report, so
nothing a third party wrote is filed. Each issue is filed once a pull request:
the record (`fix_followup.subissues`) names the pull request and what came of
each request, and the executor skips one already under the parent. A
maintainer's issue is left to them.

It follows `settings.issue_subissues`: `off` files nothing, and `dry-run` notes
each issue it would file on the report's thread and records nothing, so a later
`live` pass still files them.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from issue_triage import public_comments
from pipeline import gates, settings, storekit

if TYPE_CHECKING:
    from issue_triage.issue_model import Issue
    from issue_triage.issue_store import IssueStore

# Follow-up issues filed for one report at most.
MAX_PER_ISSUE = 5


def leftovers(issue: Issue) -> list[str]:
    """The requests of issue `issue`'s triage other than its `primary`, when
    its fix pull request merged and they are not yet filed for it."""
    fu = issue.fix_followup or {}
    tri = issue.fix_triage or {}
    meta = issue.raw.get("meta") or {}
    if (fu.get("state") != "done" or fu.get("closed_as") != "merged"
            or (fu.get("subissues") or {}).get("pr") == fu.get("pr")
            or not tri.get("primary")
            or gates.priority_author(meta.get("author"), meta.get("author_association"))):
        return []
    return [r for r in tri.get("requests") or [] if r != tri["primary"]][:MAX_PER_ISSUE]


def file_for(store: IssueStore, issue: Issue, *, mode: str) -> bool:
    """File issue `issue`'s leftover requests under it. Whether it wrote, or in
    dry-run noted, anything."""
    from prospector_app.backend import executor

    rest = leftovers(issue)
    if not rest:
        return False
    n, fu = issue.number, dict(issue.fix_followup or {})
    pr = int(fu["pr"])
    author = str((issue.raw.get("meta") or {}).get("author") or "")
    filed: list[dict] = []
    for i, request in enumerate(rest):
        key = f"subissue-{pr}-{i + 1}"
        body = public_comments.subissue_body(n, key, author, pr, request,
                                             [o for o in rest if o != request])
        if public_comments.problems(body):
            filed.append({"request": request[:300], "status": "refused", "number": None})
            continue
        res = executor.file_subissue(n, public_comments.subissue_title(request), body,
                                     marker=public_comments.marker(n, key),
                                     dry_run=mode != "live")
        filed.append({"request": request[:300], "status": res.get("status"),
                      "number": res.get("number")})
    if mode != "live":
        store.edit_issue(n).append_fix_thread({
            "at": storekit.now(), "by": "subissues", "kind": "note",
            "text": "Dry run: would file " + "; ".join(
                f"\"{public_comments.subissue_title(r)}\"" for r in rest)
                    + f" as sub-issues, after #{pr} merged."})
        return True
    if all(f["status"] in ("executed", "exists") for f in filed):
        fu["subissues"] = {"pr": pr, "at": storekit.now(), "filed": filed}
        store.set_issue_section(n, "fix_followup", fu)
    return True


def sweep(store: IssueStore, *, mode: str | None = None) -> int:
    """`file_for` on every issue whose fix merged with requests left. Returns
    how many it acted on."""
    mode = mode or settings.issue_subissues()
    if mode == "off":
        return 0
    return sum(file_for(store, issue, mode=mode)
               for issue in store.fix_issues().values() if leftovers(issue))
