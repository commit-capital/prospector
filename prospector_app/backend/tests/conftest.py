"""Backend test fixtures: pin the review profile, reset the in-memory data
snapshot between tests, and provide a throwaway SQLite store."""
from __future__ import annotations

import tempfile
import time

import pytest



@pytest.fixture
def active_reviewers(monkeypatch):
    """Make exactly the given reviewer ids the ones seen on the repository today."""
    from pipeline import review_policy, storekit

    def pin(*ids: str) -> None:
        seen = {rid: {"last_observed_at": storekit.now(), "prs": 1} for rid in ids}
        monkeypatch.setattr(review_policy, "_load_seen", lambda: seen)
        review_policy.reset()
    return pin


@pytest.fixture(autouse=True)
def _greptile_profile(active_reviewers, monkeypatch):
    """These tests were written against the greptile deployment (Greptile columns,
    filters, checks): Greptile is the one reviewer seen, unless a test names others."""
    active_reviewers("greptile")
    monkeypatch.delenv("TRIAGE_REVIEW_THRESHOLD", raising=False)


@pytest.fixture(autouse=True)
def _cold_data_snapshot(monkeypatch):
    """Reset data's in-memory store snapshot and the held activity log before
    each test, so one test's
    monkeypatched store/overlay never leaks into the next via the module-level
    cache. A test that wants data populated loads it (monkeypatch _store + refresh,
    or monkeypatch data.prs/clusters directly)."""
    from prospector_app.backend import activity
    from prospector_app.backend import data
    from prospector_app.backend import issues
    from prospector_app.backend import service
    for attr, val in (("_prs", {}), ("_clusters", {}), ("_pr_to_clusters_idx", {}),
                      ("_pr_watermark", None), ("_clu_watermark", None),
                      ("_generation", 0), ("_loaded", False), ("_last_check", 0.0)):
        monkeypatch.setattr(data, attr, val)
    monkeypatch.setattr(activity, "_log", None)
    # The row cache and the issue->PR link index are keyed on the snapshot's
    # identity, so drop them with the snapshot — a monkeypatched corpus must never
    # serve another test's rows or links.
    monkeypatch.setattr(service, "_ROWS", None)
    monkeypatch.setattr(issues, "_pr_links_cache", None)
    yield
    # A freshen a test kicked onto a daemon thread publishes under _check_lock and
    # releases it last; let it finish so it never blocks the next test's cold load
    # or publishes into that test's snapshot.
    for _ in range(250):
        if not data._check_lock.locked():
            break
        time.sleep(0.02)


@pytest.fixture(autouse=True)
def _no_failed_reviews(monkeypatch):
    """Each test starts with no PR parked by a failed review."""
    from prospector_app.backend import verify_worker
    monkeypatch.setattr(verify_worker, "security_failed", verify_worker._SkipSet())
    monkeypatch.setattr(verify_worker, "design_failed", verify_worker._SkipSet())


@pytest.fixture(autouse=True)
def _no_merge_threat_rescan(monkeypatch):
    """Merge tests fake the store and the gate; the pre-merge threat rescan
    reads the real store, so it reads clean unless a test restores it
    (test_executor_merge.py)."""
    from prospector_app.backend import executor
    monkeypatch.setattr(executor, "_threat_rescan", lambda n: None)


@pytest.fixture(autouse=True)
def _no_live_ci_read(monkeypatch):
    """The merge pre-flight's live CI read reaches GitHub; it reads clear
    unless a test restores it (test_executor_merge.py)."""
    from prospector_app.backend import executor
    monkeypatch.setattr(executor, "_live_ci_block", lambda n, head: None)


@pytest.fixture(autouse=True)
def _no_handback(monkeypatch):
    """Hunted autofix endings park or refuse as they do with hand-backs off,
    and a hand-back's live read never reaches GitHub, unless a test turns them
    on (test_handback.py)."""
    from prospector_app.backend import handback
    monkeypatch.setenv("TRIAGE_FIX_HANDBACK", "off")
    monkeypatch.setattr(handback, "live_state", lambda n: None)


@pytest.fixture(autouse=True)
def _no_worker_log_tee(monkeypatch):
    """A lane's startup mirrors stdout to the worker log; under test that would
    wrap pytest's own capture stream for the rest of the session."""
    from prospector_app.backend import worker_log
    monkeypatch.setattr(worker_log, "install", lambda: None)


@pytest.fixture(autouse=True)
def _jobs_dir(monkeypatch, tmp_path):
    """Keep every test's job records, logs and exit files in its own directory,
    with an empty registry, so no test writes the checkout's job cache."""
    from prospector_app.backend import jobs
    monkeypatch.setattr(jobs, "JOBS_DIR", tmp_path / "jobs")
    monkeypatch.setattr(jobs, "JOBS", {})
    monkeypatch.setattr(jobs, "POLL_SECONDS", 0.01)
    from prospector_app.backend import worker_children
    monkeypatch.setattr(worker_children, "CHILDREN_DIR", tmp_path / "children")


@pytest.fixture
def temp_store(monkeypatch):
    """Point the shared store engine at a throwaway SQLite DB so activity/chat
    tests never touch the real store. Returns the URL; activity._engine() and
    chat._engine() resolve to this DB via settings.store_url()."""
    from pipeline import schema
    from pipeline import storekit
    url = f"sqlite:///{tempfile.mkdtemp()}/t.db"
    monkeypatch.setenv("TRIAGE_STORE_URL", url)
    storekit.get_engine(url)  # warm the cache
    schema.METADATA.create_all(storekit.get_engine(url))
    return url
