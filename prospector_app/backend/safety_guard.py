"""Subprocess guard for the app backend — two enforced layers.

`run()` is the read-only path for the backend's own shell-outs (reads run as the
operator's local `gh` login). It:

  * allows only an explicit set of executables (`gh`, `git`, `claude`, `python*`)
  * rejects any GitHub *write* form (gh pr comment/close/edit/merge/review,
    gh issue create/edit/close, gh api with -X POST/PATCH/DELETE/PUT,
    git push to the upstream remote, curl writes to api.github.com)

Backend reads use the operator's local `gh` login.

Upstream writes go out only through the sanctioned bot paths below —
`bot_run` (executor comments / closes / reopens / reviews), `chat_bot_run`
(validated embedded-agent edits / comments / issue writes / workflow reruns),
`alert_bot_run` (alert dismissals), `propose_bot_run` (an issue-fix pull request
opened from the push user's lane branch), `replace_bot_run` (a pull request
replacing one on an unwritable fork), `subissue_bot_run` (a follow-up issue
filed under the issue it came from), and `bot_merge_run` (squash-merge).
Each fetches the bot's installation token (`pipeline.bot_token`) as it runs,
refuses without one, requires a server checkout compatible with the shared
store, and injects the token via GH_TOKEN for that one subprocess.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
from typing import TypedDict

from pipeline import bot_token
from pipeline import settings
from pipeline import schema
from pipeline import storekit
from pipeline.gh import operator_env

ALLOWED_BINARIES = {"gh", "git", "claude", "python", "python3"}

# What the chat agent's process needs to start, authenticate and push as the
# confirming operator. `SSH_AUTH_SOCK` is how an interactive resubmit reaches
# the operator's own key.
_AGENT_ENV_KEEP = ("PATH", "HOME", "USER", "LOGNAME", "SHELL", "TMPDIR", "LANG",
                   "TERM", "SSH_AUTH_SOCK")
_AGENT_ENV_PREFIXES = ("LC_", "ANTHROPIC_", "CLAUDE_", "CODEX_",
                       "TRIAGE_", "PROSPECTOR_")

# The deployment values the agent's environment withholds. `jq` is an
# allowlisted text filter and `jq -n env` prints the environment, so the store
# URL's password, the feedback token and the Slack webhook (which posts to the
# team's channel) would be one command from any text an outsider wrote, and
# `file-issue` could post any of them to a public issue. Helpers
# that need them read them from the repo-root .env, which pipeline.settings
# loads on import; a deployment configured by process environment alone, with
# no .env on disk, loses `store-read` in chat and files feedback with gh's
# stored login.
_AGENT_ENV_DROP = ("TRIAGE_STORE_URL", "PROSPECTOR_FEEDBACK_TOKEN", "TRIAGE_SLACK_WEBHOOK_URL")


def agent_env() -> dict[str, str]:
    """The environment for one chat-agent turn: the operator's, held to what
    the CLI and the curated helpers need. Its Bash commands inherit this, so
    what is not here is out of a prompt injection's reach."""
    return {
        key: value for key, value in operator_env().items()
        if key not in _AGENT_ENV_DROP
        and (key in _AGENT_ENV_KEEP or key.startswith(_AGENT_ENV_PREFIXES))
    }


# --- denied patterns, matched against the full argv joined with spaces -------
_DENY = [
    # gh write subcommands
    re.compile(r"\bgh\s+pr\s+(comment|close|edit|merge|review|create|reopen|ready)\b"),
    re.compile(r"\bgh\s+issue\s+(create|edit|close|comment|reopen|delete)\b"),
    re.compile(r"\bgh\s+release\b"),
    # NOTE: do NOT put \b before "-X" — a space-to-hyphen transition is not a
    # word boundary, so \b-X never matches "gh api -X POST". Anchor on whitespace.
    re.compile(r"\bgh\s+api\b.*(?:^|\s)-X\s*(POST|PATCH|DELETE|PUT)\b", re.I),
    re.compile(r"\bgh\s+api\b.*--method[=\s]+(POST|PATCH|DELETE|PUT)\b", re.I),
    # git writes that could reach upstream
    re.compile(r"\bgit\s+push\b"),
    # raw curl writes to the GitHub API
    re.compile(r"\bcurl\b.*(?:^|\s)-X\s*(POST|PATCH|DELETE|PUT)\b", re.I),
    re.compile(r"--request[=\s]+(POST|PATCH|DELETE|PUT)\b", re.I),
    re.compile(r"api\.github\.com.*(?:^|\s)-X\s*(POST|PATCH|DELETE|PUT)\b", re.I),
]


class WriteAttemptBlocked(RuntimeError):
    """Raised when a command cannot run through a sanctioned upstream path."""


class StoreSchemaStatus(TypedDict):
    code_version: int
    store_version: int | None
    write_block: str | None


def store_schema_status() -> StoreSchemaStatus:
    """Whether this checkout can safely write alongside the shared store."""
    from prospector_app.backend import data

    code_version = schema.STORE_SCHEMA_VERSION
    try:
        store_version = storekit.refresh_schema_guard(data.store().engine)
    except Exception:
        return {
            "code_version": code_version,
            "store_version": None,
            "write_block": "Can't verify the shared store schema. Live actions are disabled.",
        }
    write_block = None
    if store_version > code_version:
        write_block = (
            f"This server supports store schema v{code_version}, but the shared store is v{store_version}. "
            "Live actions are disabled until this server checkout is updated."
        )
    return {
        "code_version": code_version,
        "store_version": store_version,
        "write_block": write_block,
    }


def assert_store_writes_safe() -> None:
    """Refuse upstream writes from code older than the shared store."""
    status = store_schema_status()
    if status["write_block"]:
        raise WriteAttemptBlocked(status["write_block"])


def assert_read_only(argv: list[str]) -> None:
    if not argv:
        raise WriteAttemptBlocked("empty command")
    binary = argv[0].rsplit("/", 1)[-1]
    if binary not in ALLOWED_BINARIES:
        raise WriteAttemptBlocked(f"binary not allowed: {binary!r}")
    joined = " ".join(argv)
    for pat in _DENY:
        if pat.search(joined):
            raise WriteAttemptBlocked(f"blocked write-shaped command: {joined!r}")


def run(argv: list[str], *, timeout: int = 120, text: bool = True) -> subprocess.CompletedProcess:
    """Run a read-only command. Raises WriteAttemptBlocked if it looks like a write."""
    assert_read_only(argv)
    return subprocess.run(argv, capture_output=True, text=text, timeout=timeout,
                          env=operator_env())


# ---------------------------------------------------------------------------
# Sanctioned bot write path (M6).
#
# Bot writes use the configured identity, a non-empty installation token, and an
# explicit operation allowlist. The token is scoped to one subprocess.
# ---------------------------------------------------------------------------
BOT_WRITE_ALLOW = [
    re.compile(r"^gh\s+pr\s+comment\s+\d+\b"),
    re.compile(r"^gh\s+pr\s+close\s+\d+\b"),
    re.compile(r"^gh\s+pr\s+reopen\s+\d+\b"),                     # undo a close
    re.compile(r"^gh\s+pr\s+review\s+\d+\b"),                     # approve / request-changes / comment
    re.compile(r"^gh\s+issue\s+comment\s+\d+\b"),                 # comment on an issue (#192)
    re.compile(r"^gh\s+issue\s+close\s+\d+\b"),                   # close an issue as a duplicate
    re.compile(r"^gh\s+issue\s+reopen\s+\d+\b"),                  # undo an issue close
    re.compile(r"^gh\s+api\s+repos/\S+/issues/\d+/comments\b"),   # POST an issue/PR comment
    re.compile(r"^gh\s+api\b.*\bpulls/\d+/comments\b"),           # POST an inline review comment
    # dismiss one of our own PR reviews (undo a request-changes on reopen, #70)
    re.compile(r"^gh\s+api\b.*\bpulls/\d+/reviews/\d+/dismissals\b"),
    # DELETE one of our own comments (undo) — scoped to issues/comments/<id>
    re.compile(r"^gh\s+api\s+(?:-X\s*DELETE|--method[=\s]+DELETE)\s+repos/\S+/issues/comments/\d+\b"),
    re.compile(r"^gh\s+api\s+repos/\S+/issues/comments/\d+\s+(?:-X\s*DELETE|--method[=\s]+DELETE)\b"),
]
# Merge uses bot_merge_run and its executor store gate. The ordinary bot-write
# path is scoped to comments, closes, reopens, and reviews.
_BOT_FORBID = re.compile(r"\bgh\s+pr\s+(merge|edit)\b")

CHAT_BOT_WRITE_ALLOW = [
    re.compile(r"^gh\s+pr\s+comment\s+\d+\b"),
    re.compile(r"^gh\s+pr\s+edit\s+\d+\b"),
    re.compile(r"^gh\s+issue\s+comment\s+\d+\b"),
    re.compile(r"^gh\s+issue\s+create\b"),
    re.compile(r"^gh\s+issue\s+edit\s+\d+\b"),
    re.compile(r"^gh\s+issue\s+reopen\s+\d+\b"),
    re.compile(r"^gh\s+run\s+rerun\s+\d+\b"),
]


def assert_bot_write(argv: list[str]) -> None:
    if not argv or argv[0].rsplit("/", 1)[-1] != "gh":
        raise WriteAttemptBlocked("bot writes must use gh")
    joined = " ".join(argv)
    if _BOT_FORBID.search(joined):
        raise WriteAttemptBlocked(f"operation not allowed via the bot-write path: {joined!r}")
    if not any(p.search(joined) for p in BOT_WRITE_ALLOW):
        raise WriteAttemptBlocked(f"not an allowlisted bot write: {joined!r}")


def assert_chat_bot_write(argv: list[str]) -> None:
    if not argv or argv[0].rsplit("/", 1)[-1] != "gh":
        raise WriteAttemptBlocked("chat bot writes must use gh")
    joined = " ".join(argv)
    if re.search(r"\bgh\s+pr\s+merge\b", joined):
        raise WriteAttemptBlocked(f"operation not allowed via the chat bot-write path: {joined!r}")
    if not any(p.search(joined) for p in CHAT_BOT_WRITE_ALLOW):
        raise WriteAttemptBlocked(f"not an allowlisted chat bot write: {joined!r}")


ALERT_WRITE_ALLOW = [
    re.compile(r"^gh\s+api\s+(?:-X\s*PATCH|--method[=\s]+PATCH)\s+"
               r"repos/\S+/(?:code-scanning|dependabot|secret-scanning)/alerts/\d+\b"),
]


def assert_alert_bot_write(argv: list[str]) -> None:
    if not argv or argv[0].rsplit("/", 1)[-1] != "gh":
        raise WriteAttemptBlocked("alert writes must use gh")
    joined = " ".join(argv)
    if not any(p.search(joined) for p in ALERT_WRITE_ALLOW):
        raise WriteAttemptBlocked(f"not an allowlisted alert write: {joined!r}")


PROPOSE_KEYS = frozenset({"title", "body", "head", "base", "maintainer_can_modify"})
_PROPOSE_HEAD_RE = re.compile(
    r"^([A-Za-z0-9-]+):prospector/issue-[1-9][0-9]{0,8}-[0-9a-f]{8}(?:-[2-9])?$")
_REPLACE_HEAD_RE = re.compile(r"^([A-Za-z0-9-]+):prospector/replace-pr-[1-9][0-9]{0,8}-[0-9a-f]{8}$")


def _assert_pull_write(payload: dict, head_re: re.Pattern[str], branch: str) -> None:
    """Hold a pull request the bot opens to one shape: from the push user's
    `branch` into TRIAGE_REPO's default branch, with nothing but a title and a
    body, and maintainer edits explicitly declined: GitHub lets only the fork's
    owner grant them, and grants them by default."""
    if set(payload) != PROPOSE_KEYS:
        raise WriteAttemptBlocked(f"a pull request carries exactly {sorted(PROPOSE_KEYS)}")
    m = head_re.fullmatch(str(payload["head"]))
    if not m or not settings.push_login() or m.group(1) != settings.push_login():
        raise WriteAttemptBlocked(f"{payload['head']!r} is not the push user's {branch}")
    if payload["base"] != settings.default_branch():
        raise WriteAttemptBlocked(f"a pull request targets {settings.default_branch()!r}")
    if payload["maintainer_can_modify"] is not False:
        raise WriteAttemptBlocked("a pull request declines maintainer edits")
    if not isinstance(payload["title"], str) or not isinstance(payload["body"], str):
        raise WriteAttemptBlocked("a pull request's title and body are text")


def assert_propose_write(payload: dict) -> None:
    _assert_pull_write(payload, _PROPOSE_HEAD_RE, "lane branch")


def assert_replace_write(payload: dict) -> None:
    _assert_pull_write(payload, _REPLACE_HEAD_RE, "replacement branch")


def _open_pull(payload: dict, timeout: int) -> subprocess.CompletedProcess:
    argv = ["gh", "api", "--method", "POST", f"repos/{settings.repo()}/pulls", "--input", "-"]
    return _run_as_bot("open a pull request", argv, input=json.dumps(payload), timeout=timeout)


def propose_bot_run(payload: dict, *, timeout: int = 60) -> subprocess.CompletedProcess:
    """Open an issue-fix pull request on TRIAGE_REPO as the configured bot."""
    assert_propose_write(payload)
    return _open_pull(payload, timeout)


def replace_bot_run(payload: dict, *, timeout: int = 60) -> subprocess.CompletedProcess:
    """Open, as the configured bot, the pull request that replaces one whose
    fork branch nobody here can push to."""
    assert_replace_write(payload)
    return _open_pull(payload, timeout)


LABEL_OPS = ("add", "remove", "create")


def assert_label_write(op: str, label: str, number: int | None) -> None:
    """Hold a label write to the issue-fix status labels
    (`issue_triage.public_loop.LABELS`): adding one to or removing one from an
    issue or pull request by number, or creating one on the repository."""
    from issue_triage.public_loop import LABELS

    if op not in LABEL_OPS:
        raise WriteAttemptBlocked(f"not a label operation: {op!r}")
    if label not in LABELS:
        raise WriteAttemptBlocked(f"{label!r} is not an issue-fix status label")
    if op == "create":
        if number is not None:
            raise WriteAttemptBlocked("a label is created on the repository, not on a number")
    elif not isinstance(number, int) or isinstance(number, bool) or number < 1:
        raise WriteAttemptBlocked(f"a label {op} names an issue or pull request number")


def label_bot_run(op: str, label: str, *, number: int | None = None,
                  timeout: int = 60) -> subprocess.CompletedProcess:
    """Add, remove, or create one issue-fix status label on TRIAGE_REPO as the
    configured bot. The command is built here from the checked operation, so
    nothing but those three calls on the issues label endpoints can run."""
    from urllib.parse import quote

    from issue_triage.public_loop import LABELS

    assert_label_write(op, label, number)
    repo = settings.repo()
    payload: str | None = None
    if op == "add":
        argv = ["gh", "api", "--method", "POST", f"repos/{repo}/issues/{number}/labels",
                "--input", "-"]
        payload = json.dumps({"labels": [label]})
    elif op == "remove":
        argv = ["gh", "api", "--method", "DELETE",
                f"repos/{repo}/issues/{number}/labels/{quote(label, safe='')}"]
    else:
        color, description = LABELS[label]
        argv = ["gh", "api", "--method", "POST", f"repos/{repo}/labels", "--input", "-"]
        payload = json.dumps({"name": label, "color": color, "description": description})
    return _run_as_bot("write a label", argv, input=payload, timeout=timeout)


# The GitHub state_reason each unattended close may carry.
CLOSE_REASONS = ("not_planned", "completed")


def assert_close_write(number: int, reason: str) -> None:
    """Hold an unattended close (`issue_triage.close_out`) to closing one issue
    by number with a reason in CLOSE_REASONS."""
    if not isinstance(number, int) or isinstance(number, bool) or number < 1:
        raise WriteAttemptBlocked(f"a close names an issue number, not {number!r}")
    if reason not in CLOSE_REASONS:
        raise WriteAttemptBlocked(f"not an unattended close reason: {reason!r}")


def close_bot_run(number: int, reason: str, *, timeout: int = 60) -> subprocess.CompletedProcess:
    """Close issue `number` on TRIAGE_REPO as the configured bot. The command
    is built here from the checked arguments, so nothing but that one PATCH of
    the issue's state can run."""
    assert_close_write(number, reason)
    argv = ["gh", "api", "--method", "PATCH", f"repos/{settings.repo()}/issues/{number}",
            "--input", "-"]
    return _run_as_bot("close an issue", argv, timeout=timeout,
                       input=json.dumps({"state": "closed", "state_reason": reason}))


# The longest title GitHub keeps, and the most body a follow-up issue carries.
SUBISSUE_TITLE_MAX = 256
SUBISSUE_BODY_MAX = 8000


def assert_subissue_write(parent: int, title: str, body: str) -> None:
    """Hold a follow-up issue (`issue_triage.subissues`) to one shape: a title
    and a body that names its `parent` issue, filed under that parent."""
    if not isinstance(parent, int) or isinstance(parent, bool) or parent < 1:
        raise WriteAttemptBlocked(f"a follow-up issue names its parent issue, not {parent!r}")
    if not isinstance(title, str) or not title.strip() or len(title) > SUBISSUE_TITLE_MAX:
        raise WriteAttemptBlocked("a follow-up issue has a title of at most "
                                  f"{SUBISSUE_TITLE_MAX} characters")
    if not isinstance(body, str) or len(body) > SUBISSUE_BODY_MAX:
        raise WriteAttemptBlocked(f"a follow-up issue's body is text of at most "
                                  f"{SUBISSUE_BODY_MAX} characters")
    if not re.search(rf"(?<![\w/])#{parent}\b", body):
        raise WriteAttemptBlocked(f"a follow-up issue's body links its parent #{parent}")


def subissue_bot_run(parent: int, title: str, body: str, *,
                     timeout: int = 60) -> tuple[subprocess.CompletedProcess,
                                                 subprocess.CompletedProcess | None]:
    """File a follow-up issue on TRIAGE_REPO as the configured bot and attach it
    as a sub-issue of `parent`. The commands are built here from the checked
    arguments: one POST of a title and body to the issues endpoint, then one
    POST of the new issue's id to the parent's sub-issues. The second result is
    None when the first failed."""
    assert_subissue_write(parent, title, body)
    repo = settings.repo()
    made = _run_as_bot("file a follow-up issue",
                       ["gh", "api", "--method", "POST", f"repos/{repo}/issues", "--input", "-"],
                       input=json.dumps({"title": title, "body": body}), timeout=timeout)
    if made.returncode != 0:
        return made, None
    sub_id = (json.loads(made.stdout or "{}") or {}).get("id")
    if not isinstance(sub_id, int):
        return made, None
    linked = _run_as_bot("attach a sub-issue",
                         ["gh", "api", "--method", "POST",
                          f"repos/{repo}/issues/{parent}/sub_issues", "--input", "-"],
                         input=json.dumps({"sub_issue_id": sub_id}), timeout=timeout)
    return made, linked


_MERGE_RE = re.compile(r"^gh\s+pr\s+merge\s+\d+\b")


def _require_bot_identity(action: str) -> str:
    """The configured bot login. A deployment set up without a GitHub App has
    none, and a write attributed to nobody is refused rather than attempted."""
    login = settings.bot_login()
    if not login:
        raise WriteAttemptBlocked(
            f"refusing to {action}: no bot identity is configured")
    return login


def _require_bot_token(action: str) -> str:
    login = _require_bot_identity(action)
    token = bot_token.get()
    if not token:
        raise WriteAttemptBlocked(
            f"refusing to {action} without a {login} token (would fall back to default login)"
        )
    return token


def bad_credentials(result: subprocess.CompletedProcess) -> bool:
    detail = f"{result.stdout}\n{result.stderr}".lower()
    return "http 401" in detail or "bad credentials" in detail


def _run_as_bot(action: str, argv: list[str], *, timeout: int,
                input: str | None = None) -> subprocess.CompletedProcess:
    """Run a checked write with the bot's token. A token GitHub rejects (the
    App reinstalled, its key rotated) is dropped, so the next write mints."""
    token = _require_bot_token(action)
    assert_store_writes_safe()
    r = subprocess.run(argv, input=input, capture_output=True, text=True, timeout=timeout,
                       env=bot_env(token))
    if r.returncode != 0 and bad_credentials(r):
        bot_token.forget()
    return r


def bot_run(argv: list[str], *, timeout: int = 60) -> subprocess.CompletedProcess:
    """Run a sanctioned bot write as the configured bot via GH_TOKEN."""
    assert_bot_write(argv)
    return _run_as_bot("write", argv, timeout=timeout)


def chat_bot_run(argv: list[str], *, timeout: int = 60) -> subprocess.CompletedProcess:
    """Run a validated embedded-agent write as the configured bot."""
    assert_chat_bot_write(argv)
    return _run_as_bot("write", argv, timeout=timeout)


def alert_bot_run(argv: list[str], *, timeout: int = 60) -> subprocess.CompletedProcess:
    """Run a sanctioned alert dismissal/resolution as the configured bot."""
    assert_alert_bot_write(argv)
    return _run_as_bot("dismiss an alert", argv, timeout=timeout)


def bot_merge_run(argv: list[str], *, timeout: int = 120) -> subprocess.CompletedProcess:
    """Run a gated upstream squash-merge as the configured bot.

    The command shape is limited to ``gh pr merge <n>``.
    """
    if not argv or argv[0].rsplit("/", 1)[-1] != "gh":
        raise WriteAttemptBlocked("merge must use gh")
    if not _MERGE_RE.match(" ".join(argv)):
        raise WriteAttemptBlocked(f"not a pr-merge command: {' '.join(argv)!r}")
    return _run_as_bot("merge", argv, timeout=timeout)


def bot_env(token: str) -> dict[str, str]:
    """Build the configured bot environment for a GitHub subprocess."""
    env = {**os.environ, "GH_TOKEN": token, "GH_HOST": "github.com"}
    env.pop("GH_CONFIG_DIR", None)
    return env
