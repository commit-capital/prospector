"""The shared resubmit helper and its operator/worker identity policy.

The git/gh mechanics need a live fork, so the unit tests lock down the
safety-critical pure logic, then exercise the rebase and update mechanics with
local repositories. The module has no `.py` extension (it runs under bare
python3), so we load it by path.
"""
import importlib.util
import json
import os
import subprocess
from importlib.machinery import SourceFileLoader
from pathlib import Path

import pytest

from prospector_app.backend import activity
from prospector_app.backend import replacement_pr
from prospector_app.backend import resubmit_identity

REPO_ROOT = Path(__file__).resolve().parents[3]
RESUBMIT_PATH = REPO_ROOT / "prospector_app" / "agent" / "resubmit"


def _load():
    # The script has no `.py` suffix (it runs under the sandbox's bare python3),
    # so name its loader explicitly rather than inferring from the extension.
    loader = SourceFileLoader("resubmit_cli", str(RESUBMIT_PATH))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


resubmit = _load()
_REAL_ACCOUNT_ID = resubmit_identity._account_id
_REAL_INGEST = replacement_pr.ingest


@pytest.fixture(autouse=True)
def push_identity(monkeypatch, tmp_path_factory):
    """Exercise the worker identity by default; focused tests switch to chat."""
    key = tmp_path_factory.mktemp("push-key") / "id_ed25519"
    key.write_text("not-a-real-key\n")
    monkeypatch.setenv("TRIAGE_PUSH_LOGIN", "test-push-bot")
    monkeypatch.setenv("TRIAGE_PUSH_EMAIL", "1+test-push-bot@users.noreply.github.com")
    monkeypatch.setenv("TRIAGE_PUSH_SSH_KEY_FILE", str(key))
    monkeypatch.setenv(resubmit_identity.MACHINE_USER_ENV, "1")
    return key


def test_the_chat_agents_write_rules_cover_where_prepare_clones():
    from prospector_app.backend import agent_backend
    assert resubmit.WORKTREE_ROOT == agent_backend.RESUBMIT_ROOT
    assert resubmit._worktree(7) == agent_backend.RESUBMIT_ROOT / "pr-7"
    assert resubmit._meta_path(7).parent == agent_backend.RESUBMIT_ROOT


# --- eligibility: the preflight that decides whether a push is even possible ----

def _pr(**over):
    base = {"number": 42, "state": "OPEN", "baseRefName": "master", "headRefName": "fix",
            "baseRefOid": "c" * 40, "headRefOid": "a" * 40, "isCrossRepository": True,
            "maintainerCanModify": True,
            "headRepository": {"nameWithOwner": "contrib/test-repo"},
            "headRepositoryOwner": {"login": "contrib"}}
    base.update(over)
    return base


def test_eligible_when_cross_repo_and_maintainer_can_modify():
    ok, reason = resubmit.eligibility(_pr())
    assert ok is True
    assert "maintainers" in reason.lower()


def test_ineligible_when_maintainer_edits_off():
    ok, reason = resubmit.eligibility(_pr(maintainerCanModify=False))
    assert ok is False
    assert "off" in reason.lower()  # tells the operator why, so it can relay it


def test_eligible_same_repo_branch_even_without_maintainer_flag():
    # A branch on the upstream repo itself: the operator has direct push access,
    # so maintainerCanModify is irrelevant.
    ok, _ = resubmit.eligibility(_pr(isCrossRepository=False, maintainerCanModify=False))
    assert ok is True


def test_interactive_operator_needs_no_worker_identity(monkeypatch):
    # The dedicated key is an unattended-worker boundary, not a prerequisite for
    # an operator-confirmed chat resubmit on their own laptop.
    monkeypatch.delenv(resubmit_identity.MACHINE_USER_ENV)
    for k in ("TRIAGE_PUSH_LOGIN", "TRIAGE_PUSH_EMAIL", "TRIAGE_PUSH_SSH_KEY_FILE"):
        monkeypatch.delenv(k, raising=False)
    ok, reason = resubmit.eligibility(_pr())
    assert ok is True
    assert "operator" in reason


@pytest.mark.parametrize("state", ["CLOSED", "MERGED", ""])
def test_ineligible_when_not_open(state):
    ok, reason = resubmit.eligibility(_pr(state=state))
    assert ok is False
    assert "not open" in reason.lower() or "unknown state" in reason.lower()


# --- operator identity: the whole point is to NOT act as the bot -----------------

def test_operator_env_drops_bot_tokens():
    swapped = resubmit.operator_env({"GH_TOKEN": "bot", "GITHUB_TOKEN": "bot",
                                     "PATH": "/usr/bin", "HOME": "/home/op"})
    assert "GH_TOKEN" not in swapped        # would authenticate gh as test-bot
    assert "GITHUB_TOKEN" not in swapped
    assert swapped["PATH"] == "/usr/bin"    # everything else is inherited
    assert swapped["HOME"] == "/home/op"    # so ssh/git credentials still resolve


def test_interactive_git_env_uses_operator_credentials(monkeypatch):
    monkeypatch.delenv(resubmit_identity.MACHINE_USER_ENV)
    env = resubmit_identity.git_env({"GH_TOKEN": "app", "GITHUB_TOKEN": "app",
                                     "SSH_AUTH_SOCK": "/tmp/agent"})
    assert "GH_TOKEN" not in env and "GITHUB_TOKEN" not in env
    assert env["SSH_AUTH_SOCK"] == "/tmp/agent"
    assert "GIT_SSH_COMMAND" not in env


# --- fork URL: ssh so the push uses the operator's key, not any GH_TOKEN ---------

def test_fork_ssh_url_from_head_repository():
    assert resubmit.fork_ssh_url(_pr()) == "git@github.com:contrib/test-repo.git"


def test_fork_ssh_url_raises_on_deleted_fork():
    with pytest.raises(RuntimeError):
        resubmit.fork_ssh_url(_pr(headRepository={}))


# --- push flags: each mode demands its own explicit form ------------------------

def test_push_requires_a_commit_message(tmp_path, monkeypatch, capsys):
    # An edit-mode push must name its commit message; only a merge-mode push is
    # flagless, because its commit already exists.
    monkeypatch.setattr(resubmit, "WORKTREE_ROOT", tmp_path / "resubmit")
    (tmp_path / "resubmit").mkdir(parents=True)
    resubmit._write_meta(42, {"pr": 42, "branch": "fix", "head_sha": "a" * 40,
                              "fork": "url", "repo": "contrib/test-repo",
                              "mode": "edit"})
    assert resubmit.main(["42", "push"]) == 2
    assert "require -m" in capsys.readouterr().err


def test_unknown_action_is_rejected():
    with pytest.raises(SystemExit):
        resubmit.main(["42", "frobnicate"])


def test_push_without_prepare_fails_cleanly(tmp_path, monkeypatch, capsys):
    # No prepared worktree → a clear error and a non-zero exit, no git/gh calls.
    monkeypatch.setattr(resubmit, "WORKTREE_ROOT", tmp_path / "resubmit")
    rc = resubmit.cmd_push(999, "msg", dry_run=False)
    assert rc == 2
    assert "not prepared" in capsys.readouterr().err


# --- state file placement: MUST be outside the clone, else `git add -A` at push
# time sweeps it into the contributor's PR (it once shipped a stray .resubmit.json).

def test_meta_path_is_a_sibling_of_the_clone_not_inside_it(monkeypatch, tmp_path):
    monkeypatch.setattr(resubmit, "WORKTREE_ROOT", tmp_path / "resubmit")
    wt, meta = resubmit._worktree(42), resubmit._meta_path(42)
    # The meta file cannot live under the clone dir — that's the whole bug.
    assert wt not in meta.parents
    assert meta.parent == wt.parent


def test_cleanup_removes_both_clone_and_meta(monkeypatch, tmp_path):
    monkeypatch.setattr(resubmit, "WORKTREE_ROOT", tmp_path / "resubmit")
    wt, meta = resubmit._worktree(42), resubmit._meta_path(42)
    wt.mkdir(parents=True)
    (wt / "some-file").write_text("edit")
    meta.write_text("{}")
    resubmit._cleanup(42)
    assert not wt.exists()
    assert not meta.exists()


# --- rebase: real local repos exercise the resumable Git transaction -----------

def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env.update({
        "GIT_AUTHOR_NAME": "Resubmit Test", "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Resubmit Test", "GIT_COMMITTER_EMAIL": "test@example.com",
    })
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True,
                          check=True, env=env)


def _make_rebase_repos(tmp_path: Path, *, conflict: bool = True,
                       two_conflicts: bool = False) -> dict:
    """Create an upstream + contributor fork whose fix branch needs rebasing."""
    seed = tmp_path / "seed"
    seed.mkdir()
    _git(seed, "init", "-b", "master")
    (seed / "one.txt").write_text("common one\n")
    (seed / "two.txt").write_text("common two\n")
    _git(seed, "add", ".")
    _git(seed, "commit", "-m", "common base")

    upstream = tmp_path / "upstream.git"
    fork = tmp_path / "fork.git"
    _git(tmp_path, "clone", "--bare", str(seed), str(upstream))
    _git(tmp_path, "clone", "--bare", str(seed), str(fork))

    author = tmp_path / "author"
    _git(tmp_path, "clone", str(fork), str(author))
    _git(author, "switch", "-c", "fix")
    if conflict:
        (author / "one.txt").write_text("author one\n")
        _git(author, "add", "one.txt")
        _git(author, "commit", "-m", "change one")
        if two_conflicts:
            (author / "two.txt").write_text("author two\n")
            _git(author, "add", "two.txt")
            _git(author, "commit", "-m", "change two")
    else:
        (author / "feature.txt").write_text("feature\n")
        _git(author, "add", "feature.txt")
        _git(author, "commit", "-m", "add feature")
    _git(author, "push", "origin", "fix")
    old_head = _git(author, "rev-parse", "HEAD").stdout.strip()

    upstream_work = tmp_path / "upstream-work"
    _git(tmp_path, "clone", str(upstream), str(upstream_work))
    if conflict:
        (upstream_work / "one.txt").write_text("upstream one\n")
        if two_conflicts:
            (upstream_work / "two.txt").write_text("upstream two\n")
    else:
        (upstream_work / "base-only.txt").write_text("new base content\n")
    _git(upstream_work, "add", ".")
    _git(upstream_work, "commit", "-m", "advance base")
    _git(upstream_work, "push", "origin", "master")
    base_head = _git(upstream_work, "rev-parse", "HEAD").stdout.strip()
    # The base as it stood when the PR branched — what GitHub reports as
    # baseRefOid — distinct from base_head, the tip after master advanced.
    stale_base = _git(seed, "rev-parse", "HEAD").stdout.strip()
    return {"upstream": upstream, "fork": fork, "old_head": old_head,
            "base_head": base_head, "stale_base": stale_base}


def _wire_rebase(monkeypatch, tmp_path: Path, repos: dict) -> None:
    monkeypatch.setattr(resubmit, "WORKTREE_ROOT", tmp_path / "resubmit")
    monkeypatch.setattr(resubmit, "fork_ssh_url", lambda info: repos["fork"].as_uri())
    monkeypatch.setattr(resubmit, "upstream_ssh_url", lambda: repos["upstream"].as_uri())
    # baseRefOid is the base commit the PR was opened/last synced against, NOT
    # where the base branch points now — on any PR whose base has moved (i.e.
    # every PR a rebase is for) it names an older commit. The fixture models
    # that, so a check comparing it against the live tip fails here too.
    monkeypatch.setattr(
        resubmit, "_gh_json",
        lambda pr: _pr(headRefOid=repos["old_head"], baseRefOid=repos["stale_base"]),
    )
    monkeypatch.setattr(resubmit, "_log_rebase", lambda *args, **kwargs: None)
    monkeypatch.setenv("GIT_AUTHOR_NAME", "Resubmit Test")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "test@example.com")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "Resubmit Test")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "test@example.com")


def test_default_prepare_keeps_the_existing_shallow_clone(monkeypatch, tmp_path):
    monkeypatch.setattr(resubmit, "WORKTREE_ROOT", tmp_path / "resubmit")
    monkeypatch.setattr(resubmit, "_gh_json", lambda pr: _pr())
    monkeypatch.setattr(resubmit, "fork_ssh_url", lambda info: "fork-url")
    calls = []

    def ran(argv, **kwargs):
        calls.append(argv)
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(resubmit.subprocess, "run", ran)
    assert resubmit.cmd_prepare(42) == 0
    assert calls[0][:4] == ["git", "clone", "--depth", "1"]
    assert "--filter=blob:none" not in calls[0]


def _times_out(argv, **kwargs):
    raise subprocess.TimeoutExpired(argv, kwargs["timeout"])


def test_a_clone_that_times_out_exits_as_a_git_failure(monkeypatch, tmp_path, capsys):
    # The fix worker retries exit 4; a timeout talking to GitHub is that same
    # transient failure, so it reads as one line naming the command, not a crash.
    monkeypatch.setattr(resubmit, "WORKTREE_ROOT", tmp_path / "resubmit")
    monkeypatch.setattr(resubmit, "_gh_json", lambda pr: _pr())
    monkeypatch.setattr(resubmit.subprocess, "run", _times_out)

    assert resubmit.main(["42", "prepare", "--rebase"]) == 4
    err = capsys.readouterr().err
    assert err.count("\n") == 1
    assert err.startswith("resubmit: git clone --filter=blob:none ")
    assert "git@github.com:contrib/test-repo.git" in err
    assert "timed out after 300s" in err


def test_a_gh_read_that_times_out_exits_as_a_git_failure(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(resubmit, "WORKTREE_ROOT", tmp_path / "resubmit")
    monkeypatch.setattr(resubmit.subprocess, "run", _times_out)

    assert resubmit.main(["42", "prepare"]) == 4
    err = capsys.readouterr().err
    assert err.count("\n") == 1
    assert err.startswith("resubmit: gh pr view 42 ")
    assert "timed out after 60s" in err


def test_default_content_edit_still_pushes_fast_forward(monkeypatch, tmp_path):
    repos = _make_rebase_repos(tmp_path, conflict=False)
    _wire_rebase(monkeypatch, tmp_path, repos)
    monkeypatch.setattr(resubmit, "_log", lambda *args, **kwargs: None)
    assert resubmit.cmd_prepare(42) == 0
    wt = resubmit._worktree(42)
    (wt / "feature.txt").write_text("feature with maintainer edit\n")
    assert resubmit.cmd_push(42, "Adjust feature", False) == 0
    pushed = _git(repos["fork"], "rev-parse", "refs/heads/fix").stdout.strip()
    assert pushed != repos["old_head"]
    assert _git(repos["fork"], "rev-parse", f"{pushed}^").stdout.strip() == repos["old_head"]


def test_interactive_rebase_reuses_worker_mechanics_without_its_key(monkeypatch, tmp_path):
    repos = _make_rebase_repos(tmp_path, conflict=False)
    _wire_rebase(monkeypatch, tmp_path, repos)
    monkeypatch.delenv(resubmit_identity.MACHINE_USER_ENV)
    for k in ("TRIAGE_PUSH_LOGIN", "TRIAGE_PUSH_EMAIL", "TRIAGE_PUSH_SSH_KEY_FILE"):
        monkeypatch.delenv(k, raising=False)

    assert resubmit.cmd_prepare(42, rebase=True) == 0
    meta = json.loads(resubmit._meta_path(42).read_text())
    assert meta["phase"] == "ready"
    assert meta["base_sha"] == repos["base_head"]
    assert resubmit.cmd_abort(42) == 0


def test_clean_rebase_completes_without_an_edit(monkeypatch, tmp_path, capsys):
    repos = _make_rebase_repos(tmp_path, conflict=False)
    _wire_rebase(monkeypatch, tmp_path, repos)

    assert resubmit.cmd_prepare(42, rebase=True) == 0
    meta = json.loads(resubmit._meta_path(42).read_text())
    assert meta["phase"] == "ready"
    assert meta["head_sha"] == repos["old_head"]
    assert meta["base_sha"] == repos["base_head"]
    assert meta["new_head_sha"] != repos["old_head"]
    assert "head:" in capsys.readouterr().out
    assert resubmit.cmd_diff(42) == 0
    assert repos["old_head"] in capsys.readouterr().out
    assert resubmit.cmd_diff(42, whole=True) == 0
    out = capsys.readouterr().out
    assert out.startswith("diff ") and "+feature" in out
    assert "base-only.txt" not in out


def test_conflict_must_be_resolved_then_pushes_with_exact_lease(
        monkeypatch, tmp_path, capsys):
    repos = _make_rebase_repos(tmp_path)
    _wire_rebase(monkeypatch, tmp_path, repos)
    assert resubmit.cmd_prepare(42, rebase=True) == 0
    wt = resubmit._worktree(42)
    meta = json.loads(resubmit._meta_path(42).read_text())
    assert meta["phase"] == "conflicted"
    assert "one.txt" in capsys.readouterr().out

    # Git's markers cannot be staged by the helper.
    assert resubmit.cmd_continue(42) == 10
    assert "conflict markers" in capsys.readouterr().err
    (wt / "one.txt").write_text("resolved one\n")
    assert resubmit.cmd_continue(42) == 0
    meta = json.loads(resubmit._meta_path(42).read_text())
    assert meta["phase"] == "ready"
    new_head = meta["new_head_sha"]

    # The acknowledgement is exact and the remote stays untouched on a mismatch.
    assert resubmit.cmd_push(42, None, False, "deadbeef") == 11
    assert _git(repos["fork"], "rev-parse", "refs/heads/fix").stdout.strip() == repos["old_head"]

    real_git = resubmit._git
    push_calls = []

    def recording_git(args, cwd, timeout=300, extra_env=None):
        if args and args[0] == "push":
            push_calls.append(args)
        return real_git(args, cwd, timeout, extra_env)

    monkeypatch.setattr(resubmit, "_git", recording_git)
    assert resubmit.cmd_push(42, None, False, repos["old_head"]) == 0
    assert _git(repos["fork"], "rev-parse", "refs/heads/fix").stdout.strip() == new_head
    assert push_calls == [["push",
                           f"--force-with-lease=refs/heads/fix:{repos['old_head']}",
                           "origin", "HEAD:fix"]]
    assert "--force" not in push_calls[0]
    assert _git(repos["fork"], "rev-parse", "fix^").stdout.strip() == repos["base_head"]
    assert "exact force-with-lease" in capsys.readouterr().out


def test_rebase_stops_again_on_a_second_conflict(monkeypatch, tmp_path):
    repos = _make_rebase_repos(tmp_path, two_conflicts=True)
    _wire_rebase(monkeypatch, tmp_path, repos)
    assert resubmit.cmd_prepare(42, rebase=True) == 0
    wt = resubmit._worktree(42)
    assert resubmit._conflicted_paths(wt) == ["one.txt"]
    (wt / "one.txt").write_text("resolved one\n")
    assert resubmit.cmd_continue(42) == 0
    assert resubmit._conflicted_paths(wt) == ["two.txt"]
    assert json.loads(resubmit._meta_path(42).read_text())["phase"] == "conflicted"


def test_rebase_survives_a_base_that_merely_advanced(monkeypatch, tmp_path, capsys):
    # The base moving is the ordinary state of every open PR — it is why the PR
    # needs rebasing at all. A rebase pinned to a base that has since advanced is
    # simply a couple of commits behind, exactly like any other PR, so it pushes.
    repos = _make_rebase_repos(tmp_path, conflict=False)
    _wire_rebase(monkeypatch, tmp_path, repos)
    assert resubmit.cmd_prepare(42, rebase=True) == 0

    # advance upstream master after the pin is taken
    work = tmp_path / "advance"
    _git(tmp_path, "clone", str(repos["upstream"]), str(work))
    (work / "later.txt").write_text("later\n")
    _git(work, "add", ".")
    _git(work, "commit", "-m", "master moves on")
    _git(work, "push", "origin", "master")

    rc = resubmit.cmd_push(42, None, dry_run=False, confirm_rewrite=repos["old_head"])
    assert rc == 0, capsys.readouterr().err
    assert _git(repos["fork"], "rev-parse", "fix").stdout.strip() != repos["old_head"]


def test_rebase_push_refuses_if_the_base_was_rewritten(monkeypatch, tmp_path, capsys):
    # A base force-pushed out from under the pin is different: the commits the
    # rebase was computed against are gone, so the pin means nothing.
    repos = _make_rebase_repos(tmp_path, conflict=False)
    _wire_rebase(monkeypatch, tmp_path, repos)
    assert resubmit.cmd_prepare(42, rebase=True) == 0

    work = tmp_path / "rewrite"
    _git(tmp_path, "clone", str(repos["upstream"]), str(work))
    _git(work, "reset", "--hard", "HEAD~1")
    (work / "divergent.txt").write_text("divergent\n")
    _git(work, "add", ".")
    _git(work, "commit", "-m", "rewritten history")
    _git(work, "push", "--force", "origin", "master")

    rc = resubmit.cmd_push(42, None, dry_run=False, confirm_rewrite=repos["old_head"])
    assert rc == 6
    assert "rewritten" in capsys.readouterr().err
    assert _git(repos["fork"], "rev-parse", "fix").stdout.strip() == repos["old_head"]


def test_rebase_push_refuses_if_contributor_head_moved(monkeypatch, tmp_path, capsys):
    repos = _make_rebase_repos(tmp_path, conflict=False)
    _wire_rebase(monkeypatch, tmp_path, repos)
    assert resubmit.cmd_prepare(42, rebase=True) == 0
    monkeypatch.setattr(
        resubmit, "_gh_json",
        lambda pr: _pr(headRefOid="e" * 40, baseRefOid=repos["base_head"]),
    )
    assert resubmit.cmd_push(42, None, False, repos["old_head"]) == 6
    assert "head moved" in capsys.readouterr().err
    assert _git(repos["fork"], "rev-parse", "refs/heads/fix").stdout.strip() == repos["old_head"]


def test_abort_during_conflict_leaves_remote_untouched(monkeypatch, tmp_path):
    repos = _make_rebase_repos(tmp_path)
    _wire_rebase(monkeypatch, tmp_path, repos)
    assert resubmit.cmd_prepare(42, rebase=True) == 0
    assert resubmit.cmd_abort(42) == 0
    assert not resubmit._worktree(42).exists()
    assert not resubmit._meta_path(42).exists()
    assert _git(repos["fork"], "rev-parse", "refs/heads/fix").stdout.strip() == repos["old_head"]


# --- inspection: read-only git queries confined to the prepared worktree -------

def test_log_reads_back_the_commits_a_rebase_rewrote(monkeypatch, tmp_path, capsys):
    repos = _make_rebase_repos(tmp_path, conflict=False)
    _wire_rebase(monkeypatch, tmp_path, repos)
    assert resubmit.cmd_prepare(42, rebase=True) == 0
    assert resubmit.cmd_log(42, 10) == 0
    out = capsys.readouterr().out
    assert "add feature" in out          # the contributor's commit, replayed
    assert "advance base" in out         # now sitting on the advanced base


def test_log_limit_bounds_the_output(monkeypatch, tmp_path, capsys):
    repos = _make_rebase_repos(tmp_path, conflict=False)
    _wire_rebase(monkeypatch, tmp_path, repos)
    assert resubmit.cmd_prepare(42, rebase=True) == 0
    capsys.readouterr()                  # drop prepare's own report
    assert resubmit.cmd_log(42, 1) == 0
    assert len(capsys.readouterr().out.strip().splitlines()) == 1


def test_show_stat_names_the_files_in_a_commit(monkeypatch, tmp_path, capsys):
    repos = _make_rebase_repos(tmp_path, conflict=False)
    _wire_rebase(monkeypatch, tmp_path, repos)
    assert resubmit.cmd_prepare(42, rebase=True) == 0
    assert resubmit.cmd_show(42, "HEAD", stat=True) == 0
    out = capsys.readouterr().out
    assert "feature.txt" in out
    assert "+feature" not in out         # --stat, so the file list without the patch


def test_status_reports_an_uncommitted_edit(monkeypatch, tmp_path, capsys):
    repos = _make_rebase_repos(tmp_path, conflict=False)
    _wire_rebase(monkeypatch, tmp_path, repos)
    assert resubmit.cmd_prepare(42) == 0
    (resubmit._worktree(42) / "feature.txt").write_text("edited\n")
    assert resubmit.cmd_status(42) == 0
    assert "feature.txt" in capsys.readouterr().out


def test_diff_keeps_a_trailing_blank_context_line(monkeypatch, tmp_path, capsys):
    # git renders an unchanged blank line as a lone space; the last such line of
    # a diff is part of the hunk, and a patch printed without it is corrupt.
    repos = _make_rebase_repos(tmp_path, conflict=False)
    _wire_rebase(monkeypatch, tmp_path, repos)
    assert resubmit.cmd_prepare(42) == 0
    wt = resubmit._worktree(42)
    (wt / "note.txt").write_text("x\n\n")
    subprocess.run(["git", "-C", str(wt), "add", "note.txt"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(wt), "-c", "user.name=t", "-c", "user.email=t@t",
                    "commit", "-qm", "note"], check=True, capture_output=True)
    (wt / "note.txt").write_text("y\n\n")
    capsys.readouterr()
    assert resubmit.cmd_diff(42) == 0
    out = capsys.readouterr().out
    assert out.endswith("-x\n+y\n \n")


def test_diff_whole_refuses_an_edit_worktree(monkeypatch, tmp_path, capsys):
    # --whole reads a prepared rebase; on an edit worktree its "no changes yet"
    # line would otherwise pass for a patch.
    repos = _make_rebase_repos(tmp_path, conflict=False)
    _wire_rebase(monkeypatch, tmp_path, repos)
    assert resubmit.cmd_prepare(42) == 0
    capsys.readouterr()
    assert resubmit.cmd_diff(42, whole=True) == 9
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("ref", ["HEAD", "HEAD~2", "HEAD^", "a" * 40, "refs/heads/fix", "HEAD@{1}"])
def test_revision_accepts_the_shapes_a_reviewer_actually_names(ref):
    assert resubmit._revision(ref) == ref


@pytest.mark.parametrize("ref", ["a b", "x;whoami", "$(id)", "`id`", "../etc/passwd", ""])
def test_revision_refuses_shell_and_path_shapes(ref):
    with pytest.raises(RuntimeError, match="is not a revision"):
        resubmit._revision(ref)


@pytest.mark.parametrize("ref", ["-n1", "--output=/tmp/pwned"])
def test_show_refuses_a_flag_shaped_ref_before_git_runs(ref):
    # argparse rejects the flag shape outright, so _revision's leading-character
    # rule is the second of two guards, not the only one.
    with pytest.raises(SystemExit):
        resubmit.main([str(42), "show", ref])


def test_show_refuses_a_ref_that_is_not_a_revision(monkeypatch, tmp_path, capsys):
    repos = _make_rebase_repos(tmp_path, conflict=False)
    _wire_rebase(monkeypatch, tmp_path, repos)
    assert resubmit.cmd_prepare(42) == 0
    assert resubmit.main([str(42), "show", "x;whoami"]) == 4
    assert "is not a revision" in capsys.readouterr().err


@pytest.mark.parametrize("action", ["log", "show", "status"])
def test_inspection_without_prepare_fails_cleanly(monkeypatch, tmp_path, capsys, action):
    monkeypatch.setattr(resubmit, "WORKTREE_ROOT", tmp_path / "resubmit")
    assert resubmit.main([str(42), action]) == 2
    assert "was not prepared" in capsys.readouterr().err


# --- update: merge the base branch into the PR's head under either identity ----

class _Ran:
    """Records a subprocess invocation and replays a canned result."""

    def __init__(self, returncode: int = 0, stderr: str = ""):
        self.returncode, self.stderr = returncode, stderr
        self.calls: list[tuple[list[str], dict]] = []

    def __call__(self, argv, **kw):
        self.calls.append((argv, kw))
        return type("R", (), {"returncode": self.returncode, "stdout": "", "stderr": self.stderr})()


def _wire_update(monkeypatch, tmp_path: Path, repos: dict) -> list[tuple]:
    """Point cmd_update at local file:// repos and capture the activity log."""
    _wire_rebase(monkeypatch, tmp_path, repos)
    logged: list[tuple] = []
    monkeypatch.setattr(resubmit, "_log_update", lambda *a, **k: logged.append((a, k)))
    return logged


def test_update_merges_the_base_branch_as_the_machine_user(monkeypatch, tmp_path, capsys):
    # A clean base merge lands a merge commit on the fork branch, authored by the
    # machine user, and leaves the contributor's own commits in place.
    repos = _make_rebase_repos(tmp_path, conflict=False)
    logged = _wire_update(monkeypatch, tmp_path, repos)
    monkeypatch.setenv("GH_TOKEN", "bot-token")

    assert resubmit.cmd_update(42, dry_run=False) == 0
    out = capsys.readouterr().out
    assert "merged master into fix as test-push-bot" in out
    assert "reingest 42" in out
    assert logged, "the update is recorded in the activity log"

    after = _git(repos["fork"], "rev-parse", "fix").stdout.strip()
    assert after != repos["old_head"], "the fork branch moved"
    parents = _git(repos["fork"], "rev-list", "--parents", "-n", "1", "fix").stdout.split()
    assert len(parents) == 3, "a merge commit with both parents"
    assert repos["old_head"] in parents and repos["base_head"] in parents
    committer = _git(repos["fork"], "log", "-1", "--format=%cn <%ce>", "fix").stdout.strip()
    assert committer == "test-push-bot <1+test-push-bot@users.noreply.github.com>"


def test_update_leaves_the_branch_untouched_on_a_conflict(monkeypatch, tmp_path, capsys):
    # A conflicting base stops at `git merge` — the contributor's branch is never
    # moved into a half-merged state.
    repos = _make_rebase_repos(tmp_path, conflict=True)
    logged = _wire_update(monkeypatch, tmp_path, repos)

    assert resubmit.cmd_update(42, dry_run=False) == 8
    err = capsys.readouterr().err
    assert "conflict" in err and "author" in err
    assert "one.txt" in err, "the conflicted path is named"
    assert not logged, "a failed merge is not logged as one that happened"
    assert _git(repos["fork"], "rev-parse", "fix").stdout.strip() == repos["old_head"]


def test_update_refuses_when_the_machine_user_cannot_push(monkeypatch, tmp_path, capsys):
    # Maintainer edits off → no push access to the fork branch, so nothing runs.
    repos = _make_rebase_repos(tmp_path, conflict=False)
    _wire_update(monkeypatch, tmp_path, repos)
    monkeypatch.setattr(resubmit, "_gh_json", lambda pr: _pr(maintainerCanModify=False))
    ran = _Ran()
    monkeypatch.setattr(resubmit.subprocess, "run", ran)

    assert resubmit.cmd_update(42, dry_run=False) == 3
    assert ran.calls == []
    assert "Allow edits from maintainers" in capsys.readouterr().err


def test_update_refuses_without_a_push_identity(monkeypatch, tmp_path, capsys):
    # An unconfigured machine returns the feature disabled, never a push under
    # whatever identity happens to be ambient.
    repos = _make_rebase_repos(tmp_path, conflict=False)
    _wire_update(monkeypatch, tmp_path, repos)
    monkeypatch.delenv("TRIAGE_PUSH_LOGIN", raising=False)
    ran = _Ran()
    monkeypatch.setattr(resubmit.subprocess, "run", ran)

    assert resubmit.cmd_update(42, dry_run=False) == 3
    assert ran.calls == []
    assert "TRIAGE_PUSH_LOGIN" in capsys.readouterr().err


def test_update_dry_run_merges_nothing(monkeypatch, tmp_path, capsys):
    repos = _make_rebase_repos(tmp_path, conflict=False)
    _wire_update(monkeypatch, tmp_path, repos)
    ran = _Ran()
    monkeypatch.setattr(resubmit.subprocess, "run", ran)

    assert resubmit.cmd_update(42, dry_run=True) == 0
    assert ran.calls == [], "dry-run never clones or pushes"
    assert "[dry-run]" in capsys.readouterr().out


def test_update_needs_no_prepared_worktree(monkeypatch, tmp_path):
    # Unlike push, update owns no prepared state — it must work with nothing set up.
    repos = _make_rebase_repos(tmp_path, conflict=False)
    _wire_update(monkeypatch, tmp_path, repos)
    assert not resubmit._meta_path(42).exists()
    assert resubmit.cmd_update(42, dry_run=False) == 0
    assert not resubmit._worktree(42).exists(), "the throwaway clone is cleaned up"


# --- update --probe: prove the merge without pushing it -------------------------

def test_update_probe_merges_locally_and_pushes_nothing(monkeypatch, tmp_path, capsys):
    # The whole point of the pre-test: the merge really runs, and the
    # contributor's branch never moves.
    repos = _make_rebase_repos(tmp_path, conflict=False)
    logged = _wire_update(monkeypatch, tmp_path, repos)

    assert resubmit.cmd_update(42, dry_run=False, probe=True) == 0

    assert _git(repos["fork"], "rev-parse", "fix").stdout.strip() == repos["old_head"]
    assert not logged, "a probe is not an update that happened"
    assert not resubmit._worktree(42).exists(), "the throwaway clone is cleaned up"


def test_update_probe_emits_the_prs_change_over_current_base(monkeypatch, tmp_path, capsys):
    # compile_preflight.run_for_patch applies the patch over default-branch HEAD,
    # so the probe must emit the PR's own change relative to current base — not
    # the merge diff, which would carry base's commits back in on top of base.
    repos = _make_rebase_repos(tmp_path, conflict=False)
    _wire_update(monkeypatch, tmp_path, repos)

    assert resubmit.cmd_update(42, dry_run=False, probe=True) == 0

    out = capsys.readouterr().out
    assert "feature.txt" in out, "the PR's own change is in the patch"
    assert "base-only.txt" not in out, "base's own commits are not"


def test_update_probe_reports_a_conflict_without_pushing(monkeypatch, tmp_path, capsys):
    repos = _make_rebase_repos(tmp_path, conflict=True)
    _wire_update(monkeypatch, tmp_path, repos)

    assert resubmit.cmd_update(42, dry_run=False, probe=True) == 8

    err = capsys.readouterr().err
    assert "one.txt" in err, "the conflicted path is named"
    assert _git(repos["fork"], "rev-parse", "fix").stdout.strip() == repos["old_head"]


def test_update_probe_still_refuses_without_a_push_identity(monkeypatch, tmp_path, capsys):
    # A probe pushes nothing, but it clones a contributor's fork over SSH as the
    # machine user. An unconfigured machine does no such thing.
    repos = _make_rebase_repos(tmp_path, conflict=False)
    _wire_update(monkeypatch, tmp_path, repos)
    monkeypatch.delenv("TRIAGE_PUSH_LOGIN", raising=False)
    ran = _Ran()
    monkeypatch.setattr(resubmit.subprocess, "run", ran)

    assert resubmit.cmd_update(42, dry_run=False, probe=True) == 3
    assert ran.calls == []


def test_update_takes_no_rebase_flag():
    # The flag isn't merely unused — the CLI refuses it, so no prompt can smuggle
    # a force-push through this path.
    with pytest.raises(SystemExit):
        resubmit.main(["42", "update", "--rebase"])


def test_abort_with_only_a_stale_meta_still_cleans(monkeypatch, tmp_path):
    # A meta file with no clone (an interrupted prepare) still counts as prepared.
    monkeypatch.setattr(resubmit, "WORKTREE_ROOT", tmp_path / "resubmit")
    meta = resubmit._meta_path(42)
    meta.parent.mkdir(parents=True)
    meta.write_text("{}")
    rc = resubmit.cmd_abort(42)
    assert rc == 0
    assert not meta.exists()


# --- machine-user identity: pushes never ride the App token or an ambient key ----

def test_push_env_pins_the_key_and_identity(push_identity):
    env = resubmit_identity.push_env(
        {"GH_TOKEN": "app", "GITHUB_TOKEN": "app", "PATH": "/usr/bin"})
    assert "GH_TOKEN" not in env and "GITHUB_TOKEN" not in env
    # Only the pinned key may be offered: ssh_config's IdentityFile for
    # github.com and ssh-agent would otherwise land the commit under the
    # operator's account.
    assert "-o IdentitiesOnly=yes" in env["GIT_SSH_COMMAND"]
    assert "-F /dev/null" in env["GIT_SSH_COMMAND"]
    assert "-o IdentityAgent=none" in env["GIT_SSH_COMMAND"]
    assert str(push_identity) in env["GIT_SSH_COMMAND"]
    assert env["GIT_AUTHOR_NAME"] == env["GIT_COMMITTER_NAME"] == "test-push-bot"
    assert env["GIT_AUTHOR_EMAIL"].endswith("@users.noreply.github.com")
    assert env["PATH"] == "/usr/bin"


@pytest.mark.parametrize("bot_login", ["test-bot", "test-bot[bot]"])
def test_push_env_commits_as_the_app(monkeypatch, bot_login):
    # The App opens the pull request; commits by the push user would read as a
    # second contributor a squash merge has to credit.
    monkeypatch.setenv("TRIAGE_BOT_LOGIN", bot_login)
    asked = []
    monkeypatch.setattr(resubmit_identity, "_account_id",
                        lambda login: asked.append(login) or 284812584)
    env = resubmit_identity.push_env()
    assert asked == ["test-bot[bot]"]
    assert env["GIT_AUTHOR_NAME"] == env["GIT_COMMITTER_NAME"] == "test-bot[bot]"
    assert env["GIT_AUTHOR_EMAIL"] == env["GIT_COMMITTER_EMAIL"] == \
        "284812584+test-bot[bot]@users.noreply.github.com"


def test_push_env_commits_as_the_push_user_without_an_app(monkeypatch):
    monkeypatch.setenv("TRIAGE_BOT_LOGIN", "")
    monkeypatch.setattr(resubmit_identity, "_account_id",
                        lambda login: pytest.fail("no App to look up"))
    env = resubmit_identity.push_env()
    assert env["GIT_AUTHOR_NAME"] == "test-push-bot"
    assert env["GIT_AUTHOR_EMAIL"] == "1+test-push-bot@users.noreply.github.com"


def test_account_id_keeps_an_answer_and_retries_a_failure(monkeypatch):
    monkeypatch.setattr(resubmit_identity, "_account_ids", {})
    answers = iter([None, {"login": "test-bot[bot]", "id": 7}])
    paths = []
    monkeypatch.setattr(resubmit_identity.gh, "gh_json",
                        lambda path, timeout: paths.append(path) or next(answers))
    assert _REAL_ACCOUNT_ID("test-bot[bot]") is None
    assert _REAL_ACCOUNT_ID("test-bot[bot]") == 7
    assert _REAL_ACCOUNT_ID("test-bot[bot]") == 7
    assert paths == ["users/test-bot[bot]"] * 2


def test_push_env_refuses_without_a_configured_identity(monkeypatch):
    monkeypatch.delenv("TRIAGE_PUSH_LOGIN", raising=False)
    with pytest.raises(RuntimeError, match="TRIAGE_PUSH_LOGIN"):
        resubmit_identity.push_env()


def test_push_env_refuses_a_missing_key_file(monkeypatch, tmp_path):
    monkeypatch.setenv("TRIAGE_PUSH_SSH_KEY_FILE", str(tmp_path / "absent"))
    with pytest.raises(RuntimeError, match="not a readable file"):
        resubmit_identity.push_env()


# --- the push-target fence: a ruleset cannot scope to one account, this can ------

def test_push_target_accepts_the_prs_own_head_ref():
    resubmit.assert_push_target(_pr(), "fix")


@pytest.mark.parametrize("branch", ["master", "main", "other-pr-branch", ""])
def test_push_target_refuses_any_ref_that_is_not_the_head(branch):
    with pytest.raises(RuntimeError, match="refusing to push"):
        resubmit.assert_push_target(_pr(), branch)


def test_push_target_refuses_a_closed_pr():
    with pytest.raises(RuntimeError, match="not open"):
        resubmit.assert_push_target(_pr(state="CLOSED"), "fix")


@pytest.mark.parametrize(("dry_run", "status"), [(False, "executed"), (True, "dry-run")])
def test_activity_loggers_set_terminal_status(
    monkeypatch: pytest.MonkeyPatch, dry_run: bool, status: str,
) -> None:
    recorded: list[dict[str, object]] = []

    def capture(kind: str, **fields: object) -> dict[str, object]:
        row = {"kind": kind, **fields}
        recorded.append(row)
        return row

    monkeypatch.setattr(activity, "record", capture)
    meta = {
        "repo": "contrib/test-repo", "branch": "fix", "base_branch": "main",
        "base_sha": "b" * 40, "head_sha": "a" * 40,
        "old_commit_count": 1, "new_commit_count": 1,
    }
    info = _pr()

    resubmit._log(42, meta, "c" * 40, "fix it", dry_run)
    resubmit._log_rebase(42, meta, "c" * 40, dry_run)
    resubmit._log_merge(42, meta, "c" * 40, dry_run)
    resubmit._log_update(42, info, "a" * 40, "c" * 40, dry_run)

    assert [row["status"] for row in recorded] == [status] * 4


# --- merge mode: resolve conflicts inside a merge commit, rewriting no history ---

def _wire_merge(monkeypatch, tmp_path: Path, repos: dict) -> None:
    _wire_rebase(monkeypatch, tmp_path, repos)
    monkeypatch.setattr(resubmit, "_log_merge", lambda *args, **kwargs: None)


def _capture_state(pr: int) -> dict:
    import contextlib
    import io
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        assert resubmit.cmd_state(pr) == 0
    return json.loads(buf.getvalue())


def test_prepare_merge_pauses_on_conflicts_and_state_reports_them(monkeypatch, tmp_path):
    repos = _make_rebase_repos(tmp_path)
    _wire_merge(monkeypatch, tmp_path, repos)
    assert resubmit.cmd_prepare(42, merge=True) == 0
    meta = resubmit._read_meta(42)
    assert meta["mode"] == "merge"
    assert meta["phase"] == "conflicted"
    state = _capture_state(42)
    assert state["phase"] == "conflicted"
    assert state["conflicts"] == ["one.txt"]
    assert state["worktree"] == str(resubmit._worktree(42))
    assert state["base_branch"] == "master"


def test_merge_continue_refuses_markers_and_stray_edits(monkeypatch, tmp_path):
    repos = _make_rebase_repos(tmp_path)
    _wire_merge(monkeypatch, tmp_path, repos)
    resubmit.cmd_prepare(42, merge=True)
    wt = resubmit._worktree(42)
    # markers still present
    assert resubmit.cmd_continue(42) == 10
    (wt / "one.txt").write_text("resolved one\n")
    (wt / "stray.txt").write_text("agent wandered\n")
    assert resubmit.cmd_continue(42) == 10
    (wt / "stray.txt").unlink()
    assert resubmit.cmd_continue(42) == 0
    assert resubmit._read_meta(42)["phase"] == "ready"


def test_merge_continue_commits_the_refreshed_pins_and_nothing_else(monkeypatch, tmp_path):
    from pipeline import profile
    pin = profile.BlobPins(manifest="pins.json", roots=("one.txt",))
    monkeypatch.setattr(profile, "active", lambda: profile.RepoProfile(
        autofix=profile.AutofixPolicy(blob_pins=(pin,))))
    repos = _make_rebase_repos(tmp_path)
    _wire_merge(monkeypatch, tmp_path, repos)
    resubmit.cmd_prepare(42, merge=True)
    wt = resubmit._worktree(42)
    (wt / "one.txt").write_text("resolved one\n")
    (wt / "pins.json").write_text('{"inputs": {}}\n')
    (wt / "stray.txt").write_text("agent wandered\n")
    assert resubmit.cmd_continue(42) == 10
    (wt / "stray.txt").unlink()
    assert resubmit.cmd_continue(42) == 0
    pins = json.loads(_git(wt, "show", "HEAD:pins.json").stdout)
    assert pins == {"inputs": {"one.txt": _git(wt, "rev-parse", "HEAD:one.txt").stdout.strip()}}


def test_merge_diff_when_ready_is_change_relative_to_base(monkeypatch, tmp_path, capsys):
    repos = _make_rebase_repos(tmp_path)
    _wire_merge(monkeypatch, tmp_path, repos)
    resubmit.cmd_prepare(42, merge=True)
    (resubmit._worktree(42) / "one.txt").write_text("resolved one\n")
    resubmit.cmd_continue(42)
    capsys.readouterr()
    assert resubmit.cmd_diff(42) == 0
    out = capsys.readouterr().out
    assert "resolved one" in out
    assert out.startswith("diff ")


def test_merge_diff_resolution_shows_the_resolver_edits_alone(monkeypatch, tmp_path, capsys):
    repos = _make_rebase_repos(tmp_path)
    _wire_merge(monkeypatch, tmp_path, repos)
    resubmit.cmd_prepare(42, merge=True)
    wt = resubmit._worktree(42)
    (wt / "one.txt").write_text("resolved one\n")
    resubmit.cmd_continue(42)
    (wt / "follow.txt").write_text("fix\n")
    assert resubmit.cmd_commit(42, "follow-up") == 0
    capsys.readouterr()
    assert resubmit.cmd_diff(42, resolution=True) == 0
    out = capsys.readouterr().out
    assert out.startswith("diff ")
    assert "-<<<<<<<" in out and "+resolved one" in out
    assert "follow.txt" not in out


def test_merge_push_needs_no_flags_and_lands_a_merge_commit(monkeypatch, tmp_path):
    repos = _make_rebase_repos(tmp_path)
    _wire_merge(monkeypatch, tmp_path, repos)
    resubmit.cmd_prepare(42, merge=True)
    (resubmit._worktree(42) / "one.txt").write_text("resolved one\n")
    resubmit.cmd_continue(42)
    assert resubmit.cmd_push(42, None, False, None) == 0
    check = tmp_path / "check"
    _git(tmp_path, "clone", "--branch", "fix", repos["fork"].as_uri(), str(check))
    head_parents = _git(check, "rev-list", "--parents", "-n", "1", "HEAD").stdout.split()
    assert len(head_parents) == 3  # merge commit: itself + two parents
    assert repos["old_head"] in head_parents
    assert (check / "one.txt").read_text() == "resolved one\n"


def test_merge_push_refuses_flags(monkeypatch, tmp_path, capsys):
    repos = _make_rebase_repos(tmp_path)
    _wire_merge(monkeypatch, tmp_path, repos)
    resubmit.cmd_prepare(42, merge=True)
    (resubmit._worktree(42) / "one.txt").write_text("resolved one\n")
    resubmit.cmd_continue(42)
    assert resubmit.cmd_push(42, "a message", False, None) == 2
    assert resubmit.cmd_push(42, None, False, repos["old_head"]) == 2
    assert "no -m and no" in capsys.readouterr().err


def test_merge_push_refuses_when_head_moved(monkeypatch, tmp_path):
    repos = _make_rebase_repos(tmp_path)
    _wire_merge(monkeypatch, tmp_path, repos)
    resubmit.cmd_prepare(42, merge=True)
    (resubmit._worktree(42) / "one.txt").write_text("resolved one\n")
    resubmit.cmd_continue(42)
    monkeypatch.setattr(resubmit, "_gh_json",
                        lambda pr: _pr(headRefOid="f" * 40, baseRefOid=repos["stale_base"]))
    assert resubmit.cmd_push(42, None, False, None) == 6


# --- rm: file deletion confined to the prepared worktree ------------------------

def _prepared_edit_worktree(monkeypatch, tmp_path):
    repos = _make_rebase_repos(tmp_path, conflict=False)
    _wire_rebase(monkeypatch, tmp_path, repos)
    assert resubmit.cmd_prepare(42) == 0
    return resubmit._worktree(42)


def test_rm_deletes_one_worktree_file(monkeypatch, tmp_path, capsys):
    wt = _prepared_edit_worktree(monkeypatch, tmp_path)
    assert (wt / "feature.txt").is_file()
    assert resubmit.cmd_rm(42, "feature.txt") == 0
    assert not (wt / "feature.txt").exists()
    assert "deleted feature.txt" in capsys.readouterr().out


def test_rm_deletion_is_committed_by_push(monkeypatch, tmp_path):
    repos = _make_rebase_repos(tmp_path, conflict=False)
    _wire_rebase(monkeypatch, tmp_path, repos)
    monkeypatch.setattr(resubmit, "_log", lambda *args, **kwargs: None)
    assert resubmit.cmd_prepare(42) == 0
    assert resubmit.cmd_rm(42, "feature.txt") == 0
    assert resubmit.cmd_push(42, "Drop the superseded file", False) == 0
    pushed = _git(repos["fork"], "rev-parse", "refs/heads/fix").stdout.strip()
    tree = _git(repos["fork"], "ls-tree", "--name-only", pushed).stdout
    assert "feature.txt" not in tree


@pytest.mark.parametrize("path", [
    "../outside.txt", "/etc/passwd", ".git/config", "sub/../../outside.txt", ".",
])
def test_rm_refuses_paths_outside_the_worktree(monkeypatch, tmp_path, capsys, path):
    _prepared_edit_worktree(monkeypatch, tmp_path)
    (tmp_path / "resubmit" / "outside.txt").write_text("sibling of the clone\n")
    assert resubmit.cmd_rm(42, path) == 2
    assert "confined to the prepared worktree" in capsys.readouterr().err
    assert (tmp_path / "resubmit" / "outside.txt").exists()


def test_rm_refuses_a_missing_file_and_a_directory(monkeypatch, tmp_path, capsys):
    wt = _prepared_edit_worktree(monkeypatch, tmp_path)
    (wt / "adir").mkdir()
    assert resubmit.cmd_rm(42, "nope.txt") == 2
    assert resubmit.cmd_rm(42, "adir") == 2
    assert (wt / "adir").is_dir()


def test_rm_without_prepare_fails_cleanly(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(resubmit, "WORKTREE_ROOT", tmp_path / "resubmit")
    assert resubmit.main(["42", "rm", "anything.txt"]) == 2
    assert "was not prepared" in capsys.readouterr().err


def test_commit_adds_a_follow_up_on_a_kept_merge(monkeypatch, tmp_path, capsys):
    repos = _make_rebase_repos(tmp_path)
    _wire_merge(monkeypatch, tmp_path, repos)
    resubmit.cmd_prepare(42, merge=True)
    wt = resubmit._worktree(42)
    (wt / "one.txt").write_text("resolved one\n")
    assert resubmit.cmd_continue(42) == 0
    merge_sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=wt,
                               capture_output=True, text=True).stdout.strip()
    (wt / "follow.txt").write_text("fix\n")
    assert resubmit.cmd_commit(42, "Address the reviewer's objection") == 0
    log = subprocess.run(["git", "log", "-2", "--format=%s"], cwd=wt,
                         capture_output=True, text=True).stdout.splitlines()
    assert log[0] == "Address the reviewer's objection"
    parent = subprocess.run(["git", "rev-parse", "HEAD^"], cwd=wt,
                            capture_output=True, text=True).stdout.strip()
    assert parent == merge_sha
    assert resubmit._read_meta(42)["mode"] == "merge"
    assert "committed" in capsys.readouterr().out


def test_commit_refuses_a_clean_tree_and_a_non_merge_worktree(monkeypatch, tmp_path):
    repos = _make_rebase_repos(tmp_path)
    _wire_merge(monkeypatch, tmp_path, repos)
    resubmit.cmd_prepare(42, merge=True)
    (resubmit._worktree(42) / "one.txt").write_text("resolved one\n")
    assert resubmit.cmd_continue(42) == 0
    assert resubmit.cmd_commit(42, "nothing") == 5
    resubmit.cmd_abort(42)
    _wire_rebase(monkeypatch, tmp_path, repos)
    assert resubmit.cmd_prepare(42, rebase=True) == 0
    assert resubmit.cmd_commit(42, "nope") == 2


def test_commit_keeps_the_merge_push_valid_and_diff_last_shows_the_follow_up(
        monkeypatch, tmp_path, capsys):
    repos = _make_rebase_repos(tmp_path)
    _wire_merge(monkeypatch, tmp_path, repos)
    resubmit.cmd_prepare(42, merge=True)
    wt = resubmit._worktree(42)
    (wt / "one.txt").write_text("resolved one\n")
    assert resubmit.cmd_continue(42) == 0
    merge_sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=wt,
                               capture_output=True, text=True).stdout.strip()
    (wt / "follow.txt").write_text("fix\n")
    assert resubmit.cmd_commit(42, "Address the reviewer's objection") == 0
    capsys.readouterr()
    assert resubmit.cmd_diff(42, last=True) == 0
    last = capsys.readouterr().out
    assert "follow.txt" in last and "one.txt" not in last
    assert resubmit.cmd_diff(42) == 0
    combined = capsys.readouterr().out
    assert "follow.txt" in combined and "one.txt" in combined
    assert resubmit.cmd_discard(42) == 0
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=wt,
                          capture_output=True, text=True).stdout.strip()
    assert head == merge_sha and not (wt / "follow.txt").exists()
    assert resubmit._read_meta(42)["new_head_sha"] == merge_sha
    capsys.readouterr()
    assert resubmit.cmd_push(42, None, dry_run=True) == 0


def test_a_committed_follow_up_pushes_with_the_merge(monkeypatch, tmp_path, capsys):
    repos = _make_rebase_repos(tmp_path)
    _wire_merge(monkeypatch, tmp_path, repos)
    resubmit.cmd_prepare(42, merge=True)
    wt = resubmit._worktree(42)
    (wt / "one.txt").write_text("resolved one\n")
    assert resubmit.cmd_continue(42) == 0
    (wt / "follow.txt").write_text("fix\n")
    assert resubmit.cmd_commit(42, "Address the reviewer's objection") == 0
    capsys.readouterr()
    assert resubmit.cmd_push(42, None, dry_run=True) == 0


def test_discard_drops_uncommitted_edits_and_keeps_the_merge(monkeypatch, tmp_path):
    repos = _make_rebase_repos(tmp_path)
    _wire_merge(monkeypatch, tmp_path, repos)
    resubmit.cmd_prepare(42, merge=True)
    wt = resubmit._worktree(42)
    (wt / "one.txt").write_text("resolved one\n")
    assert resubmit.cmd_continue(42) == 0
    (wt / "stray.txt").write_text("half done\n")
    assert resubmit.cmd_discard(42) == 0
    assert not (wt / "stray.txt").exists()
    assert resubmit._read_meta(42)["phase"] == "ready"


def test_a_second_commit_on_a_kept_merge_is_refused(monkeypatch, tmp_path):
    repos = _make_rebase_repos(tmp_path)
    _wire_merge(monkeypatch, tmp_path, repos)
    resubmit.cmd_prepare(42, merge=True)
    wt = resubmit._worktree(42)
    (wt / "one.txt").write_text("resolved one\n")
    assert resubmit.cmd_continue(42) == 0
    (wt / "follow.txt").write_text("fix\n")
    assert resubmit.cmd_commit(42, "first") == 0
    (wt / "more.txt").write_text("more\n")
    assert resubmit.cmd_commit(42, "second") == 2


# --- replacement pull request: the fallback for a fork the operator cannot write ---

_DENIED = ("ERROR: Permission to contrib/test-repo.git denied to operator.\n"
           "fatal: Could not read from remote repository.")


def _wire_replacement(monkeypatch, tmp_path: Path, repos: dict, **pr_over) -> dict:
    """An interactive session over local repos, with the push user's fork a
    bare repository and the bot's pull-request write recorded in `seen`."""
    from issue_triage import propose
    from pipeline import bot_token
    from prospector_app.backend import safety_guard
    _wire_rebase(monkeypatch, tmp_path, repos)
    monkeypatch.delenv(resubmit_identity.MACHINE_USER_ENV)
    monkeypatch.setattr(resubmit.settings, "default_branch", lambda: "master")
    monkeypatch.setattr(resubmit, "_gh_json", lambda pr: _pr(
        headRefOid=repos["old_head"], title="Fix the thing", body="Closes #9",
        author={"login": "contrib"}, **pr_over))
    push_fork = tmp_path / "push-fork.git"
    _git(tmp_path, "clone", "--bare", str(repos["upstream"]), str(push_fork))
    monkeypatch.setattr(propose, "fork_url", lambda: push_fork.as_uri())
    monkeypatch.setattr(propose, "fork_state", lambda: {
        "full_name": "test-push-bot/test-repo", "fork": True,
        "parent": {"full_name": resubmit.settings.repo()},
        "owner": {"login": "test-push-bot"}})
    monkeypatch.setattr(resubmit_identity, "push_env", lambda base=None: dict(os.environ))
    monkeypatch.setattr(bot_token, "available", lambda: True)
    seen: dict = {"payloads": [], "ingested": [], "events": [], "push_fork": push_fork}

    def opened(payload, **kw):
        safety_guard.assert_replace_write(payload)
        seen["payloads"].append(payload)
        return subprocess.CompletedProcess([], 0, json.dumps(
            {"number": 77, "html_url": "https://github.test/pull/77"}), "")

    monkeypatch.setattr(safety_guard, "replace_bot_run", opened)
    monkeypatch.setattr(replacement_pr, "ingest",
                        lambda n: seen["ingested"].append(n))
    monkeypatch.setattr(activity, "record", lambda kind, **f: seen["events"].append(f))
    return seen


def _deny_pushes(monkeypatch, stderr: str) -> None:
    real = resubmit._git

    def git(args, cwd, timeout=300, extra_env=None):
        if args[0] == "push":
            return subprocess.CompletedProcess(args, 1, "", stderr)
        return real(args, cwd, timeout, extra_env)

    monkeypatch.setattr(resubmit, "_git", git)


def _result(capsys) -> dict:
    return json.loads(capsys.readouterr().out.strip().splitlines()[-1])


def _replacement_head(seen: dict) -> str:
    ref = f"refs/heads/prospector/replace-pr-42-{seen['old_head'][:8]}"
    return _git(seen["push_fork"], "rev-parse", ref).stdout.strip()


def _edit_and_push(monkeypatch, tmp_path, capsys, *, denied: str | None = None,
                   **pr_over) -> tuple[int, dict, dict]:
    repos = _make_rebase_repos(tmp_path, conflict=False)
    seen = _wire_replacement(monkeypatch, tmp_path, repos, **pr_over)
    seen["old_head"] = repos["old_head"]
    seen["fork"] = repos["fork"]
    assert resubmit.cmd_prepare(42) == 0
    (resubmit._worktree(42) / "feature.txt").write_text("feature with maintainer edit\n")
    if denied is not None:
        _deny_pushes(monkeypatch, denied)
    capsys.readouterr()
    rc = resubmit.cmd_push(42, "Adjust feature", False)
    return rc, seen, repos


def test_a_writable_fork_is_pushed_in_place_and_says_so(monkeypatch, tmp_path, capsys):
    rc, seen, repos = _edit_and_push(monkeypatch, tmp_path, capsys)
    assert rc == 0
    pushed = _git(repos["fork"], "rev-parse", "refs/heads/fix").stdout.strip()
    assert _result(capsys) == {
        "result": "in-place", "original_pr": 42, "head_sha": pushed, "dry_run": False,
        "replacement_pr": None, "replacement_url": None, "ingest_error": None}
    assert seen["payloads"] == [] and seen["ingested"] == []


@pytest.mark.parametrize("how", ["edits-off", "push-denied"])
def test_an_unwritable_fork_gets_a_replacement_pull_request(monkeypatch, tmp_path, capsys, how):
    rc, seen, repos = _edit_and_push(
        monkeypatch, tmp_path, capsys,
        **({"maintainerCanModify": False} if how == "edits-off" else {"denied": _DENIED}))
    assert rc == 0
    result = _result(capsys)
    assert result["result"] == "replacement" and result["original_pr"] == 42
    assert result["replacement_pr"] == 77
    assert result["replacement_url"] == "https://github.test/pull/77"
    assert result["ingest_error"] is None
    # The original branch is where the author left it.
    assert _git(repos["fork"], "rev-parse", "refs/heads/fix").stdout.strip() == repos["old_head"]
    # The replacement carries the author's commit with the edit on top.
    head = _replacement_head(seen)
    assert head == result["head_sha"]
    assert _git(seen["push_fork"], "rev-parse", f"{head}^").stdout.strip() == repos["old_head"]
    [payload] = seen["payloads"]
    assert payload["head"] == f"test-push-bot:prospector/replace-pr-42-{repos['old_head'][:8]}"
    assert payload["base"] == "master" and payload["title"] == "Fix the thing"
    assert "#42" in payload["body"] and "@contrib" in payload["body"]
    assert "Closes #9" in payload["body"]
    assert seen["ingested"] == [77]
    [event] = seen["events"]
    assert (event["action"], event["pr"], event["replacement_pr"], event["status"]) == (
        "REPLACE", 42, 77, "executed")
    assert not resubmit._worktree(42).exists()


@pytest.mark.parametrize("stderr", [
    "! [rejected] HEAD -> fix (stale info)\nerror: failed to push some refs",
    "git@github.com: Permission denied (publickey).\nfatal: Could not read from remote repository.",
    "ssh: connect to host github.com port 22: Network is unreachable",
])
def test_a_push_that_fails_for_another_reason_opens_nothing(monkeypatch, tmp_path, capsys, stderr):
    rc, seen, _ = _edit_and_push(monkeypatch, tmp_path, capsys, denied=stderr)
    assert rc == 7
    assert seen["payloads"] == [] and seen["events"] == []
    assert not _git(seen["push_fork"], "branch", "--list", "prospector/*").stdout.strip()


def test_a_moved_head_opens_nothing(monkeypatch, tmp_path, capsys):
    repos = _make_rebase_repos(tmp_path, conflict=False)
    seen = _wire_replacement(monkeypatch, tmp_path, repos, maintainerCanModify=False)
    assert resubmit.cmd_prepare(42) == 0
    (resubmit._worktree(42) / "feature.txt").write_text("edit\n")
    monkeypatch.setattr(resubmit, "_gh_json",
                        lambda pr: _pr(headRefOid="b" * 40, maintainerCanModify=False))
    assert resubmit.cmd_push(42, "Adjust feature", False) == 6
    assert seen["payloads"] == []


def test_the_worker_never_opens_a_replacement(monkeypatch, tmp_path, capsys):
    repos = _make_rebase_repos(tmp_path, conflict=False)
    seen = _wire_replacement(monkeypatch, tmp_path, repos, maintainerCanModify=False)
    monkeypatch.setenv(resubmit_identity.MACHINE_USER_ENV, "1")
    assert resubmit.cmd_prepare(42) == 3
    assert seen["payloads"] == []


@pytest.mark.parametrize("missing", ["push identity", "bot token", "default base",
                                     "unblocked author"])
def test_no_replacement_without_what_it_needs(monkeypatch, tmp_path, capsys, missing):
    from pipeline import bot_token
    repos = _make_rebase_repos(tmp_path, conflict=False)
    _wire_replacement(monkeypatch, tmp_path, repos, maintainerCanModify=False)
    if missing == "push identity":
        for k in ("TRIAGE_PUSH_LOGIN", "TRIAGE_PUSH_EMAIL", "TRIAGE_PUSH_SSH_KEY_FILE"):
            monkeypatch.delenv(k)
    elif missing == "bot token":
        monkeypatch.setattr(bot_token, "available", lambda: False)
    elif missing == "unblocked author":
        monkeypatch.setattr(replacement_pr.Store, "load_threats",
                            lambda self: {"actors": {"contrib": {"reason": "spam"}}})
    else:
        monkeypatch.setattr(resubmit.settings, "default_branch", lambda: "release")
    assert resubmit.cmd_prepare(42) == 3
    assert not resubmit._worktree(42).exists()


def test_a_failed_pull_request_keeps_the_worktree_and_a_rerun_opens_it(
        monkeypatch, tmp_path, capsys):
    from prospector_app.backend import safety_guard
    repos = _make_rebase_repos(tmp_path, conflict=False)
    seen = _wire_replacement(monkeypatch, tmp_path, repos, maintainerCanModify=False)
    seen["old_head"] = repos["old_head"]
    works = safety_guard.replace_bot_run
    monkeypatch.setattr(safety_guard, "replace_bot_run", lambda payload, **kw:
                        subprocess.CompletedProcess([], 1, "", "gh: Validation Failed (HTTP 422)"))
    assert resubmit.cmd_prepare(42) == 0
    (resubmit._worktree(42) / "feature.txt").write_text("feature with maintainer edit\n")
    assert resubmit.cmd_push(42, "Adjust feature", False) == 13
    assert "Validation Failed" in capsys.readouterr().err
    assert seen["events"][-1]["status"] == "error" and seen["ingested"] == []
    pushed = _replacement_head(seen)

    monkeypatch.setattr(safety_guard, "replace_bot_run", works)
    monkeypatch.setattr("pipeline.gh.gh_list", lambda path, **kw: [])
    assert resubmit.cmd_push(42, "Adjust feature", False) == 0
    result = _result(capsys)
    assert result["replacement_pr"] == 77 and result["head_sha"] == pushed
    assert _replacement_head(seen) == pushed


def test_an_ingest_failure_is_reported_on_an_opened_replacement(monkeypatch, tmp_path, capsys):
    repos = _make_rebase_repos(tmp_path, conflict=False)
    seen = _wire_replacement(monkeypatch, tmp_path, repos, maintainerCanModify=False)
    monkeypatch.setattr("pipeline.ingest.refresh_prs",
                        lambda store, numbers: (_ for _ in ()).throw(RuntimeError("store down")))
    monkeypatch.setattr("pipeline.store.Store", lambda: None)
    monkeypatch.setattr(replacement_pr, "ingest", _REAL_INGEST)
    assert resubmit.cmd_prepare(42) == 0
    (resubmit._worktree(42) / "feature.txt").write_text("feature with maintainer edit\n")
    assert resubmit.cmd_push(42, "Adjust feature", False) == 0
    result = _result(capsys)
    assert result["result"] == "replacement" and result["replacement_pr"] == 77
    assert "store down" in result["ingest_error"]
    assert seen["events"][-1]["status"] == "executed"


def test_a_resolved_merge_reaches_an_unwritable_fork_as_a_replacement(
        monkeypatch, tmp_path, capsys):
    repos = _make_rebase_repos(tmp_path)
    # A real merge clone is partial, so the push to a third remote fetches the
    # blobs it lacks from the contributor's fork.
    for bare in (repos["fork"], repos["upstream"]):
        _git(bare, "config", "uploadpack.allowFilter", "true")
        _git(bare, "config", "uploadpack.allowAnySHA1InWant", "true")
    seen = _wire_replacement(monkeypatch, tmp_path, repos, maintainerCanModify=False)
    seen["old_head"] = repos["old_head"]
    assert resubmit.cmd_prepare(42, merge=True) == 0
    assert _git(resubmit._worktree(42), "config", "remote.origin.promisor").stdout.strip() == "true"
    (resubmit._worktree(42) / "one.txt").write_text("resolved one\n")
    assert resubmit.cmd_continue(42) == 0
    capsys.readouterr()
    assert resubmit.cmd_push(42, None, False) == 0
    assert _result(capsys)["result"] == "replacement"
    head = _replacement_head(seen)
    parents = _git(seen["push_fork"], "rev-list", "--parents", "-n", "1", head).stdout.split()[1:]
    assert parents == [repos["old_head"], repos["base_head"]]


def test_a_dry_run_opens_no_replacement(monkeypatch, tmp_path, capsys):
    repos = _make_rebase_repos(tmp_path, conflict=False)
    seen = _wire_replacement(monkeypatch, tmp_path, repos, maintainerCanModify=False)
    assert resubmit.cmd_prepare(42) == 0
    (resubmit._worktree(42) / "feature.txt").write_text("edit\n")
    assert resubmit.cmd_push(42, "Adjust feature", True) == 0
    result = _result(capsys)
    assert result["result"] == "replacement"
    assert result["dry_run"] is True and result["replacement_pr"] is None
    assert seen["payloads"] == [] and seen["events"][-1]["status"] == "dry-run"
    assert not _git(seen["push_fork"], "branch", "--list", "prospector/*").stdout.strip()


def test_a_replacement_is_pushed_only_to_the_push_users_own_fork(monkeypatch, tmp_path, capsys):
    from issue_triage import propose
    repos = _make_rebase_repos(tmp_path, conflict=False)
    seen = _wire_replacement(monkeypatch, tmp_path, repos, maintainerCanModify=False)
    monkeypatch.setattr(propose, "fork_state", lambda: {
        "full_name": "someone/test-repo", "fork": True,
        "parent": {"full_name": resubmit.settings.repo()}, "owner": {"login": "someone"}})
    assert resubmit.cmd_prepare(42) == 0
    (resubmit._worktree(42) / "feature.txt").write_text("edit\n")
    assert resubmit.cmd_push(42, "Adjust feature", False) == 13
    assert seen["payloads"] == []
    assert not _git(seen["push_fork"], "branch", "--list", "prospector/*").stdout.strip()


def test_a_worker_push_denied_for_permission_opens_nothing(monkeypatch, tmp_path, capsys):
    repos = _make_rebase_repos(tmp_path, conflict=False)
    seen = _wire_replacement(monkeypatch, tmp_path, repos)
    monkeypatch.setenv(resubmit_identity.MACHINE_USER_ENV, "1")
    assert resubmit.cmd_prepare(42) == 0
    (resubmit._worktree(42) / "feature.txt").write_text("edit\n")
    _deny_pushes(monkeypatch, _DENIED)
    assert resubmit.cmd_push(42, "Adjust feature", False) == 7
    assert seen["payloads"] == [] and seen["events"] == []
    assert not _git(seen["push_fork"], "branch", "--list", "prospector/*").stdout.strip()


def test_the_same_change_prepared_again_reuses_its_pushed_branch(monkeypatch, tmp_path, capsys):
    from prospector_app.backend import safety_guard
    repos = _make_rebase_repos(tmp_path, conflict=False)
    seen = _wire_replacement(monkeypatch, tmp_path, repos, maintainerCanModify=False)
    seen["old_head"] = repos["old_head"]
    works = safety_guard.replace_bot_run
    monkeypatch.setattr(safety_guard, "replace_bot_run", lambda payload, **kw:
                        subprocess.CompletedProcess([], 1, "", "gh: Server Error (HTTP 502)"))
    monkeypatch.setattr("pipeline.gh.gh_list", lambda path, **kw: [])

    def attempt(text: str, message: str) -> int:
        assert resubmit.cmd_prepare(42) == 0
        (resubmit._worktree(42) / "feature.txt").write_text(text)
        return resubmit.cmd_push(42, message, False)

    assert attempt("same edit\n", "First wording") == 13
    pushed = _replacement_head(seen)
    assert resubmit.cmd_abort(42) == 0
    monkeypatch.setattr(safety_guard, "replace_bot_run", works)
    assert attempt("another edit\n", "First wording") == 13
    assert resubmit.cmd_abort(42) == 0
    capsys.readouterr()
    assert attempt("same edit\n", "Second wording") == 0
    assert _result(capsys)["head_sha"] == pushed == _replacement_head(seen)
