"""Tests for the upstream fixes ``build firmware`` carries into the firmware checkout for an OTA
build (``openmv_ota.build.carry``), on real git trees."""

from __future__ import annotations

import signal
import subprocess
import threading
from pathlib import Path

import pytest

from openmv_ota.build import carry
from openmv_ota.build import firmware as fw
from openmv_ota.project.errors import ProjectError

_ID = ["-c", "user.name=t", "-c", "user.email=t@t"]


def _git(cwd, *args):
    return subprocess.run(["git", *_ID, "-C", str(cwd), *args], check=True,
                          capture_output=True, text=True).stdout


def _repo(path: Path, files: dict[str, str]) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q")
    for name, text in files.items():
        (path / name).write_text(text)
    _git(path, "add", "-A")
    _git(path, "commit", "-qm", "init")
    return path


def _patch(repo: Path, name: str, text: str, out: Path) -> Path:
    """A patch file turning ``name`` into ``text``; the tree is left as it was."""
    old = (repo / name).read_text()
    (repo / name).write_text(text)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(_git(repo, "diff"))
    (repo / name).write_text(old)
    return out


@pytest.fixture
def tree(tmp_path, monkeypatch):
    """A firmware checkout with a ``lib/micropython`` repo of its own, and a carry dir with one
    fix for each."""
    repo = _repo(tmp_path / "fw", {"main.c": "int main;\n"})
    mp = _repo(repo / "lib" / "micropython", {"sdio.c": "void sdio(void);\n"})
    cdir = tmp_path / "carry"
    _patch(mp, "sdio.c", "void sdio(void);\nvoid sdio_wait(void);\n", cdir / "micropython" / "1-sdio.patch")
    _patch(repo, "main.c", "int main;\nint hooks;\n", cdir / "openmv" / "2-hooks.patch")
    monkeypatch.setattr(carry, "CARRY_DIR", cdir)
    return repo, mp


def test_patches_lists_the_micropython_fixes_first():
    names = [(rel, f.parent.name) for rel, f in carry.patches()]
    assert names and all(rel == {"micropython": "lib/micropython", "openmv": "."}[sub]
                         for rel, sub in names)
    assert [sub for _, sub in names] == sorted(sub for _, sub in names)       # micropython first


def test_every_bundled_fix_names_the_files_it_changes(tmp_path):
    # from outside any repository: inside one, git only reads a patch's paths under the cwd
    for _rel, f in carry.patches():
        assert carry._touched(tmp_path, f), f.name


def test_a_missing_fix_is_applied_for_the_build_and_taken_out_after(tree):
    repo, mp = tree
    clean = _git(repo, "status", "--porcelain")               # the nested repo shows as lib/
    applied = carry.apply(repo)
    assert [f.name for _, f in applied] == ["1-sdio.patch", "2-hooks.patch"]
    assert "sdio_wait" in (mp / "sdio.c").read_text() and "hooks" in (repo / "main.c").read_text()
    carry.unapply(repo, applied)
    assert _git(repo, "status", "--porcelain") == clean and _git(mp, "status", "--porcelain") == ""


def test_a_fix_the_checkout_has_goes_quiet(tree):
    repo, mp = tree
    carry.apply(repo)
    _git(mp, "commit", "-qam", "upstream has it")             # the fork took the fix
    _git(repo, "checkout", "main.c")
    assert [f.name for _, f in carry.apply(repo)] == ["2-hooks.patch"]
    _git(repo, "checkout", "main.c")
    assert carry.restore(repo) == []                          # committed is not left over


def test_a_fix_for_files_the_checkout_lacks_is_not_its_to_carry(tree, capsys):
    repo, mp = tree
    (mp / "sdio.c").unlink()
    _git(mp, "commit", "-qam", "another port")
    assert [f.name for _, f in carry.apply(repo)] == ["2-hooks.patch"]
    assert capsys.readouterr().err == ""


def test_a_fix_that_no_longer_applies_is_skipped_with_a_warning(tree, capsys):
    repo, mp = tree
    (mp / "sdio.c").write_text("rewritten upstream\n")
    _git(mp, "commit", "-qam", "moved on")
    assert [f.name for _, f in carry.apply(repo)] == ["2-hooks.patch"]
    assert "1-sdio.patch neither applies" in capsys.readouterr().err


def test_restore_takes_out_what_an_interrupted_build_left(tree):
    repo, mp = tree
    clean = _git(repo, "status", "--porcelain")
    carry.apply(repo)                                         # ...and the build was killed
    assert sorted(carry.restore(repo)) == ["1-sdio.patch", "2-hooks.patch"]
    assert _git(repo, "status", "--porcelain") == clean and _git(mp, "status", "--porcelain") == ""


def test_the_build_restores_the_checkout_before_its_clean_check(monkeypatch, capsys, tmp_path):
    from types import SimpleNamespace
    monkeypatch.setattr(fw, "load_project",
                        lambda *a, **k: SimpleNamespace(firmware_path=tmp_path))
    monkeypatch.setattr(carry, "restore", lambda repo: ["1-sdio.patch"])
    fw._restore_carried(tmp_path, None)
    assert "an interrupted build left 1-sdio.patch applied" in capsys.readouterr().err

    def refuse(*a, **k):
        raise ProjectError("no such project")
    monkeypatch.setattr(fw, "load_project", refuse)
    fw._restore_carried(tmp_path, None)                       # the verified load reports it


def test_an_ota_build_carries_the_fixes_and_takes_them_out(make_project, monkeypatch):
    seen = []

    def make(repo, args):                                     # a build that leaves an image
        if "clean" not in args:
            target = next(a.split("=", 1)[1] for a in args if a.startswith("TARGET="))
            out = Path(repo) / "build" / target / "bin" / "firmware.bin"
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(b"FW")
    monkeypatch.setattr(fw, "_run_make", make)
    monkeypatch.setattr(fw, "_relink_text2", lambda *a: None)
    monkeypatch.setattr(carry, "apply", lambda repo: seen.append("apply") or [(".", Path("x"))])
    monkeypatch.setattr(carry, "unapply", lambda repo, applied: seen.append(("unapply", applied)))
    root, repo, _app = make_project(ota=True)
    try:
        fw.build_firmware(root, firmware=repo)
    except Exception:                                         # noqa: BLE001 - the stub isn't under test
        pass
    assert seen == ["apply", ("unapply", [(".", Path("x"))])]


def test_sigterm_unwinds_the_build_through_its_finally():
    before = signal.getsignal(signal.SIGTERM)
    with pytest.raises(SystemExit) as e, fw._sigterm_unwinds():
        signal.raise_signal(signal.SIGTERM)
    assert e.value.code == 128 + signal.SIGTERM
    assert signal.getsignal(signal.SIGTERM) is before

    ran = []

    def off_main():
        with fw._sigterm_unwinds():                           # signals are not a thread's to set
            ran.append(signal.getsignal(signal.SIGTERM) is before)
    t = threading.Thread(target=off_main)
    t.start()
    t.join()
    assert ran == [True]
