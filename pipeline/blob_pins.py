"""Rewrite a repository's git-blob pin manifests in a worktree.

A repository may commit a JSON manifest mapping every file under some roots to
its git blob SHA-1, and fail CI when the manifest drifts from the tree. Any
change to a pinned file, an added file, or a merge of the base moves those
blobs. The profile's `autofix.blob_pins` names each manifest, and the host
recomputes it from the worktree with git alone: no repository code runs.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

from pipeline import profile
from pipeline.profile import BlobPins

GIT_TIMEOUT_SECONDS = 120
MAX_MANIFEST_BYTES = 4 * 1024 * 1024
# How a rewritten manifest is disclosed among an agent's changes.
RATIONALE = "The host recomputed these git-blob pins from the worktree's files."


def _git(worktree: Path, *args: str, stdin: str | None = None) -> str:
    return subprocess.run(["git", "-C", str(worktree), *args], input=stdin,
                          capture_output=True, text=True, check=True,
                          timeout=GIT_TIMEOUT_SECONDS).stdout


def refresh(worktree: str) -> list[str]:
    """The profile's manifests this rewrote: each one present in `worktree`
    whose pins differ from the worktree's files. Raises
    subprocess.SubprocessError or OSError when git cannot read the tree."""
    return [m for m, rewrote in _refresh_all(worktree) if rewrote]


def regenerated(worktree: str) -> list[str]:
    """Every profile manifest in `worktree` that, after a refresh, holds
    exactly the pins its files give, whether or not this call rewrote it."""
    return [m for m, _ in _refresh_all(worktree)]


def _refresh_all(worktree: str) -> list[tuple[str, bool]]:
    wt = Path(worktree)
    done = [(pin.manifest, _refresh_one(wt, pin))
            for pin in profile.active().autofix.blob_pins]
    return [(m, rewrote) for m, rewrote in done if rewrote is not None]


def _inside(wt: Path, path: Path) -> bool:
    """`path` is no symlink and resolves inside `wt`, so no directory link a
    contributor commits leads a read or a write out of the worktree."""
    return not path.is_symlink() and path.resolve().is_relative_to(wt.resolve())


def _refresh_one(wt: Path, pin: BlobPins) -> bool | None:
    """Whether the manifest was rewritten, or None when it is absent or holds
    no pin object."""
    path = wt / pin.manifest
    if (not _inside(wt, path) or not path.is_file()
            or path.stat().st_size > MAX_MANIFEST_BYTES):
        return None
    text = path.read_text()
    try:
        doc = json.loads(text)
    except ValueError:
        return None
    if not isinstance(doc, dict) or not isinstance(doc.get(pin.key), dict):
        return None
    listed = _git(wt, "ls-files", "-z", "--cached", "--others", "--exclude-standard",
                  "--", *pin.roots)
    # A symlink's own text is what git pins, so a linked file is left out
    # rather than read through.
    files = sorted({f for f in listed.split("\0") if f and "\n" not in f
                    and _inside(wt, wt / f) and (wt / f).is_file()})
    shas = _git(wt, "hash-object", "--no-filters", "--stdin-paths",
                stdin="".join(f + "\n" for f in files)).split() if files else []
    doc[pin.key] = dict(zip(files, shas, strict=True))
    out = json.dumps(doc, indent=2, ensure_ascii=False) + "\n"
    if out == text:
        return False
    path.write_text(out)
    return True
