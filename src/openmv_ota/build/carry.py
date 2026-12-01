"""Fixes an OTA firmware needs that the firmware checkout does not have yet.

Each one is a single upstream change as a patch file under ``data/firmware_carry/``:
``micropython/`` patches apply to the checkout's ``lib/micropython``, ``openmv/`` ones to the
checkout itself. ``build firmware`` applies them for the OTA build only and reverses them after
it, so the checkout is left as the lock pins it -- nothing is committed, and the next build
applies them again.

A patch whose change the checkout already has (it reverse-applies) is skipped, so each one goes
quiet as openmv takes it -- delete it from this tool then. One that neither applies nor is there
is skipped with a warning: the checkout changed under it, and the change has to be re-made.

An OTA build that was killed with its patches applied leaves the checkout dirty, which the next
build's clean check would refuse; :func:`restore` reverses what such a build left first.
"""

from __future__ import annotations

import sys
from pathlib import Path

from openmv_ota.project.gitrepo import run_git

CARRY_DIR = Path(__file__).resolve().parent.parent / "data" / "firmware_carry"
_TARGETS = (("micropython", "lib/micropython"), ("openmv", "."))


def patches() -> list[tuple[str, Path]]:
    """``(checkout-relative directory, patch file)`` for every carried fix, in apply order."""
    out = []
    for sub, rel in _TARGETS:
        out += [(rel, f) for f in sorted((CARRY_DIR / sub).glob("*.patch"))]
    return out


# git runs as the project's git does (gitrepo.run_git): the checkout's own config names no
# program for it to run and no filter for it to pass files through.
def _apply(cwd: Path, patch: Path, *flags: str) -> bool:
    return run_git(cwd, "apply", *flags, str(patch), check=False) is not None


def _touched(cwd: Path, patch: Path) -> list[str]:
    """The files ``patch`` changes, relative to ``cwd``."""
    out = run_git(cwd, "apply", "--numstat", str(patch), check=False) or ""
    return [line.split("\t")[2] for line in out.splitlines() if line.count("\t") >= 2]


def _ours(cwd: Path, patch: Path) -> list[str]:
    """The files ``patch`` changes, when this checkout has every one of them; else empty (a
    checkout without them -- another port's tree, a test double -- has nothing to carry)."""
    files = _touched(cwd, patch)
    return files if files and all((cwd / f).is_file() for f in files) else []


def _modified(cwd: Path, files: list[str]) -> bool:
    """True when any of ``files`` differs from the checkout's HEAD."""
    return run_git(cwd, "diff", "--quiet", "HEAD", "--", *files, check=False) is None


def restore(repo: Path) -> list[str]:
    """Reverse the patches an interrupted build left applied: those whose change is in the
    working tree but not in HEAD. A fix the checkout has COMMITTED reverse-applies too, but
    its files match HEAD, so it is left alone. Returns the names of the patches reversed."""
    undone = []
    for rel, patch in reversed(patches()):
        cwd = repo / rel
        files = _ours(cwd, patch)
        if files and _apply(cwd, patch, "--check", "-R") and _modified(cwd, files):
            _apply(cwd, patch, "-R")
            undone.append(patch.name)
    return undone


def apply(repo: Path) -> list[tuple[str, Path]]:
    """Apply every carried fix the checkout lacks; returns what was applied, for
    :func:`unapply`."""
    applied = []
    for rel, patch in patches():
        cwd = repo / rel
        if not _ours(cwd, patch) or _apply(cwd, patch, "--check", "-R"):
            continue                                       # not its files, or it has it
        if _apply(cwd, patch, "--check") and _apply(cwd, patch):
            applied.append((rel, patch))
            continue
        print("warning: %s neither applies to the firmware checkout nor is in it; building "
              "without it" % patch.name, file=sys.stderr)
    return applied


def unapply(repo: Path, applied: list[tuple[str, Path]]) -> None:
    """Reverse what :func:`apply` applied, last first."""
    for rel, patch in reversed(applied):
        _apply(repo / rel, patch, "-R")
