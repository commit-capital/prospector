"""The merge-time compile preflight: run the profile's compile command over
(current default-branch HEAD + the PR's diff) in the isolated sandbox and
record the container exit as the verdict.

This module only produces the record; the policy over it is
gates.compile_preflight_gate, and the executor runs both immediately before a
live merge fires, unless the machine switches the merge run off. The base is
resolved live per run. Its tier-1 image is reused while the default branch
stays put, and once it moves, a recent image this machine
already built is carried to the new HEAD by upstream's own diff
(verify_driver.head_delta_base); only when none qualifies is HEAD's image
built. Either way the compile measures the PR against the exact tree it is
about to land on. A PR that changes dependency manifests is refused:
PR-controlled dependencies are never installed in the sandbox, so its compile
result would be meaningless.
"""
from __future__ import annotations

import logging
import time
from pathlib import Path

from pipeline import diffpaths, gates, profile, progress, settings, verify_driver
from pipeline.store import Store

logger = logging.getLogger(__name__)


# How much of a failure's own text the record keeps: enough of a build's
# stderr tail to name the cause from the store alone.
ERROR_CHARS = 1500


def _record_unexpected_error(result: dict, error: Exception) -> None:
    logger.error("compile preflight failed unexpectedly",
                 exc_info=(type(error), error, error.__traceback__))
    # A build failure's text is the build's own output tail; any other
    # exception's stays in the server log.
    result["error"] = (f"BuildFailure: {str(error)[-ERROR_CHARS:]}"
                       if isinstance(error, verify_driver.BuildFailure)
                       else "compile preflight failed unexpectedly; see server logs")


def run_for_patch(pr: int, head_sha: str, patch: Path) -> dict | None:
    """The compile-preflight record for `pr` with `patch` applied over current
    default-branch HEAD, or None when the active profile configures no
    verify.compile_cmd. Takes the patch rather than fetching it, so a change
    that exists only in a local worktree — an autofix authored but not yet
    pushed — is measured before it reaches the contributor's branch.

    Fail-safe shape, fail-closed content: every failure — a refusal, an
    unresolvable base, a docker or build error — lands in the record for
    gates.compile_preflight_gate to block on; nothing raises into the caller."""
    cmd = profile.active().verify.compile_cmd
    if cmd is None:
        return None
    return run_command_for_patch(pr, head_sha, patch, cmd)


def run_command_for_patch(pr: int, head_sha: str, patch: Path, cmd: str, *,
                          lane: str = "compile", runs_tests: bool = False) -> dict:
    """The sandbox record for `cmd` run over current default-branch HEAD with
    `patch` applied — the compile preflight's mechanics under a caller-chosen
    command, which is how the fix author's sandbox check runs the profile's
    test runner over named test files and the fix worker runs its lint. `lane`
    names the command in a base fault (`error_kind` "base-<lane>"), and
    `runs_tests` has the profile's test setup run ahead of it and keeps a
    failing run a verdict, never a base fault. Fail-safe
    shape, fail-closed content: every failure lands in the record; nothing
    raises into the caller."""
    t0 = time.monotonic()
    result: dict = {"cmd": cmd, "pr": pr, "head_sha": head_sha}
    try:
        _compile_over(result, patch, cmd, head_sha, lane, runs_tests=runs_tests)
    except Exception as e:
        _record_unexpected_error(result, e)
    finally:
        result["duration_s"] = round(time.monotonic() - t0, 1)
    return result


def run_for_merge(pr: int, head_sha: str) -> dict | None:
    """The compile-preflight record for a live merge of `pr` at `head_sha`, or
    None when the active profile configures no verify.compile_cmd or this
    machine switches the merge preflight off. Fail-safe shape, fail-closed
    content: every failure — a refusal, an unresolvable base, a docker or
    build error — lands in the record for gates.compile_preflight_gate to
    block on; nothing raises into the merge path."""
    cmd = profile.active().verify.compile_cmd
    if cmd is None or not settings.merge_compile_preflight():
        return None
    t0 = time.monotonic()
    result: dict = {"cmd": cmd, "pr": pr, "head_sha": head_sha}
    try:
        if not head_sha:
            result["refused"] = "the PR has no recorded head SHA"
            return result
        progress.step("fetching the PR diff")
        patch = verify_driver.fetch_patch(pr, head_sha)
        _compile_over(result, patch, cmd, head_sha)
    except Exception as e:
        _record_unexpected_error(result, e)
    finally:
        result["duration_s"] = round(time.monotonic() - t0, 1)
    return result


def _compile_over(result: dict, patch: Path, cmd: str, head_sha: str,
                  lane: str = "compile", *, runs_tests: bool = False) -> None:
    """Find or build a tier-1 base image for current default-branch HEAD and
    run `cmd` over HEAD's tree with `patch` applied, recording the outcome into
    `result`. Refusals (an empty diff, a dependency-manifest change) land as
    `refused` and run nothing."""
    paths = diffpaths.changed_paths(patch.read_text())
    if not paths:
        result["refused"] = "the PR diff is empty or unparsable"
        return
    if gates.deps_touched(paths):
        result["refused"] = (
            "the PR changes dependency manifests — PR-controlled "
            "dependencies are never installed in the sandbox, so its "
            "compile result would be meaningless; verify by hand")
        return
    progress.step("resolving the default-branch HEAD")
    sha = verify_driver.resolve_base_sha()
    result["base_sha"] = sha
    tag = verify_driver.base_image_tag(sha, 1)
    if not verify_driver.image_exists(tag):
        progress.step("looking for a recent base image to reuse")
        with verify_driver.head_delta_base(sha, tier=1) as reuse:
            if reuse is not None:
                # An image this machine built for an earlier default-branch
                # commit, carried to HEAD inside the phase by upstream's own
                # diff: the tree the command runs over is HEAD's all the same,
                # without the clone, install and image build a new commit would
                # otherwise cost.
                result["image_base_sha"], reused, delta = reuse
                _run_compile(result, reused, patch, delta, cmd, sha, head_sha, lane,
                             runs_tests)
                return
        verify_driver.build_base_image(sha, tier=1)
        # A default-branch move no built image could be carried across builds
        # another generation; the sweep keeps this machine's verify pin and the
        # newest beside it and reclaims the rest, so a busy day cannot fill the
        # Docker volume.
        verify_driver.collect_garbage(verify_driver.local_pin(Store()).get("base_sha"))
    _run_compile(result, tag, patch, None, cmd, sha, head_sha, lane, runs_tests)


def _run_compile(result: dict, tag: str, patch: Path, delta: Path | None, cmd: str,
                 sha: str, head_sha: str, lane: str, runs_tests: bool) -> None:
    """Run `cmd` over `tag` with the optional `delta` then `patch` applied,
    recording the exit and, on a failure, its reading into `result`."""
    progress.step(f"running {cmd} in the sandbox")
    exit_code, tail = verify_driver.run_phase(
        "compile", tag, patch=patch, pre_patch=delta, tier=1, test_cmd=cmd,
        base_sha=sha, head_sha=head_sha, runs_tests=runs_tests)
    result["exit"] = exit_code
    excerpt = verify_driver.error_excerpt(tail)
    if exit_code == gates.SENTINEL_TEST_FAIL and runs_tests:
        # A test failing over the patch is the change's result: the base may
        # lack the test file, or fail it for the reason the change fixes.
        result["error_excerpt"] = excerpt
    elif exit_code == gates.SENTINEL_TEST_FAIL:
        result["error_excerpt"] = excerpt
        progress.step(f"re-running {cmd} over the unpatched base")
        # Cached per tree: a reused image measures HEAD only with its diff.
        base_failure = verify_driver.base_command_failure(
            tag if delta is None else f"{tag}@{sha[:12]}", cmd, lambda: verify_driver.run_phase(
                "compile", tag, pre_patch=delta, tier=1, test_cmd=cmd, base_sha=sha,
                head_sha="pristine", pristine=True, runs_tests=runs_tests))
        if base_failure is not None:
            result["error"] = gates.base_fault_text(lane, f"at {sha[:12]}: {base_failure}")
            result["error_kind"] = f"base-{lane}"
    elif exit_code == gates.SENTINEL_PATCH_CONFLICT:
        result["error_excerpt"] = excerpt
    elif exit_code == gates.SENTINEL_PATCH_UNREADABLE:
        result["error"] = ("the sandbox could not apply the patch for a reason that "
                           "is not the patch's" + (f": {excerpt}" if excerpt else ""))
    elif exit_code not in (gates.SENTINEL_PASS, gates.SENTINEL_PROBE_FAIL):
        result["error"] = (f"the sandbox phase exited {exit_code} before the command "
                           f"concluded" + (f": {excerpt}" if excerpt else ""))
