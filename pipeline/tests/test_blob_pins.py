"""Rewriting a repository's git-blob pin manifests from a worktree."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from pipeline import blob_pins, profile

MANIFEST = "tests/inputs.json"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], check=True,
                          capture_output=True, text=True).stdout


def _blob(cwd: Path, path: str) -> str:
    return _git(cwd, "rev-parse", f"HEAD:{path}").strip()


@pytest.fixture
def pins(monkeypatch):
    pin = profile.BlobPins(manifest=MANIFEST, roots=("src", "package.json"))
    monkeypatch.setattr(profile, "active", lambda: profile.RepoProfile(
        autofix=profile.AutofixPolicy(blob_pins=(pin,))))


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A repo whose committed manifest pins src/ and package.json exactly."""
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "tests").mkdir()
    _git(repo, "init", "-b", "master")
    (repo / "src" / "a.ts").write_text("export const a = 1;\n")
    (repo / "src" / "b.ts").write_text("export const b = 2;\n")
    (repo / "package.json").write_text("{}\n")
    (repo / "README.md").write_text("unpinned\n")
    _git(repo, "add", ".")
    _git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init")
    doc = {"version": 1, "inputs": {p: _blob(repo, p)
                                    for p in ("package.json", "src/a.ts", "src/b.ts")}}
    (repo / MANIFEST).write_text(json.dumps(doc, indent=2) + "\n")
    return repo


def test_a_current_manifest_is_left_alone(repo, pins):
    before = (repo / MANIFEST).stat().st_mtime_ns
    assert blob_pins.refresh(str(repo)) == []
    assert (repo / MANIFEST).stat().st_mtime_ns == before


def test_changed_added_and_deleted_files_are_repinned(repo, pins):
    (repo / "src" / "a.ts").write_text("export const a = 3;\n")
    (repo / "src" / "c.json").write_text("{}\n")  # untracked, as an agent leaves it
    (repo / "src" / "b.ts").unlink()
    (repo / "README.md").write_text("still unpinned\n")

    assert blob_pins.refresh(str(repo)) == [MANIFEST]

    doc = json.loads((repo / MANIFEST).read_text())
    want = {p: _git(repo, "hash-object", p).strip()
            for p in ("package.json", "src/a.ts", "src/c.json")}
    assert doc == {"version": 1, "inputs": want}
    assert list(doc["inputs"]) == sorted(want)


def test_the_rewrite_keeps_the_manifests_own_format(repo, pins):
    # JSON.stringify(doc, null, 2) plus a newline, which a CI generator emits.
    (repo / "src" / "a.ts").write_text("changed\n")
    blob_pins.refresh(str(repo))
    text = (repo / MANIFEST).read_text()
    assert text == json.dumps(json.loads(text), indent=2) + "\n"
    assert text.startswith('{\n  "version": 1,\n  "inputs": {\n    "package.json": ')


def test_a_symlink_is_never_followed(repo, pins, tmp_path):
    secret = tmp_path / "secret"
    secret.write_text("outside the worktree\n")
    os.symlink(secret, repo / "src" / "link.ts")
    blob_pins.refresh(str(repo))
    assert "src/link.ts" not in json.loads((repo / MANIFEST).read_text())["inputs"]


@pytest.mark.parametrize("text", ["not json", "[]", '{"other": {}}'])
def test_a_manifest_without_the_pin_object_is_left_alone(repo, pins, text):
    (repo / MANIFEST).write_text(text)
    (repo / "src" / "a.ts").write_text("changed\n")
    assert blob_pins.refresh(str(repo)) == []
    assert (repo / MANIFEST).read_text() == text


def test_no_configured_manifest_reads_nothing(monkeypatch):
    monkeypatch.setattr(profile, "active", lambda: profile.RepoProfile())
    assert blob_pins.refresh("/nonexistent") == []


def test_a_linked_directory_never_leads_a_write_out_of_the_worktree(repo, pins, tmp_path):
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "inputs.json").write_text('{"inputs": {}}\n')
    (repo / MANIFEST).unlink()
    (repo / "tests").rmdir()
    os.symlink(outside, repo / "tests")
    assert blob_pins.refresh(str(repo)) == []
    assert (outside / "inputs.json").read_text() == '{"inputs": {}}\n'


def test_regenerated_names_a_current_manifest_too(repo, pins):
    assert blob_pins.refresh(str(repo)) == []
    assert blob_pins.regenerated(str(repo)) == [MANIFEST]
