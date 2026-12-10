"""The autofix worker's push discipline: what it parks, what it pushes, and what
it re-proves first.

The property under test throughout is that the idle hunter can run without
touching a contributor's branch. Every mechanical action parks with its evidence
unless TRIAGE_FIX_AUTOPUSH names it, and an approved push re-derives the change
against current base rather than pushing a result proven against a base that has
since moved.
"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from pipeline import capacity, headless_agent, profile, review_policy, reviewers, settings
from pipeline import store as S
from pipeline.storekit import now as _now
from prospector_app.backend import data, fix_queue, fix_worker, sandbox_check
from pipeline.testsupport import greptile_entry, reviews_section

HEAD = "a" * 40
NOW = "2026-06-10T00:00:00+00:00"
PR_DIFF = "diff --git a/pr.ts b/pr.ts\n+pr\n"


@pytest.fixture
def store(tmp_path, monkeypatch):
    st = S.Store(tmp_path / "store")
    st.save_pr({"pr": 1,
                "meta": {"title": "fix boom", "state": "open", "head_sha": HEAD},
                "signals": {"ci": "failing", "mergeable": False,
                            "checked_at": NOW, "against_head_sha": HEAD},
                "reviews": reviews_section(HEAD, NOW),
                "drift": {"state": "conflicts", "checked_at": NOW,
                          "against_head_sha": HEAD}})
    monkeypatch.setattr(data, "_store", st)
    monkeypatch.setenv("TRIAGE_FIX_AUTOPUSH", "")
    monkeypatch.setattr(fix_worker, "_preflight", lambda n, patch: {"exit": 0})
    # The fix path reads the PR's diff from GitHub for the agent and the sandbox;
    # the reviewers' summaries come from the stored reviews section.
    pr_patch = tmp_path / "pr.patch"
    pr_patch.write_text(PR_DIFF)
    monkeypatch.setattr(fix_worker.verify_driver, "fetch_patch", lambda pr, head: pr_patch)
    data.refresh()
    return st


@pytest.fixture(autouse=True)
def _capacity_open(monkeypatch):
    """The AI capacity gate open, so no test reads this machine's account."""
    monkeypatch.setattr(fix_worker.lane_health, "capacity_open", lambda lane: True)


class _Probe:
    """Replays a scripted resubmit run, recording every subcommand invoked."""

    def __init__(self, rc: int = 0, stdout: str = "diff --git a/a.ts b/a.ts\n+x",
                 overrides: dict | None = None, stderr: str = "boom"):
        self.rc, self.stdout, self.stderr, self.calls = rc, stdout, stderr, []
        self.overrides = overrides or {}
        self.applied: list[str] = []
        # The `unattended` flag of each pushing subcommand, so tests can assert
        # which pushes were the automation's own call.
        self.push_unattended: list[bool] = []

    def __call__(self, n, *args, stdin: str | None = None, unattended: bool = False):
        self.calls.append(args)
        if args[0] == "push" or args == ("update",):
            self.push_unattended.append(unattended)
        if args[0] == "apply" and stdin is not None:
            self.applied.append(stdin)
        rc, out = self.overrides.get(args, self.overrides.get(args[0], (self.rc, self.stdout)))
        return type("R", (), {"returncode": rc, "stdout": out, "stderr": self.stderr})()


def _failure_kind(store) -> str | None:
    """The category the last ledger row books a machine failure under, which
    its outcome's stage carries too."""
    raw = [r for r in store.runs() if getattr(r, "phase", "") == "fix:single"][-1].raw
    assert raw["outcome"]["stage"] == raw["stats"]["kind"]
    return raw["stats"]["kind"]


def _pushed(probe: _Probe) -> bool:
    """Whether anything the worker ran could have reached the contributor's
    branch: an explicit push, or a bare `update`, which merges AND pushes."""
    return any(a[0] == "push" or a == ("update",) for a in probe.calls)


# --- the hunt bar ---------------------------------------------------------------

def test_hunter_requires_the_review_bar(store):
    rec = store.load_pr(1).raw
    rec["reviews"]["greptile"]["score"] = 4
    store.save_pr(rec)
    data.refresh()
    assert fix_worker.next_auto() is None


def test_hunter_takes_an_unmergeable_pr_that_meets_the_bar(store):
    # CI is failing and the PR does not merge — the two things pr_clean refuses
    # on, and the two things an update exists to clear.
    assert fix_worker.next_auto() == ("rebase", 1, None)


# --- update parks instead of pushing --------------------------------------------

def test_update_parks_for_review_and_pushes_nothing(store, monkeypatch):
    fix_queue.queue_pr(1, "update")
    probe = _Probe()
    monkeypatch.setattr(fix_worker, "_resubmit", probe)

    fix_worker.run_one(1)

    req = store.load_pr(1).fix_request
    assert req["status"] == "awaiting-review"
    assert req["result"]["autopush"] is False
    assert not _pushed(probe), "an unattended update must not reach the branch"
    assert ("update", "--probe") in probe.calls


def test_update_pushes_when_autopush_names_it(store, monkeypatch, retriggers):
    monkeypatch.setenv("TRIAGE_FIX_AUTOPUSH", "update")
    fix_queue.queue_pr(1, "update")
    probe = _Probe(overrides={("update",): (0, "resubmit: head is now " + "e" * 40 + "\n")})
    monkeypatch.setattr(fix_worker, "_resubmit", probe)

    fix_worker.run_one(1)

    assert store.load_pr(1).fix_request["status"] == "pushed"
    assert _pushed(probe)
    # An autopushed action skips the parking approval, so its push is marked
    # the automation's own for the activity log.
    assert probe.push_unattended == [True]
    # The head it created is recorded, and an update asks for no fresh review.
    assert store.load_pr(1).fix_request["result"]["pushed_head_sha"] == "e" * 40
    assert retriggers == []


def test_a_conflicted_probe_refuses_rather_than_parking(store, monkeypatch):
    # Exit 8 is "the base conflicts". There is nothing for an operator to approve,
    # so it must not land in the reviewable pile.
    fix_queue.queue_pr(1, "update")
    probe = _Probe(rc=8)
    monkeypatch.setattr(fix_worker, "_resubmit", probe)

    fix_worker.run_one(1)

    assert store.load_pr(1).fix_request["status"] == "refused"
    assert not _pushed(probe)


# What an uncaught exception in resubmit leaves on stderr as the interpreter
# exits 1.
RESUBMIT_CRASH = (
    "Traceback (most recent call last):\n"
    '  File "prospector_app/agent/resubmit", line 1294, in <module>\n'
    "    raise SystemExit(main())\n"
    "                     ~~~~^^\n"
    '  File "prospector_app/agent/resubmit", line 333, in cmd_prepare\n'
    '    branch = info["x"]\n'
    "KeyError: 'x'\n")


def test_a_crashed_resubmit_fails_rather_than_refusing(store, monkeypatch):
    # A traceback is the helper breaking on this machine, not a verdict on the
    # PR: the request ends `failed`, which the hunter retries once it cools and
    # lane health books, and its reason names the exception.
    booked: list[str] = []
    monkeypatch.setattr(fix_worker.lane_health, "note_failure",
                        lambda lane, **kw: booked.append(lane))
    fix_queue.queue_pr(1, "rebase", source="auto")
    probe = _Probe(rc=1, stderr=RESUBMIT_CRASH)
    monkeypatch.setattr(fix_worker, "_resubmit", probe)

    fix_worker.run_one(1)

    req = store.load_pr(1).fix_request
    assert req["status"] == "failed"
    assert "KeyError: 'x'" in req["error"]
    assert "Traceback (most recent call last):" not in req["error"]
    assert req["result"]["output"] == RESUBMIT_CRASH.strip()
    assert booked == ["fix"]
    assert ("prepare", "--rebase") in probe.calls and not _pushed(probe)


def test_a_parked_request_records_the_base_it_was_proven_against(store, monkeypatch):
    fix_queue.queue_pr(1, "update")
    monkeypatch.setattr(fix_worker, "_resubmit", _Probe())
    monkeypatch.setattr(fix_worker, "_base_sha", lambda: "b" * 40)

    fix_worker.run_one(1)

    assert store.load_pr(1).fix_request["base_sha"] == "b" * 40


def test_a_parked_mechanical_request_keeps_no_worktree(store, monkeypatch):
    # The approve path re-derives the change, so holding the tree would only
    # accumulate clones on the sandbox machine for a backlog of dozens.
    fix_queue.queue_pr(1, "rebase")
    probe = _Probe(overrides={"state": (0, '{"phase": "ready", "conflicts": []}')})
    monkeypatch.setattr(fix_worker, "_resubmit", probe)

    fix_worker.run_one(1)

    assert store.load_pr(1).fix_request["status"] == "awaiting-review"
    assert any(a[0] == "abort" for a in probe.calls), "the prepared tree is discarded"


def test_a_clean_rebase_hands_the_preflight_its_whole_change(store, monkeypatch):
    # The plain `diff` of a finished rebase is a range-diff summary, which
    # names no paths for the preflight to measure.
    fix_queue.queue_pr(1, "rebase")
    probe = _Probe(overrides={"state": (0, '{"phase": "ready", "conflicts": []}'),
                              "diff": (0, "rebase rewrite for PR #1:"),
                              ("diff", "--whole"): (0, "diff --git a/a.ts b/a.ts\n+x")})
    monkeypatch.setattr(fix_worker, "_resubmit", probe)
    handed: list[str] = []
    monkeypatch.setattr(fix_worker, "_preflight",
                        lambda n, patch: handed.append(patch) or {"exit": 0})

    fix_worker.run_one(1)

    assert handed == ["diff --git a/a.ts b/a.ts\n+x"]


def test_a_clean_rebase_confirms_its_push_with_the_head_it_rebased(store, monkeypatch, retriggers):
    monkeypatch.setenv("TRIAGE_FIX_AUTOPUSH", "rebase")
    fix_queue.queue_pr(1, "rebase")
    head = store.load_pr(1).head_sha
    probe = _Probe(overrides={"state": (0, '{"phase": "ready", "conflicts": []}'),
                              ("diff", "--whole"): (0, "diff --git a/a.ts b/a.ts\n+x")})
    monkeypatch.setattr(fix_worker, "_resubmit", probe)

    fix_worker.run_one(1)

    assert ("push", "--confirm-rewrite", head) in probe.calls


def test_an_approved_rebase_refuses_a_head_that_moved(store, monkeypatch, retriggers):
    fix_queue.queue_pr(1, "rebase")
    proven = store.load_pr(1).head_sha
    store.edit_pr(1).record_fix_request("approved", "rebase", head_sha=proven)
    rec = store.edit_pr(1)
    rec.raw["meta"]["head_sha"] = "f" * 40
    store.save_pr(rec.raw)

    claimed = store.claim_fix_request(1, host="h", statuses=("approved",), to_status="pushing")

    assert claimed is not None and claimed["against_head_sha"] == proven


def test_an_agent_give_up_on_a_hunted_rebase_ends_as_a_resolve(store, monkeypatch, tmp_path):
    monkeypatch.setenv("TRIAGE_FIX_HUNT_RESOLVE", "1")
    fix_queue.queue_pr(1, "rebase", source="auto")
    monkeypatch.setattr(fix_worker, "_resubmit", _ConflictedResubmit(tmp_path))
    monkeypatch.setattr(fix_worker.resolve_conflicts, "resolve",
                        lambda wt, paths, **kw: {"give_up": "needs a person"})

    fix_worker.run_one(1)

    req = store.load_pr(1).fix_request
    assert (req["status"], req["action"]) == ("refused", "resolve")


def test_a_diff_ending_in_a_blank_context_line_reaches_the_preflight_whole(store, monkeypatch):
    # git renders an unchanged blank line as a lone space; a patch that loses it
    # is corrupt, and the sandbox would refuse the change as not applying.
    fix_queue.queue_pr(1, "update")
    monkeypatch.setattr(fix_worker, "_resubmit",
                        _Probe(stdout="diff --git a/a.ts b/a.ts\n@@ -1,2 +1,2 @@\n-x\n+y\n \n"))
    handed: list[str] = []
    monkeypatch.setattr(fix_worker, "_preflight",
                        lambda n, patch: handed.append(patch) or {"exit": 0})

    fix_worker.run_one(1)

    assert handed == ["diff --git a/a.ts b/a.ts\n@@ -1,2 +1,2 @@\n-x\n+y\n "]


def test_a_step_write_keeps_the_requests_action(store, monkeypatch):
    # The step writer replaces the whole fix_request section, so the action has
    # to be carried through it — a row must never flip to another action's name
    # mid-run.
    fix_queue.queue_pr(1, "update")
    monkeypatch.setattr(fix_worker, "_resubmit", _Probe())

    fix_worker.run_one(1)

    assert store.load_pr(1).fix_request["action"] == "update"


# --- approving re-proves before it pushes ---------------------------------------

PATCH = "diff --git a/a.ts b/a.ts\n@@ -1 +1 @@\n-old\n+new\n"


def _parked(store, action: str, **result) -> None:
    store.load_pr(1).record_fix_request(
        "approved", action, queued_at=NOW, result={"message": "m", **result},
        head_sha=HEAD)
    data.refresh()


def test_approving_an_update_re_merges_against_current_base(store, monkeypatch):
    # A week-old "resolvable" verdict says nothing about today's main. The push
    # runs the merge again rather than trusting the stored result.
    _parked(store, "update")
    probe = _Probe()
    monkeypatch.setattr(fix_worker, "_resubmit", probe)

    fix_worker.push_approved(1)

    assert store.load_pr(1).fix_request["status"] == "pushed"
    assert ("update",) in probe.calls, "the merge is re-run, not replayed from cache"
    # An operator's approval authorized this push, so it is not the
    # automation's own in the activity log.
    assert probe.push_unattended == [False]


def test_approving_refuses_when_the_base_now_conflicts(store, monkeypatch):
    _parked(store, "update")
    probe = _Probe(rc=8)
    monkeypatch.setattr(fix_worker, "_resubmit", probe)

    fix_worker.push_approved(1)

    req = store.load_pr(1).fix_request
    assert req["status"] == "refused"
    assert "conflicts" in (req.get("refused_reason") or "").lower()


def test_the_reviewable_pile_is_listed_before_work_still_in_flight(store):
    # The proven-and-waiting set is the whole point of the tab: it is what an
    # operator acts on, so it must not be buried under running work.
    store.load_pr(1).record_fix_request("queued", "update", queued_at=NOW)
    store.save_pr({"pr": 2, "meta": {"title": "second", "state": "open",
                                     "head_sha": "b" * 40}})
    store.load_pr(2).record_fix_request(
        "awaiting-review", "rebase", queued_at=NOW, base_sha="c" * 40,
        result={"compile_preflight": {"exit": 0}})
    data.refresh()

    rows = fix_queue.queue_entries()

    assert [r["pr"] for r in rows] == [2, 1]
    assert rows[0]["status"] == "awaiting-review"
    assert rows[0]["action"] == "rebase"
    assert rows[0]["base_sha"] == "c" * 40
    assert rows[0]["resolvable"] is True


def test_a_parked_request_whose_preflight_failed_is_not_resolvable(store):
    store.load_pr(1).record_fix_request(
        "awaiting-review", "update", queued_at=NOW,
        result={"compile_preflight": {"exit": 1}})
    data.refresh()
    assert fix_queue.queue_entries()[0]["resolvable"] is False


def test_a_request_with_no_configured_preflight_is_still_resolvable(store):
    # A deployment with no verify.compile_cmd records None. The merge itself
    # resolving is the claim being made; the build check is corroboration.
    store.load_pr(1).record_fix_request(
        "awaiting-review", "update", queued_at=NOW,
        result={"compile_preflight": None})
    data.refresh()
    assert fix_queue.queue_entries()[0]["resolvable"] is True


def test_settled_requests_are_not_listed(store):
    store.load_pr(1).record_fix_request("pushed", "update", queued_at=NOW)
    data.refresh()
    assert fix_queue.queue_entries() == []


def test_the_queue_route_serves_the_reviewable_pile(store):
    from fastapi.testclient import TestClient

    from prospector_app.backend import app as appmod

    store.load_pr(1).record_fix_request(
        "awaiting-review", "update", queued_at=NOW, base_sha="c" * 40,
        result={"compile_preflight": {"exit": 0}})
    data.refresh()

    body = TestClient(appmod.app).get("/api/fix/queue").json()

    assert [r["pr"] for r in body["queue"]] == [1]
    assert body["queue"][0]["resolvable"] is True
    assert "runner" in body


def test_approving_a_fix_re_applies_the_reviewed_patch_verbatim(store, monkeypatch):
    # The bytes a person approved are the bytes that land: the push clones the
    # head and applies the stored patch, and never runs the agent again.
    monkeypatch.setattr(
        profile, "active",
        lambda: profile.RepoProfile(autofix=profile.AutofixPolicy(fixable_gates=("ci",))))
    _parked(store, "fix", patch=PATCH)
    probe = _Probe()
    monkeypatch.setattr(fix_worker, "_resubmit", probe)

    fix_worker.push_approved(1)

    assert store.load_pr(1).fix_request["status"] == "pushed"
    assert probe.applied == [PATCH]
    assert ("prepare",) in probe.calls


def test_an_approved_fix_hands_git_a_patch_it_can_apply(store, monkeypatch, tmp_path):
    # A stored patch is a captured diff with its final newline trimmed
    # (_diff_text); git apply rejects one that ends mid-line as corrupt.
    import subprocess
    monkeypatch.setattr(
        profile, "active",
        lambda: profile.RepoProfile(autofix=profile.AutofixPolicy(fixable_gates=("ci",))))

    def git(*args: str, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
                              cwd=tmp_path, input=stdin, capture_output=True, text=True,
                              check=True)

    git("init", "-q")
    (tmp_path / "a.ts").write_text("one\n  }\n}\n")
    git("add", "a.ts")
    git("commit", "-qm", "base")
    (tmp_path / "a.ts").write_text("two\n  }\n}\n")
    stored = fix_worker._diff_text(git("diff"))
    git("checkout", "--", "a.ts")
    assert not stored.endswith("\n")
    _parked(store, "fix", patch=stored)
    probe = _Probe()
    monkeypatch.setattr(fix_worker, "_resubmit", probe)

    fix_worker.push_approved(1)

    [applied] = probe.applied
    git("apply", "--check", "-", stdin=applied)
    assert store.load_pr(1).fix_request["status"] == "pushed"


def test_any_machine_can_push_an_approved_fix(store, monkeypatch):
    # The patch is rebuilt from the store, so the machine that authored it is
    # not the only one that can push it.
    monkeypatch.setattr(
        profile, "active",
        lambda: profile.RepoProfile(autofix=profile.AutofixPolicy(fixable_gates=("ci",))))
    _parked(store, "fix", patch=PATCH)
    rec = store.load_pr(1)
    req = dict(rec.fix_request or {})
    rec.record_fix_request("approved", "fix", queued_at=NOW, result=req["result"],
                           host="some-other-machine", head_sha=HEAD)
    data.refresh()
    monkeypatch.setattr(fix_worker, "_resubmit", _Probe())

    assert fix_worker.next_approved() == 1
    fix_worker.push_approved(1)
    assert store.load_pr(1).fix_request["status"] == "pushed"


def test_a_resolve_is_left_to_the_machine_holding_its_merge(store, monkeypatch):
    # The merge commit being approved lives in that machine's worktree; no other
    # can rebuild it, so no other may claim the push.
    _parked(store, "resolve")
    rec = store.load_pr(1)
    rec.record_fix_request("approved", "resolve", queued_at=NOW,
                           result={"message": "m"}, host="some-other-machine",
                           head_sha=HEAD)
    data.refresh()

    assert fix_worker.next_approved() is None


def test_an_approved_fix_without_its_patch_refuses(store, monkeypatch):
    # Nothing to re-apply means nothing to push — never a silent empty commit.
    monkeypatch.setattr(
        profile, "active",
        lambda: profile.RepoProfile(autofix=profile.AutofixPolicy(fixable_gates=("ci",))))
    _parked(store, "fix")
    probe = _Probe()
    monkeypatch.setattr(fix_worker, "_resubmit", probe)

    fix_worker.push_approved(1)

    assert store.load_pr(1).fix_request["status"] == "refused"
    assert not _pushed(probe)


@pytest.mark.parametrize("rc, stderr, status, field, named", [
    (1, RESUBMIT_CRASH, "failed", "error", "KeyError: 'x'"),
    (9, "resubmit: the patch does not apply to PR #1's head: error: patch failed: a.ts:1",
     "refused", "refused_reason", "no longer applies"),
], ids=["crash", "refusal"])
def test_an_approved_fix_whose_apply_stops_fails_a_crash_and_refuses_a_verdict(
        store, monkeypatch, rc, stderr, status, field, named):
    monkeypatch.setattr(
        profile, "active",
        lambda: profile.RepoProfile(autofix=profile.AutofixPolicy(fixable_gates=("ci",))))
    booked: list[str] = []
    monkeypatch.setattr(fix_worker.lane_health, "note_failure",
                        lambda lane, **kw: booked.append(lane))
    _parked(store, "fix", patch=PATCH)
    probe = _Probe(stderr=stderr, overrides={"apply": (rc, "")})
    monkeypatch.setattr(fix_worker, "_resubmit", probe)

    fix_worker.push_approved(1)

    req = store.load_pr(1).fix_request
    assert req["status"] == status
    assert named in req[field]
    assert req["result"]["output"] == stderr.strip()
    assert req["result"]["patch"] == PATCH
    assert booked == (["fix"] if status == "failed" else [])
    assert ("abort",) in probe.calls and not _pushed(probe)


# --- a conflicted rebase escalates to an agent-authored merge resolution --------

class _ConflictedResubmit:
    """A resubmit whose rebase pauses on conflicts and whose merge prepare
    pauses on the same paths; continue/diff then succeed."""

    def __init__(self, tmp_path):
        self.calls = []
        self.wt = str(tmp_path / "wt")
        self.merged = False

    def __call__(self, n, *args, stdin: str | None = None, unattended: bool = False):
        self.calls.append(args)
        rc, out = 0, ""
        if args[0] == "state":
            out = json.dumps({
                "phase": "ready" if self.merged else "conflicted",
                "mode": "merge" if self.merged else "rebase",
                "conflicts": [] if self.merged else ["one.txt"],
                "worktree": self.wt, "base_branch": "master"})
        elif args[0] == "diff":
            out = ("diff --git a/one.txt b/one.txt\n+resolved" if self.merged
                   else "diff --git a/one.txt b/one.txt\n+<<<<<<< conflict")
        elif args[0] == "continue":
            self.merged = True
        return type("R", (), {"returncode": rc, "stdout": out, "stderr": ""})()


def test_conflicted_rebase_escalates_to_agent_and_parks_resolve(store, monkeypatch, tmp_path):
    fix_queue.queue_pr(1, "rebase")
    fake = _ConflictedResubmit(tmp_path)
    monkeypatch.setattr(fix_worker, "_resubmit", fake)
    monkeypatch.setattr(fix_worker.resolve_conflicts, "resolve",
                        lambda wt, paths, **kw: {"resolutions": [
                            {"path": "one.txt", "rationale": "kept both"}]})

    fix_worker.run_one(1)

    req = store.load_pr(1).fix_request
    assert req["status"] == "awaiting-review"
    assert req["action"] == "resolve"
    assert req["result"]["resolutions"][0]["rationale"] == "kept both"
    assert req["result"]["conflict_paths"] == ["one.txt"]
    assert req["result"]["merge_diff"].startswith("diff ")
    assert "resolved" in req["result"]["patch"]
    assert ("continue",) in fake.calls
    assert not _pushed(fake)
    # the parked worktree is kept: no abort after the merge was prepared
    after_merge = fake.calls[fake.calls.index(("prepare", "--merge")):]
    assert ("abort",) not in after_merge


def test_a_queued_resolve_merges_and_parks_an_agent_resolution(store, monkeypatch, tmp_path):
    # A merge takes a head with merge commits, which a rebase refuses to flatten.
    fix_queue.queue_pr(1, "resolve")
    fake = _ConflictedResubmit(tmp_path)
    monkeypatch.setattr(fix_worker, "_resubmit", fake)
    monkeypatch.setattr(fix_worker.resolve_conflicts, "resolve",
                        lambda wt, paths, **kw: {"resolutions": [
                            {"path": "one.txt", "rationale": "kept both"}]})

    fix_worker.run_one(1)

    req = store.load_pr(1).fix_request
    assert req["status"] == "awaiting-review"
    assert req["action"] == "resolve"
    assert req["result"]["conflict_paths"] == ["one.txt"]
    assert req["result"]["merge_diff"].startswith("diff ")
    assert "resolved" in req["result"]["patch"]
    # One merge: the agent resolves in the worktree the trial merge paused in.
    assert [a for a in fake.calls if a[0] == "prepare"] == [("prepare", "--merge")]
    assert not _pushed(fake)


def test_a_queued_resolve_on_a_clean_merge_becomes_an_update(store, monkeypatch):
    fix_queue.queue_pr(1, "resolve")
    probe = _Probe(overrides={"state": (0, json.dumps({"phase": "ready", "conflicts": []}))})
    monkeypatch.setattr(fix_worker, "_resubmit", probe)
    called = []
    monkeypatch.setattr(fix_worker.resolve_conflicts, "resolve",
                        lambda *a, **kw: called.append(1))

    fix_worker.run_one(1)

    req = store.load_pr(1).fix_request
    assert req["status"] == "awaiting-review"
    assert req["action"] == "update"
    assert not called
    assert req["result"]["patch"].startswith("diff ")
    assert probe.calls[:3] == [("prepare", "--merge"), ("state",), ("diff",)]
    assert not _pushed(probe)


def test_a_hunted_resolve_waits_for_the_hunt_resolve_opt_in(store, monkeypatch, tmp_path):
    fix_queue.queue_pr(1, "resolve", source="auto")
    fake = _ConflictedResubmit(tmp_path)
    monkeypatch.setattr(fix_worker, "_resubmit", fake)
    called = []
    monkeypatch.setattr(fix_worker.resolve_conflicts, "resolve",
                        lambda *a, **kw: called.append(1))

    fix_worker.run_one(1)

    assert store.load_pr(1).fix_request["status"] == "refused"
    assert not called
    assert fake.calls[-1] == ("abort",)


def test_resubmit_chatter_is_not_a_patch(store, monkeypatch):
    fix_queue.queue_pr(1, "rebase")
    probe = _Probe(overrides={
        "state": (0, json.dumps({"phase": "ready", "conflicts": []})),
        ("diff", "--whole"): (0, "resubmit: no changes yet in /wt — author the edits first.")})
    monkeypatch.setattr(fix_worker, "_resubmit", probe)

    fix_worker.run_one(1)

    req = store.load_pr(1).fix_request
    assert req["status"] == "refused"
    assert "produced no change" in req["refused_reason"]


def test_auto_queued_conflicted_rebase_keeps_the_refusal(store, monkeypatch, tmp_path):
    fix_queue.queue_pr(1, "rebase", source="auto")
    fake = _ConflictedResubmit(tmp_path)
    monkeypatch.setattr(fix_worker, "_resubmit", fake)
    called = []
    monkeypatch.setattr(fix_worker.resolve_conflicts, "resolve",
                        lambda *a, **kw: called.append(1))

    fix_worker.run_one(1)

    req = store.load_pr(1).fix_request
    assert req["status"] == "refused"
    assert not called
    assert ("prepare", "--merge") not in fake.calls


def test_auto_queued_conflicted_rebase_escalates_when_opted_in(store, monkeypatch, tmp_path):
    monkeypatch.setenv("TRIAGE_FIX_HUNT_RESOLVE", "1")
    fix_queue.queue_pr(1, "rebase", source="auto")
    fake = _ConflictedResubmit(tmp_path)
    monkeypatch.setattr(fix_worker, "_resubmit", fake)
    monkeypatch.setattr(fix_worker.resolve_conflicts, "resolve",
                        lambda wt, paths, **kw: {"resolutions": [
                            {"path": "one.txt", "rationale": "kept both"}]})

    fix_worker.run_one(1)

    req = store.load_pr(1).fix_request
    assert req["status"] == "awaiting-review"
    assert req["action"] == "resolve"
    assert req["source"] == "auto"
    assert not _pushed(fake)


def test_a_hunted_rebase_waits_for_capacity_before_an_agent_resolves(store, monkeypatch,
                                                                      tmp_path):
    monkeypatch.setenv("TRIAGE_FIX_HUNT_RESOLVE", "1")
    _gate(monkeypatch, False)
    booked: list[str] = []
    monkeypatch.setattr(fix_worker.lane_health, "note_failure",
                        lambda lane, **kw: booked.append(lane))
    fix_queue.queue_pr(1, "rebase", source="auto")
    fake = _ConflictedResubmit(tmp_path)
    monkeypatch.setattr(fix_worker, "_resubmit", fake)
    monkeypatch.setattr(fix_worker.resolve_conflicts, "resolve",
                        lambda *a, **kw: pytest.fail("an agent resolved while paused"))

    fix_worker.run_one(1)

    req = store.load_pr(1).fix_request
    assert req["status"] == "failed" and "capacity" in req["error"]
    assert ("prepare", "--merge") not in fake.calls
    assert booked == []
    [ending] = [r.raw["stats"] for r in store.runs() if getattr(r, "phase", "") == "fix:single"]
    assert ending["status"] == "failed" and ending["kind"] == capacity.PAUSED_KIND


def test_a_rebase_held_for_capacity_waits_for_the_gate_not_the_cooldown(store, monkeypatch,
                                                                       tmp_path):
    # The head is known to need an agent, so re-running its rebase while the gate
    # stays shut only pauses on the same conflicts again. It waits for the gate
    # however old its failure is; other PRs' rebases go on meanwhile.
    from datetime import datetime, timedelta, timezone
    monkeypatch.setenv("TRIAGE_FIX_HUNT_RESOLVE", "1")
    _gate(monkeypatch, False)
    fix_queue.queue_pr(1, "rebase", source="auto")
    monkeypatch.setattr(fix_worker, "_resubmit", _ConflictedResubmit(tmp_path))
    fix_worker.run_one(1)
    rec = store.load_pr(1).raw
    rec["fix_request"]["finished_at"] = (datetime.now(timezone.utc) - timedelta(
        seconds=fix_worker.FAILED_RETRY_COOLDOWN_SECONDS + 60)).isoformat()
    store.save_pr(rec)
    data.refresh()

    assert fix_worker.next_auto() is None
    other = {**rec, "pr": 2}
    other.pop("fix_request")
    store.save_pr(other)
    data.refresh()
    assert fix_worker.next_auto() == ("rebase", 2, None)
    _gate(monkeypatch, True)
    assert fix_worker.next_auto() == ("rebase", 1, None)


def test_agent_give_up_refuses_with_reason(store, monkeypatch, tmp_path):
    fix_queue.queue_pr(1, "rebase")
    fake = _ConflictedResubmit(tmp_path)
    monkeypatch.setattr(fix_worker, "_resubmit", fake)
    monkeypatch.setattr(fix_worker.resolve_conflicts, "resolve",
                        lambda wt, paths, **kw: {"give_up": "the sides contradict"})

    fix_worker.run_one(1)

    req = store.load_pr(1).fix_request
    assert req["status"] == "refused"
    assert "the sides contradict" in req["refused_reason"]
    after_merge = fake.calls[fake.calls.index(("prepare", "--merge")):]
    assert ("abort",) in after_merge


def test_resolve_agent_with_blocked_edits_fails_instead_of_refusing(store, monkeypatch,
                                                                    tmp_path):
    # An edit grant that never reached the agent is the machine's fault: the
    # ending must be retryable, not a verdict that rests the head.
    fix_queue.queue_pr(1, "rebase")
    fake = _ConflictedResubmit(tmp_path)
    monkeypatch.setattr(fix_worker, "_resubmit", fake)
    monkeypatch.setattr(fix_worker.resolve_conflicts, "resolve",
                        lambda wt, paths, **kw: (_ for _ in ()).throw(
                            headless_agent.EditsBlockedError(
                                "the edit grant did not reach the agent")))

    fix_worker.run_one(1)

    req = store.load_pr(1).fix_request
    assert req["status"] == "failed"
    assert "edit grant" in req["error"]
    after_merge = fake.calls[fake.calls.index(("prepare", "--merge")):]
    assert ("abort",) in after_merge
    assert _failure_kind(store) == "agent-edits"


def test_resolve_preflight_failure_refuses_and_aborts(store, monkeypatch, tmp_path):
    fix_queue.queue_pr(1, "rebase")
    fake = _ConflictedResubmit(tmp_path)
    monkeypatch.setattr(fix_worker, "_resubmit", fake)
    monkeypatch.setattr(fix_worker.resolve_conflicts, "resolve",
                        lambda wt, paths, **kw: {"resolutions": [
                            {"path": "one.txt", "rationale": "kept both"}]})
    monkeypatch.setattr(fix_worker, "_preflight",
                        lambda n, patch: {"exit": 1, "error_excerpt": "boom"})

    fix_worker.run_one(1)

    req = store.load_pr(1).fix_request
    assert req["status"] == "refused"
    after_merge = fake.calls[fake.calls.index(("prepare", "--merge")):]
    assert ("abort",) in after_merge


@pytest.mark.parametrize("rc, stderr, status, field, named", [
    (1, RESUBMIT_CRASH, "failed", "error", "KeyError: 'x'"),
    (10, "resubmit: conflict markers or whitespace errors remain; nothing was staged:\n"
         "one.txt:3: leftover conflict marker",
     "refused", "refused_reason", "did not pass the merge checks: resubmit: conflict markers"),
], ids=["crash", "refusal"])
def test_a_resolution_whose_continue_stops_fails_a_crash_and_refuses_a_verdict(
        store, monkeypatch, tmp_path, rc, stderr, status, field, named):
    booked: list[str] = []
    monkeypatch.setattr(fix_worker.lane_health, "note_failure",
                        lambda lane, **kw: booked.append(lane))
    fix_queue.queue_pr(1, "rebase")
    paused = json.dumps({"phase": "conflicted", "conflicts": ["one.txt"],
                         "worktree": str(tmp_path / "wt"), "base_branch": "master"})
    probe = _Probe(stderr=stderr, overrides={"state": (0, paused), "continue": (rc, "")})
    monkeypatch.setattr(fix_worker, "_resubmit", probe)
    monkeypatch.setattr(fix_worker.resolve_conflicts, "resolve",
                        lambda wt, paths, **kw: {"resolutions": [
                            {"path": "one.txt", "rationale": "kept both"}]})

    fix_worker.run_one(1)

    req = store.load_pr(1).fix_request
    assert req["status"] == status
    assert named in req[field]
    assert req["result"]["conflict_paths"] == ["one.txt"]
    assert booked == (["fix"] if status == "failed" else [])
    assert probe.calls[-1] == ("abort",) and not _pushed(probe)
    if status == "failed":
        assert req["result"]["output"] == stderr.strip()
        assert _failure_kind(store) == "helper-crash"


def test_a_resolution_that_leaves_no_change_rests_the_head(store, monkeypatch, tmp_path):
    booked: list[str] = []
    monkeypatch.setattr(fix_worker.lane_health, "note_failure",
                        lambda lane, **kw: booked.append(lane))
    fix_queue.queue_pr(1, "rebase")
    paused = json.dumps({"phase": "conflicted", "conflicts": ["one.txt"],
                         "worktree": str(tmp_path / "wt"), "base_branch": "master"})
    probe = _Probe(overrides={"state": (0, paused), "continue": (0, ""), "diff": (0, "")})
    monkeypatch.setattr(fix_worker, "_resubmit", probe)
    monkeypatch.setattr(fix_worker.resolve_conflicts, "resolve",
                        lambda wt, paths, **kw: {"resolutions": [
                            {"path": "one.txt", "rationale": "kept the base"}]})

    fix_worker.run_one(1)

    req = store.load_pr(1).fix_request
    assert req["status"] == "refused"
    assert "no change against the base" in req["refused_reason"]
    assert booked == []
    assert probe.calls[-1] == ("abort",) and not _pushed(probe)


def test_approved_resolve_pushes_the_kept_tree_without_rederiving(store, monkeypatch):
    store.load_pr(1).record_fix_request(
        "approved", "resolve", queued_at=NOW,
        result={"patch": "diff", "conflict_paths": ["one.txt"]}, head_sha=HEAD)
    data.refresh()
    probe = _Probe()
    monkeypatch.setattr(fix_worker, "_resubmit", probe)

    fix_worker.push_approved(1)

    assert probe.calls == [("push",)]
    assert store.load_pr(1).fix_request["status"] == "pushed"


# --- an agent-authored fix ------------------------------------------------------

def _queue_fix(guidance: str | None = "bound the retry loop") -> None:
    fix_queue.queue_pr(1, "fix", guidance=guidance)


def _fix_probe() -> _Probe:
    """A resubmit whose `prepare` leaves a readable worktree — what the fix path
    reads the agent's edits out of."""
    return _Probe(overrides={"state": (0, json.dumps({"phase": "prepared",
                                                      "mode": "edit",
                                                      "worktree": "/wt"}))})


def _authored(monkeypatch, verdict: dict | None = None, capture: dict | None = None):
    """Stub the authoring agent, recording the kwargs it was driven with."""
    def fake_author(worktree, **kw):
        if capture is not None:
            capture.update(kw, worktree=worktree)
        return verdict or {"summary": "Bound the retry loop",
                           "changes": [{"path": "a.ts", "rationale": "added a cap"}]}
    monkeypatch.setattr(fix_worker.author_fix, "author", fake_author)


def _reviewed(monkeypatch, verdict: dict | None = None, capture: dict | None = None):
    def fake_review(worktree, patch, **kw):
        if capture is not None:
            capture.update(kw, worktree=worktree, patch=patch)
        return verdict or {"verdict": "safe", "reason": "local and bounded",
                           "concerns": []}
    monkeypatch.setattr(fix_worker.review_fix, "review", fake_review)


def test_an_authored_fix_parks_with_its_rationale_and_pushes_nothing(store, monkeypatch):
    _queue_fix()
    probe = _fix_probe()
    monkeypatch.setattr(fix_worker, "_resubmit", probe)
    _authored(monkeypatch)
    _reviewed(monkeypatch)

    fix_worker.run_one(1)

    req = store.load_pr(1).fix_request
    assert req["status"] == "awaiting-review"
    assert req["action"] == "fix"
    assert req["result"]["changes"][0]["rationale"] == "added a cap"
    assert req["result"]["review_verdict"]["verdict"] == "safe"
    assert req["result"]["message"] == "Bound the retry loop"
    assert not _pushed(probe)


def test_an_authored_fix_discloses_the_pins_the_host_refreshed(store, monkeypatch):
    _queue_fix()
    probe = _fix_probe()
    probe.overrides["diff"] = (0, "diff --git a/a.ts b/a.ts\n+x\n"
                                  "diff --git a/tests/pins.json b/tests/pins.json\n+y")
    monkeypatch.setattr(fix_worker, "_resubmit", probe)
    _authored(monkeypatch)
    _reviewed(monkeypatch)
    refreshed: list[str] = []

    def refresh(wt):
        refreshed.append(wt)
        return ["tests/pins.json"]
    monkeypatch.setattr(fix_worker.blob_pins, "refresh", refresh)

    fix_worker.run_one(1)

    req = store.load_pr(1).fix_request
    assert refreshed == ["/wt"]
    assert req["result"]["changes"] == [
        {"path": "a.ts", "rationale": "added a cap"},
        {"path": "tests/pins.json", "rationale": fix_worker.blob_pins.RATIONALE}]
    assert req["status"] == "awaiting-review"


def test_a_pin_refresh_git_cannot_read_fails_the_fix(store, monkeypatch):
    _queue_fix()
    probe = _fix_probe()
    monkeypatch.setattr(fix_worker, "_resubmit", probe)
    _authored(monkeypatch)
    _reviewed(monkeypatch)

    def refresh(wt):
        raise subprocess.CalledProcessError(128, ["git", "ls-files"])
    monkeypatch.setattr(fix_worker.blob_pins, "refresh", refresh)

    fix_worker.run_one(1)

    req = store.load_pr(1).fix_request
    assert req["status"] == "failed" and "blob pins" in req["error"]
    assert ("abort",) in probe.calls and not _pushed(probe)


def test_an_authored_fix_keeps_the_checks_the_agent_ran(store, monkeypatch, tmp_path):
    # The agent's sandbox runs are the only evidence of whether its change was
    # exercised; the worker collects them off the check tool's file and stores
    # them on the request, and a stale file from an earlier run is not read.
    monkeypatch.setenv("TRIAGE_VERIFY_SCRATCH", str(tmp_path / "scratch"))
    stale = sandbox_check.checks_path(1)
    stale.parent.mkdir(parents=True)
    stale.write_text(json.dumps({"kind": "typecheck", "exit": 20}) + "\n")
    _queue_fix()
    monkeypatch.setattr(fix_worker, "_resubmit", _fix_probe())

    def fake_author(worktree, **kw):
        sandbox_check.checks_path(1).write_text(
            json.dumps({"kind": "typecheck", "files": [], "cmd": "tsc", "exit": 0,
                        "error_kind": None, "error": None, "error_excerpt": None,
                        "duration_s": 9.0, "at": NOW}) + "\n"
            + json.dumps({"kind": "test", "files": ["a.test.ts"], "cmd": "vitest a.test.ts",
                          "exit": None, "error_kind": "infrastructure",
                          "error": "TimeoutError: lock", "error_excerpt": None,
                          "duration_s": 0.1, "at": NOW}) + "\n")
        return {"summary": "Bound the retry loop",
                "changes": [{"path": "a.ts", "rationale": "added a cap"}]}
    monkeypatch.setattr(fix_worker.author_fix, "author", fake_author)
    _reviewed(monkeypatch)

    fix_worker.run_one(1)

    req = store.load_pr(1).fix_request
    assert req["status"] == "awaiting-review"
    checks = req["result"]["checks"]
    assert [(c["kind"], c["exit"], c["error_kind"]) for c in checks] == [
        ("typecheck", 0, None), ("test", None, "infrastructure")]
    assert not sandbox_check.checks_path(1).exists()


def test_a_declined_fix_still_keeps_the_checks_the_agent_ran(store, monkeypatch, tmp_path):
    monkeypatch.setenv("TRIAGE_VERIFY_SCRATCH", str(tmp_path / "scratch"))
    _queue_fix()
    monkeypatch.setattr(fix_worker, "_resubmit", _fix_probe())

    def fake_author(worktree, **kw):
        p = sandbox_check.checks_path(1)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"kind": "typecheck", "exit": 20}) + "\n")
        return {"give_up": "the typecheck fails before my change"}
    monkeypatch.setattr(fix_worker.author_fix, "author", fake_author)

    fix_worker.run_one(1)

    req = store.load_pr(1).fix_request
    assert req["status"] == "refused"
    assert [c["kind"] for c in req["result"]["checks"]] == ["typecheck"]


def test_an_authored_fix_parks_its_patch_and_drops_its_worktree(store, monkeypatch):
    # The reviewed patch is the artifact, so the clone is released and the
    # approval is not tied to this machine.
    _queue_fix()
    probe = _fix_probe()
    monkeypatch.setattr(fix_worker, "_resubmit", probe)
    _authored(monkeypatch)
    _reviewed(monkeypatch)

    fix_worker.run_one(1)

    req = store.load_pr(1).fix_request
    assert req["status"] == "awaiting-review"
    assert req["result"]["patch"].startswith("diff ")
    assert ("abort",) in probe.calls


def test_the_operators_guidance_becomes_the_agents_goal(store, monkeypatch):
    _queue_fix("drop the retry loop, keep the timeout")
    monkeypatch.setattr(fix_worker, "_resubmit", _fix_probe())
    seen: dict = {}
    _authored(monkeypatch, capture=seen)
    _reviewed(monkeypatch)

    fix_worker.run_one(1)

    assert "drop the retry loop, keep the timeout" in seen["goal"]


def test_an_unguided_fix_aims_at_the_outstanding_findings(store, monkeypatch):
    rec = store.load_pr(1).raw
    rec["reviews"]["greptile"]["score"] = 3
    rec["greptile_review"] = {"severity": "defects", "against_head_sha": HEAD,
                              "checked_at": NOW,
                              "findings": [{"headline": "retry never exits",
                                            "class": "substantive", "why": "still there"}]}
    store.save_pr(rec)
    data.refresh()
    monkeypatch.setattr(
        profile, "active",
        lambda: profile.RepoProfile(autofix=profile.AutofixPolicy(fixable_gates=("review",))))
    fix_queue.queue_pr(1, "fix")
    monkeypatch.setattr(fix_worker, "_resubmit", _fix_probe())
    seen: dict = {}
    _authored(monkeypatch, capture=seen)
    _reviewed(monkeypatch)

    fix_worker.run_one(1)

    assert seen["findings"][0]["headline"] == "retry never exits"


def _sub_bar_review(store, findings: list[dict] | None = None,
                    summary: str | None = None, reviewed_sha: str = HEAD) -> None:
    """A PR Greptile scored 3/5 at `reviewed_sha`, with the given digest and
    stored summary."""
    rec = store.load_pr(1).raw
    rec["reviews"]["greptile"].update({"score": 3, "reviewed_sha": reviewed_sha,
                                       "summary": summary})
    rec["greptile_review"] = {"severity": "defects" if findings else "clean",
                              "against_head_sha": HEAD, "checked_at": NOW,
                              "findings": findings or []}
    store.save_pr(rec)
    data.refresh()


def test_the_review_summary_is_evidence_when_the_digest_has_no_findings(store, monkeypatch):
    # Greptile's reasons for a sub-bar score live in its summary comment, which
    # names defects even when it left no inline comment for the digest to carry.
    _sub_bar_review(store, summary="The armSilenceTimer guard misses terminalResultSeen.")
    monkeypatch.setattr(
        profile, "active",
        lambda: profile.RepoProfile(autofix=profile.AutofixPolicy(fixable_gates=("review",))))
    fix_queue.queue_pr(1, "fix")
    monkeypatch.setattr(fix_worker, "_resubmit", _fix_probe())
    seen: dict = {}
    _authored(monkeypatch, capture=seen)
    reviewed: dict = {}
    _reviewed(monkeypatch, capture=reviewed)

    fix_worker.run_one(1)

    assert "misses terminalResultSeen" in seen["review_summary"]
    assert "misses terminalResultSeen" in reviewed["review_summary"]


def test_a_summary_for_another_head_is_not_evidence(store, monkeypatch):
    # A stale verdict describes a head the author moved past: its summary is not
    # a fix goal, so the request refuses for want of evidence.
    _sub_bar_review(store, summary="stale reasoning", reviewed_sha="b" * 40)
    monkeypatch.setattr(
        profile, "active",
        lambda: profile.RepoProfile(autofix=profile.AutofixPolicy(fixable_gates=("review",))))
    fix_queue.queue_pr(1, "fix")
    probe = _fix_probe()
    monkeypatch.setattr(fix_worker, "_resubmit", probe)
    _authored(monkeypatch)
    _reviewed(monkeypatch)

    fix_worker.run_one(1)

    req = store.load_pr(1).fix_request
    assert req["status"] == "refused" and "Nothing to aim" in req["refused_reason"]
    assert ("prepare",) not in probe.calls


def test_a_fix_with_nothing_to_aim_at_refuses_before_any_agent_runs(store, monkeypatch):
    _sub_bar_review(store)
    monkeypatch.setattr(
        profile, "active",
        lambda: profile.RepoProfile(autofix=profile.AutofixPolicy(fixable_gates=("review",))))
    fix_queue.queue_pr(1, "fix")
    probe = _fix_probe()
    monkeypatch.setattr(fix_worker, "_resubmit", probe)
    _authored(monkeypatch, verdict=None,
              capture=None)
    monkeypatch.setattr(fix_worker.author_fix, "author",
                        lambda *a, **k: pytest.fail("agent ran with no evidence"))

    fix_worker.run_one(1)

    req = store.load_pr(1).fix_request
    assert req["status"] == "refused" and "Nothing to aim" in req["refused_reason"]
    assert probe.calls == []


def _design_failing(store) -> None:
    """Greptile at the bar, a blocking and a minor design finding at the head."""
    rec = store.load_pr(1).raw
    rec["reviews"]["design"] = {
        "kind": "review", "reviewed_sha": HEAD, "checks": [],
        "extra": {"rubric": reviewers.DESIGN_RUBRIC}, "summary": "design prose",
        "findings": [{"severity": "blocking", "title": "duplicates src/util.ts pad",
                      "body": "use pad", "path": "src/a.ts", "line": 3,
                      "verification": {"verdict": "confirmed", "reason": "r"},
                      "resolved": False, "outdated": False},
                     {"severity": "minor", "title": "naming", "body": "n", "path": "src/a.ts",
                      "line": 4, "resolved": False, "outdated": False}]}
    store.save_pr(rec)
    data.refresh()


@pytest.mark.parametrize("mode", ["advisory", "gate"])
def test_design_findings_aim_a_fix_only_when_the_profile_names_design(store, monkeypatch, mode):
    _design_failing(store)
    monkeypatch.setenv("TRIAGE_DESIGN_REVIEW", mode)
    review_policy.reset()
    monkeypatch.setattr(fix_worker, "_resubmit", _fix_probe())
    _reviewed(monkeypatch)
    for gates_, aimed in ((("review",), []), (("design",), ["duplicates src/util.ts pad"])):
        monkeypatch.setattr(profile, "active", lambda g=gates_: profile.RepoProfile(
            autofix=profile.AutofixPolicy(fixable_gates=g)))
        _queue_fix(None)
        seen: dict = {}
        _authored(monkeypatch, capture=seen)
        fix_worker.run_one(1)
        assert [f["headline"] for f in seen.get("findings", [])] == aimed


def _withholding_profile(monkeypatch, *, fixable_gates: tuple[str, ...] = ("review",)) -> None:
    monkeypatch.setattr(profile, "active", lambda: profile.RepoProfile(
        codeowners=profile.CodeownersPolicy(gated_globs=("skills/**",), owners=("@core",)),
        autofix=profile.AutofixPolicy(deny_globs=(".github/**",), fixable_gates=fixable_gates)))


def test_findings_all_on_withheld_paths_refuse_before_any_agent_runs(store, monkeypatch):
    # Every change that meets this goal fails the re-gate over the finished
    # patch, so the request refuses first, naming the paths, and spends no
    # agent time.
    _sub_bar_review(store, findings=[
        {"headline": "skill prose drifts", "class": "substantive", "why": "still there",
         "path": "skills/agent/SKILL.md", "line": 3},
        {"headline": "workflow typo", "class": "nitpick", "why": "still there",
         "path": ".github/workflows/ci.yml", "line": 9}])
    _withholding_profile(monkeypatch)
    fix_queue.queue_pr(1, "fix")
    probe = _fix_probe()
    monkeypatch.setattr(fix_worker, "_resubmit", probe)
    monkeypatch.setattr(fix_worker.author_fix, "author",
                        lambda *a, **k: pytest.fail("agent ran on withheld paths"))

    fix_worker.run_one(1)

    req = store.load_pr(1).fix_request
    assert req["status"] == "refused"
    assert "skills/agent/SKILL.md" in req["refused_reason"]
    assert ".github/workflows/ci.yml" in req["refused_reason"]
    assert probe.calls == []


def test_a_finding_on_an_open_path_lets_the_agent_run(store, monkeypatch):
    _sub_bar_review(store, findings=[
        {"headline": "skill prose drifts", "class": "substantive", "why": "still there",
         "path": "skills/agent/SKILL.md", "line": 3},
        {"headline": "retry never exits", "class": "substantive", "why": "still there",
         "path": "src/retry.ts", "line": 12}])
    _withholding_profile(monkeypatch)
    fix_queue.queue_pr(1, "fix")
    monkeypatch.setattr(fix_worker, "_resubmit", _fix_probe())
    seen: dict = {}
    _authored(monkeypatch, capture=seen)
    _reviewed(monkeypatch)

    fix_worker.run_one(1)

    assert store.load_pr(1).fix_request["status"] == "awaiting-review"
    assert seen["withheld_globs"] == ("skills/**", ".github/**")


def test_a_finding_without_a_path_lets_the_agent_run(store, monkeypatch):
    # A pathless finding points somewhere the store cannot see, so only the
    # agent can say whether the goal needs a withheld path.
    _sub_bar_review(store, findings=[
        {"headline": "skill prose drifts", "class": "substantive", "why": "still there",
         "path": "skills/agent/SKILL.md", "line": 3},
        {"headline": "naming is inconsistent", "class": "nitpick", "why": "still there"}])
    _withholding_profile(monkeypatch)
    fix_queue.queue_pr(1, "fix")
    monkeypatch.setattr(fix_worker, "_resubmit", _fix_probe())
    _authored(monkeypatch)
    _reviewed(monkeypatch)

    fix_worker.run_one(1)

    assert store.load_pr(1).fix_request["status"] == "awaiting-review"


def test_a_failing_check_is_a_target_when_the_findings_are_withheld(store, monkeypatch):
    _sub_bar_review(store, findings=[
        {"headline": "skill prose drifts", "class": "substantive", "why": "still there",
         "path": "skills/agent/SKILL.md", "line": 3}])
    _withholding_profile(monkeypatch, fixable_gates=("review", "ci"))
    monkeypatch.setattr(fix_worker.gh, "check_runs",
                        lambda sha: [{"name": "build", "conclusion": "failure"}])
    fix_queue.queue_pr(1, "fix")
    monkeypatch.setattr(fix_worker, "_resubmit", _fix_probe())
    seen: dict = {}
    _authored(monkeypatch, capture=seen)
    _reviewed(monkeypatch)

    fix_worker.run_one(1)

    assert store.load_pr(1).fix_request["status"] == "awaiting-review"
    assert seen["ci_failures"] == ["build"]


def test_guidance_aims_past_withheld_findings(store, monkeypatch):
    # The operator's typed goal is the goal; the findings ride along as evidence.
    _sub_bar_review(store, findings=[
        {"headline": "skill prose drifts", "class": "substantive", "why": "still there",
         "path": "skills/agent/SKILL.md", "line": 3}])
    _withholding_profile(monkeypatch)
    _queue_fix("bound the retry loop in src/retry.ts")
    monkeypatch.setattr(fix_worker, "_resubmit", _fix_probe())
    _authored(monkeypatch)
    _reviewed(monkeypatch)

    fix_worker.run_one(1)

    assert store.load_pr(1).fix_request["status"] == "awaiting-review"


def test_the_agent_gets_the_pr_diff_and_the_sandbox_sees_pr_plus_edits(store, monkeypatch,
                                                                       tmp_path):
    _queue_fix()
    monkeypatch.setattr(fix_worker, "_resubmit", _fix_probe())
    seen: dict = {}
    _authored(monkeypatch, capture=seen)
    _reviewed(monkeypatch)
    preflighted: list[str] = []
    monkeypatch.setattr(fix_worker, "_preflight",
                        lambda n, patch: (preflighted.append(patch), {"exit": 0})[1])

    fix_worker.run_one(1)

    assert seen["diff_path"].endswith("pr.patch") and seen["head_sha"] == HEAD
    # The agent's edits were written against the PR's tree, so the sandbox
    # applies the PR's diff first and the edits after it.
    (patch,) = preflighted
    assert patch.startswith(PR_DIFF)
    assert patch.endswith("diff --git a/a.ts b/a.ts\n+x")


def test_a_pr_diff_that_cannot_be_fetched_fails_the_request_before_the_agent(store,
                                                                             monkeypatch):
    _queue_fix()
    probe = _fix_probe()
    monkeypatch.setattr(fix_worker, "_resubmit", probe)
    monkeypatch.setattr(fix_worker.verify_driver, "fetch_patch",
                        lambda pr, head: (_ for _ in ()).throw(
                            fix_worker.verify_driver.FetchFailure("gh down")))
    monkeypatch.setattr(fix_worker.author_fix, "author",
                        lambda *a, **k: pytest.fail("agent ran without the PR diff"))

    fix_worker.run_one(1)

    req = store.load_pr(1).fix_request
    assert req["status"] == "failed" and "gh down" in req["error"]
    assert probe.calls == []
    assert _failure_kind(store) == "github"


def test_a_give_up_refuses_with_the_agents_reason(store, monkeypatch):
    _queue_fix()
    probe = _fix_probe()
    monkeypatch.setattr(fix_worker, "_resubmit", probe)
    _authored(monkeypatch, {"give_up": "the finding needs a product call"})
    _reviewed(monkeypatch)

    fix_worker.run_one(1)

    req = store.load_pr(1).fix_request
    assert req["status"] == "refused"
    assert "product call" in req["refused_reason"]
    assert not _pushed(probe)
    assert ("abort",) in probe.calls


def test_a_rejected_change_refuses_and_keeps_the_patch_visible(store, monkeypatch):
    # The operator should be able to see what the reviewer turned down.
    _queue_fix()
    probe = _fix_probe()
    monkeypatch.setattr(fix_worker, "_resubmit", probe)
    _authored(monkeypatch)
    _reviewed(monkeypatch, {"verdict": "unsafe", "reason": "breaks parse() callers",
                            "concerns": ["parse() now throws"]})

    fix_worker.run_one(1)

    req = store.load_pr(1).fix_request
    assert req["status"] == "refused"
    assert "breaks parse() callers" in req["refused_reason"]
    assert req["result"]["patch"].startswith("diff ")
    assert req["result"]["review_verdict"]["concerns"] == ["parse() now throws"]
    assert not _pushed(probe)


def test_a_hunted_fix_the_reviewer_rejects_goes_to_the_author(store, monkeypatch,
                                                              handback_live):
    fix_queue.queue_pr(1, "fix", source="auto", guidance="bound the retry loop")
    monkeypatch.setattr(fix_worker, "_resubmit", _fix_probe())
    _authored(monkeypatch)
    _reviewed(monkeypatch, {"verdict": "unsafe", "reason": "breaks parse() callers",
                            "concerns": []})
    fix_worker.run_one(1)
    req = store.load_pr(1).fix_request
    assert req["status"] == "refused" and req["result"]["handed_back"]["kind"] == "fix"
    [(kind, _, body)] = handback_live["writes"]
    assert kind == "comment" and "review feedback" in body


def test_an_undisclosed_edit_refuses(store, monkeypatch):
    # The patch touches a.ts; the agent only admitted to b.ts.
    _queue_fix()
    probe = _fix_probe()
    monkeypatch.setattr(fix_worker, "_resubmit", probe)
    _authored(monkeypatch, {"summary": "s",
                            "changes": [{"path": "b.ts", "rationale": "r"}]})
    _reviewed(monkeypatch)

    fix_worker.run_one(1)

    req = store.load_pr(1).fix_request
    assert req["status"] == "refused"
    assert not _pushed(probe)


def test_the_authored_patch_is_regated_on_the_paths_it_really_touched(store, monkeypatch):
    # The queue-time gate judged the PR's existing paths. What the agent wrote is
    # judged too, or an agent could author its way onto a withheld path.
    _queue_fix()
    monkeypatch.setattr(
        profile, "active",
        lambda: profile.RepoProfile(autofix=profile.AutofixPolicy(deny_globs=("*.ts",))))
    probe = _fix_probe()
    monkeypatch.setattr(fix_worker, "_resubmit", probe)
    _authored(monkeypatch)
    _reviewed(monkeypatch)

    fix_worker.run_one(1)

    req = store.load_pr(1).fix_request
    assert req["status"] == "refused"
    assert "withholds from autofix" in req["refused_reason"]
    assert not _pushed(probe)


def test_the_reviewer_never_sees_a_patch_the_gate_already_refused(store, monkeypatch):
    # Ordering matters for cost and for reach: a patch on a withheld path is not
    # a judgment call, so it never reaches the reviewing agent.
    _queue_fix()
    monkeypatch.setattr(
        profile, "active",
        lambda: profile.RepoProfile(autofix=profile.AutofixPolicy(deny_globs=("*.ts",))))
    monkeypatch.setattr(fix_worker, "_resubmit", _fix_probe())
    _authored(monkeypatch)
    seen: dict = {}
    _reviewed(monkeypatch, capture=seen)

    fix_worker.run_one(1)

    assert store.load_pr(1).fix_request["status"] == "refused"
    assert seen == {}


def test_guidance_survives_the_claim_and_the_approval(store, monkeypatch):
    # Guidance is what authorizes a fix where the profile names no fixable
    # gates. Every transition rewrites the whole section, so if it is dropped
    # anywhere the operator's own approved change refuses at the push.
    _queue_fix("drop the retry loop")
    monkeypatch.setattr(fix_worker, "_resubmit", _fix_probe())
    _authored(monkeypatch)
    _reviewed(monkeypatch)

    fix_worker.run_one(1)
    assert store.load_pr(1).fix_request["guidance"] == "drop the retry loop"

    fix_queue.approve_pr(1, dry_run=False)
    probe = _fix_probe()
    monkeypatch.setattr(fix_worker, "_resubmit", probe)
    fix_worker.push_approved(1)

    req = store.load_pr(1).fix_request
    assert req["status"] == "pushed", req.get("refused_reason")


# --- terminal records keep their head stamp -------------------------------------

def test_terminal_records_carry_the_head_they_ran_against(store, monkeypatch):
    # The one-attempt-per-head guard reads the stamp off refused/failed/pushed
    # records; a terminal record that dropped it would re-arm the PR instantly.
    fix_queue.queue_pr(1, "update")
    probe = _Probe(rc=8)  # base conflicts → refused
    monkeypatch.setattr(fix_worker, "_resubmit", probe)
    fix_worker.run_one(1)
    req = store.load_pr(1).fix_request
    assert req["status"] == "refused"
    assert req["against_head_sha"] == HEAD


# --- hunting agent-authored fixes -----------------------------------------------

def _fixable_pr(n: int = 2) -> dict:
    """A CI-passing, mergeable PR scored below the review bar at its current
    head — what the fix hunt targets."""
    return {"pr": n,
            "meta": {"title": "below bar", "state": "open", "head_sha": HEAD},
            "signals": {"ci": "passing", "mergeable": True,
                        "checked_at": NOW, "against_head_sha": HEAD},
            "reviews": reviews_section(HEAD, NOW, greptile=greptile_entry(4, HEAD))}


@pytest.fixture
def fix_profile(monkeypatch):
    p = profile.RepoProfile(autofix=profile.AutofixPolicy(fixable_gates=("review",)))
    monkeypatch.setattr(profile, "active", lambda: p)


def _describable_pr(n: int = 5) -> dict:
    """A CI-passing, mergeable PR whose only open Greptile finding at its head
    is about the description — what the describe hunt targets."""
    entry = greptile_entry(4, HEAD)
    entry["findings"] = [{"title": "PR description is missing required template sections",
                          "body": "**PR description is missing required template sections**",
                          "resolved": False, "outdated": False, "path": "README.md"}]
    return {"pr": n,
            "meta": {"title": "docs only", "state": "open", "head_sha": HEAD,
                     "body": "Adds a paragraph."},
            "signals": {"ci": "passing", "mergeable": True,
                        "checked_at": NOW, "against_head_sha": HEAD},
            "reviews": reviews_section(HEAD, NOW, greptile=entry)}


def test_hunter_queues_describe_for_a_description_only_nit(store, fix_profile, monkeypatch):
    monkeypatch.setenv("TRIAGE_FIX_HUNT_FIX", "1")
    store.save_pr(_describable_pr())
    data.refresh()
    assert fix_worker.auto_fixable(data.prs()[5]) == ("describe", None)


def test_a_code_finding_beside_the_description_nit_is_a_fix_not_a_describe(
        store, fix_profile, monkeypatch):
    monkeypatch.setenv("TRIAGE_FIX_HUNT_FIX", "1")
    rec = _describable_pr()
    rec["reviews"]["greptile"]["findings"].append(
        {"title": "retry loop never exits", "body": "x", "resolved": False, "outdated": False})
    store.save_pr(rec)
    data.refresh()
    assert fix_worker.auto_fixable(data.prs()[5]) == ("fix", None)


def test_a_head_the_required_checks_never_ran_on_is_hunted_as_an_update(store, monkeypatch):
    monkeypatch.delenv("TRIAGE_FIX_HUNT_FIX", raising=False)
    store.save_pr({"pr": 6, "meta": {"title": "t", "state": "open", "head_sha": HEAD},
                   "signals": {"ci": "unreported", "mergeable": True,
                               "checked_at": NOW, "against_head_sha": HEAD},
                   "reviews": reviews_section(HEAD, NOW, greptile=greptile_entry(5, HEAD))})
    data.refresh()
    assert fix_worker.auto_fixable(data.prs()[6]) == ("update", None)
    rec = store.load_pr(6).raw
    rec["fix_request"] = {"status": "refused", "action": "update", "source": "auto",
                          "against_head_sha": HEAD, "finished_at": NOW}
    store.save_pr(rec)
    data.refresh()
    assert fix_worker.auto_fixable(data.prs()[6]) is None


def test_a_head_whose_workflows_await_approval_is_not_hunted(store, monkeypatch):
    store.save_pr({"pr": 6, "meta": {"title": "t", "state": "open", "head_sha": HEAD},
                   "signals": {"ci": "awaiting-approval", "mergeable": True,
                               "checked_at": NOW, "against_head_sha": HEAD},
                   "reviews": reviews_section(HEAD, NOW, greptile=greptile_entry(5, HEAD))})
    data.refresh()
    assert fix_worker.auto_fixable(data.prs()[6]) is None


def _fake_describe_inputs(monkeypatch, tmp_path):
    monkeypatch.setattr(fix_worker.describe_pr, "fetch_template", lambda: "## What Changed\n")
    monkeypatch.setattr(fix_worker.describe_pr, "required_sections", lambda: ("What Changed",))
    monkeypatch.setattr(fix_worker.gh, "fetch_pr",
                        lambda n: {"title": "docs only", "body": "Adds a paragraph."})
    patch = tmp_path / "pr.patch"
    patch.write_text("diff --git a b\n")
    monkeypatch.setattr(fix_worker.verify_driver, "fetch_patch", lambda n, sha: patch)


def test_describe_parks_the_new_body_and_posts_nothing(store, monkeypatch, tmp_path):
    store.save_pr(_describable_pr())
    data.refresh()
    fix_queue.queue_pr(5, "describe")
    _fake_describe_inputs(monkeypatch, tmp_path)
    monkeypatch.setattr(fix_worker.describe_pr, "describe",
                        lambda **kw: {"body": "## What Changed\n- a paragraph\n\n"
                                              "## Original description\nAdds a paragraph.\n"})
    posted = []
    monkeypatch.setattr(fix_worker.safety_guard, "chat_bot_run",
                        lambda argv, **kw: posted.append(argv))

    fix_worker.run_one(5)

    req = store.load_pr(5).fix_request
    assert req["status"] == "awaiting-review"
    assert req["action"] == "describe"
    assert req["result"]["body"].startswith("## What Changed")
    assert req["result"]["previous_body"] == "Adds a paragraph."
    assert posted == []


def test_approved_describe_posts_as_the_bot_and_retriggers(store, monkeypatch, tmp_path):
    store.save_pr(_describable_pr())
    data.refresh()
    fix_queue.queue_pr(5, "describe")
    _fake_describe_inputs(monkeypatch, tmp_path)
    monkeypatch.setattr(fix_worker.describe_pr, "describe",
                        lambda **kw: {"body": "## What Changed\n- a\n"})
    fix_worker.run_one(5)
    fix_queue.approve_pr(5, dry_run=False)

    posted = []
    monkeypatch.setattr("pipeline.bot_token.get", lambda: "tok")
    monkeypatch.setattr(fix_worker.safety_guard, "chat_bot_run",
                        lambda argv, **kw: (posted.append(argv),
                                             type("R", (), {"returncode": 0, "stdout": "ok",
                                                            "stderr": ""})())[1])
    logged = []
    monkeypatch.setattr(fix_worker.activity, "record", lambda kind, **f: logged.append((kind, f)))
    retriggered = []
    monkeypatch.setattr(fix_worker, "_retrigger_review", lambda n: retriggered.append(n))

    fix_worker.push_approved(5)

    req = store.load_pr(5).fix_request
    assert req["status"] == "pushed"
    argv = posted[0]
    assert argv[:4] == ["gh", "pr", "edit", "5"] and "--body-file" in argv
    assert logged and logged[0][0] == "pr-edit" and logged[0][1]["pr"] == 5
    assert retriggered == [5]


def test_approved_describe_without_a_bot_token_fails_and_posts_nothing(
        store, monkeypatch, tmp_path):
    store.save_pr(_describable_pr())
    data.refresh()
    fix_queue.queue_pr(5, "describe")
    _fake_describe_inputs(monkeypatch, tmp_path)
    monkeypatch.setattr(fix_worker.describe_pr, "describe",
                        lambda **kw: {"body": "## What Changed\n- a\n"})
    fix_worker.run_one(5)
    fix_queue.approve_pr(5, dry_run=False)
    monkeypatch.setattr("pipeline.bot_token.get", lambda: None)
    posted = []
    monkeypatch.setattr(fix_worker.safety_guard, "chat_bot_run",
                        lambda argv, **kw: posted.append(argv))

    fix_worker.push_approved(5)

    req = store.load_pr(5).fix_request
    assert req["status"] == "failed"
    assert "bot token" in req["error"]
    assert posted == []


def test_describe_give_up_refuses_with_the_reason(store, monkeypatch, tmp_path):
    store.save_pr(_describable_pr())
    data.refresh()
    fix_queue.queue_pr(5, "describe")
    _fake_describe_inputs(monkeypatch, tmp_path)
    monkeypatch.setattr(fix_worker.describe_pr, "describe",
                        lambda **kw: {"give_up": "the diff is binary"})
    fix_worker.run_one(5)
    req = store.load_pr(5).fix_request
    assert req["status"] == "refused"
    assert "the diff is binary" in req["refused_reason"]


def test_hunter_ignores_fix_without_the_opt_in(store, fix_profile, monkeypatch):
    monkeypatch.delenv("TRIAGE_FIX_HUNT_FIX", raising=False)
    store.save_pr(_fixable_pr())
    data.refresh()
    assert fix_worker.auto_fixable(data.prs()[2]) is None


def test_hunter_queues_fix_with_the_opt_in(store, fix_profile, monkeypatch):
    monkeypatch.setenv("TRIAGE_FIX_HUNT_FIX", "1")
    store.save_pr(_fixable_pr())
    data.refresh()
    assert fix_worker.auto_fixable(data.prs()[2]) == ("fix", None)


def test_one_fix_attempt_per_head(store, fix_profile, monkeypatch):
    monkeypatch.setenv("TRIAGE_FIX_HUNT_FIX", "1")
    rec = _fixable_pr()
    rec["fix_request"] = {"status": "refused", "action": "fix",
                          "against_head_sha": HEAD}
    store.save_pr(rec)
    data.refresh()
    assert fix_worker.auto_fixable(data.prs()[2]) is None
    # A moved head re-arms the PR.
    rec["fix_request"] = {"status": "refused", "action": "fix",
                          "against_head_sha": "b" * 40}
    store.save_pr(rec)
    data.refresh()
    assert fix_worker.auto_fixable(data.prs()[2]) == ("fix", None)


def test_mechanical_pool_runs_while_the_fix_slots_are_full(store, fix_profile, monkeypatch):
    monkeypatch.setenv("TRIAGE_FIX_HUNT_FIX", "1")
    monkeypatch.setenv("TRIAGE_FIX_HUNT_LIMIT", "1")
    parked = _fixable_pr(3)
    parked["fix_request"] = {"status": "awaiting-review", "action": "fix", "source": "auto"}
    store.save_pr(parked)
    store.save_pr(_fixable_pr(2))
    data.refresh()
    # PR 2 is a fix candidate and PR 1 a rebase; the one slot is held by PR 3.
    assert fix_worker.next_auto() == ("rebase", 1, None)


def test_a_resolve_ending_rests_the_rebase_hunt(store):
    rec = store.load_pr(1).raw
    rec["fix_request"] = {"status": "refused", "action": "resolve",
                          "against_head_sha": rec["meta"]["head_sha"]}
    store.save_pr(rec)
    data.refresh()
    assert fix_worker.auto_fixable(data.prs()[1]) is None


def test_plain_reason_names_why_a_rebase_stopped():
    out = "resubmit: PR #7 contains merge commits; automatic rebasing refuses to flatten that history."
    assert fix_worker.plain_reason(9, out) == (
        "The rebase couldn't be completed automatically. PR #7 contains merge commits; "
        "automatic rebasing refuses to flatten that history.")
    assert fix_worker.plain_reason(9, "") == "The rebase couldn't be completed automatically."


def test_plain_reason_names_the_exception_a_crash_ended_on():
    why = fix_worker.plain_reason(1, RESUBMIT_CRASH)
    assert why.endswith("KeyError: 'x'")
    assert "Traceback" not in why and "File " not in why
    # Chained tracebacks end on the exception that propagated; frames that
    # wrap across lines stay indented, so the exception is the first line
    # back at the margin.
    chained = ("warning: a line on stderr before the crash\n" + RESUBMIT_CRASH
               + "\nDuring handling of the above exception, another exception occurred:\n\n"
               "Traceback (most recent call last):\n"
               '  File "subprocess.py", line 1268, in _check_timeout\n'
               "    raise TimeoutExpired(\n"
               "    ...<2 lines>...\n"
               "            stderr=b''.join(stderr_seq) if stderr_seq else None)\n"
               "subprocess.TimeoutExpired: Command '['git', 'clone']' timed out after "
               "300 seconds\n")
    assert fix_worker.plain_reason(1, chained).endswith(
        "subprocess.TimeoutExpired: Command '['git', 'clone']' timed out after 300 seconds")


def test_fix_hunt_respects_the_in_flight_cap(store, fix_profile, monkeypatch):
    monkeypatch.setenv("TRIAGE_FIX_HUNT_FIX", "1")
    monkeypatch.setenv("TRIAGE_FIX_HUNT_LIMIT", "1")
    running = _fixable_pr(3)
    running["fix_request"] = {"status": "running", "action": "fix", "source": "auto"}
    store.save_pr(running)
    store.save_pr(_fixable_pr(2))
    # Drop PR 1 below the mechanical hunt's review bar so only fixes compete.
    one = store.load_pr(1).raw
    one["reviews"]["greptile"]["score"] = 4
    store.save_pr(one)
    data.refresh()
    assert fix_worker.next_auto() is None


def test_hunt_order_fix_first_then_nits_then_tiers(store, fix_profile, monkeypatch):
    monkeypatch.setenv("TRIAGE_FIX_HUNT_FIX", "1")
    # PR numbers deliberately run against the priority order, so a first-match
    # scan by number would pick every one of these wrong.
    three = _fixable_pr(2)
    three["reviews"]["greptile"]["score"] = 3
    four = _fixable_pr(3)
    nits = _fixable_pr(4)
    nits["greptile_review"] = {"severity": "nits", "checked_at": NOW,
                               "against_head_sha": HEAD}
    for rec in (three, four, nits):
        store.save_pr(rec)
    data.refresh()
    # A fix slot is free, so the agent lane leads PR 1's rebase.
    assert fix_worker.next_auto() == ("fix", 4, None)  # nits beat score tiers
    nits2 = store.load_pr(4).raw
    nits2["fix_request"] = {"status": "running", "action": "fix"}
    store.save_pr(nits2)
    data.refresh()
    assert fix_worker.next_auto() == ("fix", 3, None)  # 4/5 beats 3/5


@pytest.fixture
def retriggers(monkeypatch) -> list[int]:
    """The PRs a push asked the reviewers to look at again."""
    asked: list[int] = []
    monkeypatch.setattr("pipeline.bot_token.get", lambda: None)
    monkeypatch.setattr(fix_worker.executor, "retrigger_review",
                        lambda n, rid, **kw: asked.append(n) or {"status": "dry-run"})
    return asked


def test_authored_fix_pushes_when_autopush_names_fix(store, monkeypatch, retriggers):
    monkeypatch.setenv("TRIAGE_FIX_AUTOPUSH", "fix")
    _queue_fix()
    probe = _fix_probe()
    monkeypatch.setattr(fix_worker, "_resubmit", probe)
    _authored(monkeypatch)
    _reviewed(monkeypatch)

    fix_worker.run_one(1)

    req = store.load_pr(1).fix_request
    assert req["status"] == "pushed"
    assert _pushed(probe)
    # The pushed fix is what the reviewers' verdict must now judge.
    assert retriggers == [1]


def test_a_failed_retrigger_leaves_the_push_standing(store, monkeypatch):
    monkeypatch.setenv("TRIAGE_FIX_AUTOPUSH", "fix")
    attempts = []
    monkeypatch.setattr("pipeline.bot_token.get", lambda: "tok")
    monkeypatch.setattr(fix_worker.executor, "retrigger_review",
                        lambda *a, **k: attempts.append(a) or (_ for _ in ()).throw(
                            RuntimeError("no network")))
    _queue_fix()
    monkeypatch.setattr(fix_worker, "_resubmit", _fix_probe())
    _authored(monkeypatch)
    _reviewed(monkeypatch)

    fix_worker.run_one(1)

    assert attempts
    assert store.load_pr(1).fix_request["status"] == "pushed"


def test_a_failed_ending_is_hunted_again_once_it_cools(store, monkeypatch):
    # A failure is the machine's, not a verdict on the code: the PR rests only
    # for the cooldown, then a recovered worker picks it back up unprompted.
    from datetime import datetime, timedelta, timezone
    rec = store.load_pr(1).raw
    just_now = datetime.now(timezone.utc).isoformat()
    rec["fix_request"] = {"status": "failed", "action": "rebase", "source": "auto",
                          "against_head_sha": HEAD, "finished_at": just_now,
                          "error": "the autofix worker restarted mid-run"}
    store.save_pr(rec)
    data.refresh()
    assert fix_worker.auto_fixable(data.prs()[1]) is None
    long_ago = (datetime.now(timezone.utc) - timedelta(
        seconds=fix_worker.FAILED_RETRY_COOLDOWN_SECONDS + 60)).isoformat()
    rec["fix_request"]["finished_at"] = long_ago
    store.save_pr(rec)
    data.refresh()
    assert fix_worker.auto_fixable(data.prs()[1]) == ("rebase", None)


def _fail_hunted_rebase(store, kind: str = "run-failed") -> None:
    """Queue, claim and fail PR 1's hunted rebase, then age the failure past
    the cooldown."""
    from datetime import datetime, timedelta, timezone
    fix_queue.queue_pr(1, "rebase", source="auto")
    claimed = store.claim_fix_request(1, host=settings.worker_id())
    fix_worker._fail(1, claimed, "the sandbox could not run", kind=kind)
    rec = store.load_pr(1).raw
    rec["fix_request"]["finished_at"] = (datetime.now(timezone.utc) - timedelta(
        seconds=fix_worker.FAILED_RETRY_COOLDOWN_SECONDS + 60)).isoformat()
    store.save_pr(rec)
    data.refresh()


def test_a_head_that_keeps_failing_rests_from_the_hunter(store, monkeypatch):
    for _ in range(fix_worker.HUNT_MAX_FAILURES - 1):
        _fail_hunted_rebase(store)
        assert fix_worker.next_auto() == ("rebase", 1, None)
    _fail_hunted_rebase(store, kind=capacity.PAUSED_KIND)  # ran nothing
    assert fix_worker.next_auto() == ("rebase", 1, None)
    _fail_hunted_rebase(store)
    assert store.load_pr(1).fix_request["failures"] == fix_worker.HUNT_MAX_FAILURES
    assert fix_worker.next_auto() is None
    # A new head is new work.
    rec = store.load_pr(1).raw
    rec["meta"]["head_sha"] = "b" * 40
    for section in ("signals", "drift", "reviews"):
        rec[section]["against_head_sha"] = "b" * 40
    store.save_pr(rec)
    data.refresh()
    fix_queue.queue_pr(1, "rebase", source="auto")
    assert "failures" not in store.load_pr(1).fix_request


def test_an_agent_that_does_not_land_is_a_failure_not_a_verdict(store, monkeypatch):
    _queue_fix()
    probe = _fix_probe()
    monkeypatch.setattr(fix_worker, "_resubmit", probe)
    monkeypatch.setattr(fix_worker.author_fix, "author",
                        lambda *a, **k: (_ for _ in ()).throw(
                            RuntimeError("claude did not exit within 1800s")))
    _reviewed(monkeypatch)

    fix_worker.run_one(1)

    req = store.load_pr(1).fix_request
    assert req["status"] == "failed" and "1800s" in req["error"]
    assert ("abort",) in probe.calls and not _pushed(probe)


def test_a_reviewer_without_a_verdict_fails_the_request_and_keeps_the_patch(store,
                                                                            monkeypatch):
    _queue_fix()
    probe = _fix_probe()
    monkeypatch.setattr(fix_worker, "_resubmit", probe)
    _authored(monkeypatch)
    _reviewed(monkeypatch, {"verdict": "unsafe", "concerns": [], "failed": True,
                            "reason": "the reviewing agent did not finish: timeout"})

    fix_worker.run_one(1)

    req = store.load_pr(1).fix_request
    assert req["status"] == "failed" and "did not finish" in req["error"]
    assert req["result"]["patch"].startswith("diff --git")
    assert not _pushed(probe)


def test_a_broken_sandbox_fails_while_a_failed_compile_refuses(store, monkeypatch):
    # Same gate outcome — nothing is pushed — but a sandbox that could not run
    # is the machine's problem and the hunter may retry it; a compile that ran
    # and failed is a verdict on the change.
    for pf, status in (({"cmd": "pnpm -r typecheck", "error": "docker: daemon down"},
                        "failed"),
                       ({"cmd": "pnpm -r typecheck", "exit": 20, "error_excerpt": "TS2345"},
                        "refused")):
        _queue_fix()
        monkeypatch.setattr(fix_worker, "_resubmit", _fix_probe())
        _authored(monkeypatch)
        _reviewed(monkeypatch)
        monkeypatch.setattr(fix_worker, "_preflight", lambda n, patch, pf=pf: pf)

        fix_worker.run_one(1)

        req = store.load_pr(1).fix_request
        assert req["status"] == status, pf
        assert req["result"]["compile_preflight"] == pf


def test_a_refused_rebase_is_not_hunted_again_at_the_same_head(store, monkeypatch):
    # Without this the hunter ping-pongs on the lowest-numbered conflicted PRs,
    # re-attempting the same refused rebase every sweep.
    rec = store.load_pr(1).raw
    rec["fix_request"] = {"status": "refused", "action": "rebase",
                          "against_head_sha": HEAD, "source": "auto"}
    store.save_pr(rec)
    data.refresh()
    assert fix_worker.auto_fixable(data.prs()[1]) is None
    # A moved head re-arms the PR.
    rec["fix_request"] = {"status": "refused", "action": "rebase",
                          "against_head_sha": "b" * 40, "source": "auto"}
    store.save_pr(rec)
    data.refresh()
    assert fix_worker.auto_fixable(data.prs()[1]) == ("rebase", None)


# --- the resolve auto-review lane -----------------------------------------------

RESOLVE_RESULT = {
    "patch": "diff --git a/one.txt b/one.txt\n+resolved",
    "merge_diff": "diff --git a/one.txt b/one.txt\n+<<<<<<< conflict",
    "conflict_paths": ["one.txt"],
    "resolutions": [{"path": "one.txt", "rationale": "kept both"}],
    "compile_preflight": {"exit": 0},
    "message": "Merge current base, conflicts agent-resolved",
}


def _parked_resolve(store, host: str | None = "me", head: str = HEAD,
                    result: dict | None = None) -> None:
    import socket
    store.load_pr(1).record_fix_request(
        "awaiting-review", "resolve", queued_at=NOW, source="auto",
        result=dict(result if result is not None else RESOLVE_RESULT),
        host=socket.gethostname() if host == "me" else host, head_sha=head)
    data.refresh()


class _ReadyMergeResubmit(_Probe):
    """A resubmit holding a completed merge worktree for PR 1."""

    def __init__(self, tmp_path):
        super().__init__()
        self.wt = str(tmp_path / "wt")

    def __call__(self, n, *args, stdin: str | None = None, unattended: bool = False):
        if args[0] == "state":
            self.calls.append(args)
            out = json.dumps({"phase": "ready", "mode": "merge",
                              "conflicts": [], "worktree": self.wt,
                              "base_branch": "master"})
            return type("R", (), {"returncode": 0, "stdout": out, "stderr": ""})()
        return super().__call__(n, *args, stdin=stdin)


@pytest.fixture
def review_lane(store, monkeypatch, tmp_path):
    """The lane with its subprocess boundaries mocked: evidence assembly is
    canned, both reviewers say safe, the sandbox run passes."""
    monkeypatch.setenv("TRIAGE_FIX_AUTOPUSH", "resolve")
    fake = _ReadyMergeResubmit(tmp_path)
    monkeypatch.setattr(fix_worker, "_resubmit", fake)
    monkeypatch.setattr(fix_worker.resolve_evidence, "history",
                        lambda wt, paths: "one.txt: abc #101")
    monkeypatch.setattr(fix_worker.resolve_evidence, "store_context",
                        lambda rec: "a retry fix")
    monkeypatch.setattr(fix_worker.resolve_evidence, "related_tests",
                        lambda wt, paths: ["tests/test_one.py"])
    reviews: list[dict] = []
    review_calls: list[dict] = []

    def fake_review(wt, **kw):
        review_calls.append({"worktree": wt, **kw})
        if reviews:
            return reviews.pop(0)
        return {"verdict": "safe", "reason": "ok", "concerns": []}

    monkeypatch.setattr(fix_worker.review_resolve, "review", fake_review)
    runs: list[str] = []
    run_patches: list[str] = []

    def fake_run(pr, head, patch, cmd, runs_tests=False):
        assert runs_tests
        runs.append(cmd)
        run_patches.append(patch.read_text())
        return {"exit": 0, "cmd": cmd}

    monkeypatch.setattr(fix_worker.compile_preflight, "run_command_for_patch",
                        fake_run)
    fix_worker._review_backoff.clear()
    return {"resubmit": fake, "reviews": reviews, "runs": runs,
            "review_calls": review_calls, "run_patches": run_patches}


def _parked_fix(store) -> None:
    import socket
    store.load_pr(1).record_fix_request(
        "awaiting-review", "fix", queued_at=NOW, result={"patch": "diff x"},
        host=socket.gethostname(), head_sha=HEAD)
    data.refresh()


@pytest.mark.parametrize("autopush, park, picked", [
    ("update,rebase", lambda st: _parked_resolve(st), None),
    ("resolve", lambda st: _parked_resolve(st), 1),
    ("resolve", lambda st: _parked_resolve(st, host="some-other-machine"), None),
    # A record without a host stamp has its worktree on an unknown machine;
    # judging it here could only cancel work another machine can still push.
    ("resolve", lambda st: _parked_resolve(st, host=None), None),
    ("resolve", _parked_fix, None),
    ("resolve", lambda st: _parked_resolve(st, result={**RESOLVE_RESULT,
                                                      "auto_review": {"reviews": []}}), None),
], ids=["flag-off", "this-hosts-resolve", "other-host", "hostless", "not-a-resolve",
        "already-judged"])
def test_the_lane_judges_only_this_hosts_unjudged_resolves(store, monkeypatch, autopush,
                                                          park, picked):
    monkeypatch.setenv("TRIAGE_FIX_AUTOPUSH", autopush)
    park(store)
    assert fix_worker.next_reviewable() == picked


_REJECTED = {"tier": {"tier": 2, "pinned_by": ["a.ts"]},
             "reviews": [{"lens": "behavior", "verdict": "unsafe", "reason": "x"}],
             "bar": {"ok": False, "reason": "x"}}


@pytest.mark.parametrize("gates, budget, extra, picked", [
    (("objection",), 5, {}, 1),
    (("objection",), 5, {"rounds": [{"objection": {}}]}, None),
    (("objection",), 0, {}, None),
    (("ci",), 5, {}, None),
    (("objection",), 5, {"auto_review": {**_REJECTED, "tier": {"tier": 0}}}, None),
], ids=["owed", "already-continued", "budget-spent", "not-opted-in", "tier-0"])
def test_a_rejection_no_continuation_answered_is_judged_again(store, monkeypatch, gates,
                                                              budget, extra, picked):
    monkeypatch.setenv("TRIAGE_FIX_AUTOPUSH", "resolve")
    monkeypatch.setattr(profile, "active", lambda: profile.RepoProfile(
        autofix=profile.AutofixPolicy(fixable_gates=gates)))
    monkeypatch.setattr(fix_worker.objections, "budget_left", lambda st, w: budget)
    fix_worker._review_backoff.clear()
    _parked_resolve(store, result={**RESOLVE_RESULT, "auto_review": _REJECTED, **extra})
    assert fix_worker.next_reviewable() == picked


def test_a_refused_budget_rests_the_owed_resolve(store, monkeypatch):
    monkeypatch.setenv("TRIAGE_FIX_AUTOPUSH", "resolve")
    monkeypatch.setattr(profile, "active", lambda: profile.RepoProfile(
        autofix=profile.AutofixPolicy(fixable_gates=("objection",))))
    reads: list[int] = []
    monkeypatch.setattr(fix_worker.objections, "budget_left",
                        lambda st, w: reads.append(1) or 0)
    fix_worker._review_backoff.clear()
    _parked_resolve(store, result={**RESOLVE_RESULT, "auto_review": _REJECTED})
    assert fix_worker.next_reviewable() is None
    assert fix_worker.next_reviewable() is None
    assert len(reads) == 1


def test_an_owed_continuation_starts_from_the_stamped_rejection(review_lane, store,
                                                                 monkeypatch):
    monkeypatch.setattr(fix_worker, "_may_continue", lambda rec, objection: True)
    continued: list[tuple[dict, dict]] = []
    monkeypatch.setattr(fix_worker, "_continue_resolve",
                        lambda n, rec, claimed, head, wt, result, stamp, objection:
                        continued.append((stamp, objection)))
    _parked_resolve(store, result={**RESOLVE_RESULT, "auto_review": _REJECTED})
    fix_worker.review_parked_resolve(1)
    assert review_lane["review_calls"] == []
    [(stamp, objection)] = continued
    assert stamp["reviews"] == _REJECTED["reviews"]
    assert objection["kind"] == "resolve-review"


def test_a_clean_bar_approves_for_the_push_lane(review_lane, store):
    _parked_resolve(store)
    fix_worker.review_parked_resolve(1)
    req = store.load_pr(1).fix_request
    assert req["status"] == "approved"
    auto = req["result"]["auto_review"]
    assert [r["verdict"] for r in auto["reviews"]] == ["safe", "safe"]
    assert auto["tests"]["run"]["exit"] == 0
    assert auto["bar"]["ok"] is True
    assert fix_worker.next_approved() == 1


def test_an_unsafe_review_stays_parked_with_the_reason(review_lane, store):
    review_lane["reviews"].extend([
        {"verdict": "safe", "reason": "ok", "concerns": []},
        {"verdict": "unsafe", "reason": "drops the base side's guard",
         "concerns": []}])
    _parked_resolve(store)
    fix_worker.review_parked_resolve(1)
    req = store.load_pr(1).fix_request
    assert req["status"] == "awaiting-review"
    assert req["result"]["auto_review"]["bar"]["ok"] is False
    assert "guard" in req["result"]["auto_review"]["bar"]["reason"]
    assert fix_worker.next_reviewable() is None  # not re-judged


def test_an_unsafe_first_review_skips_the_second_and_the_sandbox(review_lane, store):
    review_lane["reviews"].append(
        {"verdict": "unsafe", "reason": "half-kept hunk", "concerns": []})
    _parked_resolve(store)
    fix_worker.review_parked_resolve(1)
    req = store.load_pr(1).fix_request
    assert req["status"] == "awaiting-review"
    assert len(req["result"]["auto_review"]["reviews"]) == 1
    assert review_lane["runs"] == []


def test_a_tier0_conflict_is_reviewed_and_tested_but_parks(review_lane, store):
    _parked_resolve(store, result={**RESOLVE_RESULT,
                                   "conflict_paths": ["package.json"]})
    fix_worker.review_parked_resolve(1)
    req = store.load_pr(1).fix_request
    auto = req["result"]["auto_review"]
    assert req["status"] == "awaiting-review"
    assert [r["lens"] for r in auto["reviews"]] == ["behavior", "history"]
    assert auto["tests"]["run"]["exit"] == 0
    assert auto["bar"]["ok"] is False
    assert "tier 0" in auto["bar"]["reason"]


def test_a_tier0_objection_parks_without_a_continuation(review_lane, store, monkeypatch):
    monkeypatch.setattr(fix_worker, "_may_continue", lambda rec, objection: True)
    monkeypatch.setattr(fix_worker, "_continue_resolve",
                        lambda *a, **kw: pytest.fail("a tier-0 resolve was continued"))
    review_lane["reviews"].append(
        {"verdict": "unsafe", "reason": "drops a warn event", "concerns": []})
    _parked_resolve(store, result={**RESOLVE_RESULT,
                                   "conflict_paths": ["package.json"]})
    fix_worker.review_parked_resolve(1)
    auto = store.load_pr(1).fix_request["result"]["auto_review"]
    assert auto["reviews"][0]["verdict"] == "unsafe"
    assert auto["tests"] is None
    assert auto["bar"]["ok"] is False


def test_a_tier0_stamp_without_reviews_is_judged_again(review_lane, store):
    _parked_resolve(store, result={
        **RESOLVE_RESULT, "conflict_paths": ["package.json"],
        "auto_review": {"tier": {"tier": 0, "pinned_by": ["package.json"]},
                        "reviews": [], "tests": None,
                        "bar": {"ok": False, "reason": "tier 0"}}})
    assert fix_worker.next_reviewable() == 1
    fix_worker.review_parked_resolve(1)
    assert len(store.load_pr(1).fix_request["result"]["auto_review"]["reviews"]) == 2
    assert fix_worker.next_reviewable() is None


def test_failing_related_tests_stay_parked(review_lane, store, monkeypatch):
    monkeypatch.setattr(fix_worker.compile_preflight, "run_command_for_patch",
                        lambda pr, head, patch, cmd, runs_tests=False: {"exit": 1, "cmd": cmd})
    _parked_resolve(store)
    fix_worker.review_parked_resolve(1)
    req = store.load_pr(1).fix_request
    assert req["status"] == "awaiting-review"
    assert "test" in req["result"]["auto_review"]["bar"]["reason"]


@pytest.fixture
def handback_live(monkeypatch):
    """Hand-backs on, against a live PR still open at HEAD whose author was
    active `days_ago` days ago; the bot's writes are recorded, not made."""
    from datetime import datetime, timedelta, timezone
    from prospector_app.backend import handback
    monkeypatch.setenv("TRIAGE_FIX_HANDBACK", "live")
    state = {"days_ago": 2, "writes": []}
    monkeypatch.setattr(handback, "live_state", lambda n: {
        "state": "open", "head": HEAD, "author": "contrib",
        "last_active": datetime.now(timezone.utc) - timedelta(days=state["days_ago"])})
    monkeypatch.setattr("pipeline.bot_token.get", lambda: "tok")
    monkeypatch.setattr(handback.executor, "hand_back_comment",
                        lambda n, body, **kw: state["writes"].append(("comment", n, body))
                        or {"status": "executed"})
    monkeypatch.setattr(handback.executor, "execute_pr",
                        lambda n, action, **kw: state["writes"].append(
                            ("close", n, action.comment)) or {"status": "executed"})
    return state


def test_a_judged_rejection_of_a_hunted_resolve_goes_to_the_author(
        review_lane, store, handback_live):
    review_lane["reviews"].append(
        {"verdict": "unsafe", "reason": "drops the base side's guard", "concerns": []})
    _parked_resolve(store)
    fix_worker.review_parked_resolve(1)
    req = store.load_pr(1).fix_request
    assert req["status"] == "refused"
    assert req["result"]["handed_back"]["do"] == "comment"
    assert "Handed back to the author." in req["refused_reason"]
    [(kind, n, body)] = handback_live["writes"]
    assert (kind, n) == ("comment", 1)
    assert "@contrib" in body and "`one.txt`" in body and HEAD[:12] in body
    assert ("abort",) in review_lane["resubmit"].calls


def test_a_silent_contributor_is_closed_instead(review_lane, store, handback_live):
    handback_live["days_ago"] = 45
    review_lane["reviews"].append({"verdict": "unsafe", "reason": "r", "concerns": []})
    _parked_resolve(store)
    fix_worker.review_parked_resolve(1)
    assert store.load_pr(1).fix_request["result"]["handed_back"]["do"] == "close"
    assert [w[0] for w in handback_live["writes"]] == ["close"]


def test_a_maintainer_is_never_closed(review_lane, store, handback_live):
    handback_live["days_ago"] = 45
    rec = store.load_pr(1).raw
    rec["meta"] |= {"author": "lead", "author_association": "MEMBER"}
    store.save_pr(rec)
    data.refresh()
    review_lane["reviews"].append({"verdict": "unsafe", "reason": "r", "concerns": []})
    _parked_resolve(store)
    fix_worker.review_parked_resolve(1)
    assert [w[0] for w in handback_live["writes"]] == ["comment"]


def test_a_tier0_resolve_stays_parked_for_the_operator(review_lane, store, handback_live):
    _parked_resolve(store, result={**RESOLVE_RESULT, "conflict_paths": ["package.json"]})
    fix_worker.review_parked_resolve(1)
    req = store.load_pr(1).fix_request
    assert req["status"] == "awaiting-review"
    assert req["result"]["auto_review"]["bar"]["judged"] is False
    assert handback_live["writes"] == []


def test_an_operators_resolve_stays_parked(review_lane, store, handback_live):
    review_lane["reviews"].append({"verdict": "unsafe", "reason": "r", "concerns": []})
    import socket
    store.load_pr(1).record_fix_request(
        "awaiting-review", "resolve", queued_at=NOW, result=dict(RESOLVE_RESULT),
        host=socket.gethostname(), head_sha=HEAD)
    data.refresh()
    fix_worker.review_parked_resolve(1)
    assert store.load_pr(1).fix_request["status"] == "awaiting-review"
    assert handback_live["writes"] == []


def test_a_dry_run_hand_back_is_delivered_once_live(review_lane, store, handback_live,
                                                   monkeypatch):
    monkeypatch.setenv("TRIAGE_FIX_HANDBACK", "dry-run")
    monkeypatch.setattr(fix_worker.handback.executor, "hand_back_comment",
                        lambda n, body, **kw: {"status": "dry-run"})
    review_lane["reviews"].append({"verdict": "unsafe", "reason": "r", "concerns": []})
    _parked_resolve(store)
    fix_worker.review_parked_resolve(1)
    req = store.load_pr(1).fix_request
    assert req["status"] == "refused" and req["result"]["handed_back"]["status"] == "dry-run"
    assert fix_worker.hand_back_backlog() == []  # dry-run makes no writes
    monkeypatch.setenv("TRIAGE_FIX_HANDBACK", "live")
    monkeypatch.setattr(fix_worker.handback.executor, "hand_back_comment",
                        lambda n, body, **kw: handback_live["writes"].append(n)
                        or {"status": "executed"})
    assert fix_worker.hand_back_backlog() == [1]
    req = store.load_pr(1).fix_request
    assert req["result"]["handed_back"]["status"] == "executed"
    assert req["refused_reason"].endswith("Handed back to the author.")
    assert "(dry-run)" not in req["refused_reason"]
    assert fix_worker.hand_back_backlog() == []


@pytest.mark.parametrize(("reason", "handed"), [
    ("the behavior-lens reviewer did not clear it: drops a guard", True),
    ("the continuation agent declined: the reviewer is wrong", True),
    ("the continued worktree's diff could not be read", False),
    ("conflicted paths reach risk tier 0: server/heartbeat.ts", False),
])
def test_the_backlog_hands_back_judged_parks_only(review_lane, store, handback_live,
                                                  reason, handed):
    _parked_resolve(store, result={**RESOLVE_RESULT, "auto_review": {
        "reviews": [], "bar": {"ok": False, "reason": reason}}})
    assert fix_worker.hand_back_backlog() == ([1] if handed else [])
    status = store.load_pr(1).fix_request["status"]
    assert status == ("refused" if handed else "awaiting-review")


def test_a_sandbox_error_leaves_no_stamp_so_a_recovered_host_retries(
        review_lane, store, monkeypatch):
    monkeypatch.setattr(
        fix_worker.compile_preflight, "run_command_for_patch",
        lambda pr, head, patch, cmd, runs_tests=False: {
            "cmd": cmd,
            "error": "compile preflight failed unexpectedly; see server logs"})
    _parked_resolve(store)
    fix_worker.review_parked_resolve(1)
    req = store.load_pr(1).fix_request
    assert req["status"] == "awaiting-review"
    assert "auto_review" not in (req.get("result") or {})
    assert fix_worker.next_reviewable() is None
    fix_worker._review_backoff.clear()
    assert fix_worker.next_reviewable() == 1


def test_a_review_that_keeps_failing_as_a_machine_waits_for_an_operator(
        review_lane, store, monkeypatch):
    monkeypatch.setattr(
        fix_worker.compile_preflight, "run_command_for_patch",
        lambda pr, head, patch, cmd, runs_tests=False: {"cmd": cmd, "error": "no docker"})
    _parked_resolve(store)
    for _ in range(fix_worker.MAX_ATTEMPTS):
        fix_worker._review_backoff.clear()
        assert fix_worker.next_reviewable() == 1
        fix_worker.review_parked_resolve(1)
    req = store.load_pr(1).fix_request
    assert req["status"] == "awaiting-review"
    assert req["result"]["review_failures"] == fix_worker.MAX_ATTEMPTS
    fix_worker._review_backoff.clear()
    assert fix_worker.next_reviewable() is None


def test_a_review_no_agent_could_run_is_not_counted(review_lane, store, monkeypatch):
    def down(wt, **kw):
        raise capacity.CapacityPaused(capacity.Decision(False, "window full", None))
    monkeypatch.setattr(fix_worker.review_resolve, "review", down)
    _parked_resolve(store)
    fix_worker.review_parked_resolve(1)
    req = store.load_pr(1).fix_request
    assert req["status"] == "awaiting-review"
    assert "review_failures" not in req["result"]


def test_a_sandbox_refusal_stamps_with_its_reason(review_lane, store, monkeypatch):
    monkeypatch.setattr(
        fix_worker.compile_preflight, "run_command_for_patch",
        lambda pr, head, patch, cmd, runs_tests=False: {
            "cmd": cmd,
            "refused": "the PR changes dependency manifests"})
    _parked_resolve(store)
    fix_worker.review_parked_resolve(1)
    req = store.load_pr(1).fix_request
    assert req["status"] == "awaiting-review"
    bar = req["result"]["auto_review"]["bar"]
    assert bar["ok"] is False
    assert "could not run" in bar["reason"]
    assert "dependency manifests" in bar["reason"]
    assert fix_worker.next_reviewable() is None  # not re-judged


def test_no_related_tests_passes_on_the_reviews_alone(review_lane, store, monkeypatch):
    monkeypatch.setattr(fix_worker.resolve_evidence, "related_tests",
                        lambda wt, paths: [])
    _parked_resolve(store)
    fix_worker.review_parked_resolve(1)
    req = store.load_pr(1).fix_request
    assert req["status"] == "approved"
    assert req["result"]["auto_review"]["tests"] is None
    assert review_lane["runs"] == []


def test_a_moved_head_cancels_and_frees_the_worktree(review_lane, store):
    _parked_resolve(store, head="b" * 40)
    fix_worker.review_parked_resolve(1)
    req = store.load_pr(1).fix_request
    assert req["status"] == "cancelled"
    assert "head" in (req.get("refused_reason") or "").lower()
    assert ("abort",) in review_lane["resubmit"].calls


def test_a_lost_worktree_cancels_with_a_reason(review_lane, store, monkeypatch):
    fake = _Probe(overrides={"state": (0, json.dumps({"phase": "none"}))})
    monkeypatch.setattr(fix_worker, "_resubmit", fake)
    _parked_resolve(store)
    fix_worker.review_parked_resolve(1)
    req = store.load_pr(1).fix_request
    assert req["status"] == "cancelled"
    assert "worktree" in (req.get("refused_reason") or "").lower()


@pytest.mark.parametrize("auto_review, shown", [
    ({"reviews": [], "bar": {"ok": False, "reason": "tier 0"}},
     {"ok": False, "reason": "tier 0", "reviewed": 0, "objected": False}),
    ({"reviews": [{"lens": "behavior", "verdict": "unsafe", "reason": "r"}],
      "bar": {"ok": False, "reason": "tier 0"}},
     {"ok": False, "reason": "tier 0", "reviewed": 1, "objected": True}),
    (None, None),
], ids=["no-review", "objection", "unstamped"])
def test_queue_entries_carry_the_auto_review_bar(store, auto_review, shown):
    result = dict(RESOLVE_RESULT) if auto_review is None else {**RESOLVE_RESULT,
                                                               "auto_review": auto_review}
    _parked_resolve(store, result=result)
    entry = next(e for e in fix_queue.queue_entries() if e["pr"] == 1)
    assert entry["auto_review"] == shown


def test_the_review_holds_the_request_as_running_while_it_judges(review_lane, store,
                                                                monkeypatch):
    seen: list[str] = []

    def spying_review(wt, **kw):
        seen.append(store.load_pr(1).fix_request["status"])
        return {"verdict": "safe", "reason": "ok", "concerns": []}

    monkeypatch.setattr(fix_worker.review_resolve, "review", spying_review)
    _parked_resolve(store)
    fix_worker.review_parked_resolve(1)
    assert seen and all(status == "running" for status in seen)
    assert store.load_pr(1).fix_request["status"] == "approved"


def test_a_machine_failure_backs_off_before_retrying(review_lane, store):
    review_lane["reviews"].extend([
        {"verdict": "unsafe", "reason": "agent timed out", "failed": True,
         "concerns": []},
        {"verdict": "unsafe", "reason": "agent crashed", "failed": True,
         "concerns": []}])
    _parked_resolve(store)
    fix_worker.review_parked_resolve(1)
    req = store.load_pr(1).fix_request
    assert req["status"] == "awaiting-review"
    assert "auto_review" not in (req.get("result") or {})
    assert fix_worker.next_reviewable() is None
    fix_worker._review_backoff.clear()
    assert fix_worker.next_reviewable() == 1


def test_one_failed_reviewer_beside_a_safe_leaves_no_stamp(review_lane, store):
    review_lane["reviews"].extend([
        {"verdict": "unsafe", "reason": "agent timed out", "failed": True,
         "concerns": []},
        {"verdict": "safe", "reason": "ok", "concerns": []}])
    _parked_resolve(store)
    fix_worker.review_parked_resolve(1)
    req = store.load_pr(1).fix_request
    assert req["status"] == "awaiting-review"
    assert "auto_review" not in (req.get("result") or {})


def test_a_judged_rejection_beside_a_failed_reviewer_still_stamps(review_lane, store):
    review_lane["reviews"].extend([
        {"verdict": "unsafe", "reason": "agent timed out", "failed": True,
         "concerns": []},
        {"verdict": "unsafe", "reason": "drops the base side's guard",
         "concerns": []}])
    _parked_resolve(store)
    fix_worker.review_parked_resolve(1)
    req = store.load_pr(1).fix_request
    assert req["status"] == "awaiting-review"
    assert "guard" in req["result"]["auto_review"]["bar"]["reason"]


def test_the_reviewers_judge_the_resolution_and_the_tests_run_the_full_diff(
        review_lane, store, monkeypatch):
    full = "diff --git a/one.txt b/one.txt\n+the full resolution\n"
    resolution = "diff --git a/one.txt b/one.txt\n-<<<<<<< ours\n+the full resolution\n"
    fake = review_lane["resubmit"]
    fake.overrides["diff"] = (0, full)
    fake.overrides[("diff", "--resolution")] = (0, resolution)
    _parked_resolve(store, result={**RESOLVE_RESULT,
                                   "patch": "+a stored 4000-char tail"})
    fix_worker.review_parked_resolve(1)
    assert store.load_pr(1).fix_request["status"] == "approved"
    assert all(c["resolution"] == resolution.strip() for c in review_lane["review_calls"])
    assert review_lane["run_patches"] and full.strip() in review_lane["run_patches"][0]


def test_an_unreadable_resolution_restores_the_request(review_lane, store):
    review_lane["resubmit"].overrides[("diff", "--resolution")] = (4, "")
    _parked_resolve(store)
    fix_worker.review_parked_resolve(1)
    assert store.load_pr(1).fix_request["status"] == "awaiting-review"
    assert not review_lane["review_calls"]


def test_an_evidence_crash_restores_the_request_and_backs_off(review_lane, store,
                                                              monkeypatch):
    def boom(wt, paths):
        raise RuntimeError("git timed out")

    monkeypatch.setattr(fix_worker.resolve_evidence, "history", boom)
    _parked_resolve(store)
    fix_worker.review_parked_resolve(1)
    req = store.load_pr(1).fix_request
    assert req["status"] == "awaiting-review"
    assert "auto_review" not in (req.get("result") or {})
    assert fix_worker.next_reviewable() is None


class TestLaneHealth:
    """Endings feed the fix lane's health; an agent outage trips every agent
    lane at once and ends the run as the machine's, not the PR's."""

    def _health(self, store):
        from pipeline import settings, worker_health
        return worker_health.load(store, settings.worker_id())

    def test_agent_outage_during_resolve_fails_and_trips_the_agent_lanes(
            self, store, monkeypatch, tmp_path):
        from pipeline import worker_health
        monkeypatch.setenv("TRIAGE_FIX_WORKER", "1")
        fix_queue.queue_pr(1, "rebase")
        fake = _ConflictedResubmit(tmp_path)
        monkeypatch.setattr(fix_worker, "_resubmit", fake)
        monkeypatch.setattr(fix_worker.resolve_conflicts, "resolve",
                            lambda wt, paths, **kw: (_ for _ in ()).throw(
                                headless_agent.AgentUnavailable(
                                    "claude exited 1: Failed to authenticate")))

        fix_worker.run_one(1)

        req = store.load_pr(1).fix_request
        assert req["status"] == "failed"
        assert "Failed to authenticate" in req["error"]
        rec = self._health(store)
        # Only the lanes this machine runs trip: a fix-only worker closes fix.
        assert worker_health.is_tripped(rec, "fix")
        assert not worker_health.is_tripped(rec, "security")
        trips = [r for r in store.runs() if getattr(r, "phase", "") == "worker:trip"]
        assert [r.raw["stats"]["lanes"] for r in trips] == [["fix"]]

    def test_three_machine_failures_trip_the_fix_lane(self, store, monkeypatch, tmp_path):
        from pipeline import worker_health
        for _ in range(3):
            fix_queue.queue_pr(1, "update")
            monkeypatch.setattr(fix_worker, "_resubmit", _Probe(rc=0))
            monkeypatch.setattr(fix_worker, "_preflight",
                                lambda n, patch: {"error": "docker: cannot connect"})
            fix_worker.run_one(1)
            assert store.load_pr(1).fix_request["status"] == "failed"
        rec = self._health(store)
        assert worker_health.is_tripped(rec, "fix")
        assert not worker_health.is_tripped(rec, "verify")
        assert rec["lanes"]["fix"]["tripped"]["kind"] == "sandbox"

    def test_a_refusal_ends_the_failure_run(self, store, monkeypatch, tmp_path):
        from pipeline import worker_health
        for _ in range(2):
            fix_queue.queue_pr(1, "update")
            monkeypatch.setattr(fix_worker, "_resubmit", _Probe(rc=0))
            monkeypatch.setattr(fix_worker, "_preflight",
                                lambda n, patch: {"error": "docker: cannot connect"})
            fix_worker.run_one(1)
        fix_queue.queue_pr(1, "update")
        monkeypatch.setattr(fix_worker, "_resubmit", _Probe(rc=3))
        fix_worker.run_one(1)
        assert store.load_pr(1).fix_request["status"] == "refused"
        rec = self._health(store)
        assert rec["lanes"]["fix"]["consecutive_failures"] == 0
        assert not worker_health.is_tripped(rec, "fix")

    def test_a_tripped_lane_picks_nothing_until_its_self_test_passes(
            self, store, monkeypatch):
        from pipeline import settings, worker_health
        from prospector_app.backend import lane_health
        worker_health.update(store, settings.worker_id(),
                             lambda r: worker_health.trip(r, "fix", kind="sandbox", reason="x"))
        # Before the first retest interval the lane answers closed without testing.
        monkeypatch.setattr(lane_health.worker_selftest, "run",
                            lambda kind: (_ for _ in ()).throw(AssertionError("too early")))
        assert lane_health.open_or_retest("fix") is False
        monkeypatch.setattr(lane_health.worker_health, "retest_due", lambda rec, name, now=None: True)
        monkeypatch.setattr(lane_health.worker_selftest, "run", lambda kind: "still down")
        assert lane_health.open_or_retest("fix") is False
        assert self._health(store)["lanes"]["fix"]["retest"]["ok"] is False
        monkeypatch.setattr(lane_health.worker_health, "retest_due", lambda rec, name, now=None: False)
        # Between retests the lane answers closed without testing again.
        monkeypatch.setattr(lane_health.worker_selftest, "run",
                            lambda kind: (_ for _ in ()).throw(AssertionError("retested")))
        assert lane_health.open_or_retest("fix") is False
        # A due retest that passes reopens it.
        monkeypatch.setattr(lane_health.worker_health, "retest_due", lambda rec, name, now=None: True)
        monkeypatch.setattr(lane_health.worker_selftest, "run", lambda kind: None)
        assert lane_health.open_or_retest("fix") is True
        assert not worker_health.is_tripped(self._health(store), "fix")

    def test_a_trip_no_probe_answers_waits_for_the_cool_down(self, store, monkeypatch):
        from pipeline import settings, worker_health
        from prospector_app.backend import lane_health
        worker_health.update(store, settings.worker_id(),
                             lambda r: worker_health.trip(r, "fix", kind="run-failed", reason="x"))
        monkeypatch.setattr(lane_health.worker_selftest, "run",
                            lambda kind: (_ for _ in ()).throw(AssertionError("probed")))
        assert lane_health.open_or_retest("fix") is False
        monkeypatch.setattr(lane_health.worker_health, "cooled", lambda rec, name, now=None: True)
        assert lane_health.open_or_retest("fix") is True


def test_plain_preflight_tells_a_conflict_from_a_worker_fault_from_a_compile_failure():
    assert "did not apply cleanly" in fix_worker.plain_preflight({"exit": 30})
    assert "didn't compile" in fix_worker.plain_preflight({"exit": 20})
    worker = fix_worker.plain_preflight({"error": "the sandbox could not read the patch it was handed"})
    assert "problem with the worker" in worker and "could not read the patch" in worker


class TestMergeCommitFallback:
    """A hunted rebase on a history the rebase refuses to flatten takes a
    base merge instead of refusing; an operator's rebase keeps its refusal."""

    class _Resubmit:
        def __init__(self, update_rc: int = 0):
            self.calls = []
            self.update_rc = update_rc

        def __call__(self, n, *args, stdin=None, unattended=False):
            self.calls.append(args)
            if args[:2] == ("prepare", "--rebase"):
                return type("R", (), {"returncode": 9, "stdout": "", "stderr":
                            "resubmit: PR #1 contains merge commits; automatic rebasing "
                            "refuses to flatten that history."})()
            if args[:2] == ("update", "--probe"):
                return type("R", (), {"returncode": self.update_rc,
                                      "stdout": "diff --git a/a.ts b/a.ts\n+x",
                                      "stderr": "resubmit: the base conflicts"})()
            return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    def test_a_hunted_rebase_becomes_an_update(self, store, monkeypatch):
        fake = self._Resubmit()
        monkeypatch.setattr(fix_worker, "_resubmit", fake)
        fix_queue.queue_pr(1, "rebase", source="auto")
        fix_worker.run_one(1)
        req = store.load_pr(1).fix_request
        assert req["status"] == "awaiting-review" and req["action"] == "update"
        assert ("update", "--probe") in fake.calls

    def test_the_update_it_became_rests_the_rebase_hunt_at_that_head(self, store, monkeypatch):
        # The ending is booked under `update`, the action that ran, while the
        # hunter still asks after `rebase` for an unmergeable PR.
        monkeypatch.setattr(fix_worker, "_resubmit", self._Resubmit(update_rc=8))
        fix_queue.queue_pr(1, "rebase", source="auto")
        fix_worker.run_one(1)
        req = store.load_pr(1).fix_request
        assert req["status"] == "refused" and req["action"] == "update"
        assert req["against_head_sha"] == HEAD
        assert fix_worker.next_auto() is None
        # A moved head re-arms the PR.
        rec = store.load_pr(1).raw
        rec["fix_request"]["against_head_sha"] = "b" * 40
        store.save_pr(rec)
        data.refresh()
        assert fix_worker.next_auto() == ("rebase", 1, None)

    def test_an_operators_rebase_keeps_its_refusal(self, store, monkeypatch):
        fake = self._Resubmit()
        monkeypatch.setattr(fix_worker, "_resubmit", fake)
        fix_queue.queue_pr(1, "rebase")
        fix_worker.run_one(1)
        req = store.load_pr(1).fix_request
        assert req["status"] == "refused" and req["action"] == "rebase"
        assert "merge commits" in req["refused_reason"]
        assert ("update", "--probe") not in fake.calls


class TestResolveContinuation:
    """A reviewer's judged rejection becomes the author agent's goal inside the
    kept merge worktree; the result is re-reviewed under the same bar."""

    def _parked(self, store, tmp_path):
        from pipeline import settings
        wt = tmp_path / "wt"
        wt.mkdir()
        (wt / "pr.patch").write_text("diff --git a/one.txt b/one.txt\n+x\n")
        store.edit_pr(1).record_fix_request(
            "awaiting-review", "resolve", queued_at="2026-09-14T00:00:00+00:00",
            source="auto", host=settings.worker_id(), head_sha=HEAD,
            result={"conflict_paths": ["one.txt"], "merge_diff": "diff --cc one.txt",
                    "resolutions": [{"path": "one.txt", "rationale": "kept both"}]})
        data.refresh()
        return wt

    def _fakes(self, monkeypatch, wt, verdicts, gates_=("objection",)):
        monkeypatch.setattr(profile, "active", lambda: profile.RepoProfile(
            autofix=profile.AutofixPolicy(fixable_gates=tuple(gates_))))
        calls: dict = {"author": 0, "review": 0, "resubmit": []}
        seq = iter(verdicts)

        def review(worktree, **kw):
            calls["review"] += 1
            return next(seq)
        monkeypatch.setattr(fix_worker.review_resolve, "review", review)

        def author(worktree, **kw):
            calls["author"] += 1
            calls["goal"] = kw["goal"]
            return {"summary": "Keep the base's deletion",
                    "changes": [{"path": "one.txt", "note": "n"}]}
        monkeypatch.setattr(fix_worker.author_fix, "author", author)
        monkeypatch.setattr(fix_worker.author_fix, "assert_disclosed", lambda changes, paths: None)
        monkeypatch.setattr(fix_worker.verify_driver, "fetch_patch", lambda pr, head: wt / "pr.patch")
        monkeypatch.setattr(fix_worker, "_related_tests_run", lambda *a, **k: None)
        monkeypatch.setattr(fix_worker.risktier, "tier_facet",
                            lambda paths: {"tier": 2, "pinned_by": []})
        monkeypatch.setattr(fix_worker.risktier, "pr_tier", lambda paths: 2)
        monkeypatch.setattr(fix_worker.resolve_evidence, "history", lambda wt, paths: "")
        monkeypatch.setattr(fix_worker.resolve_evidence, "store_context", lambda rec: "")
        monkeypatch.setattr(fix_worker.resolve_evidence, "related_tests", lambda wt, paths: [])

        def resubmit(n, *args, stdin=None):
            calls["resubmit"].append(args)
            out = ""
            if args[0] == "state":
                out = json.dumps({"phase": "ready", "mode": "merge", "conflicts": [],
                                  "worktree": str(wt), "base_branch": "master"})
            elif args[0] == "diff":
                out = "diff --git a/one.txt b/one.txt\n+resolved"
            return type("R", (), {"returncode": 0, "stdout": out, "stderr": ""})()
        monkeypatch.setattr(fix_worker, "_resubmit", resubmit)
        return calls

    def test_a_rejection_is_continued_and_re_reviewed(self, store, monkeypatch, tmp_path):
        wt = self._parked(store, tmp_path)
        unsafe = {"verdict": "unsafe", "reason": "drops the base's deletion", "concerns": ["c1"]}
        safe = {"verdict": "safe", "reason": "ok", "concerns": []}
        calls = self._fakes(monkeypatch, wt, [unsafe, safe, safe])
        fix_worker.review_parked_resolve(1)
        req = store.load_pr(1).fix_request
        assert req["status"] == "approved"
        assert calls["author"] == 1 and "drops the base's deletion" in calls["goal"]
        assert ("commit", "-m", "Keep the base's deletion") in calls["resubmit"]
        assert [r["objection"]["kind"] for r in req["result"]["rounds"]] == [
            "resolve-review", "resolve-review"]
        assert req["objection"]["signature"].startswith("resolve-review:")

    def test_a_second_rejection_parks_with_both_rounds(self, store, monkeypatch, tmp_path):
        wt = self._parked(store, tmp_path)
        unsafe = {"verdict": "unsafe", "reason": "still wrong", "concerns": []}
        self._fakes(monkeypatch, wt, [unsafe, unsafe])
        fix_worker.review_parked_resolve(1)
        req = store.load_pr(1).fix_request
        assert req["status"] == "awaiting-review"
        assert len(req["result"]["rounds"]) == 2
        assert not req["result"]["auto_review"]["bar"]["ok"]
        ledger = [r for r in store.runs() if getattr(r, "phase", "") == "fix:single"]
        assert ledger[-1].raw["stats"]["objection"].startswith("resolve-review:")

    def test_without_the_gate_the_rejection_parks_as_before(self, store, monkeypatch, tmp_path):
        wt = self._parked(store, tmp_path)
        calls = self._fakes(monkeypatch, wt,
                            [{"verdict": "unsafe", "reason": "r", "concerns": []}],
                            gates_=("review",))
        fix_worker.review_parked_resolve(1)
        assert store.load_pr(1).fix_request["status"] == "awaiting-review"
        assert calls["author"] == 0

    def test_an_exhausted_budget_parks_as_before(self, store, monkeypatch, tmp_path):
        wt = self._parked(store, tmp_path)
        calls = self._fakes(monkeypatch, wt,
                            [{"verdict": "unsafe", "reason": "r", "concerns": []}])
        monkeypatch.setattr(fix_worker.objections, "budget_left", lambda st, w, now=None: 0)
        fix_worker.review_parked_resolve(1)
        assert calls["author"] == 0
        assert store.load_pr(1).fix_request["status"] == "awaiting-review"

    def test_an_objection_already_answered_on_this_head_is_not_retried(
            self, store, monkeypatch, tmp_path):
        from pipeline import objections as obj_mod
        wt = self._parked(store, tmp_path)
        calls = self._fakes(monkeypatch, wt,
                            [{"verdict": "unsafe", "reason": "r", "concerns": []}])
        monkeypatch.setattr(obj_mod, "spent", lambda pr, sig: True)
        fix_worker.review_parked_resolve(1)
        assert calls["author"] == 0


class TestFixRetry:
    """A rejected fix is retried once from the reviewer's objection; a second
    rejection refuses with both reasons."""

    def _setup(self, store, monkeypatch, verdicts, gates_=("review", "objection")):
        monkeypatch.setattr(profile, "active", lambda: profile.RepoProfile(
            autofix=profile.AutofixPolicy(fixable_gates=tuple(gates_))))
        seq = iter(verdicts)
        calls: dict = {"author": [], "review": 0}

        def author(wt, **kw):
            calls["author"].append(kw["goal"])
            return {"summary": "s", "changes": [{"path": "a.ts", "note": "n"}]}
        monkeypatch.setattr(fix_worker.author_fix, "author", author)
        monkeypatch.setattr(fix_worker.author_fix, "assert_disclosed", lambda c, p: None)

        def review(wt, patch, **kw):
            calls["review"] += 1
            return next(seq)
        monkeypatch.setattr(fix_worker.review_fix, "review", review)
        monkeypatch.setattr(fix_worker, "_resubmit", _fix_probe())
        _queue_fix()
        return calls

    def test_a_rejected_fix_is_retried_once_with_the_objection(self, store, monkeypatch):
        calls = self._setup(store, monkeypatch, [
            {"verdict": "unsafe", "reason": "it removed the guard", "concerns": []},
            {"verdict": "safe", "reason": "ok", "concerns": []}])
        fix_worker.run_one(1)
        req = store.load_pr(1).fix_request
        assert req["status"] == "awaiting-review"
        assert len(calls["author"]) == 2 and "it removed the guard" in calls["author"][1]
        assert req["objection"]["kind"] == "fix-review"

    def test_a_design_rejection_reaches_the_retry_with_its_concerns(self, store, monkeypatch):
        # The design reviewer names each problem by file:line; the author can
        # only answer what it is shown.
        calls = self._setup(store, monkeypatch, [
            {"verdict": "unsafe", "reason": "design: restates an exported constant",
             "concerns": ["design: a.ts:4 repeats MAX_RETRIES from limits.ts:2"]},
            {"verdict": "safe", "reason": "ok", "concerns": []}])
        fix_worker.run_one(1)
        req = store.load_pr(1).fix_request
        assert req["status"] == "awaiting-review"
        assert "restates an exported constant" in calls["author"][1]
        assert "a.ts:4 repeats MAX_RETRIES" in calls["author"][1]

    def test_two_rejections_refuse_with_both_reasons(self, store, monkeypatch):
        self._setup(store, monkeypatch, [
            {"verdict": "unsafe", "reason": "first", "concerns": []},
            {"verdict": "unsafe", "reason": "second", "concerns": []}])
        fix_worker.run_one(1)
        req = store.load_pr(1).fix_request
        assert req["status"] == "refused"
        assert "first" in req["refused_reason"] and "second" in req["refused_reason"]

    def test_without_the_gate_a_rejection_refuses_at_once(self, store, monkeypatch):
        calls = self._setup(store, monkeypatch,
                            [{"verdict": "unsafe", "reason": "no", "concerns": []}],
                            gates_=("review",))
        fix_worker.run_one(1)
        assert store.load_pr(1).fix_request["status"] == "refused"
        assert len(calls["author"]) == 1


class TestDeclinedPrompt:
    """A prompt the API's safeguards refuse is a verdict on the PR's text: the
    request ends refused, resting the head, and counts toward no lane trip."""

    def test_a_declined_fix_is_refused_not_failed(self, store, monkeypatch):
        probe = _fix_probe()
        monkeypatch.setattr(fix_worker, "_resubmit", probe)

        def declined(worktree, **kw):
            raise headless_agent.AgentDeclined("API Error: safeguards flagged this message")
        monkeypatch.setattr(fix_worker.author_fix, "author", declined)
        _queue_fix()
        fix_worker.run_one(1)
        req = store.load_pr(1).fix_request
        assert req["status"] == "refused"
        assert "safeguards declined" in req["refused_reason"]
        assert "API Error" not in req["refused_reason"]
        assert ("abort",) in probe.calls

    def test_a_declined_describe_is_refused_not_failed(self, store, monkeypatch, tmp_path):
        store.save_pr(_describable_pr())
        data.refresh()
        fix_queue.queue_pr(5, "describe")
        _fake_describe_inputs(monkeypatch, tmp_path)

        def declined(**kw):
            raise headless_agent.AgentDeclined("API Error: safeguards flagged this message")
        monkeypatch.setattr(fix_worker.describe_pr, "describe", declined)
        fix_worker.run_one(5)
        req = store.load_pr(5).fix_request
        assert req["status"] == "refused"
        assert "safeguards declined" in req["refused_reason"]
        assert "API Error" not in req["refused_reason"]


class TestCiObjection:
    """A CI failure at a head this bot pushed is the bot's next fix goal."""

    def _bot_pushed_head(self, store, ci="failing"):
        rec = store.load_pr(1).raw
        new_head = "b" * 40
        rec["meta"]["head_sha"] = new_head
        rec["signals"].update({"ci": ci, "mergeable": True, "against_head_sha": new_head,
                               "checked_at": _now()})
        rec["reviews"] = reviews_section(new_head, _now())
        rec["drift"] = {"state": "applicable", "checked_at": _now(), "against_head_sha": new_head}
        rec["fix_request"] = {"action": "fix", "status": "pushed", "source": "auto",
                              "against_head_sha": HEAD, "host": "w",
                              "queued_at": _now(), "started_at": _now(), "finished_at": _now(),
                              "result": {"pushed_head_sha": new_head, "patch": PR_DIFF}}
        store.save_pr(rec)
        data.refresh()

    def _checks(self, monkeypatch):
        monkeypatch.setattr(fix_worker.gh, "check_runs", lambda sha: [
            {"app": "github-actions", "name": "ci / verify", "status": "completed", "conclusion": "failure"},
            {"app": "greptile-apps", "name": "Greptile Review", "status": "completed", "conclusion": "failure"},
            {"app": "github-actions", "name": "ci / lint", "status": "completed", "conclusion": "success"}])

    def _gate(self, monkeypatch):
        monkeypatch.setenv("TRIAGE_FIX_HUNT_FIX", "1")
        monkeypatch.setattr(profile, "active", lambda: profile.RepoProfile(
            autofix=profile.AutofixPolicy(fixable_gates=("objection",))))

    def test_a_head_the_bot_pushed_with_failing_ci_is_hunted_from_the_failing_checks(
            self, store, monkeypatch):
        self._gate(monkeypatch); self._checks(monkeypatch); self._bot_pushed_head(store)
        pick = fix_worker.next_auto()
        assert pick is not None and pick[0] == "fix" and pick[1] == 1
        assert pick[2]["kind"] == "ci"
        assert pick[2]["text"] == "- ci / verify"
        assert pick[2]["from"]["checks"] == ["ci / verify"]

    def test_a_head_the_author_pushed_is_not_the_bot_s_to_repair(self, store, monkeypatch):
        self._gate(monkeypatch); self._checks(monkeypatch); self._bot_pushed_head(store)
        rec = store.load_pr(1).raw
        rec["meta"]["head_sha"] = "c" * 40
        for section in ("signals", "reviews", "drift"):
            rec[section]["against_head_sha"] = "c" * 40
        store.save_pr(rec); data.refresh()
        assert fix_worker.next_auto() is None

    def test_passing_ci_at_the_pushed_head_raises_no_objection(self, store, monkeypatch):
        self._gate(monkeypatch); self._checks(monkeypatch)
        self._bot_pushed_head(store, ci="passing")
        assert fix_worker.next_auto() is None

class TestFixAutopush:
    def _run(self, store, monkeypatch, tier, related=(), run=None):
        monkeypatch.setenv("TRIAGE_FIX_AUTOPUSH", "fix")
        monkeypatch.setattr(fix_worker.risktier, "pr_tier", lambda paths: tier)
        probe = _fix_probe()
        monkeypatch.setattr(fix_worker, "_resubmit", probe)
        _authored(monkeypatch)
        _reviewed(monkeypatch)
        asked: dict = {}
        monkeypatch.setattr(fix_worker.resolve_evidence, "related_tests",
                            lambda wt, paths: asked.setdefault("paths", list(paths)) and list(related))
        monkeypatch.setattr(
            fix_worker, "_related_tests_run",
            lambda n, head, patch, files: (asked.setdefault("patch", patch),
                                           {"files": files, "run": run} if files else None)[1])
        _queue_fix()
        fix_worker.run_one(1)
        return probe, store.load_pr(1).fix_request, asked

    def test_a_fix_past_the_bar_is_pushed(self, store, monkeypatch):
        probe, req, _ = self._run(store, monkeypatch, tier=2)
        assert req["status"] == "pushed" and _pushed(probe)
        assert req["result"]["autopush_bar"]["ok"] is True

    def test_a_fix_under_the_bar_parks_with_the_reason(self, store, monkeypatch):
        probe, req, _ = self._run(store, monkeypatch, tier=1)
        assert req["status"] == "awaiting-review" and not _pushed(probe)
        assert "tier" in req["result"]["autopush_bar"]["reason"]

    def test_related_tests_run_over_the_composed_tree_before_a_push(self, store, monkeypatch):
        probe, req, asked = self._run(store, monkeypatch, tier=2,
                                      related=["src/a.test.ts"], run={"exit": 0})
        assert req["status"] == "pushed" and _pushed(probe)
        assert asked["paths"] == ["a.ts"]
        assert asked["patch"].startswith(PR_DIFF) and "diff --git a/a.ts" in asked["patch"]
        assert req["result"]["tests"] == {"files": ["src/a.test.ts"], "run": {"exit": 0}}

    def test_failing_related_tests_park_the_fix(self, store, monkeypatch):
        probe, req, _ = self._run(store, monkeypatch, tier=2,
                                  related=["src/a.test.ts"], run={"exit": 20})
        assert req["status"] == "awaiting-review" and not _pushed(probe)
        assert "did not pass" in req["result"]["autopush_bar"]["reason"]

    def test_a_related_tests_sandbox_that_cannot_run_is_the_machine_s_failure(
            self, store, monkeypatch):
        probe, req, _ = self._run(store, monkeypatch, tier=2, related=["src/a.test.ts"],
                                  run={"error": "docker is not running", "error_kind": "sandbox"})
        assert req["status"] == "failed" and not _pushed(probe)
        assert "could not run" in req["error"]
        assert ("abort",) in probe.calls


class TestCompileObjection:
    def test_a_hunted_update_that_fails_to_compile_queues_a_compile_fix(self, store, monkeypatch):
        monkeypatch.setattr(profile, "active", lambda: profile.RepoProfile(
            autofix=profile.AutofixPolicy(fixable_gates=("objection",))))
        fix_queue.queue_pr(1, "update", source="auto")
        monkeypatch.setattr(fix_worker, "_resubmit", _Probe(rc=0))
        monkeypatch.setattr(fix_worker, "_preflight",
                            lambda n, patch: {"exit": 20, "error_excerpt": "error TS2322: x",
                                              "base_sha": "b" * 40})
        fix_worker.run_one(1)
        req = store.load_pr(1).fix_request
        assert req["status"] == "queued" and req["action"] == "fix"
        assert req["source"] == "objection" and req["objection"]["kind"] == "compile"
        endings = [r for r in store.runs() if getattr(r, "phase", "") == "fix:single"]
        assert endings[-1].raw["stats"]["status"] == "refused"
        assert "A fix is queued" in endings[-1].raw["stats"]["detail"]

    def test_an_operators_update_that_fails_to_compile_just_refuses(self, store, monkeypatch):
        monkeypatch.setattr(profile, "active", lambda: profile.RepoProfile(
            autofix=profile.AutofixPolicy(fixable_gates=("objection",))))
        fix_queue.queue_pr(1, "update")
        monkeypatch.setattr(fix_worker, "_resubmit", _Probe(rc=0))
        monkeypatch.setattr(fix_worker, "_preflight",
                            lambda n, patch: {"exit": 20, "error_excerpt": "error TS2322: x",
                                              "base_sha": "b" * 40})
        fix_worker.run_one(1)
        req = store.load_pr(1).fix_request
        assert req["status"] == "refused" and req["action"] == "update"

    def test_a_base_that_fails_too_queues_nothing(self, store, monkeypatch):
        monkeypatch.setattr(profile, "active", lambda: profile.RepoProfile(
            autofix=profile.AutofixPolicy(fixable_gates=("objection",))))
        fix_queue.queue_pr(1, "update", source="auto")
        monkeypatch.setattr(fix_worker, "_resubmit", _Probe(rc=0))
        monkeypatch.setattr(fix_worker, "_preflight",
                            lambda n, patch: {"exit": 20, "error": "the compile command fails on the base itself",
                                              "error_kind": "base-compile", "base_sha": "b" * 40})
        fix_worker.run_one(1)
        req = store.load_pr(1).fix_request
        assert req["status"] == "failed" and req["action"] == "update"


class TestSecurityLane:
    def _yellow(self, store):
        rec = store.load_pr(1).raw
        rec["signals"].update({"ci": "passing", "mergeable": True})
        rec["drift"]["state"] = "applicable"
        rec["security"] = {"verdict": "YELLOW", "checked_at": _now(), "against_head_sha": HEAD,
                           "findings": [{"severity": "yellow", "title": "unbounded retry",
                                         "detail": "the loop never gives up"}]}
        store.save_pr(rec)
        data.refresh()

    def _gate(self, monkeypatch):
        monkeypatch.setattr(profile, "active", lambda: profile.RepoProfile(
            autofix=profile.AutofixPolicy(fixable_gates=("objection",))))

    def test_a_yellow_pr_is_hunted_as_an_objection_fix(self, store, monkeypatch):
        monkeypatch.setenv("TRIAGE_FIX_HUNT_SECURITY", "1")
        monkeypatch.setenv("TRIAGE_FIX_HUNT_FIX", "1")
        self._gate(monkeypatch)
        self._yellow(store)
        pick = fix_worker.next_auto()
        assert pick is not None and pick[0] == "fix" and pick[2]["kind"] == "security"
        assert "unbounded retry" in pick[2]["text"]

    def test_the_lane_is_off_without_its_flag(self, store, monkeypatch):
        monkeypatch.delenv("TRIAGE_FIX_HUNT_SECURITY", raising=False)
        monkeypatch.setenv("TRIAGE_FIX_HUNT_FIX", "1")
        self._gate(monkeypatch)
        self._yellow(store)
        assert fix_worker.next_auto() is None

    def test_an_answered_objection_is_not_hunted_again(self, store, monkeypatch):
        monkeypatch.setenv("TRIAGE_FIX_HUNT_SECURITY", "1")
        monkeypatch.setenv("TRIAGE_FIX_HUNT_FIX", "1")
        self._gate(monkeypatch)
        self._yellow(store)
        pick = fix_worker.next_auto()
        store.edit_pr(1).record_fix_request("refused", "fix", source="objection",
                                            objection=pick[2], head_sha=HEAD)
        data.refresh()
        assert fix_worker.next_auto() is None

class TestResolveContinuationMechanics:
    """The continuation commits before it reads, discloses the follow-up
    alone, compile-checks the combined change, and discards on any stop."""

    def _parked(self, store, tmp_path):
        from pipeline import settings
        wt = tmp_path / "wt"
        wt.mkdir()
        (wt / "pr.patch").write_text("diff --git a/one.txt b/one.txt\n+x\n")
        store.edit_pr(1).record_fix_request(
            "awaiting-review", "resolve", queued_at="2026-09-14T00:00:00+00:00",
            source="auto", host=settings.worker_id(), head_sha=HEAD,
            result={"conflict_paths": ["one.txt"], "merge_diff": "diff --cc one.txt",
                    "resolutions": [{"path": "one.txt", "rationale": "kept both"}]})
        data.refresh()
        return wt

    def _fakes(self, monkeypatch, wt, verdicts, *, changes=None, preflight=None):
        monkeypatch.setattr(profile, "active", lambda: profile.RepoProfile(
            autofix=profile.AutofixPolicy(fixable_gates=("objection",))))
        seq = iter(verdicts)
        calls: dict = {"resubmit": [], "disclosed": [], "preflight": [], "reviews": []}
        monkeypatch.setattr(fix_worker.review_resolve, "review",
                            lambda worktree, **kw: calls["reviews"].append(kw) or next(seq))
        monkeypatch.setattr(fix_worker.author_fix, "author",
                            lambda worktree, **kw: {"summary": "Follow up",
                                                    "changes": changes or [{"path": "two.txt", "note": "n"}]})
        monkeypatch.setattr(fix_worker.author_fix, "assert_disclosed",
                            lambda c, paths: calls["disclosed"].append(paths))
        monkeypatch.setattr(fix_worker.verify_driver, "fetch_patch", lambda pr, head: wt / "pr.patch")
        monkeypatch.setattr(fix_worker, "_related_tests_run", lambda *a, **k: None)
        monkeypatch.setattr(fix_worker.risktier, "tier_facet",
                            lambda paths: {"tier": 2, "pinned_by": []})
        monkeypatch.setattr(fix_worker.risktier, "pr_tier", lambda paths: 2)
        monkeypatch.setattr(fix_worker.resolve_evidence, "history", lambda wt, paths: "")
        monkeypatch.setattr(fix_worker.resolve_evidence, "store_context", lambda rec: "")
        monkeypatch.setattr(fix_worker.resolve_evidence, "related_tests", lambda wt, paths: [])
        monkeypatch.setattr(fix_worker, "_preflight",
                            lambda n, patch: calls["preflight"].append(patch) or (preflight or {"exit": 0}))

        def resubmit(n, *args, stdin=None):
            calls["resubmit"].append(args)
            out = ""
            if args[0] == "state":
                out = json.dumps({"phase": "ready", "mode": "merge", "conflicts": [],
                                  "worktree": str(wt), "base_branch": "master"})
            elif args == ("diff", "--last"):
                out = "diff --git a/two.txt b/two.txt\n+follow"
            elif args[0] == "diff":
                out = "diff --git a/one.txt b/one.txt\n+resolved\ndiff --git a/two.txt b/two.txt\n+follow"
            return type("R", (), {"returncode": 0, "stdout": out, "stderr": ""})()
        monkeypatch.setattr(fix_worker, "_resubmit", resubmit)
        return calls

    def test_commit_precedes_the_reads_and_the_follow_up_is_what_is_disclosed(
            self, store, monkeypatch, tmp_path):
        wt = self._parked(store, tmp_path)
        unsafe = {"verdict": "unsafe", "reason": "drops the deletion", "concerns": []}
        safe = {"verdict": "safe", "reason": "ok", "concerns": []}
        calls = self._fakes(monkeypatch, wt, [unsafe, safe, safe])
        fix_worker.review_parked_resolve(1)
        names = [a[0] + ("--last" if "--last" in a else "") for a in calls["resubmit"]]
        last_combined = len(names) - 1 - names[::-1].index("diff")
        assert names.index("commit") < names.index("diff--last") < last_combined
        assert calls["disclosed"] == [["two.txt"]]
        assert calls["preflight"] and "one.txt" in calls["preflight"][0] and "two.txt" in calls["preflight"][0]
        req = store.load_pr(1).fix_request
        assert req["status"] == "approved"
        assert req["result"]["touched_paths"] == ["one.txt", "two.txt"]
        assert req["result"]["compile_preflight"] == {"exit": 0}
        first, *second = calls["reviews"]
        assert "follow_up" not in first
        assert second and all(kw["follow_up"].endswith("+follow") for kw in second)

    def test_the_follow_up_carries_the_pins_it_moved(self, store, monkeypatch, tmp_path):
        wt = self._parked(store, tmp_path)
        unsafe = {"verdict": "unsafe", "reason": "drops the deletion", "concerns": []}
        safe = {"verdict": "safe", "reason": "ok", "concerns": []}
        calls = self._fakes(monkeypatch, wt, [unsafe, safe, safe])
        disclosed: list = []
        monkeypatch.setattr(fix_worker.author_fix, "assert_disclosed",
                            lambda c, paths: disclosed.append([x["path"] for x in c]))
        refreshed_at: list[int] = []
        monkeypatch.setattr(fix_worker.blob_pins, "refresh", lambda w: refreshed_at.append(
            len(calls["resubmit"])) or ["tests/pins.json"])
        fix_worker.review_parked_resolve(1)
        commit = next(i for i, a in enumerate(calls["resubmit"]) if a[0] == "commit")
        assert refreshed_at == [commit]
        assert disclosed == [["two.txt", "tests/pins.json"]]

    def test_a_failing_compile_after_the_continuation_discards_and_parks(
            self, store, monkeypatch, tmp_path):
        wt = self._parked(store, tmp_path)
        unsafe = {"verdict": "unsafe", "reason": "r", "concerns": []}
        calls = self._fakes(monkeypatch, wt, [unsafe], preflight={"exit": 20, "error_excerpt": "TS2322"})
        fix_worker.review_parked_resolve(1)
        req = store.load_pr(1).fix_request
        assert req["status"] == "awaiting-review"
        assert "compile preflight" in req["result"]["auto_review"]["bar"]["reason"]
        assert ("discard",) in calls["resubmit"]
        assert len(req["result"]["rounds"]) == 1

    def test_an_undisclosed_follow_up_discards_and_parks(self, store, monkeypatch, tmp_path):
        wt = self._parked(store, tmp_path)
        calls = self._fakes(monkeypatch, wt, [{"verdict": "unsafe", "reason": "r", "concerns": []}])
        monkeypatch.setattr(fix_worker.author_fix, "assert_disclosed",
                            lambda c, paths: (_ for _ in ()).throw(ValueError("changed files it did not report")))
        fix_worker.review_parked_resolve(1)
        req = store.load_pr(1).fix_request
        assert req["status"] == "awaiting-review" and "not trusted" in req["result"]["auto_review"]["bar"]["reason"]
        assert ("discard",) in calls["resubmit"]


class TestObjectionBookkeeping:
    def test_a_security_fix_rejected_twice_keeps_its_security_objection_spent(
            self, store, monkeypatch):
        from pipeline import objections
        monkeypatch.setattr(profile, "active", lambda: profile.RepoProfile(
            autofix=profile.AutofixPolicy(fixable_gates=("objection",))))
        seq = iter([{"verdict": "unsafe", "reason": "first", "concerns": []},
                    {"verdict": "unsafe", "reason": "second", "concerns": []}])
        monkeypatch.setattr(fix_worker.author_fix, "author",
                            lambda wt, **kw: {"summary": "s", "changes": [{"path": "a.ts", "note": "n"}]})
        monkeypatch.setattr(fix_worker.author_fix, "assert_disclosed", lambda c, p: None)
        monkeypatch.setattr(fix_worker.review_fix, "review", lambda wt, patch, **kw: next(seq))
        monkeypatch.setattr(fix_worker, "_resubmit", _fix_probe())
        rec = store.load_pr(1).raw
        rec["signals"].update({"ci": "passing", "mergeable": True})
        rec["drift"]["state"] = "applicable"
        store.save_pr(rec)
        data.refresh()
        security = objections.build("security", "unbounded retry")
        fix_queue.queue_pr(1, "fix", objection=security)
        fix_worker.run_one(1)
        pr = data.prs()[1]
        assert pr.fix_request["status"] == "refused"
        assert pr.fix_request["objection"] == security
        assert objections.spent(pr, security["signature"])
        assert all(r["objection"]["kind"] == "fix-review" for r in pr.fix_request["result"]["rounds"])

    def test_a_cancel_keeps_the_objection(self, store, monkeypatch):
        from pipeline import objections
        monkeypatch.setattr(profile, "active", lambda: profile.RepoProfile(
            autofix=profile.AutofixPolicy(fixable_gates=("objection",))))
        rec = store.load_pr(1).raw
        rec["signals"].update({"ci": "passing", "mergeable": True})
        rec["drift"]["state"] = "applicable"
        store.save_pr(rec)
        data.refresh()
        security = objections.build("security", "unbounded retry")
        fix_queue.queue_pr(1, "fix", objection=security)
        fix_queue.dequeue_pr(1)
        pr = data.prs()[1]
        assert pr.fix_request["objection"] == security
        assert objections.spent(pr, security["signature"])

    def test_recheck_asks_the_objection_question(self, store, monkeypatch):
        from pipeline import objections
        monkeypatch.setattr(profile, "active", lambda: profile.RepoProfile(
            autofix=profile.AutofixPolicy(fixable_gates=("objection",))))
        rec = store.load_pr(1).raw
        rec["signals"].update({"ci": "passing", "mergeable": True})
        rec["drift"]["state"] = "applicable"
        store.save_pr(rec)
        data.refresh()
        fix_queue.queue_pr(1, "fix", objection=objections.build("compile", "e"))
        monkeypatch.setattr(profile, "active", lambda: profile.RepoProfile(
            autofix=profile.AutofixPolicy(fixable_gates=("review",))))
        ok, why = fix_worker.recheck_eligibility(1, "fix", ["a.ts"])
        assert not ok and "objection" in why


class TestSecurityLaneBounds:
    def _yellow(self, store):
        rec = store.load_pr(1).raw
        rec["signals"].update({"ci": "passing", "mergeable": True})
        rec["drift"]["state"] = "applicable"
        rec["security"] = {"verdict": "YELLOW", "checked_at": _now(), "against_head_sha": HEAD,
                           "findings": [{"severity": "yellow", "title": "unbounded retry",
                                         "detail": "the loop never gives up"}]}
        store.save_pr(rec)
        data.refresh()

    def _on(self, monkeypatch, *gates_):
        monkeypatch.setenv("TRIAGE_FIX_HUNT_SECURITY", "1")
        monkeypatch.setenv("TRIAGE_FIX_HUNT_FIX", "1")
        monkeypatch.setattr(profile, "active", lambda: profile.RepoProfile(
            autofix=profile.AutofixPolicy(fixable_gates=tuple(gates_))))

    def test_a_spent_yellow_falls_through_to_the_ordinary_hunt(self, store, monkeypatch):
        self._on(monkeypatch, "objection", "review")
        self._yellow(store)
        rec = store.load_pr(1).raw
        rec["reviews"]["greptile"]["score"] = 4
        store.save_pr(rec)
        data.refresh()
        pick = fix_worker.next_auto()
        assert pick[2] is not None
        # A cancel stamped `reclaimed` re-arms the head for the hunter while the
        # objection stays answered, so the ordinary review-driven fix runs.
        store.edit_pr(1).record_fix_request(
            "cancelled", "fix", source="objection", objection=pick[2], head_sha=HEAD,
            finished_at="2026-09-01T00:00:00+00:00",
            result={"reclaimed": {"from": "w", "at": "2026-09-01T00:00:00+00:00"}})
        data.refresh()
        assert fix_worker.next_auto() == ("fix", 1, None)

    def test_an_exhausted_budget_blocks_the_security_pick(self, store, monkeypatch):
        self._on(monkeypatch, "objection")
        self._yellow(store)
        monkeypatch.setattr(fix_worker, "_budget_used", lambda st: 10 ** 6)
        assert fix_worker.next_auto() is None

    def test_an_overridden_yellow_is_left_alone(self, store, monkeypatch):
        self._on(monkeypatch, "objection")
        self._yellow(store)
        rec = store.load_pr(1).raw
        rec["security"]["override"] = {"reason": "accepted", "by": "op", "at": _now()}
        store.save_pr(rec)
        data.refresh()
        assert fix_worker.next_auto() is None


def test_a_maintainer_s_pr_goes_ahead_of_every_hunt_lane(store, fix_profile, monkeypatch):
    monkeypatch.setenv("TRIAGE_FIX_HUNT_FIX", "1")
    store.save_pr(_fixable_pr(2))
    data.refresh()
    assert fix_worker.next_auto() == ("fix", 2, None)
    rec = store.load_pr(1).raw
    rec["meta"].update(author="maint", author_association="MEMBER")
    store.save_pr(rec)
    data.refresh()
    assert fix_worker.next_auto() == ("rebase", 1, None)


def test_next_queued_takes_a_maintainer_s_request_ahead_of_an_older_one(store):
    one = store.load_pr(1).raw
    one["fix_request"] = {"status": "queued", "action": "rebase", "source": "auto",
                          "queued_at": "2026-07-01T00:00:00+00:00"}
    store.save_pr(one)
    two = _fixable_pr(2)
    two["meta"].update(author="maint", author_association="OWNER")
    two["fix_request"] = {"status": "queued", "action": "rebase", "source": "auto",
                          "queued_at": "2026-07-20T00:00:00+00:00"}
    store.save_pr(two)
    data.refresh()
    assert fix_worker.next_queued() == 2


# --- the AI capacity gate -------------------------------------------------------

def _gate(monkeypatch, is_open: bool) -> list[str]:
    """Pin the capacity gate to `is_open`; returns the lanes it was asked for."""
    asked: list[str] = []

    def capacity_open(lane: str) -> bool:
        asked.append(lane)
        return is_open
    monkeypatch.setattr(fix_worker.lane_health, "capacity_open", capacity_open)
    return asked


def _queue(store, n: int, action: str, source: str | None, queued_at: str = NOW) -> None:
    store.load_pr(n).record_fix_request("queued", action, queued_at=queued_at,
                                        source=source, head_sha=HEAD)
    data.refresh()


class _OneTick:
    """A stop event that lets the drain loop make one pass and then ends it."""

    def __init__(self) -> None:
        self.ticks = 0

    def is_set(self) -> bool:
        self.ticks += 1
        return self.ticks > 1

    def wait(self, seconds: float) -> bool:
        return True


def _drain_once(monkeypatch) -> dict[str, list[int]]:
    """Run one pass of the drain loop with its actions recorded, not run."""
    did: dict[str, list[int]] = {"run": [], "review": [], "queued": []}
    monkeypatch.setattr(fix_worker, "stop", _OneTick())
    monkeypatch.setattr(fix_worker.verify_driver, "stop_orphaned_sandboxes", lambda: [])
    monkeypatch.setattr(fix_worker, "recover_orphans", lambda: [])
    monkeypatch.setattr(fix_worker, "beat", lambda: None)
    monkeypatch.setattr(fix_worker.lane_health, "open_or_retest", lambda lane: True)
    monkeypatch.setattr(fix_worker, "run_one", lambda n: did["run"].append(n))
    monkeypatch.setattr(fix_worker, "review_parked_resolve",
                        lambda n: did["review"].append(n))
    monkeypatch.setattr(fix_worker.fix_queue, "queue_pr",
                        lambda n, action, **kw: did["queued"].append(n))
    fix_worker._drain_loop()
    return did


def test_a_closed_gate_holds_the_automations_fix_but_not_the_operators(store, monkeypatch):
    asked = _gate(monkeypatch, False)
    store.save_pr(_fixable_pr(2))
    _queue(store, 2, "fix", "auto", queued_at="2026-06-09T00:00:00+00:00")
    _queue(store, 1, "fix", None)
    assert fix_worker.next_queued() == 1
    store.load_pr(1).record_fix_request("pushed", "fix", head_sha=HEAD)
    data.refresh()
    assert fix_worker.next_queued() is None
    assert asked == ["fix"]


def test_a_closed_gate_holds_an_objection_continuation(store, monkeypatch):
    _gate(monkeypatch, False)
    _queue(store, 1, "fix", "objection")
    assert fix_worker.next_queued() is None


@pytest.mark.parametrize("gate_open, queue, ran", [
    # The mechanical pool runs while the gate is shut; the agent work waits.
    (False, lambda st: (_queue(st, 2, "fix", "auto", queued_at="2026-06-09T00:00:00+00:00"),
                        _queue(st, 1, "rebase", "auto")), {"run": [1]}),
    (True, lambda st: _queue(st, 2, "fix", "auto"), {"run": [2]}),
    # The resolve auto-review's reviewers are agents whoever queued the resolve.
    (False, lambda st: _parked_resolve(st), {"review": []}),
    (True, lambda st: _parked_resolve(st), {"review": [1]}),
], ids=["shut-rebase", "open-fix", "shut-review", "open-review"])
def test_the_drain_loop_holds_agent_work_behind_the_gate(store, monkeypatch, gate_open,
                                                         queue, ran):
    _gate(monkeypatch, gate_open)
    monkeypatch.setattr(fix_worker, "_review_backoff", {})
    monkeypatch.setenv("TRIAGE_FIX_AUTOPUSH", "resolve")
    store.save_pr(_fixable_pr(2))
    queue(store)
    did = _drain_once(monkeypatch)
    for key, prs in ran.items():
        assert did[key] == prs


def test_a_closed_gate_holds_the_hunters_agent_picks_not_its_mechanical_pool(
        store, fix_profile, monkeypatch):
    monkeypatch.setenv("TRIAGE_FIX_HUNT_FIX", "1")
    store.save_pr(_fixable_pr(2))
    data.refresh()
    asked = _gate(monkeypatch, True)
    assert fix_worker.next_auto() == ("fix", 2, None)
    _gate(monkeypatch, False)
    assert fix_worker.next_auto() == ("rebase", 1, None)
    assert asked == ["fix"]


def test_a_closed_gate_holds_the_hunters_describe(store, fix_profile, monkeypatch):
    monkeypatch.setenv("TRIAGE_FIX_HUNT_FIX", "1")
    store.save_pr(_describable_pr())
    # PR 1's rebase is out of the hunt while an operator's request is in flight.
    _queue(store, 1, "update", None)
    assert fix_worker.next_auto() == ("describe", 5, None)
    _gate(monkeypatch, False)
    assert fix_worker.next_auto() is None


def _clear(store, n: int) -> None:
    rec = store.load_pr(n).raw
    rec.pop("fix_request", None)
    store.save_pr(rec)
    data.refresh()


def test_nothing_unattended_and_agentic_asks_the_gate(store, monkeypatch):
    asked = _gate(monkeypatch, False)
    monkeypatch.setenv("TRIAGE_FIX_AUTOHUNT", "1")
    monkeypatch.setenv("TRIAGE_FIX_AUTOPUSH", "resolve")
    store.save_pr(_fixable_pr(2))
    _queue(store, 2, "fix", None)
    assert _drain_once(monkeypatch)["run"] == [2]
    _clear(store, 2)
    _queue(store, 1, "rebase", "auto")
    assert _drain_once(monkeypatch)["run"] == [1]
    _clear(store, 1)
    # Nothing queued and no parked resolve: the hunter's one pick is PR 1's rebase.
    assert _drain_once(monkeypatch)["queued"] == [1]
    assert asked == []


def test_automation_s_request_runs_metered_under_the_fix_lane(store, monkeypatch):
    from pipeline import capacity as policy
    _gate(monkeypatch, True)
    store.save_pr(_fixable_pr(2))
    _queue(store, 2, "rebase", "auto")
    lanes: list[str | None] = []
    monkeypatch.setattr(fix_worker, "stop", _OneTick())
    monkeypatch.setattr(fix_worker.verify_driver, "stop_orphaned_sandboxes", lambda: [])
    monkeypatch.setattr(fix_worker, "recover_orphans", lambda: [])
    monkeypatch.setattr(fix_worker, "beat", lambda: None)
    monkeypatch.setattr(fix_worker.lane_health, "open_or_retest", lambda lane: True)
    monkeypatch.setattr(fix_worker, "run_one", lambda n: lanes.append(policy.meter_lane()))
    fix_worker._drain_loop()
    assert lanes == ["fix"]


# --- the repository's lint over an authored fix -----------------------------------

def _lint_profile(tmp_path, monkeypatch) -> None:
    fixture = json.loads(Path(os.environ["TRIAGE_PROFILE"]).read_text())
    fixture["verify"]["lint_cmd"] = "pnpm check:module-boundaries"
    path = tmp_path / "lint-profile.json"
    path.write_text(json.dumps(fixture))
    monkeypatch.setenv("TRIAGE_PROFILE", str(path))


def _linted(monkeypatch, tmp_path, with_fix: dict, pr_alone: dict | None = None) -> list[dict]:
    """Script the lint: `with_fix` over the PR plus the authored change, and
    `pr_alone` over the PR's own diff. Returns the runs made."""
    monkeypatch.setenv("TRIAGE_VERIFY_SCRATCH", str(tmp_path / "scratch"))
    runs: list[dict] = []

    def fake_run(pr, head, patch, cmd, lane="compile", runs_tests=False):
        alone = patch.read_text() == PR_DIFF
        runs.append({"cmd": cmd, "lane": lane, "alone": alone})
        return dict(pr_alone if alone else with_fix, cmd=cmd)
    monkeypatch.setattr(fix_worker.compile_preflight, "run_command_for_patch", fake_run)
    return runs


def _run_linted_fix(store, monkeypatch) -> dict:
    _queue_fix()
    probe = _fix_probe()
    monkeypatch.setattr(fix_worker, "_resubmit", probe)
    _authored(monkeypatch)
    _reviewed(monkeypatch)
    fix_worker.run_one(1)
    assert not _pushed(probe)
    return store.load_pr(1).fix_request


def test_a_fix_that_brings_in_a_lint_failure_is_refused(store, monkeypatch, tmp_path):
    _lint_profile(tmp_path, monkeypatch)
    runs = _linted(monkeypatch, tmp_path,
                   {"exit": 20, "error_excerpt": "ui/a.tsx imports server/b.ts"}, {"exit": 0})
    req = _run_linted_fix(store, monkeypatch)
    assert req["status"] == "refused"
    assert req["refused_reason"] == ("The fix fails the repository's lint: "
                                     "ui/a.tsx imports server/b.ts")
    assert req["result"]["lint"]["exit"] == 20
    assert runs == [{"cmd": "pnpm check:module-boundaries", "lane": "lint", "alone": False},
                    {"cmd": "pnpm check:module-boundaries", "lane": "lint", "alone": True}]


def test_a_lint_failure_the_pr_already_has_is_not_held_against_the_fix(store, monkeypatch,
                                                                        tmp_path):
    _lint_profile(tmp_path, monkeypatch)
    _linted(monkeypatch, tmp_path, {"exit": 20}, {"exit": 20})
    req = _run_linted_fix(store, monkeypatch)
    assert req["status"] == "awaiting-review"
    assert req["result"]["lint"]["tree_fails"] is True


def test_a_lint_failure_the_default_branch_shares_is_not_held_against_the_fix(
        store, monkeypatch, tmp_path):
    _lint_profile(tmp_path, monkeypatch)
    runs = _linted(monkeypatch, tmp_path,
                   {"exit": 20, "error": "fails on trunk itself", "error_kind": "base-lint"})
    req = _run_linted_fix(store, monkeypatch)
    assert req["status"] == "awaiting-review"
    assert len(runs) == 1


def test_a_lint_sandbox_that_cannot_run_fails_the_request(store, monkeypatch, tmp_path):
    _lint_profile(tmp_path, monkeypatch)
    _linted(monkeypatch, tmp_path, {"error": "docker: daemon down"})
    req = _run_linted_fix(store, monkeypatch)
    assert req["status"] == "failed"
    assert "daemon down" in req["error"]


def test_without_a_lint_command_no_lint_runs(store, monkeypatch, tmp_path):
    runs = _linted(monkeypatch, tmp_path, {"exit": 20})
    req = _run_linted_fix(store, monkeypatch)
    assert req["status"] == "awaiting-review"
    assert "lint" not in req["result"] and runs == []


def test_a_patch_past_the_cap_keeps_its_start_and_says_so():
    patch = "diff --git a/a b/a\n" + "+x\n" * fix_worker.PATCH_CHARS
    shown = fix_worker._shown_patch(patch)
    assert shown["patch"] == patch[:fix_worker.PATCH_CHARS] and shown["patch_truncated"] is True


@pytest.mark.parametrize("error, kind", [
    (headless_agent.EditsBlockedError("no grant"), "agent-edits"),
    (headless_agent.AgentTransient("overloaded"), "agent-overloaded"),
    (fix_worker.capacity.CapacityPaused(fix_worker.capacity.Decision(False, "paused", None)),
     fix_worker.capacity.PAUSED_KIND),
    (ValueError("no JSON in the answer"), "agent-answer"),
])
def test_an_agent_error_books_the_category_of_what_went_wrong(error, kind):
    assert fix_worker._agent_kind(error) == kind


def test_an_overloaded_agent_never_trips_every_agent_lane(store, monkeypatch):
    tripped: list[str] = []
    monkeypatch.setattr(fix_worker.lane_health, "trip_agent_lanes", lambda why: tripped.append(why))
    fix_queue.queue_pr(1, "rebase")
    req = store.load_pr(1).fix_request
    fix_worker._fail(1, req, "overloaded", kind=fix_worker._agent_kind(
        headless_agent.AgentTransient("overloaded")))
    assert tripped == []
