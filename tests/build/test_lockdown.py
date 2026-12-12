"""The device lockdown's host-side wiring: the stub build's ``lockdown`` object
(:func:`stub.build_lockdown`), the overlay that pulls it into the FIRMWARE's link and the
``--wrap`` flags that redirect the firmware's calls to it (:func:`firmware._firmware_lockdown`),
and the post-build check that the wrappers really survived the link
(:func:`firmware._check_lockdown_links`). The object itself is C, built and proven on hardware.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from openmv_ota.build import firmware as fw
from openmv_ota.build import stub as stub_mod
from openmv_ota.build.errors import BuildError


def _lockdown_make(monkeypatch, *, produce=True):
    """make for the lockdown object: record the args, drop lockdown.o (or not: a port with no
    fuse read, nothing forced -- the target makes nothing)."""
    calls: list[dict] = []

    def fake(args):
        kv = dict(a.split("=", 1) for a in args if "=" in a)
        kv["args"] = list(args)
        calls.append(kv)
        if produce:
            Path(kv["BUILD"]).mkdir(parents=True)
            (Path(kv["BUILD"]) / "lockdown.o").write_bytes(b"\x7fELF lockdown")

    monkeypatch.setattr(stub_mod, "_run_make", fake)
    return calls


# --- stub.build_lockdown -----------------------------------------------------------------------

def test_build_lockdown_builds_the_object_with_the_stubs_make(make_project, monkeypatch, tmp_path):
    from openmv_ota.project.project import load_project
    calls = _lockdown_make(monkeypatch)
    root, repo, _app = make_project(ota=True)
    p = load_project(root, firmware=repo)
    out = stub_mod.build_lockdown(p, "OPENMV_N6", tmp_path / "lockdown.o", 3)
    assert out == tmp_path / "lockdown.o" and out.read_bytes() == b"\x7fELF lockdown"
    [c] = calls
    assert c["args"][-1] == "lockdown" and c["BOARD"] == "OPENMV_N6" and "-j3" in c["args"]
    assert "LOCKDOWN_FORCE=1" not in c["args"]           # [ota].lockdown off: the fuses decide
    assert not Path(c["KEYS_DIR"]).exists()                # its scratch is gone


def test_build_lockdown_forces_the_locked_behaviour_when_the_project_asks(make_project, monkeypatch, tmp_path):
    from openmv_ota.project.project import load_project
    calls = _lockdown_make(monkeypatch)
    root, repo, _app = make_project(ota=True)
    p = load_project(root, firmware=repo)
    monkeypatch.setattr(p.config, "lockdown", True)
    stub_mod.build_lockdown(p, "OPENMV_N6", tmp_path / "lockdown.o", 1)
    assert "LOCKDOWN_FORCE=1" in calls[0]["args"]


def test_build_lockdown_is_none_where_the_lockdown_does_not_apply(make_project, monkeypatch, tmp_path):
    """A port with no fuse read and nothing forced: the make target makes no object, and that is
    not an error -- the lockdown simply does not apply to that board."""
    from openmv_ota.project.project import ProjectPaths, load_project
    _lockdown_make(monkeypatch, produce=False)
    root, repo, _app = make_project(ota=True)
    p = load_project(root, firmware=repo)
    assert stub_mod.build_lockdown(p, "OPENMV_N6", tmp_path / "lockdown.o", 1) is None
    ProjectPaths(root).root_keys.unlink()
    with pytest.raises(BuildError, match="root_keys"):
        stub_mod.build_lockdown(p, "OPENMV_N6", tmp_path / "lockdown.o", 1)


# --- firmware._firmware_lockdown ---------------------------------------------------------------

def test_firmware_lockdown_pulls_the_object_into_the_firmware_link_only(make_project, monkeypatch, tmp_path):
    from openmv_ota.project.project import load_project
    root, repo, _app = make_project(ota=True)
    p = load_project(root, firmware=repo)
    overlay = tmp_path / "overlay"
    overlay.mkdir()
    (overlay / "board_config.h").write_text("#define OMV_X 1\n")
    tmp = tmp_path / "tmp"
    tmp.mkdir()

    def build(_p, name, dest, _jobs):
        dest.write_bytes(b"\x7fELF lockdown")
        return dest

    monkeypatch.setattr(stub_mod, "build_lockdown", build)
    wraps = fw._firmware_lockdown(p, repo, "OPENMV_N6", overlay, tmp, 1)
    assert wraps == list(stub_mod.LOCKDOWN_WRAPS)
    h = (overlay / "board_config.h").read_text()
    assert "INPUT(%s)" % (tmp / "lockdown.o").as_posix() in h
    # the firmware's linker script only: the bootloader's defines BOOTLOADER, and the script
    # includes this file more than once
    assert "#if defined(LINKER_SCRIPT) && !defined(BOOTLOADER) && !defined(OMV_OTA_LOCKDOWN)" in h
    assert "#define OMV_X 1" in h                          # the overlay's own content kept


def test_firmware_lockdown_is_nothing_where_it_does_not_apply(make_project, monkeypatch, tmp_path):
    from openmv_ota.project.project import load_project
    root, repo, _app = make_project(ota=True)
    p = load_project(root, firmware=repo)
    overlay = tmp_path / "overlay"
    overlay.mkdir()
    (overlay / "board_config.h").write_text("#define OMV_X 1\n")
    # a board with no boot stub: never asked
    monkeypatch.setattr(stub_mod, "build_lockdown",
                        lambda *a: pytest.fail("no stub, no lockdown"))
    assert fw._firmware_lockdown(p, repo, "OPENMV4", overlay, tmp_path, 1) == []
    # a stub board whose port cannot read its fuses (nothing forced): no object, nothing added
    monkeypatch.setattr(stub_mod, "build_lockdown", lambda *a: None)
    assert fw._firmware_lockdown(p, repo, "OPENMV_N6", overlay, tmp_path, 1) == []
    assert (overlay / "board_config.h").read_text() == "#define OMV_X 1\n"


# --- firmware._check_lockdown_links ------------------------------------------------------------

def test_check_lockdown_links_requires_every_wrapper_to_survive_the_link(tmp_path):
    wraps = list(stub_mod.LOCKDOWN_WRAPS)
    fw._check_lockdown_links(tmp_path, "OPENMV_N6", [])              # lockdown did not apply
    fw._check_lockdown_links(tmp_path, "OPENMV_N6", wraps)           # no ELF left: nothing to check
    bdir = tmp_path / "build" / "OPENMV_N6" / "bin"
    bdir.mkdir(parents=True)
    elf = bdir / "firmware.elf"
    elf.write_bytes(b"\x7fELF" + b"".join(b"\x00__wrap_%s" % w.encode() for w in wraps) + b"\x00")
    fw._check_lockdown_links(tmp_path, "OPENMV_N6", wraps)           # all four referenced + kept
    # a tree without the OMV_OTA_EXTRA_LDFLAGS hook: nothing referenced the wrappers, gc dropped
    # them -- a locked camera would keep its REPL
    elf.write_bytes(b"\x7fELF\x00__wrap_pyexec_friendly_repl\x00pyexec_raw_repl\x00")
    with pytest.raises(BuildError, match="device lockdown is not in the firmware's path.*__wrap_pyexec_raw_repl"):
        fw._check_lockdown_links(tmp_path, "OPENMV_N6", wraps)


def test_check_lockdown_links_reads_the_ae3s_hp_core_elf(tmp_path):
    wraps = list(stub_mod.LOCKDOWN_WRAPS)
    bdir = tmp_path / "build" / "OPENMV_AE3" / "bin"
    bdir.mkdir(parents=True)
    (bdir / "firmware_M55_HP.elf").write_bytes(
        b"\x7fELF" + b"".join(b"\x00__wrap_%s" % w.encode() for w in wraps))
    fw._check_lockdown_links(tmp_path, "OPENMV_AE3", wraps)
