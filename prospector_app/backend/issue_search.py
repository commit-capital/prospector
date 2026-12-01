"""Natural-language issue query → the Issues table's filters.

The issue-side twin of pr_search: a one-shot classifier translates the
operator's sentence, `coerce` keeps only values the table's own controls can
show, and issues.query_issues produces the rows.
"""
from __future__ import annotations

from issue_triage import fix_review
from prospector_app.backend import claude_backend
from prospector_app.backend import pr_search

_ENUMS = {
    "state": {"open", "closed", "all"},
    "disposition": {"link-pr", "close-dup", "close-fixed", "request-changes", "request-repro",
                    "needs-human", "close-disputed", "none"},
    "fix_status": {*fix_review.STATUSES, "needs-you", "any", "none"},
}
_STRINGS = {"q", "author", "subsystem", "labels"}
_TRUE_ONLY = {"maintainer", "author_return"}
_COUNTS = {"pain", "dups", "linked_prs"}
_GRADES = {"A", "B", "C", "D", "E", "F"}


def _cmp(v: object) -> dict | None:
    if not isinstance(v, dict) or v.get("op") not in ("<", ">"):
        return None
    val = v.get("value")
    if not isinstance(val, (int, float)) or isinstance(val, bool):
        return None
    return {"op": v["op"], "value": val}


def coerce(raw: object) -> dict:
    """Keep only schema-valid keys with valid values. Never raises."""
    if not isinstance(raw, dict):
        return {}
    out: dict = {}
    for k, v in raw.items():
        if k in _ENUMS:
            if isinstance(v, str) and v in _ENUMS[k]:
                out[k] = v
        elif k in _STRINGS:
            if isinstance(v, str) and v.strip():
                out[k] = v.strip()
        elif k in _TRUE_ONLY:
            if v is True:
                out[k] = True
        elif k in _COUNTS:
            c = _cmp(v)
            if c:
                out[k] = c
        elif k == "repro_grade":
            grades = [v] if isinstance(v, str) else v if isinstance(v, list) else []
            kept = sorted({g for g in grades if isinstance(g, str) and g in _GRADES})
            if kept:
                out[k] = kept
    return out


_PROMPT = """Translate the reviewer's GitHub-issue query into a JSON filter spec.

Output ONLY a single JSON object, no prose. Allowed keys:
- q (string): ONE short literal word or phrase that must appear in the title, author or subsystem. Omit it for topical or descriptive asks ("issues about flaky login"); those are answered by a separate deep search.
- author (string): the login the author's name starts with
- subsystem (string): a fragment of the subsystem tag, e.g. "auth", "billing"
- labels (string): a fragment of a GitHub label, e.g. "bug", "enhancement"
- state: open|closed|all   (default open; omit unless they ask for closed or all)
- disposition: the triage verdict — link-pr (an open PR addresses it) | close-dup | close-fixed | request-changes (report below the bar) | request-repro (needs reporter info) | needs-human | close-disputed (we closed it and the author objected) | none (not analyzed yet)
- fix_status: the auto-fix factory's status — needs-you (waiting on the operator) | review (fix to review) | question (question for the operator) | running | reporter (waiting on reporter) | pr-open | chosen (going with another PR) | pr-closed | pr-merged | failed (didn't finish) | declined (no fix) | any (any attempt) | none (never attempted)
- maintainer: true — only issues a maintainer filed
- author_return: true — only open issues whose author came back after we closed their work
- repro_grade: list of reproduction grades A (best) through F (worst), e.g. "well reproduced" => ["A","B"]
- pain/dups/linked_prs: {{"op": "<"|">", "value": <number>}} — community pain score, duplicate count, linked-PR count

Omit any key you're unsure about. Reviewer query: {query}"""


async def search_to_spec(query: str) -> dict:
    """Run the one-shot agent and return a validated spec (possibly {})."""
    text = await claude_backend.classify(_PROMPT.format(query=query))
    return coerce(pr_search.extract_spec(text))
