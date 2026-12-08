"""The merge-time compile preflight: the sandbox phase contract and the host
driver that runs (current default-branch tree + PR diff + profile compile
command) and records the container exit as the verdict."""
import contextlib
import re
from pathlib import Path

import pytest

from pipeline import compile_preflight, profile, verify_driver

SANDBOX = Path(__file__).resolve().parents[2] / "sandbox"

CONFIGURED = profile.parse_profile(
    {"version": 1, "verify": {"compile_cmd": "pnpm -r typecheck"}}, "t")

SRC_DIFF = """diff --git a/src/app.ts b/src/app.ts
index 1111111..2222222 100644
--- a/src/app.ts
+++ b/src/app.ts
@@ -1,1 +1,2 @@
 line
+added
"""

DEPS_DIFF = """diff --git a/package.json b/package.json
index 1111111..2222222 100644
--- a/package.json
+++ b/package.json
@@ -1,1 +1,2 @@
 {}
+x
"""

BASE = "f" * 40


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setattr(profile, "active", lambda: CONFIGURED)


@pytest.fixture
def no_sandbox_calls(monkeypatch):
    """Fail the test if any docker-reaching seam is hit."""
    def boom(*a, **k):
        raise AssertionError("sandbox reached")
    monkeypatch.setattr(verify_driver, "run_phase", boom)
    monkeypatch.setattr(verify_driver, "build_base_image", boom)
    monkeypatch.setattr(verify_driver, "image_exists", boom)


def _patch_file(tmp_path, text):
    p = tmp_path / "h.patch"
    p.write_text(text)
    return p


class TestRunForMerge:
    def test_unconfigured_profile_means_no_preflight(self, monkeypatch, no_sandbox_calls):
        monkeypatch.setattr(profile, "active", lambda: profile.GENERIC)
        assert compile_preflight.run_for_merge(1, "a" * 40) is None

    def test_switched_off_means_no_preflight(self, configured, no_sandbox_calls, monkeypatch):
        monkeypatch.setenv("TRIAGE_MERGE_COMPILE_PREFLIGHT", "0")
        assert compile_preflight.run_for_merge(1, "a" * 40) is None

    @pytest.mark.parametrize("value", ["", "true", "off"])
    def test_only_a_zero_switches_it_off(self, configured, no_sandbox_calls, monkeypatch, value):
        monkeypatch.setenv("TRIAGE_MERGE_COMPILE_PREFLIGHT", value)
        res = compile_preflight.run_for_merge(1, "")
        assert res is not None and "head" in res["refused"]

    def test_switched_off_still_preflights_a_patch(self, configured, no_sandbox_calls,
                                                   monkeypatch, tmp_path):
        monkeypatch.setenv("TRIAGE_MERGE_COMPILE_PREFLIGHT", "0")
        res = compile_preflight.run_for_patch(1, "a" * 40, _patch_file(tmp_path, "not a diff"))
        assert res is not None and "unparsable" in res["refused"]

    def test_blank_head_is_refused(self, configured, no_sandbox_calls, monkeypatch):
        monkeypatch.delenv("TRIAGE_MERGE_COMPILE_PREFLIGHT", raising=False)
        res = compile_preflight.run_for_merge(1, "")
        assert res is not None and "head" in res["refused"]

    def test_empty_diff_is_refused(self, configured, no_sandbox_calls, monkeypatch, tmp_path):
        monkeypatch.setattr(verify_driver, "fetch_patch",
                            lambda pr, head: _patch_file(tmp_path, "not a diff"))
        res = compile_preflight.run_for_merge(1, "a" * 40)
        assert res is not None and "unparsable" in res["refused"]

    def test_deps_touching_diff_is_refused(self, configured, no_sandbox_calls,
                                           monkeypatch, tmp_path):
        monkeypatch.setattr(verify_driver, "fetch_patch",
                            lambda pr, head: _patch_file(tmp_path, DEPS_DIFF))
        res = compile_preflight.run_for_merge(1, "a" * 40)
        assert res is not None and "dependency manifests" in res["refused"]

    def test_clean_run_records_exit_and_base(self, configured, monkeypatch, tmp_path):
        calls: list = []
        patch = _patch_file(tmp_path, SRC_DIFF)
        monkeypatch.setattr(verify_driver, "fetch_patch", lambda pr, head: patch)
        monkeypatch.setattr(verify_driver, "resolve_base_sha", lambda: BASE)
        monkeypatch.setattr(verify_driver, "image_exists", lambda tag: True)
        monkeypatch.setattr(verify_driver, "build_base_image",
                            lambda sha, *, tier: pytest.fail("built despite image"))

        def fake_run(phase, image, **kw):
            calls.append((phase, image, kw))
            return 0, "ok"
        monkeypatch.setattr(verify_driver, "run_phase", fake_run)
        res = compile_preflight.run_for_merge(7, "a" * 40)
        assert res is not None
        assert res["exit"] == 0 and res["base_sha"] == BASE
        assert res["cmd"] == "pnpm -r typecheck"
        assert "error" not in res and "refused" not in res
        phase, image, kw = calls[0]
        assert phase == "compile"
        assert image == verify_driver.base_image_tag(BASE, 1)
        assert kw["tier"] == 1 and kw["test_cmd"] == "pnpm -r typecheck"
        assert kw["patch"] == patch and kw["base_sha"] == BASE

    def test_missing_image_is_built_first(self, configured, monkeypatch, tmp_path):
        order: list = []
        monkeypatch.setattr(verify_driver, "fetch_patch",
                            lambda pr, head: _patch_file(tmp_path, SRC_DIFF))
        monkeypatch.setattr(verify_driver, "resolve_base_sha", lambda: BASE)
        monkeypatch.setattr(verify_driver, "image_exists", lambda tag: False)
        monkeypatch.setattr(verify_driver, "head_delta_base",
                            lambda sha, *, tier: contextlib.nullcontext(None))

        def fake_build(sha, *, tier):
            order.append("build")
            return verify_driver.base_image_tag(sha, tier)
        monkeypatch.setattr(verify_driver, "build_base_image", fake_build)
        monkeypatch.setattr(verify_driver, "collect_garbage",
                            lambda pinned, **kw: order.append("sweep") or {"ok": True})
        monkeypatch.setattr(verify_driver, "run_phase",
                            lambda *a, **k: (order.append("run"), (0, ""))[1])
        res = compile_preflight.run_for_merge(7, "a" * 40)
        assert res is not None and res["exit"] == 0
        assert order == ["build", "sweep", "run"]

    def test_a_build_is_followed_by_a_sweep_that_keeps_the_verify_pin(
            self, configured, monkeypatch, tmp_path):
        swept: list = []
        monkeypatch.setattr(verify_driver, "fetch_patch",
                            lambda pr, head: _patch_file(tmp_path, SRC_DIFF))
        monkeypatch.setattr(verify_driver, "resolve_base_sha", lambda: BASE)
        monkeypatch.setattr(verify_driver, "image_exists", lambda tag: False)
        monkeypatch.setattr(verify_driver, "head_delta_base",
                            lambda sha, *, tier: contextlib.nullcontext(None))
        monkeypatch.setattr(verify_driver, "build_base_image",
                            lambda sha, *, tier: verify_driver.base_image_tag(sha, tier))
        monkeypatch.setattr(verify_driver, "local_pin", lambda store: {"base_sha": "p" * 40})
        monkeypatch.setattr(verify_driver, "collect_garbage",
                            lambda pinned, **kw: swept.append(pinned) or {"ok": True})
        monkeypatch.setattr(verify_driver, "run_phase", lambda *a, **k: (0, ""))
        res = compile_preflight.run_for_merge(7, "a" * 40)
        assert res is not None and res["exit"] == 0
        assert swept == ["p" * 40]

    def test_an_image_already_present_is_not_swept_for(self, configured, monkeypatch, tmp_path):
        monkeypatch.setattr(verify_driver, "fetch_patch",
                            lambda pr, head: _patch_file(tmp_path, SRC_DIFF))
        monkeypatch.setattr(verify_driver, "resolve_base_sha", lambda: BASE)
        monkeypatch.setattr(verify_driver, "image_exists", lambda tag: True)
        monkeypatch.setattr(verify_driver, "collect_garbage",
                            lambda *a, **k: pytest.fail("no build, no sweep"))
        monkeypatch.setattr(verify_driver, "run_phase", lambda *a, **k: (0, ""))
        res = compile_preflight.run_for_merge(7, "a" * 40)
        assert res is not None and res["exit"] == 0

    def test_a_moved_default_branch_reuses_a_built_image_with_its_diff(
            self, configured, monkeypatch, tmp_path):
        older = "e" * 40
        delta = _patch_file(tmp_path, SRC_DIFF).rename(tmp_path / "delta.patch")
        monkeypatch.setattr(verify_driver, "fetch_patch",
                            lambda pr, head: _patch_file(tmp_path, SRC_DIFF))
        monkeypatch.setattr(verify_driver, "resolve_base_sha", lambda: BASE)
        monkeypatch.setattr(verify_driver, "image_exists", lambda tag: False)
        monkeypatch.setattr(verify_driver, "head_delta_base",
                            lambda sha, *, tier: contextlib.nullcontext(
                                (older, verify_driver.base_image_tag(older, 1), delta)))
        monkeypatch.setattr(verify_driver, "build_base_image",
                            lambda *a, **k: pytest.fail("built despite a reusable image"))
        monkeypatch.setattr(verify_driver, "collect_garbage",
                            lambda *a, **k: pytest.fail("no build, no sweep"))
        calls: list = []
        monkeypatch.setattr(verify_driver, "run_phase",
                            lambda phase, image, **kw: (calls.append((image, kw)), (0, ""))[1])
        res = compile_preflight.run_for_merge(7, "a" * 40)
        assert res is not None and res["exit"] == 0
        assert res["base_sha"] == BASE and res["image_base_sha"] == older
        image, kw = calls[0]
        assert image == verify_driver.base_image_tag(older, 1)
        assert kw["pre_patch"] == delta and kw["base_sha"] == BASE

    def test_a_reused_images_pristine_rerun_measures_head_too(
            self, configured, monkeypatch, tmp_path):
        older = "e" * 40
        delta = tmp_path / "delta.patch"
        delta.write_text(SRC_DIFF)
        monkeypatch.setattr(verify_driver, "fetch_patch",
                            lambda pr, head: _patch_file(tmp_path, SRC_DIFF))
        monkeypatch.setattr(verify_driver, "resolve_base_sha", lambda: BASE)
        monkeypatch.setattr(verify_driver, "image_exists", lambda tag: False)
        monkeypatch.setattr(verify_driver, "head_delta_base",
                            lambda sha, *, tier: contextlib.nullcontext(
                                (older, verify_driver.base_image_tag(older, 1), delta)))
        keys: list = []
        monkeypatch.setattr(verify_driver, "base_command_failure",
                            lambda key, cmd, rerun: keys.append(key) or rerun() and None)
        calls: list = []
        monkeypatch.setattr(verify_driver, "run_phase",
                            lambda phase, image, **kw: (calls.append(kw), (20, "boom"))[1])
        compile_preflight.run_for_merge(7, "a" * 40)
        assert len(calls) == 2 and calls[1]["pristine"] and calls[1]["pre_patch"] == delta
        assert keys == [f"{verify_driver.base_image_tag(older, 1)}@{BASE[:12]}"]

    def test_compile_failure_extracts_error_excerpt(self, configured, monkeypatch, tmp_path):
        monkeypatch.setattr(verify_driver, "fetch_patch",
                            lambda pr, head: _patch_file(tmp_path, SRC_DIFF))
        monkeypatch.setattr(verify_driver, "resolve_base_sha", lambda: BASE)
        monkeypatch.setattr(verify_driver, "image_exists", lambda tag: True)
        tail = ("> tsc -b\nsome noise\n"
                "src/x.ts(3,1): error TS2739: Type is missing fields\n"
                "found 1 error\n")
        monkeypatch.setattr(verify_driver, "run_phase", lambda *a, **k: (20, tail))
        res = compile_preflight.run_for_merge(7, "a" * 40)
        assert res is not None and res["exit"] == 20
        assert "TS2739" in res["error_excerpt"]

    def test_resolve_failure_is_an_error_not_a_raise(self, configured, monkeypatch, tmp_path):
        monkeypatch.setattr(verify_driver, "fetch_patch",
                            lambda pr, head: _patch_file(tmp_path, SRC_DIFF))

        def boom():
            raise RuntimeError("cannot resolve default branch")
        monkeypatch.setattr(verify_driver, "resolve_base_sha", boom)
        monkeypatch.setattr(verify_driver, "run_phase",
                            lambda *a, **k: pytest.fail("ran despite no base"))
        res = compile_preflight.run_for_merge(7, "a" * 40)
        assert res is not None
        assert res["error"] == "compile preflight failed unexpectedly; see server logs"
        assert "exit" not in res

    def test_every_record_carries_duration(self, configured, no_sandbox_calls):
        res = compile_preflight.run_for_merge(1, "")
        assert res is not None and isinstance(res["duration_s"], float)


class TestPhaseDeclared:
    """The host driver names the phase "compile"; both sandbox scripts must
    know it, or every preflight would exit 2 (bad --phase) — a non-sentinel
    the gate reads as an infrastructure block."""

    def test_run_phase_has_compile_arm(self):
        text = (SANDBOX / "run-phase.sh").read_text()
        assert re.search(r"^  compile\)$", text, re.MULTILINE)

    def test_launcher_allows_compile_phase(self):
        text = (SANDBOX / "sandbox-run.sh").read_text()
        m = re.search(r'case "\$PHASE" in ([a-z0-9|-]+)\) ;;', text)
        assert m is not None and "compile" in m.group(1).split("|")

    def test_compile_takes_a_pre_patch_and_reads_its_failure_as_the_harnesss(self):
        launcher = (SANDBOX / "sandbox-run.sh").read_text()
        m = re.search(r'--pre-patch is for --phase ([a-z|]+)"', launcher)
        assert m is not None and "compile" in m.group(1).split("|")
        phase = (SANDBOX / "run-phase.sh").read_text()
        arm = re.search(r"^  compile\)\n(.*?)\n    ;;", phase, re.MULTILINE | re.DOTALL)
        assert arm is not None
        body = arm.group(1)
        assert 'apply_pre_patch || exit "$SENTINEL_PATCH_UNREADABLE"' in body
        assert body.index("apply_pre_patch") < body.index("apply_patch ||")

    def test_launcher_requires_a_patch_or_pristine_for_compile(self):
        text = (SANDBOX / "sandbox-run.sh").read_text()
        m = re.search(r"^  (compile\|build)\)\n(.*?)\n    ;;", text, re.MULTILINE | re.DOTALL)
        assert m is not None
        assert "requires --patch F or --pristine" in m.group(2)
        assert "--pristine takes no --patch" in m.group(2)


class TestRunCommandForPatch:
    def test_a_callers_command_runs_without_a_configured_compile_cmd(
            self, monkeypatch, tmp_path):
        # The fix author's sandbox check runs the profile's test runner through
        # this seam; a deployment with no compile_cmd still has a test runner.
        monkeypatch.setattr(profile, "active", lambda: profile.parse_profile(
            {"version": 1}, "t"))
        calls: list = []
        patch = _patch_file(tmp_path, SRC_DIFF)
        monkeypatch.setattr(verify_driver, "resolve_base_sha", lambda: BASE)
        monkeypatch.setattr(verify_driver, "image_exists", lambda tag: True)

        def fake_run(phase, image, **kw):
            calls.append((phase, kw))
            return 0, "ok"
        monkeypatch.setattr(verify_driver, "run_phase", fake_run)
        res = compile_preflight.run_command_for_patch(
            7, "a" * 40, patch, "npx vitest run src/app.test.ts")
        assert res["exit"] == 0 and res["cmd"] == "npx vitest run src/app.test.ts"
        phase, kw = calls[0]
        assert phase == "compile" and kw["test_cmd"] == "npx vitest run src/app.test.ts"
        assert kw["patch"] == patch

    def test_a_failing_test_run_is_a_verdict_never_a_base_fault(self, monkeypatch, tmp_path):
        # The base may lack the test file the patch adds, or fail it for the
        # reason the change fixes: neither is the base's fault.
        patch = _patch_file(tmp_path, SRC_DIFF)
        monkeypatch.setattr(verify_driver, "resolve_base_sha", lambda: BASE)
        monkeypatch.setattr(verify_driver, "image_exists", lambda tag: True)
        monkeypatch.setattr(verify_driver, "base_command_failure",
                            lambda *a: pytest.fail("re-ran a test command over the base"))
        calls: list = []

        def fake_run(phase, image, **kw):
            calls.append(kw)
            return 20, "No test files found, exiting with code 1"
        monkeypatch.setattr(verify_driver, "run_phase", fake_run)
        rec = compile_preflight.run_command_for_patch(7, "a" * 40, patch, "npx vitest run x",
                                                      runs_tests=True)
        assert [kw["runs_tests"] for kw in calls] == [True]
        assert rec["exit"] == 20 and "error" not in rec and "error_kind" not in rec
        assert "No test files found" in rec["error_excerpt"]

    def test_nothing_raises_into_the_caller(self, monkeypatch, tmp_path):
        patch = _patch_file(tmp_path, SRC_DIFF)
        monkeypatch.setattr(verify_driver, "resolve_base_sha",
                            lambda: (_ for _ in ()).throw(RuntimeError("no docker")))
        res = compile_preflight.run_command_for_patch(7, "a" * 40, patch, "x")
        assert "error" in res and "exit" not in res


class TestExitClassification:
    """Which container exits are verdicts on the change and which are the
    worker's own faults, recorded so the store alone names the cause."""

    def _run(self, configured, monkeypatch, tmp_path, exit_code, tail):
        from pipeline import compile_preflight, verify_driver
        patch = tmp_path / "p.patch"
        patch.write_text("diff --git a/x.ts b/x.ts\n--- a/x.ts\n+++ b/x.ts\n@@ -1 +1 @@\n-a\n+b\n")
        monkeypatch.setattr(verify_driver, "resolve_base_sha", lambda: "b" * 40)
        monkeypatch.setattr(verify_driver, "image_exists", lambda tag: True)
        monkeypatch.setattr(verify_driver, "run_phase", lambda *a, **k: (exit_code, tail))
        return compile_preflight.run_for_patch(1, "a" * 40, patch)

    def test_a_patch_conflict_keeps_the_applys_own_words(self, configured, monkeypatch, tmp_path):
        rec = self._run(configured, monkeypatch, tmp_path, 30, "error: patch failed: x.ts:1\n")
        assert rec["exit"] == 30 and "error" not in rec
        assert "patch failed" in rec["error_excerpt"]

    def test_an_unreadable_patch_is_the_workers_fault(self, configured, monkeypatch, tmp_path):
        rec = self._run(configured, monkeypatch, tmp_path, 40,
                        "patch mount does not match what the host wrote after 20 reads\n")
        assert rec["exit"] == 40
        assert "could not apply the patch" in rec["error"]
        assert "does not match" in rec["error"]

    def test_a_non_sentinel_exit_is_the_workers_fault(self, configured, monkeypatch, tmp_path):
        rec = self._run(configured, monkeypatch, tmp_path, 137, "Killed\n")
        assert "exited 137" in rec["error"]

    def test_a_build_failure_keeps_its_text(self, configured, monkeypatch, tmp_path):
        from pipeline import compile_preflight, verify_driver
        patch = tmp_path / "p.patch"
        patch.write_text("diff --git a/x.ts b/x.ts\n--- a/x.ts\n+++ b/x.ts\n@@ -1 +1 @@\n-a\n+b\n")
        monkeypatch.setattr(verify_driver, "resolve_base_sha", lambda: "b" * 40)
        monkeypatch.setattr(verify_driver, "image_exists", lambda tag: False)

        def boom(sha, *, tier):
            raise verify_driver.BuildFailure(
                "building pr-verify-base:x exited 1: ERR_PNPM_NO_OFFLINE_META  No offline metadata")
        monkeypatch.setattr(verify_driver, "build_base_image", boom)
        rec = compile_preflight.run_for_patch(1, "a" * 40, patch)
        assert rec["error"].startswith("BuildFailure: ")
        assert "ERR_PNPM_NO_OFFLINE_META" in rec["error"]


class TestBaseCompile:
    """A compile command the base itself cannot pass fails every PR the same
    way; the lane must read that as its own fault, not as compile verdicts."""

    def _setup(self, monkeypatch, tmp_path, exits):
        from pipeline import compile_preflight, verify_driver
        verify_driver._base_command_failures.clear()
        patch = tmp_path / "p.patch"
        patch.write_text("diff --git a/x.ts b/x.ts\n--- a/x.ts\n+++ b/x.ts\n@@ -1 +1 @@\n-a\n+b\n")
        calls: list[dict] = []
        seq = iter(exits)

        def fake_run(phase, image, **kw):
            calls.append(kw)
            return next(seq), "ERR_PNPM_RECURSIVE_RUN_FIRST_FAIL typecheck:rust cargo: not found\n"
        monkeypatch.setattr(verify_driver, "resolve_base_sha", lambda: "b" * 40)
        monkeypatch.setattr(verify_driver, "image_exists", lambda tag: True)
        monkeypatch.setattr(verify_driver, "run_phase", fake_run)
        return compile_preflight, patch, calls

    def test_a_base_that_fails_the_command_is_the_workers_fault(self, configured, monkeypatch, tmp_path):
        cp, patch, calls = self._setup(monkeypatch, tmp_path, [20, 20])
        rec = cp.run_for_patch(1, "a" * 40, patch)
        assert rec["exit"] == 20
        assert rec["error_kind"] == "base-compile"
        assert "fails on master itself" in rec["error"] or "itself, before this PR" in rec["error"]
        assert "cargo: not found" in rec["error"]
        assert calls[1].get("pristine") is True and "patch" not in calls[1]

    def test_a_base_fault_is_named_by_its_lane(self, configured, monkeypatch, tmp_path):
        cp, patch, calls = self._setup(monkeypatch, tmp_path, [20, 20])
        rec = cp.run_command_for_patch(1, "a" * 40, patch, "pnpm lint", lane="lint")
        assert rec["error_kind"] == "base-lint"
        assert "lint command fails on" in rec["error"]

    def test_a_base_that_passes_leaves_the_prs_failure_a_verdict(self, configured, monkeypatch, tmp_path):
        cp, patch, calls = self._setup(monkeypatch, tmp_path, [20, 0])
        rec = cp.run_for_patch(1, "a" * 40, patch)
        assert rec["exit"] == 20 and "error" not in rec
        assert "ERR_PNPM" in rec["error_excerpt"]

    def test_the_base_answer_is_remembered_per_image(self, configured, monkeypatch, tmp_path):
        cp, patch, calls = self._setup(monkeypatch, tmp_path, [20, 20, 20])
        cp.run_for_patch(1, "a" * 40, patch)
        rec = cp.run_for_patch(2, "c" * 40, patch)
        assert rec["error_kind"] == "base-compile"
        assert sum(1 for c in calls if c.get("pristine")) == 1

    def test_a_passing_pr_never_asks_about_the_base(self, configured, monkeypatch, tmp_path):
        cp, patch, calls = self._setup(monkeypatch, tmp_path, [0])
        cp.run_for_patch(1, "a" * 40, patch)
        assert len(calls) == 1
