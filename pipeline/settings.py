"""Deployment target — the one place the repo/bot identity lives.

Every pipeline and app module reads these from here instead of re-declaring a
literal, so pointing the whole system at a different repository is a matter of
setting a few environment variables rather than editing a dozen files. No identity
is baked into the source. Set them in .env — see .env.example.

Each value is read from the environment on the call, so configuration written to
.env while the app runs takes effect without a restart. `configured()` answers
whether this checkout has a deployment target at all; a checkout without one
reads empty everywhere and its API refuses to serve.
"""
from __future__ import annotations

import os
import socket
import subprocess
from functools import lru_cache
from pathlib import Path

from dotenv import load_dotenv

# The repo-root .env is the single environment source for the whole system
# (Python here, plus setup.sh and Vite). Load it before reading any value
# so a CLI run picks up the same config the app does. The file wins over the
# inherited environment (override=True): the Setup page edits .env, and a
# process restarted by `serve --dev`'s reloader inherits its launcher's stale
# copy of the file, which must not mask what the file says now. The path is
# resolved relative to this file so it works regardless of the current working
# directory.
# TRIAGE_SKIP_DOTENV (set by the test conftests) disables loading so the suite is
# hermetic and never adopts a developer's real .env (e.g. a live database URL).
REPO_ROOT = Path(__file__).resolve().parents[1]


def load_env_file(path: Path = REPO_ROOT / ".env") -> bool:
    """Load `path` into os.environ, overriding already-set vars. Returns
    True if the file was read, False if it was absent or skipped via
    TRIAGE_SKIP_DOTENV."""
    if os.environ.get("TRIAGE_SKIP_DOTENV"):
        return False
    return load_dotenv(path, override=True, interpolate=False)


load_env_file()

def configured() -> bool:
    """Whether this checkout has a deployment target. The ONE predicate the
    unconfigured gate and the onboarding wizard both read."""
    return "/" in os.environ.get("TRIAGE_REPO", "")


def repo() -> str:
    """"owner/name" of the upstream repository being triaged. Read-only fetches
    and every upstream write target it. Empty until the deployment is
    configured, which makes those calls fail rather than reach another repo."""
    return os.environ.get("TRIAGE_REPO", "")


def repo_owner() -> str:
    target = repo()
    return target.split("/", 1)[0] if "/" in target else ""


def repo_name() -> str:
    target = repo()
    return target.split("/", 1)[1] if "/" in target else ""


def repo_url() -> str:
    """GitHub web URL of the upstream repository — the base every PR/issue/blob
    link is built from."""
    return f"https://github.com/{repo()}"


def display_name() -> str:
    """Human-facing product name for the app (tab title, headings). Defaults to
    the repository's short name."""
    return os.environ.get("TRIAGE_DISPLAY_NAME") or repo_name()


def agent_model() -> str | None:
    """The model every headless agent run is pinned to, or None to leave the
    CLI's own default in charge. TRIAGE_AGENT_MODEL, default "opus"; an empty
    value means None."""
    raw = os.environ.get("TRIAGE_AGENT_MODEL", "opus").strip()
    return raw or None


def agent_provider() -> str:
    """Which local CLI backs the app's in-chat agent pane, or "none".

    Defaults to Claude; an unrecognized value reads as "none", failing toward
    no agent rather than spawning a CLI the operator did not pick.
    """
    raw = os.environ.get("TRIAGE_AGENT_PROVIDER", "").strip().lower()
    if not raw:
        return "claude"
    return raw if raw in ("claude", "codex", "none") else "none"


def feedback_repo() -> str:
    """"owner/name" the app's 🐞 Feedback button files issues into. Empty
    disables the button — feedback about this tool must never land on the
    triaged upstream."""
    return os.environ.get("PROSPECTOR_FEEDBACK_REPO", "")


def feedback_assignee() -> str | None:
    """The login the Feedback button pre-assigns, or None to assign the
    operator's gh login. A blank value reads as None."""
    return os.environ.get("PROSPECTOR_FEEDBACK_ASSIGNEE", "").strip() or None


def feedback_token() -> str | None:
    """The token `file-issue` files on the feedback repo with, or None to use
    gh's stored login. A blank value reads as None."""
    return os.environ.get("PROSPECTOR_FEEDBACK_TOKEN", "").strip() or None


@lru_cache(maxsize=1)
def default_branch() -> str:
    """The upstream repository's default branch. TRIAGE_DEFAULT_BRANCH wins when
    set; otherwise discovered once from GitHub via `gh` and cached for the
    process. Falls back to "main" when discovery is unavailable (offline, no gh
    auth)."""
    pinned = os.environ.get("TRIAGE_DEFAULT_BRANCH")
    if pinned:
        return pinned
    from pipeline.gh import operator_env  # deferred: gh.py imports REPO from here
    try:
        r = subprocess.run(
            ["gh", "api", f"repos/{repo()}", "--jq", ".default_branch"],
            capture_output=True, text=True, timeout=15, env=operator_env(),
        )
    except (OSError, subprocess.SubprocessError):
        return "main"
    out = r.stdout.strip()
    return out if r.returncode == 0 and out else "main"

def bot_login() -> str:
    """Login of the GitHub App identity the app executes upstream writes as.
    Empty when no App is configured; a write attributed to nobody is refused."""
    return os.environ.get("TRIAGE_BOT_LOGIN", "")


def store_url() -> str | None:
    """SQLAlchemy URL for the backing store. None → each Store falls back to a
    local SQLite file under its root (dev, CI, OSS-solo). Set it to a shared
    PostgreSQL database (e.g. postgresql+psycopg://…) to point the whole team at
    one store. SQLite and PostgreSQL are the supported store dialects."""
    return os.environ.get("TRIAGE_STORE_URL") or None

# When "1", a checkout whose schema.STORE_SCHEMA_VERSION is behind the store's
# stamp may still write — the guard's refusal downgrades to a stderr warning.
# Emergency escape hatch; leave unset normally.
STORE_ALLOW_STALE: bool = os.environ.get("TRIAGE_STORE_ALLOW_STALE", "") == "1"

# When "1", a process whose REPO differs from the store's stamped repo may still
# write to the activity log — the guard's refusal downgrades to a stderr warning.
# Emergency escape hatch; leave unset normally.
STORE_ALLOW_FOREIGN_REPO: bool = os.environ.get("TRIAGE_STORE_ALLOW_FOREIGN_REPO", "") == "1"

# Host scratch root for the VERIFY sandbox — base clones, patches, exclusion
# sets, and the suite config all live under it. Tilde-expanded. Defaults to a
# per-repo directory so two triaged repositories on one machine never share
# base trees. Must live under $HOME on macOS+Colima: Colima's virtiofs shares
# only $HOME, so a path outside it is invisible to the VM that runs Docker.
def verify_scratch() -> Path:
    scratch = os.environ.get("TRIAGE_VERIFY_SCRATCH", "")
    if scratch:
        return Path(scratch).expanduser()
    return Path.home() / ".pr-triage-verify" / f"{repo_owner()}-{repo_name()}"

# The name this machine's workers stamp on every claim, pin, heartbeat, and
# kept worktree. TRIAGE_WORKER_ID when set, else the hostname. The env value is
# the one to set on a worker machine: a hostname on macOS follows the network,
# and a record stamped under one name is invisible to the same machine under
# another.
def worker_id() -> str:
    raw = os.environ.get("TRIAGE_WORKER_ID", "").strip()
    return raw or socket.gethostname()


def verify_worker_enabled() -> bool:
    """Whether this machine drains the verification queue."""
    return os.environ.get("TRIAGE_VERIFY_WORKER", "") == "1"


def design_review_mode() -> str:
    """What the Prospector-run design reviewer does (`pipeline/design_review.py`):
    `gate` (the default) reviews PR heads and makes its bar a merge requirement,
    `advisory` shows the verdict and gates nothing, `off` reviews nothing."""
    value = os.environ.get("TRIAGE_DESIGN_REVIEW", "gate").strip().lower()
    return value if value in ("off", "advisory", "gate") else "gate"


DESIGN_COMMENT_AUDIENCES = ("off", "maintainers", "everyone")


def design_comment_audience() -> str:
    """Whose PRs get their confirmed blocking and major design findings posted
    as a comment (`pipeline/design_comment.py`): `off` (the default),
    `maintainers` (`gates.priority_author`), or `everyone`."""
    value = os.environ.get("TRIAGE_DESIGN_COMMENT", "off").strip().lower()
    return value if value in DESIGN_COMMENT_AUDIENCES else "off"


def design_coverage() -> bool:
    """Whether the design lane measures a head's changed-line coverage in the
    sandbox before its review (`pipeline/coverage.py`; TRIAGE_DESIGN_COVERAGE,
    default on)."""
    return os.environ.get("TRIAGE_DESIGN_COVERAGE", "1") == "1"


# Comma-separated host:port entries the sandbox boot probe must FAIL to reach
# (this machine's sensitive host services, e.g. a credentialed local server).
# Empty keeps sandbox/boot-probe.sh's built-in default list.
VERIFY_PROBE_DENY: str = os.environ.get("TRIAGE_VERIFY_PROBE_DENY", "")

# Repository policy profile — path to a JSON file carrying the triaged
# repository's policy vocabulary (pipeline/profile.py owns the schema and
# validation). Relative paths resolve against the repo root. Empty selects the
# built-in generic default profile.
def profile_path() -> str:
    return os.environ.get("TRIAGE_PROFILE", "")


def reviewer_active_days() -> int:
    """How recently a reviewer must have posted on an open PR to count as active
    and gate merges."""
    return positive_int("TRIAGE_REVIEWER_ACTIVE_DAYS", 14)


def verify_max_age_days() -> int:
    """How many days a verification that found for the PR, or found nothing either
    way, keeps counting for merge. The default branch moves under a PR, so such an
    outcome ages out; one that found against the PR holds until a re-run."""
    return positive_int("TRIAGE_VERIFY_MAX_AGE_DAYS", 30)


def verify_pin_max_age_days() -> int:
    """How many days a verify worker's pinned base may go without being brought
    current before the worker stops verifying on it."""
    return positive_int("TRIAGE_VERIFY_PIN_MAX_AGE_DAYS", 2)


def docker_min_free_gb() -> int:
    return positive_int("TRIAGE_DOCKER_MIN_FREE_GB", 20)


def review_threshold() -> int | None:
    """Override of Greptile's pass score. None → 5, and so does a value that is
    not a positive integer."""
    n = positive_int("TRIAGE_REVIEW_THRESHOLD", 0)
    return n or None

# The autofix actions a fix request may carry. `update` merges the base branch
# into the PR head, `rebase` rebases onto current base behind a pinned lease,
# `fix` has an agent author a change against a failing gate, and `resolve` has
# an agent resolve merge conflicts inside a merge of the base into the head —
# recorded on requests the worker escalates from a conflicted rebase, never
# queued directly.
FIX_ACTIONS: tuple[str, ...] = ("update", "rebase", "fix", "resolve", "describe")

# The contributor-push user: the GitHub *user* account that pushes to
# contributor PR head branches — a dedicated account or the operator's own,
# distinct from the App identity in BOT_LOGIN. Pushing to a fork head branch
# rides the PR's "Allow edits from maintainers", which grants push to maintainer
# users — an App installation token can never satisfy it. The account
# authenticates by a pinned SSH key alone (no API token), so its whole reach is
# git refs. Read on each call, so a write from the app takes effect in the
# running process.
#
# All three unset → contributor-branch pushes are unavailable and the app
# surfaces them disabled. Setting only some of them is a misconfiguration, not a
# half-enabled feature: it fails loudly at boot rather than pushing under
# whatever identity happens to be ambient.
def push_login() -> str:
    return os.environ.get("TRIAGE_PUSH_LOGIN", "").strip()


def push_email() -> str:
    return os.environ.get("TRIAGE_PUSH_EMAIL", "").strip()


def push_ssh_key_file() -> Path | None:
    raw = os.environ.get("TRIAGE_PUSH_SSH_KEY_FILE", "").strip()
    return Path(raw).expanduser() if raw else None


def key_files() -> list[str]:
    """The deployment's configured private keys, as resolved paths."""
    return [os.path.realpath(Path(raw).expanduser())
            for var in ("TRIAGE_BOT_KEY_FILE", "TRIAGE_PUSH_SSH_KEY_FILE")
            if (raw := os.environ.get(var, "").strip())]


def push_identity_partial() -> bool:
    """Whether some but not all of the contributor-push values are set."""
    got = (push_login(), push_email(), push_ssh_key_file())
    return any(got) and not all(got)


if push_identity_partial():
    raise SystemExit(
        "TRIAGE_PUSH_LOGIN, TRIAGE_PUSH_EMAIL and TRIAGE_PUSH_SSH_KEY_FILE must be "
        "set together (the contributor-push user's login, its no-reply email, and "
        "its private key). Set all three or none — see .env.example."
    )


def push_identity_configured() -> bool:
    """Whether this machine holds a complete contributor-push identity. False
    leaves every autofix action unavailable rather than falling back to another
    identity."""
    return bool(push_login() and push_email() and push_ssh_key_file())


def parse_fix_autopush(raw: str | None) -> frozenset[str]:
    """The autofix actions that push on a clean preflight instead of parking for
    human review. Empty by default; an unknown action name is a hard error so a
    typo never silently withholds the automation it was meant to enable."""
    names = {part.strip().lower() for part in (raw or "").split(",") if part.strip()}
    unknown = sorted(names - set(FIX_ACTIONS))
    if unknown:
        raise SystemExit(
            f"TRIAGE_FIX_AUTOPUSH names unknown actions: {', '.join(unknown)}. "
            f"Valid actions are {', '.join(FIX_ACTIONS)} — see .env.example."
        )
    return frozenset(names)


# The autofix worker's three switches, read live rather than frozen at import:
# the app writes them to .env and reloads, and a toggle that only took effect on
# the next process start would not be the control it presents itself as.


def fix_worker_enabled() -> bool:
    """Whether this machine drains the autofix queue."""
    return os.environ.get("TRIAGE_FIX_WORKER", "") == "1"


def issue_fix_worker_enabled() -> bool:
    """Whether this machine drains the issue-fix review queue."""
    return os.environ.get("TRIAGE_ISSUE_FIX_WORKER", "") == "1"


def feature_screen() -> bool:
    """Whether the issue-fix worker screens open feature requests."""
    return os.environ.get("TRIAGE_FEATURE_SCREEN", "") == "1"


def cluster_worker_enabled() -> bool:
    """Whether this machine runs the clustering lane."""
    return os.environ.get("TRIAGE_CLUSTER_WORKER", "") == "1"


def cluster_daily_prs() -> int:
    return positive_int("TRIAGE_CLUSTER_DAILY_PRS", 150)


def cluster_daily_clusters() -> int:
    return positive_int("TRIAGE_CLUSTER_DAILY_CLUSTERS", 30)


def display_daily() -> int:
    return positive_int("TRIAGE_DISPLAY_DAILY", 60)


def issue_fix_hunt() -> bool:
    """Whether an idle issue-fix worker queues attempts on issues itself."""
    return os.environ.get("TRIAGE_ISSUE_FIX_HUNT", "") == "1"


def issue_fix_followup() -> str:
    """What the issue-fix worker does with a proposed pull request that is not
    yet green (`issue_triage.followup`): `live` (the default), `dry-run` (decide
    each step and note it on the issue, writing nothing upstream and spending
    no agent), or `off`."""
    value = os.environ.get("TRIAGE_ISSUE_FIX_FOLLOWUP", "live").strip().lower()
    return value if value in ("off", "dry-run", "live") else "live"


def issue_subissues() -> str:
    """What the issue-fix worker does with the requests a merged fix left
    (`issue_triage.subissues`): `dry-run` (the default) notes each follow-up
    issue it would file, `live` files them, `off` neither."""
    value = os.environ.get("TRIAGE_ISSUE_SUBISSUES", "dry-run").strip().lower()
    return value if value in ("off", "dry-run", "live") else "dry-run"


def issue_redirect() -> str:
    """What the issue-fix worker does with an issue the profile's
    `issue_redirects` send elsewhere (`issue_triage.issue_redirect`): `dry-run`
    (the default) judges it and notes the close, `live` closes it, `off`
    neither."""
    value = os.environ.get("TRIAGE_ISSUE_REDIRECT", "dry-run").strip().lower()
    return value if value in ("off", "dry-run", "live") else "dry-run"


def issue_fix_public() -> str:
    """What the issue-fix worker writes on GitHub for an issue in the public
    loop's scope (`issue_triage.public_loop`): `live` (the default) sets its
    status label and posts its comments, opens its pull request, asks its
    question, and starts another attempt on an actionable reply; `dry-run`
    notes each write on the issue and makes none; `off` leaves GitHub alone."""
    value = os.environ.get("TRIAGE_ISSUE_FIX_PUBLIC", "live").strip().lower()
    return value if value in ("off", "dry-run", "live") else "live"


def issue_fix_public_scope() -> str:
    """Which issues the public loop serves: `maintainers` (the default), the
    issues a maintainer filed (`gates.priority_author`); `all`; or
    `all-dry-run`, every issue, with the ones a maintainer did not file held
    to dry-run."""
    value = os.environ.get("TRIAGE_ISSUE_FIX_PUBLIC_SCOPE", "maintainers").strip().lower()
    return value if value in ("maintainers", "all", "all-dry-run") else "maintainers"


def issue_fix_hunt_budget() -> int:
    """How many attempts the issue-fix hunter queues per UTC day."""
    return positive_int("TRIAGE_ISSUE_FIX_HUNT_BUDGET", 5)


def fix_autopush() -> frozenset[str]:
    """The actions that skip `awaiting-review` once their preflight is clean."""
    return parse_fix_autopush(os.environ.get("TRIAGE_FIX_AUTOPUSH"))


def fix_autohunt() -> bool:
    """Whether an idle fix worker queues eligible PRs itself."""
    return os.environ.get("TRIAGE_FIX_AUTOHUNT", "") == "1"


def fix_hunt_fix() -> bool:
    """Whether an idle fix worker may queue agent-authored `fix` actions on its
    own. A separate opt-in from fix_autohunt: mechanical hunting and unattended
    code authoring are different amounts of trust."""
    return os.environ.get("TRIAGE_FIX_HUNT_FIX", "") == "1"


def fix_hunt_resolve() -> bool:
    """Whether a hunted `rebase` that pauses on real conflicts may escalate to
    an agent-authored `resolve`, parked for review like an operator's. Its own
    opt-in: a conflict resolution is unattended agent time spent on a merge
    nobody asked for."""
    return os.environ.get("TRIAGE_FIX_HUNT_RESOLVE", "") == "1"


def fix_handback() -> str:
    """What the fix worker does on GitHub with a hunted request the agents
    could not clear (`prospector_app.backend.handback`): `live` comments to
    the author or closes a stale PR, `dry-run` (the default) logs each write
    and makes none, `off` leaves GitHub alone."""
    value = os.environ.get("TRIAGE_FIX_HANDBACK", "dry-run").strip().lower()
    return value if value in ("off", "dry-run", "live") else "dry-run"


def positive_int(name: str, default: int) -> int:
    """The environment's positive integer for `name`; an unparseable or
    non-positive value reads as `default`."""
    try:
        n = int(os.environ.get(name, ""))
    except ValueError:
        return default
    return n if n > 0 else default


def fix_hunt_limit() -> int:
    """The most auto-queued `fix` requests allowed in flight at once. Each fix
    spends two agents plus a compile preflight, so the hunter feeds them in
    small batches."""
    return positive_int("TRIAGE_FIX_HUNT_LIMIT", 3)


def fix_objection_budget() -> int:
    """Continuations an objection may start per worker per UTC day."""
    return positive_int("TRIAGE_FIX_OBJECTION_BUDGET", 20)


def slack_webhook_url() -> str | None:
    """The Slack incoming-webhook URL the threat scan's alerts post to, or None
    when this machine posts none."""
    return os.environ.get("TRIAGE_SLACK_WEBHOOK_URL", "").strip() or None


def merge_compile_preflight() -> bool:
    """Whether a live merge from this machine runs the compile preflight first
    (TRIAGE_MERGE_COMPILE_PREFLIGHT, default on)."""
    return os.environ.get("TRIAGE_MERGE_COMPILE_PREFLIGHT", "1") != "0"


def pr_watch() -> bool:
    """Whether a worker machine records new PRs and pushed heads from GitHub on
    a cadence (TRIAGE_PR_WATCH, default on)."""
    return os.environ.get("TRIAGE_PR_WATCH", "1") == "1"


def abandoned_close() -> str:
    """Whether a worker machine closes PRs whose authors went quiet on the
    feedback holding them (`prospector_app.backend.abandoned_close`): `off`
    (the default), `dry-run` (each close is logged and none is made) or
    `live`."""
    value = os.environ.get("TRIAGE_ABANDONED_CLOSE", "off").strip().lower()
    return value if value in ("off", "dry-run", "live") else "off"


def abandoned_close_daily() -> int:
    """Abandoned PRs closed (or, in dry-run, logged) per UTC day."""
    return positive_int("TRIAGE_ABANDONED_CLOSE_DAILY", 5)


def responses_sweep() -> bool:
    """Whether a worker machine re-reads how authors responded to our actions
    on a cadence (TRIAGE_RESPONSES_SWEEP, default on)."""
    return os.environ.get("TRIAGE_RESPONSES_SWEEP", "1") == "1"


def fix_hunt_rereview() -> bool:
    """Whether an idle fix worker asks an active reviewer for the verdict a PR's
    current head never got (TRIAGE_FIX_HUNT_REREVIEW, default on)."""
    return os.environ.get("TRIAGE_FIX_HUNT_REREVIEW", "1") == "1"


def rereview_budget() -> int:
    """Re-review requests one worker may post per UTC day."""
    return positive_int("TRIAGE_REREVIEW_BUDGET", 40)


def rereview_window_days() -> int:
    """How recently GitHub must have updated a PR for the re-review hunter to ask
    about its head."""
    return positive_int("TRIAGE_REREVIEW_WINDOW_DAYS", 30)


def fix_hunt_security() -> bool:
    """Whether an idle fix worker may queue an objection fix against a current
    YELLOW security verdict on a mergeable, CI-green PR."""
    return os.environ.get("TRIAGE_FIX_HUNT_SECURITY", "") == "1"


def fix_autopush_min_tier() -> int:
    """The lowest risk tier a fix may touch and still push unattended."""
    return positive_int("TRIAGE_FIX_AUTOPUSH_MIN_TIER", 2)


def fix_autopush_max_lines() -> int:
    """The most changed lines a fix may carry and still push unattended."""
    return positive_int("TRIAGE_FIX_AUTOPUSH_MAX_LINES", 300)


def issue_fix_max_lines() -> int:
    """The most changed lines an issue-fix lane's agent-authored fix may carry."""
    return positive_int("TRIAGE_ISSUE_FIX_MAX_LINES", 300)


def sandbox_large_slots() -> int | None:
    """How many large-class sandbox phases this machine runs at once,
    as TRIAGE_SANDBOX_LARGE_SLOTS names it; None sizes it from the Docker VM
    (`verify_driver.large_slots`)."""
    n = positive_int("TRIAGE_SANDBOX_LARGE_SLOTS", 0)
    return n or None


def issue_fix_slots() -> int:
    """How many issue-fix requests this machine carries out at once."""
    return positive_int("TRIAGE_ISSUE_FIX_SLOTS", 1)


def review_slots() -> int:
    """How many security and design reviews the verify worker runs at once."""
    return positive_int("TRIAGE_REVIEW_SLOTS", 1)


def sandbox_large_cpus() -> int | None:
    """The CPUs each large-class sandbox phase gets, as TRIAGE_SANDBOX_LARGE_CPUS
    names it; None sizes it from the Docker VM (`verify_driver.large_cpus`)."""
    n = positive_int("TRIAGE_SANDBOX_LARGE_CPUS", 0)
    return n or None


# The cross lane's candidate models when TRIAGE_ISSUE_FIX_MODELS is unset.
ISSUE_FIX_MODELS: tuple[str, ...] = ("opus", "sonnet", "opus")


def issue_fix_models() -> tuple[str, ...]:
    """The model each candidate of the cross-tested issue-fix lane runs on, one
    candidate per entry: TRIAGE_ISSUE_FIX_MODELS, comma-separated, else two on
    Opus and one on Sonnet. A `codex:<model>` entry runs on Codex."""
    raw = os.environ.get("TRIAGE_ISSUE_FIX_MODELS", "")
    models = tuple(m.strip() for m in raw.split(",") if m.strip())
    return models or ISSUE_FIX_MODELS


def issue_fix_review_models() -> tuple[str | None, ...]:
    """The models every issue-fix review lens runs on, each in its own run:
    TRIAGE_ISSUE_FIX_REVIEW_MODELS, comma-separated and deduplicated, or
    `(None,)` to take `agent_model()`. A `codex:<model>` runs on Codex."""
    raw = os.environ.get("TRIAGE_ISSUE_FIX_REVIEW_MODELS", "")
    return tuple(dict.fromkeys(m.strip() for m in raw.split(",") if m.strip())) or (None,)


def issue_fix_review_model() -> str | None:
    """The one model the issue-fix lane's claim-test author and reproduction
    judge run on: the first of `issue_fix_review_models()`."""
    return issue_fix_review_models()[0]


def issue_fix_codex_model() -> str | None:
    """The first `codex:<model>` among the issue-fix candidate and reviewer
    models: the issue-fix lane's fallback while Claude's capacity is closed
    (`capacity.fallback`). None when neither list names one."""
    from pipeline import headless_codex
    return next((m for m in (*issue_fix_models(), *issue_fix_review_models())
                 if m and m.startswith(headless_codex.PREFIX)), None)


def issue_fix_suite() -> bool:
    """Whether the issue-fix lanes run the full suite over a fix that clears
    their other checks. On unless TRIAGE_ISSUE_FIX_SUITE=0."""
    return os.environ.get("TRIAGE_ISSUE_FIX_SUITE", "1") == "1"


# Reject a malformed TRIAGE_FIX_AUTOPUSH while the process is still starting.
# parse_fix_autopush exits on an unknown action, and that belongs at boot rather
# than at whichever read happens to reach it first.
fix_autopush()
