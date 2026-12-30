"""Tests for ``openmv-ota build firmware`` (the make invocation is mocked -- no
ARM toolchain in CI)."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest

from openmv_ota.build import firmware as fw
from openmv_ota.build.errors import BuildError
from openmv_ota.project.errors import ProjectError
from tests import alif_toc


def _fake_make(artifacts):
    """A drop-in for ``fw._run_make`` that records calls and, on the build call
    (not ``clean``), drops ``artifacts`` (paths relative to ``build/<TARGET>``)."""
    calls: list[list[str]] = []

    def fake(repo, args):
        calls.append(list(args))
        target = next(a.split("=", 1)[1] for a in args if a.startswith("TARGET="))
        if "clean" in args:
            return
        bdir = Path(repo) / "build" / target
        for rel in artifacts:
            f = bdir / rel
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_bytes(b"FW")

    fake.calls = calls
    return fake


_COMMON_REL = "lib/micropython/extmod/mbedtls/mbedtls_config_common.h"
_PORT_REL = "lib/micropython/ports/stm32/mbedtls/mbedtls_config_port.h"


# --- PEM-enable: a patched COPY of the per-port mbedtls config (source untouched) -----

def _fake_fw(tmp_path, *, port="stm32", pem_in_common=False, port_cfg=True):
    repo = tmp_path / "fw"
    common = repo / _COMMON_REL
    common.parent.mkdir(parents=True)
    common.write_text("#define MBEDTLS_X509_USE_C\n"
                      + ("#define MBEDTLS_PEM_PARSE_C\n" if pem_in_common else ""))
    bd = repo / "boards" / "OPENMV_N6"
    bd.mkdir(parents=True)
    (bd / "board_config.mk").write_text("PORT=%s\n" % port)
    if port_cfg:
        pc = repo / "lib" / "micropython" / "ports" / port / "mbedtls"
        pc.mkdir(parents=True)
        (pc / "mbedtls_config_port.h").write_text(
            '#include <time.h>\n#include "extmod/mbedtls/mbedtls_config_common.h"\n#endif\n')
    return repo


def test_board_port_from_board_config_mk(tmp_path):
    repo = _fake_fw(tmp_path, port="alif")
    assert fw._board_port(repo, "OPENMV_N6") == "alif"
    assert fw._board_port(repo, "NOPE") is None        # no boards/NOPE/board_config.mk


def test_board_port_none_without_port_line(tmp_path):
    repo = tmp_path / "fw"
    (repo / "boards" / "B").mkdir(parents=True)
    (repo / "boards" / "B" / "board_config.mk").write_text("FOO=bar\n")
    assert fw._board_port(repo, "B") is None


def _capture_make(monkeypatch, headers):
    """A fake make that records the build args and, while the wrapper dir still exists,
    the generated mbedtls header the args point at."""
    seen = []

    def fake(repo_, args):
        seen.extend(args)
        for a in args:
            if a.startswith("MBEDTLS_CONFIG_FILE="):
                headers.append(Path(a.split("=", 1)[1].strip('\\"')).read_text())
        if "clean" not in args:
            target = next(a.split("=", 1)[1] for a in args if a.startswith("TARGET="))
            f = Path(repo_) / "build" / target / "bin" / "firmware.bin"
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_bytes(b"FW")
    monkeypatch.setattr(fw, "_run_make", fake)
    return seen


def test_an_ota_build_adds_the_mbedtls_speed_options_the_firmware_lacks(make_project, monkeypatch):
    """Without them an AE3 TLS handshake with verification took ~17 s and Cloudflare cut it
    off; an OTA build for a TLS-update board adds them through a wrapper header that
    includes the port's own config unchanged -- the firmware source is never touched."""
    root, repo, _app = make_project(ota=True)
    common = Path(repo) / _COMMON_REL
    before = common.read_text()
    headers = []
    seen = _capture_make(monkeypatch, headers)
    fw.build_firmware(root, firmware=repo, boards=["OPENMV_N6"])

    arg = [a for a in seen if a.startswith("MBEDTLS_CONFIG_FILE=")]
    assert len(arg) == 1 and arg[0].startswith('MBEDTLS_CONFIG_FILE=\\"')   # a C string literal
    (h,) = headers
    assert h.index('#include "mbedtls/mbedtls_config_port.h"') < h.index("#define MBEDTLS_HAVE_ASM")
    for d in fw._MBEDTLS_SPEED:
        assert "#ifndef %s\n#define %s\n#endif" % (d, d) in h
    assert common.read_text() == before             # firmware source untouched, as ever


def test_the_speed_options_fall_away_once_the_firmware_has_them(tmp_path):
    """Upstream took them: once the firmware's own config (common or port) defines every
    option, nothing is injected and the build is exactly the firmware's. One already there
    is just not repeated."""
    from types import SimpleNamespace
    proj = SimpleNamespace(board=lambda name: SimpleNamespace(role="main", mbedtls=True))
    repo = _fake_fw(tmp_path, port="alif")
    out = tmp_path / "wrap"
    out.mkdir()
    port_cfg = repo / "lib" / "micropython" / "ports" / "alif" / "mbedtls" / "mbedtls_config_port.h"
    port_cfg.write_text(port_cfg.read_text() + "#define MBEDTLS_ECP_NIST_OPTIM\n")
    arg = fw._mbedtls_speed_arg(proj, repo, "OPENMV_N6", out)
    h = (out / "mbedtls_config_openmv_ota.h").read_text()
    assert arg and "MBEDTLS_ECP_NIST_OPTIM" not in h and "MBEDTLS_HAVE_ASM" in h

    common = repo / _COMMON_REL
    common.write_text(common.read_text() + "  #define MBEDTLS_HAVE_ASM\n"
                      "#define MBEDTLS_ECP_DP_CURVE25519_ENABLED\n")
    assert fw._mbedtls_speed_arg(proj, repo, "OPENMV_N6", out) is None
    # a mention that is not a define (a comment, an #ifdef) does not count as having it
    common.write_text(common.read_text().replace("  #define MBEDTLS_HAVE_ASM", "// MBEDTLS_HAVE_ASM"))
    assert fw._mbedtls_speed_arg(proj, repo, "OPENMV_N6", out) is not None


def test_the_1792k_boards_get_the_speed_options_too(make_project, monkeypatch):
    """The Nicla, Portenta and Giga cannot carry the CA bundle, but they reach the same
    Cloudflare edge: without the options their handshake stalls past its cutoff just the same.
    Every main-role OTA board whose port builds mbedtls gets them."""
    root, repo, _app = make_project(ota=True, boards=("ARDUINO_NICLA_VISION",))
    monkeypatch.setattr(fw, "_copy_wifi_blobs", lambda *a: [])   # the fake tree has none
    monkeypatch.setattr(fw, "_relink_text2", lambda *a: None)    # the second region is not under test here
    headers = []
    seen = _capture_make(monkeypatch, headers)
    fw.build_firmware(root, firmware=repo)
    assert any(a.startswith("MBEDTLS_CONFIG_FILE=") for a in seen)
    (h,) = headers
    for d in fw._MBEDTLS_SPEED:
        assert "#define %s\n" % d in h


@pytest.mark.parametrize("board", [dict(role="coprocessor", mbedtls=True),
                                   dict(role="main", mbedtls=False)])
def test_no_speed_options_for_a_board_that_does_no_tls(tmp_path, board):
    """A coprocessor core never runs TLS, and a port built without mbedtls has nothing to
    speed up: both are left exactly as they build."""
    from types import SimpleNamespace
    proj = SimpleNamespace(board=lambda name: SimpleNamespace(**board))
    assert fw._mbedtls_speed_arg(proj, tmp_path, "OPENMV_AE3", tmp_path) is None


def test_build_firmware_non_ota(make_project, monkeypatch):
    fake = _fake_make(["bin/firmware.bin"])
    monkeypatch.setattr(fw, "_run_make", fake)
    root, repo, _app = make_project()
    results = fw.build_firmware(root, firmware=repo)
    assert len(results) == 1
    r = results[0]
    assert r.board == "OPENMV_N6" and r.ota is False and r.build_dir is None
    assert [o.name for o in r.outputs] == ["OPENMV_N6-firmware.bin"]
    assert r.outputs[0].read_bytes() == b"FW"
    # clean then build (default), build carries the TARGET + -j
    assert fake.calls[0] == ["TARGET=OPENMV_N6", "clean"]
    assert "TARGET=OPENMV_N6" in fake.calls[1] and any(a.startswith("-j") for a in fake.calls[1])
    assert not any(a.startswith("FROZEN_MANIFEST=") for a in fake.calls[1])


def test_build_firmware_collects_bootloader(make_project, monkeypatch):
    # the bootloader binary, when the port builds one, is collected for `flash bootloader`;
    # the AE3 also emits a padded TOC written alongside its bootloader
    fake = _fake_make(["bin/firmware.bin", "bin/bootloader.bin", "bin/firmware_pad.toc"])
    monkeypatch.setattr(fw, "_run_make", fake)
    root, repo, _app = make_project()
    names = [o.name for o in fw.build_firmware(root, firmware=repo)[0].outputs]
    assert "OPENMV_N6-bootloader.bin" in names
    assert "OPENMV_N6-firmware_pad.toc" in names


def test_wrapper_dir_is_a_fixed_path_in_the_build_tree_left_for_the_next_build(make_project, monkeypatch):
    """The objects' dependency files name the wrapper's board headers: a fresh temp dir per
    build left the second `--incremental` build on "No rule to make target"."""
    fake = _fake_make(["bin/firmware.bin"])
    monkeypatch.setattr(fw, "_run_make", fake)
    monkeypatch.setattr(fw, "_relink_text2", lambda *a: None)
    root, repo, _app = make_project(ota=True)
    (repo / ".git" / "info").mkdir(parents=True, exist_ok=True)
    (repo / ".git" / "info" / "exclude").write_text("build/\n")
    r = fw.build_firmware(root, firmware=repo)[0]
    wrapper = repo / "build" / ("openmv-ota-" + r.board)
    assert r.build_dir is None and (wrapper / "manifest.py").exists()        # kept without the flag
    (wrapper / "stale").write_text("from last time")
    r = fw.build_firmware(root, firmware=repo, incremental=True, keep_build_dir=True)[0]
    assert r.build_dir == wrapper and (wrapper / "manifest.py").exists()
    assert not (wrapper / "stale").exists()                                   # rewritten, same path
    assert all("FROZEN_MANIFEST=%s" % (wrapper / "manifest.py").as_posix() in c for c in fake.calls[1:])


def test_build_firmware_incremental_skips_clean(make_project, monkeypatch):
    fake = _fake_make(["bin/firmware.bin"])
    monkeypatch.setattr(fw, "_run_make", fake)
    root, repo, _app = make_project()
    fw.build_firmware(root, firmware=repo, incremental=True, jobs=4)
    assert len(fake.calls) == 1                       # no clean
    assert "-j4" in fake.calls[0]


def test_incremental_cleans_when_the_tools_own_inputs_changed(make_project, monkeypatch):
    """`--incremental` skips the clean -- unless the overlay, the frozen manifest or the
    injected modules differ from the last build of that target. make cannot see those
    (they live in a per-build temp dir), so an incremental build after a board stopped
    dropping a decoder kept objects compiled with the old imlib_config.h. The build
    records a digest of its inputs; a differing digest forces the clean, a matching one
    (or none at all, a tree from before the stamp) keeps the flag's word. `-j` is not an
    input."""
    fake = _fake_make(["bin/firmware.bin"])
    monkeypatch.setattr(fw, "_run_make", fake)
    root, repo, _app = make_project()
    # The real firmware tree ignores build/; the fixture's does not, and a second build would
    # otherwise find the first one's outputs as a dirty checkout. Exclude it outside the tree.
    (repo / ".git" / "info").mkdir(parents=True, exist_ok=True)
    (repo / ".git" / "info" / "exclude").write_text("build/\n")
    fw.build_firmware(root, firmware=repo, incremental=True, jobs=2)
    assert len(fake.calls) == 1, "no stamp yet: incremental means no clean"
    stamp = repo / "build" / "OPENMV_N6" / fw._INPUTS_STAMP
    recorded = stamp.read_text().strip()
    assert len(recorded) == 64

    fake.calls.clear()
    fw.build_firmware(root, firmware=repo, incremental=True, jobs=4)
    assert len(fake.calls) == 1, "same inputs, different -j: still no clean"
    assert stamp.read_text().strip() == recorded

    stamp.write_text("0" * 64 + "\n")                  # the last build had other inputs
    fake.calls.clear()
    fw.build_firmware(root, firmware=repo, incremental=True, jobs=4)
    assert len(fake.calls) == 2 and "clean" in fake.calls[0], "changed inputs force the clean"
    assert stamp.read_text().strip() == recorded, "the stamp is rewritten after the build"


def test_build_firmware_ignores_openmv_bin(make_project, monkeypatch):
    # The bootloader-combined openmv.bin is deliberately not collected; only
    # firmware.bin is. firmware.bin present -> openmv.bin alongside is ignored.
    fake = _fake_make(["bin/firmware.bin", "bin/openmv.bin"])
    monkeypatch.setattr(fw, "_run_make", fake)
    root, repo, _app = make_project()
    r = fw.build_firmware(root, firmware=repo)[0]
    assert [o.name for o in r.outputs] == ["OPENMV_N6-firmware.bin"]


def test_build_firmware_openmv_bin_only_is_no_image(make_project, monkeypatch):
    # openmv.bin without a firmware.bin counts as no firmware image at all.
    monkeypatch.setattr(fw, "_run_make", _fake_make(["bin/openmv.bin"]))
    root, repo, _app = make_project()
    with pytest.raises(BuildError, match="produced no image"):
        fw.build_firmware(root, firmware=repo)


def test_build_firmware_alif_per_core(make_project, monkeypatch):
    fake = _fake_make(["bin/firmware_M55_HP.bin", "bin/firmware_M55_HE.bin", "bin/firmware.toc"])
    monkeypatch.setattr(fw, "_run_make", fake)
    root, repo, _app = make_project(boards=("OPENMV_AE3",))
    r = fw.build_firmware(root, firmware=repo)[0]
    # both cores collected, the bootloader-written .toc ignored
    assert sorted(o.name for o in r.outputs) == ["OPENMV_AE3-firmware-M55_HE.bin", "OPENMV_AE3-firmware-M55_HP.bin"]


def test_a_board_without_a_network_freezes_no_network_recovery(make_project, monkeypatch):
    """The M4 has no network, so recovery (bring a network up, check in) can never run on it;
    freezing it there overflowed its FLASH_TEXT. The installer stays: the runtime installs
    with the frozen copy on a classic board."""
    fake = _fake_make(["bin/firmware.bin"])
    monkeypatch.setattr(fw, "_run_make", fake)
    root, repo, _app = make_project(boards=("OPENMV2",), ota=True)
    r = fw.build_firmware(root, firmware=repo, keep_build_dir=True)[0]
    manifest = (r.build_dir / "manifest.py").read_text()
    for mod in ("openmv_netcfg.py", "openmv_recovery.py"):
        assert mod not in manifest and not (r.build_dir / mod).exists()
    for mod in ("openmv_installer.py", "openmv_log.py", "openmv_rtc.py", "boot.py"):
        assert mod in manifest


def test_what_the_tool_writes_is_frozen_without_line_numbers(make_project, monkeypatch):
    """boot.py, the generated config, the installer, the keys' package and the device modules
    the project has no copy of are frozen at opt=3 (no line numbers: the M4 and the H7 ran out
    of FLASH_TEXT carrying them); the project's own copies are its code and are frozen as they
    are."""
    import re
    monkeypatch.setattr(fw, "_run_make", _fake_make(["bin/firmware.bin"]))
    root, repo, _app = make_project(ota=True)
    r = fw.build_firmware(root, firmware=repo, keep_build_dir=True)[0]
    lines = [ln for ln in (r.build_dir / "manifest.py").read_text().splitlines()
             if ln.startswith("freeze(")]
    opt = {re.search(r'"([^"]+)"(, opt=3)?\)$', ln).group(1): ln.endswith(", opt=3)")
           for ln in lines}
    for mod in ("boot.py", "_ota_config.py", "openmv_installer.py", "openmv_se/soft.py",
                "openmv_rtc.py", "openmv_netcfg.py", "openmv_recovery.py"):
        assert opt[mod], mod
    for mod in ("openmv_log.py", "openmv_wdt.py"):          # scaffolded: the project's copies
        assert opt[mod] is False, mod


def test_a_project_copy_of_a_tool_device_module_is_frozen_as_it_is(make_project, monkeypatch):
    """The clock, the settings parser and recovery are the tool's, at opt=3, until the project
    keeps its own copy of one: that copy is its code, and keeps its line numbers."""
    import re
    monkeypatch.setattr(fw, "_run_make", _fake_make(["bin/firmware.bin"]))
    root, repo, _app = make_project(ota=True)
    (root / "device" / "openmv_rtc.py").write_bytes(
        (Path(fw.__file__).parent / "device" / "openmv_rtc.py").read_bytes())
    r = fw.build_firmware(root, firmware=repo, keep_build_dir=True)[0]
    lines = [ln for ln in (r.build_dir / "manifest.py").read_text().splitlines()
             if ln.startswith("freeze(")]
    opt = {re.search(r'"([^"]+)"(, opt=3)?\)$', ln).group(1): ln.endswith(", opt=3)")
           for ln in lines}
    assert opt["openmv_rtc.py"] is False
    assert opt["openmv_recovery.py"]


def test_nothing_frozen_at_opt_3_relies_on_an_assert():
    """opt=3 drops every assert and turns __debug__ off: in the modules frozen that way, either
    would be a check that silently stops running."""
    import ast
    dev = Path(fw.__file__).parent / "device"
    files = [dev / "boot.py", dev / "openmv_ota" / "data" / "installer.py",
             dev / fw._SLOT_ENGINE_MODULE, *sorted((dev / "openmv_se").rglob("*.py")),
             *(dev / m for m in fw._FROZEN_DEVICE_MODULES)]      # the defaults, when the project has none
    for f in files:
        for node in ast.walk(ast.parse(f.read_text(encoding="utf-8"))):
            assert not isinstance(node, ast.Assert), "%s:%d" % (f.name, node.lineno)
            assert not (isinstance(node, ast.Name) and node.id == "__debug__"), f.name


def test_build_firmware_ota_injects_boot(make_project, monkeypatch):
    fake = _fake_make(["bin/firmware.bin"])
    monkeypatch.setattr(fw, "_run_make", fake)
    root, repo, _app = make_project(ota=True)
    r = fw.build_firmware(root, firmware=repo, keep_build_dir=True)[0]
    assert r.ota is True and r.build_dir is not None
    # FROZEN_MANIFEST was pointed at our wrapper
    frozen = [a for a in fake.calls[1] if a.startswith("FROZEN_MANIFEST=")]
    assert len(frozen) == 1 and frozen[0].endswith("manifest.py")
    # wrapper includes the board manifest + freezes BOTH boot.py and _ota_config.py
    manifest = (r.build_dir / "manifest.py").read_text()
    assert "include(" in manifest and "boards/OPENMV_N6/manifest.py" in manifest
    assert 'freeze(' in manifest and "boot.py" in manifest and "_ota_config.py" in manifest
    # RECOVERY must be in the FIRMWARE, not the romfs -- it runs precisely when the romfs is
    # gone. That includes the installer: the romfs copy is the OTA-updatable one, this is the
    # floor a bad update cannot erase.
    for mod in ("openmv_netcfg.py", "openmv_recovery.py", "openmv_installer.py"):
        assert mod in manifest, "%s is not frozen -- recovery could not run" % mod
        assert (r.build_dir / mod).exists()
    # ...and so are the camera's keys: recovery signs its check-ins and opens its updates
    # with them. Only the N6's own module (soft) is frozen, with its generated wiring.
    for mod in ("openmv_se/__init__.py", "openmv_se/soft.py", "openmv_se/board.py"):
        assert mod in manifest, "%s is not frozen -- recovery has no keys" % mod
        assert (r.build_dir / mod).exists()
    assert not (r.build_dir / "openmv_se" / "se050.py").exists()
    # ...and the frozen installer is byte-identical to the one the romfs ships, so a fix
    # cannot land on the normal path and miss the recovery one
    shipped = (Path(fw.__file__).parent / "device" / "openmv_ota" / "data" / "installer.py")
    assert (r.build_dir / "openmv_installer.py").read_bytes() == shipped.read_bytes()
    assert "openmv_log.py" in manifest and "openmv_wdt.py" in manifest  # logger + watchdog frozen
    # No --ca -> no frozen trust store: the public bundle is ~186 KB and freezing it overflows
    # FLASH_TEXT on every 1792 KB board, so it ships in the romfs instead.
    assert "openmv_ca.py" not in manifest
    # the real boot.py (not a placeholder) + the generated config + device modules are present
    assert "OtaBoot" in (r.build_dir / "boot.py").read_text()
    cfg = (r.build_dir / "_ota_config.py").read_text()
    assert "ROOT_KEYS" in cfg and "PARTITION_SIZE" in cfg
    assert "TRUSTED_KEYS" not in cfg                    # the camera trusts certificates, not a key table
    assert "PRODUCT_ID" in cfg
    assert "ENABLED" in (r.build_dir / "openmv_log.py").read_text()   # the project's copy
    assert "def relax(" in (r.build_dir / "openmv_wdt.py").read_text()


@pytest.mark.parametrize("link", ["build", "build/OPENMV_N6", "build/openmv-ota-OPENMV_N6",
                                  "modules/ecdsa_verify.c", "lib/micropython/mpy-cross/build",
                                  "build/OPENMV_N6/bin"])
def test_a_link_where_the_build_writes_in_the_firmware_tree_is_refused(make_project,
                                                                       monkeypatch, tmp_path,
                                                                       link):
    """The tree's build/ is git-ignored, so the clean check does not see a link there: the
    generated _ota_config.py, with the payload keys, and the frozen modules make compiles it
    into went wherever it pointed."""
    import shutil
    fake = _fake_make(["bin/firmware.bin"])
    monkeypatch.setattr(fw, "_run_make", fake)
    monkeypatch.setattr(fw, "_ensure_mpy_cross", lambda repo: None)
    root, repo, _app = make_project(ota=True)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    at = Path(repo) / link
    if at.is_dir():
        shutil.rmtree(at)
    at.parent.mkdir(parents=True, exist_ok=True)
    at.symlink_to(elsewhere)
    # the build's own guard: the clean check refuses most of these first (a link git does not
    # ignore is an untracked file), but not one inside the ignored build/
    from openmv_ota.project import project as proj
    monkeypatch.setattr(fw, "load_project", lambda project, firmware=None, verify=True:
                        proj.load_project(project, firmware, verify=False))
    with pytest.raises(BuildError, match="is a link"):
        fw.build_firmware(root, firmware=repo, boards=["OPENMV_N6"])
    assert list(elsewhere.iterdir()) == [] and fake.calls == []


def test_a_link_inside_the_ignored_build_dir_passes_the_clean_check_but_not_the_build(
        make_project, monkeypatch, tmp_path, git_cmd):
    from openmv_ota.project import project as proj
    monkeypatch.setattr(fw, "_run_make", _fake_make(["bin/firmware.bin"]))
    root, repo, _app = make_project(ota=True)
    with open(Path(repo) / ".gitignore", "a") as f:
        f.write("/build/\n")               # not the toolkit's own build/
    git_cmd(repo, "commit", "-qam", "ignore build output")
    proj.sync_project(root, firmware=repo, install_sdk=False, allow_dirty=False,
                      sdk_home_override=proj._local_sdk_home(proj.ProjectPaths(root)),
                      now="2026-01-01T00:00:00Z")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (Path(repo) / "build").mkdir(exist_ok=True)
    (Path(repo) / "build" / "openmv-ota-OPENMV_N6").symlink_to(elsewhere)
    assert proj.verify_locked(root, firmware=repo) == []
    with pytest.raises(BuildError, match="is a link"):
        fw.build_firmware(root, firmware=repo, boards=["OPENMV_N6"])
    assert list(elsewhere.iterdir()) == []


def test_build_firmware_log_falls_back_to_default(make_project, monkeypatch):
    # An OTA project missing its device/openmv_log.py still freezes a logger -- the bundled default.
    monkeypatch.setattr(fw, "_run_make", _fake_make(["bin/firmware.bin"]))
    root, repo, _app = make_project(ota=True)
    (Path(root) / "device" / "openmv_log.py").unlink()
    r = fw.build_firmware(root, firmware=repo, keep_build_dir=True)[0]
    assert "ENABLED" in (r.build_dir / "openmv_log.py").read_text()


def test_ota_config_values(make_project, monkeypatch):
    monkeypatch.setattr(fw, "_run_make", _fake_make(["bin/firmware.bin"]))
    root, repo, _app = make_project(ota=True)
    r = fw.build_firmware(root, firmware=repo, keep_build_dir=True)[0]
    ns = {}
    exec((r.build_dir / "_ota_config.py").read_text(), ns)  # noqa: S102 (generated code)
    assert ns["PARTITION_SIZE"] > 0 and 0 < ns["FRONT_SIZE"] < ns["PARTITION_SIZE"]
    assert ns["CONTROL_BLOCK"] == 4096
    assert ns["MODE"] == "ab"                      # the N6 has room for two slots
    assert ns["MAX_ATTEMPTS"] == 3                 # the trial budget boot.py enforces
    assert isinstance(ns["PRODUCT_ID"], int) and ns["PRODUCT_ID"] != 0   # OTA pins it
    assert isinstance(ns["PLATFORM_VERSION"], int)
    assert "TRUSTED_KEYS" not in ns                   # no key table: every key arrives certified
    roots = ns["ROOT_KEYS"]                           # what boot.py and the installer chain a cert to
    assert set(roots) == {0, 1} and all(len(p) == 65 and p[0] == 0x04 for p in roots.values())
    assert ns["STUB_RECORD_ADDR"] == 0x703FF000       # the N6 stub's install record sector


def test_ota_config_carries_the_payload_keys_and_the_romfs_does_not(make_project, monkeypatch):
    """The payload key is SECRET, unlike the trusted set beside it. It is baked into
    the firmware and deliberately not into the romfs -- the romfs is the thing being
    downloaded, so a key inside it would be a key anyone who can reach the artifact
    already has."""
    import os

    from openmv_ota.project import payload_keys as pk
    from openmv_ota.project.project import ProjectPaths

    monkeypatch.setattr(fw, "_run_make", _fake_make(["bin/firmware.bin"]))
    root, repo, _app = make_project(ota=True)
    r = fw.build_firmware(root, firmware=repo, keep_build_dir=True)[0]
    ns = {}
    exec((r.build_dir / "_ota_config.py").read_text(), ns)  # noqa: S102 (generated code)

    mine = pk.read(ProjectPaths(root).private_keys_dir, os.environ["OPENMV_OTA_KEY_PASSPHRASE"])
    assert ns["PAYLOAD_KEYS"] == mine["OPENMV_N6"]        # this board's, not another board's
    assert all(len(k) == 32 for k in ns["PAYLOAD_KEYS"].values())


def test_a_board_added_after_the_project_was_created_gets_a_payload_key(make_project, monkeypatch):
    """Adding a board is an ordinary edit, not a key ceremony."""
    import os

    from openmv_ota.project import payload_keys as pk
    from openmv_ota.project.project import ProjectPaths

    monkeypatch.setattr(fw, "_run_make", _fake_make(["bin/firmware.bin"]))
    root, repo, _app = make_project(ota=True)
    private = ProjectPaths(root).private_keys_dir
    phrase = os.environ["OPENMV_OTA_KEY_PASSPHRASE"]
    keys = pk.read(private, phrase)
    del keys["OPENMV_N6"]                                  # as if the board were added later
    keys["OPENMV_AE3"] = {1: b"k" * 32}
    pk.write(private, keys, phrase)

    r = fw.build_firmware(root, firmware=repo, keep_build_dir=True)[0]
    ns = {}
    exec((r.build_dir / "_ota_config.py").read_text(), ns)  # noqa: S102
    assert ns["PAYLOAD_KEYS"] == pk.read(private, phrase)["OPENMV_N6"]
    assert ns["PAYLOAD_KEYS"] != {1: b"k" * 32}            # its own key, not the other board's


def test_a_non_ota_project_needs_no_payload_keys_and_no_passphrase(make_project, monkeypatch):
    """A plain firmware build has nothing to decrypt, so it must not start asking for
    a passphrase to unlock keys that were never minted."""
    monkeypatch.delenv("OPENMV_OTA_KEY_PASSPHRASE", raising=False)
    monkeypatch.setattr(fw, "_run_make", _fake_make(["bin/firmware.bin"]))
    root, repo, _app = make_project(ota=False)
    r = fw.build_firmware(root, firmware=repo, keep_build_dir=True)[0]
    assert r.ota is False and r.build_dir is None


def test_a_build_without_the_payload_keys_says_what_is_missing(make_project, monkeypatch):
    """The file is the fleet's ability to receive updates. A build that cannot find it
    stops and says so, rather than quietly producing firmware that can decrypt nothing."""
    from openmv_ota.project import payload_keys as pk
    from openmv_ota.project.project import ProjectPaths

    monkeypatch.setattr(fw, "_run_make", _fake_make(["bin/firmware.bin"]))
    root, repo, _app = make_project(ota=True)
    pk.path_for(ProjectPaths(root).private_keys_dir).unlink()
    with pytest.raises(BuildError, match="Restore them with"):
        fw.build_firmware(root, firmware=repo)


def test_ota_config_carries_no_signing_keys(make_project, monkeypatch):
    """Revoking a signing key is no longer a firmware matter: the camera never held the key.
    It trusts certificates chained to ROOT_KEYS, and a retired key is a raised epoch."""
    from openmv_ota.ota.keys import read_trusted_keys, write_trusted_keys
    from openmv_ota.project.project import ProjectPaths

    monkeypatch.setattr(fw, "_run_make", _fake_make(["bin/firmware.bin"]))
    root, repo, _app = make_project(ota=True)
    tk = ProjectPaths(root).trusted_keys
    keys = read_trusted_keys(tk)
    next(k for k in keys if k.role == "ota").revoked = True   # the key that rotates; the factory
    write_trusted_keys(tk, keys)                                 # key still seals the stub

    r = fw.build_firmware(root, firmware=repo, keep_build_dir=True)[0]
    ns = {}
    text = (r.build_dir / "_ota_config.py").read_text()
    exec(text, ns)  # noqa: S102
    assert "TRUSTED_KEYS" not in ns and "TRUSTED_KEYS" not in text
    for k in keys:
        assert bytes.fromhex(k.pubkey) not in ns["ROOT_KEYS"].values()


def test_build_firmware_ota_wrapper_lives_under_the_firmware_build_dir(make_project, monkeypatch):
    captured = {}
    real_writer = fw._write_wrapper_manifest

    def spy(p, repo, name, payload_keys):
        d = real_writer(p, repo, name, payload_keys)
        captured["dir"] = d
        return d

    monkeypatch.setattr(fw, "_write_wrapper_manifest", spy)
    monkeypatch.setattr(fw, "_run_make", _fake_make(["bin/firmware.bin"]))
    root, repo, _app = make_project(ota=True)
    fw.build_firmware(root, firmware=repo)
    assert captured["dir"].parent == repo / "build"          # in the tree make's .d files point at
    assert captured["dir"].exists()                          # and still there for --incremental


def test_install_verify_module_drops_and_is_idempotent(tmp_path):
    repo = tmp_path / "fw"
    repo.mkdir()
    dst = fw._install_verify_module(repo)
    assert dst == repo / "modules" / "ecdsa_verify.c" and dst.exists()
    assert "mbedtls_ecdsa_verify" in dst.read_text()
    assert fw._install_verify_module(repo) is None   # already present -> not clobbered


def test_build_firmware_ota_compiles_then_removes_c_module(make_project, monkeypatch):
    root, repo, _app = make_project(ota=True)
    cmod = repo / "modules" / "ecdsa_verify.c"
    seen = {}

    def make_spy(rp, args):
        if "clean" not in args:                       # the build call
            seen["present"] = cmod.exists()           # module was dropped in before build
            f = repo / "build" / "OPENMV_N6" / "bin" / "firmware.bin"
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_bytes(b"FW")

    monkeypatch.setattr(fw, "_run_make", make_spy)
    fw.build_firmware(root, firmware=repo)
    assert seen.get("present") is True                # auto-compiled during the build
    assert not cmod.exists()                          # removed afterwards (tree restored)


def test_build_firmware_non_ota_no_c_module(make_project, monkeypatch):
    monkeypatch.setattr(fw, "_run_make", _fake_make(["bin/firmware.bin"]))
    root, repo, _app = make_project()                 # non-OTA: no module, no config
    fw.build_firmware(root, firmware=repo)
    assert not (repo / "modules" / "ecdsa_verify.c").exists()


def test_build_firmware_no_image_errors(make_project, monkeypatch):
    monkeypatch.setattr(fw, "_run_make", _fake_make([]))  # build produces nothing
    root, repo, _app = make_project()
    with pytest.raises(BuildError, match="produced no image"):
        fw.build_firmware(root, firmware=repo)


def test_build_firmware_no_matching_boards(make_project, monkeypatch):
    monkeypatch.setattr(fw, "_run_make", _fake_make(["bin/firmware.bin"]))
    root, repo, _app = make_project()
    with pytest.raises(BuildError, match="no matching boards"):
        fw.build_firmware(root, firmware=repo, boards=["OPENMV_AE3"])


def test_build_firmware_refuses_on_drift(make_project, git_cmd, monkeypatch):
    monkeypatch.setattr(fw, "_run_make", _fake_make(["bin/firmware.bin"]))
    root, repo, _app = make_project()
    (repo / "newfile.txt").write_text("x")
    git_cmd(repo, "add", "-A")
    git_cmd(repo, "commit", "-q", "-m", "drift")
    with pytest.raises(BuildError, match="refusing to proceed"):
        fw.build_firmware(root, firmware=repo)


def _mpy_cross_dir(repo: Path) -> Path:
    d = repo / "lib" / "micropython" / "mpy-cross"
    d.mkdir(parents=True)
    return d


def test_ensure_mpy_cross_absent_is_noop(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: calls.append(a))
    fw._ensure_mpy_cross(tmp_path)            # no lib/micropython/mpy-cross tree
    assert calls == []


def test_ensure_mpy_cross_already_built_is_noop(tmp_path, monkeypatch):
    built = _mpy_cross_dir(tmp_path) / "build" / "mpy-cross"
    built.parent.mkdir()
    built.write_text("binary")
    calls = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: calls.append(a))
    fw._ensure_mpy_cross(tmp_path)
    assert calls == []


def test_ensure_mpy_cross_builds_with_clean_env(tmp_path, monkeypatch):
    d = _mpy_cross_dir(tmp_path)
    monkeypatch.setenv("CFLAGS", "-mcpu=cortex-m7 -mthumb")  # the leak we must drop
    monkeypatch.setenv("CXXFLAGS", "-mthumb")
    seen = {}
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: seen.update(cmd=cmd, kw=kw))
    fw._ensure_mpy_cross(tmp_path)
    assert seen["cmd"] == [fw.MAKE, "-C", str(d)] and seen["kw"]["check"] is True
    env = seen["kw"]["env"]
    assert "CFLAGS" not in env and "CXXFLAGS" not in env   # compiler flags stripped
    assert "PATH" in env                                   # the rest of the env kept


def test_ensure_mpy_cross_make_not_found(tmp_path, monkeypatch):
    _mpy_cross_dir(tmp_path)

    def boom(*a, **k):
        raise FileNotFoundError

    monkeypatch.setattr(subprocess, "run", boom)
    with pytest.raises(BuildError, match="make not found"):
        fw._ensure_mpy_cross(tmp_path)


def test_ensure_mpy_cross_build_failure(tmp_path, monkeypatch):
    _mpy_cross_dir(tmp_path)

    def boom(*a, **k):
        raise subprocess.CalledProcessError(2, ["make"])

    monkeypatch.setattr(subprocess, "run", boom)
    with pytest.raises(BuildError, match="mpy-cross build failed"):
        fw._ensure_mpy_cross(tmp_path)


def test_run_make_success(tmp_path, monkeypatch):
    seen = {}
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: seen.update(cmd=cmd, kw=kw))
    fw._run_make(tmp_path, ["TARGET=X", "clean"])
    assert seen["cmd"] == ["make", "TARGET=X", "clean"] and seen["kw"]["check"] is True


def test_run_make_not_found(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise FileNotFoundError

    monkeypatch.setattr(subprocess, "run", boom)
    with pytest.raises(BuildError, match="make not found"):
        fw._run_make(tmp_path, ["TARGET=X"])


def test_run_make_failed(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise subprocess.CalledProcessError(2, ["make"])

    monkeypatch.setattr(subprocess, "run", boom)
    with pytest.raises(BuildError, match="firmware build failed"):
        fw._run_make(tmp_path, ["TARGET=X"])


def test_the_sdk_gcc_leads_path_only_while_make_runs(tmp_path, monkeypatch):
    """The tree's toolchain check runs ``$(shell arm-none-eabi-gcc -dumpversion)`` on the
    host's PATH (make 4.3 keeps its own exported PATH from ``$(shell)``): the SDK's gcc goes
    first for the duration of the make calls, and PATH is what it was afterwards."""
    gcc = tmp_path / "sdk" / "gcc" / "bin"
    gcc.mkdir(parents=True)
    monkeypatch.setenv("PATH", "/usr/bin")
    with fw._sdk_gcc_first(tmp_path / "sdk"):
        assert os.environ["PATH"] == "%s%s/usr/bin" % (gcc, os.pathsep)
    assert os.environ["PATH"] == "/usr/bin"
    # a host without a PATH at all gets one for the build and none after
    monkeypatch.delenv("PATH")
    with fw._sdk_gcc_first(tmp_path / "sdk"):
        assert os.environ["PATH"] == "%s%s" % (gcc, os.pathsep)
    assert "PATH" not in os.environ


@pytest.mark.parametrize("sdk_home", [None, "no-such-sdk", "sdk-without-gcc"])
def test_no_sdk_gcc_leaves_path_alone(tmp_path, monkeypatch, sdk_home):
    if sdk_home == "sdk-without-gcc":
        (tmp_path / sdk_home / "python").mkdir(parents=True)
    monkeypatch.setenv("PATH", "/usr/bin")
    with fw._sdk_gcc_first(None if sdk_home is None else tmp_path / sdk_home):
        assert os.environ["PATH"] == "/usr/bin"
    assert fw._sdk_gcc_bin(None if sdk_home is None else tmp_path / sdk_home) is None


def test_build_firmware_runs_make_with_the_sdk_gcc_first(make_project, monkeypatch):
    seen: list[str] = []
    inner = _fake_make(["bin/firmware.bin"])

    def spy(repo, args):
        seen.append(os.environ["PATH"])
        inner(repo, args)

    monkeypatch.setattr(fw, "_run_make", spy)
    root, repo, _app = make_project()
    sdk_home = fw.load_project(root).sdk_home
    gcc = Path(sdk_home) / "gcc" / "bin"
    gcc.mkdir(parents=True)
    before = os.environ["PATH"]
    fw.build_firmware(root, firmware=repo)
    assert len(seen) == 2 and all(p.startswith(str(gcc) + os.pathsep) for p in seen)
    assert os.environ["PATH"] == before


def test_copy_wifi_blobs_for_arduino(tmp_path):
    # an Arduino board's CYW4343 blobs are copied out of the firmware tree, version-matched
    wdir = tmp_path / "repo" / "drivers" / "cyw4343" / "firmware"
    wdir.mkdir(parents=True)
    (wdir / "cyw4343_7_45_98_102.bin").write_bytes(b"WIFI")
    (wdir / "cyw4343_btfw.bin").write_bytes(b"BT")
    out = tmp_path / "out"
    out.mkdir()
    copied = fw._copy_wifi_blobs(tmp_path / "repo", "ARDUINO_PORTENTA_H7", out)
    assert [p.name for p in copied] == ["cyw4343_7_45_98_102.bin", "cyw4343_btfw.bin"]
    assert (out / "cyw4343_btfw.bin").read_bytes() == b"BT"


def test_copy_wifi_blobs_noop_for_non_arduino(tmp_path):
    assert fw._copy_wifi_blobs(tmp_path, "OPENMV4", tmp_path) == []


def test_copy_wifi_blobs_missing_blob_raises(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    with pytest.raises(BuildError, match="not found in the firmware tree"):
        fw._copy_wifi_blobs(tmp_path / "repo", "ARDUINO_PORTENTA_H7", out)


# --- the clock floor stamped into _ota_config -------------------------------

def test_build_time_is_the_locks_timestamp_not_the_wall_clock():
    # taken from the lock so a build stays reproducible: same lock, same firmware
    from openmv_ota.build.firmware import _build_time
    lock = type("L", (), {"generated_at": "2026-01-01T00:00:00Z"})()
    assert _build_time(type("P", (), {"lock": lock})()) == 1767225600


def test_build_time_is_zero_when_the_lock_has_no_usable_stamp():
    # no floor is better than a wrong one -- openmv_rtc then reports the clock
    # untrusted rather than trusting a floor it doesn't have
    from openmv_ota.build.firmware import _build_time
    for stamp in ("", "not-a-date", None):
        lock = type("L", (), {"generated_at": stamp})()
        assert _build_time(type("P", (), {"lock": lock})()) == 0


# --- v2: mode + recovery config stamped into _ota_config ---------------------------------

class _FakeCfg:
    def __init__(self, ca="", server_url="", single_image=False):
        self.ca, self.server_url, self.single_image = ca, server_url, single_image


class _FakeProj:
    def __init__(self, root, **kw):
        self.root, self.config = root, _FakeCfg(**kw)


class _FakeTarget:
    def __init__(self, name="OPENMV_N6", recovery_ca_bundle=False, tls_verify=True):
        self.name, self.recovery_ca_bundle = name, recovery_ca_bundle
        self.tls_verify = tls_verify


def test_recovery_ca_empty_freezes_the_project_bundle_on_a_board_with_room(tmp_path):
    """Most servers sit behind a public CA, so 'unset' has to be a first-class answer -- and it
    must yield REAL anchors: recovery runs when the romfs copy of the bundle is gone, so an
    empty CA_PEM would leave TLS with nothing to verify against, retrying forever. On a board
    flagged recovery_ca_bundle the scaffold's own bundle is frozen in."""
    from openmv_ota.build.firmware import _recovery_ca

    certs = tmp_path / "certs"
    certs.mkdir()
    (certs / "ca.pem").write_bytes(b"-----BEGIN CERTIFICATE-----\nbundle\n-----END CERTIFICATE-----\n")
    big = _FakeTarget(recovery_ca_bundle=True)
    assert _recovery_ca(_FakeProj(tmp_path), big).startswith(b"-----BEGIN")
    assert _recovery_ca(_FakeProj(tmp_path, ca="   "), big).startswith(b"-----BEGIN")


def test_recovery_ca_empty_on_a_board_without_room_fails_the_build_loudly(tmp_path):
    """A 1792 KB board cannot link the ~186 KB bundle (measured: H7 Plus 106.85%, PureThermal
    104.57%, Nicla 101.56%), and shipping recovery with no anchors instead would strand every
    device it recovers -- so the build refuses and says what to set."""
    from openmv_ota.build.errors import BuildError
    from openmv_ota.build.firmware import _recovery_ca

    with pytest.raises(BuildError, match=r"cannot hold the public CA bundle") as e:
        _recovery_ca(_FakeProj(tmp_path), _FakeTarget(name="OPENMV4P"))
    assert "openmv-cloud-roots.pem" in str(e.value)   # says where the hosted roots are


def test_recovery_ca_missing_project_bundle_fails_the_build_loudly(tmp_path):
    """A flagged board with the scaffold bundle deleted must not fall back to empty anchors."""
    from openmv_ota.build.errors import BuildError
    from openmv_ota.build.firmware import _recovery_ca

    with pytest.raises(BuildError, match=r"CA bundle .* is not readable"):
        _recovery_ca(_FakeProj(tmp_path), _FakeTarget(recovery_ca_bundle=True))


def test_recovery_ca_is_read_at_BUILD_time_not_looked_up_on_device(tmp_path):
    """The device must never have to find this file: recovery runs precisely when the
    filesystem that would hold it is gone. So the bytes go into the firmware image."""
    from openmv_ota.build.firmware import _recovery_ca

    (tmp_path / "certs").mkdir()
    (tmp_path / "certs" / "root.pem").write_bytes(b"-----BEGIN CERTIFICATE-----\nxx\n-----END CERTIFICATE-----\n")
    got = _recovery_ca(_FakeProj(tmp_path, ca="certs/root.pem"), _FakeTarget())
    assert got.startswith(b"-----BEGIN")


def test_the_firmware_freezes_a_bundles_certificates_and_not_its_text(tmp_path):
    """mbedtls reads only the BEGIN CERTIFICATE blocks, so the text around them is not frozen:
    the hosted cloud's roots carry 1.9 KB of names and fingerprints, and the OpenMV Cam H7 Plus
    overflowed by 796 bytes with them (2026-12-29). The certificates go in as written, and a
    file whose certificate never ends is no bundle."""
    from openmv_ota.build.errors import BuildError
    from openmv_ota.build.firmware import CLOUD_ROOTS, _recovery_ca

    (tmp_path / "certs").mkdir()
    pem = tmp_path / "certs" / "root.pem"
    a = b"-----BEGIN CERTIFICATE-----\r\nMIIa\r\nAQAB\r\n-----END CERTIFICATE-----"
    b = b"-----BEGIN CERTIFICATE-----\nMIIb\n-----END CERTIFICATE-----"
    pem.write_bytes(b"# Anchors for the hosted OpenMV Cloud\n\n# CN=A\n# sha256 00\n" + a
                    + b"\n\n# CN=B\nGTS Root R1\n===========\n" + b + b"\ntrailing text\n")
    proj = _FakeProj(tmp_path, ca="certs/root.pem")
    assert _recovery_ca(proj, _FakeTarget()) == a + b"\n" + b + b"\n"

    pem.write_bytes(CLOUD_ROOTS.read_bytes())
    got = _recovery_ca(proj, _FakeTarget())
    assert got.count(b"-----BEGIN CERTIFICATE-----") == 11 and b"#" not in got
    assert len(CLOUD_ROOTS.read_bytes()) - len(got) > 1900

    pem.write_bytes(b"-----BEGIN CERTIFICATE-----\nMIIa\n")
    with pytest.raises(BuildError, match="does not look like a PEM certificate bundle"):
        _recovery_ca(proj, _FakeTarget())


def test_an_unreadable_ca_fails_the_build_loudly(tmp_path):
    """Silently shipping firmware with no trust anchor would strand every device it recovers:
    it would reach the server and refuse the certificate, with nothing to say why."""
    from openmv_ota.build.errors import BuildError
    from openmv_ota.build.firmware import _recovery_ca

    with pytest.raises(BuildError, match="not readable"):
        _recovery_ca(_FakeProj(tmp_path, ca="certs/missing.pem"), _FakeTarget())


def test_an_unverified_board_without_ca_freezes_no_anchors_and_stamps_false(tmp_path):
    """The M4/M7/H7 (tls_verify false) with [ota].ca unset: an EMPTY CA_PEM -- not the bundle,
    not a refusal -- and TLS_VERIFY False, the one stamp that lets the device connect unverified.
    Every other board stamps True."""
    from openmv_ota.build.firmware import _recovery_ca, _tls_verify_stamp

    legacy = _FakeTarget(name="OPENMV4", tls_verify=False)
    assert _recovery_ca(_FakeProj(tmp_path), legacy) == b""
    assert _tls_verify_stamp(_FakeProj(tmp_path), legacy) is False
    assert _tls_verify_stamp(_FakeProj(tmp_path, ca="  "), legacy) is False
    for t in (_FakeTarget(), _FakeTarget(recovery_ca_bundle=True)):
        assert _tls_verify_stamp(_FakeProj(tmp_path), t) is True


def test_an_unverified_board_with_an_explicit_ca_verifies_and_stamps_true(tmp_path):
    """[ota].ca is an opt-in, and it still works on those boards: its anchors are frozen and
    the stamp is True, so the device verifies (and refuses without anchors) like any other."""
    from openmv_ota.build.firmware import _recovery_ca, _tls_verify_stamp

    (tmp_path / "certs").mkdir()
    (tmp_path / "certs" / "root.pem").write_bytes(b"-----BEGIN CERTIFICATE-----\nxx\n-----END CERTIFICATE-----\n")
    p = _FakeProj(tmp_path, ca="certs/root.pem")
    legacy = _FakeTarget(name="OPENMV4", tls_verify=False)
    assert _recovery_ca(p, legacy).startswith(b"-----BEGIN")
    assert _tls_verify_stamp(p, legacy) is True


@pytest.mark.parametrize(("ca", "want_pem", "want_verify"), [
    (None, b"", False),                   # H7 alone: no anchors, unverified
    ("tiny", b"MIGa", True),              # H7 with --ca: verifies against it
])
def test_ota_config_stamps_tls_verify_for_the_h7(make_project, monkeypatch, ca, want_pem,
                                                 want_verify):
    """End to end through `build firmware`: the generated _ota_config carries the stamp."""
    fake = _fake_make(["bin/firmware.bin"])
    monkeypatch.setattr(fw, "_run_make", fake)
    monkeypatch.setattr(fw, "_ensure_mpy_cross", lambda repo: None)
    root, repo, _app = make_project(boards=("OPENMV4",), ota=True, ca=ca)
    r = fw.build_firmware(root, firmware=repo, boards=["OPENMV4"], keep_build_dir=True)[0]
    ns = {}
    exec((r.build_dir / "_ota_config.py").read_text(), ns)
    assert want_pem in ns["CA_PEM"] and bool(ns["CA_PEM"]) is want_verify
    assert ns["TLS_VERIFY"] is want_verify


def test_build_firmware_freezes_the_configured_trust_store_once(make_project, monkeypatch):
    """[ota].ca is frozen as _ota_config.CA_PEM -- recovery's anchors AND the runtime's
    (builtin_ca) -- and nowhere else. A second frozen copy (the old openmv_ca module) doubled
    the flash cost of a ~17 KB store, and went stale the moment certs/root.pem was replaced;
    a leftover device/openmv_ca.py is ignored."""
    fake = _fake_make(["bin/firmware.bin"])
    monkeypatch.setattr(fw, "_run_make", fake)
    root, repo, _app = make_project(ota=True, boards=("ARDUINO_NICLA_VISION",))
    monkeypatch.setattr(fw, "_copy_wifi_blobs", lambda *a: [])   # the fake tree has none
    monkeypatch.setattr(fw, "_relink_text2", lambda *a: None)    # the second region is not under test here
    (root / "device" / "openmv_ca.py").write_text('PEM = b"stale"\n')
    pem = (root / "certs" / "root.pem").read_bytes()

    r = fw.build_firmware(root, firmware=repo, keep_build_dir=True)[0]

    assert "openmv_ca" not in (r.build_dir / "manifest.py").read_text()
    assert not (r.build_dir / "openmv_ca.py").exists()
    ns = {}
    exec((r.build_dir / "_ota_config.py").read_text(), ns)
    # its certificates, every one, and none of the file's text (each root's name, for one)
    certs = re.findall(rb"-----BEGIN CERTIFICATE-----\n.*?-----END CERTIFICATE-----", pem, re.S)
    assert len(certs) == 11 and b"GTS Root R4" in pem
    assert ns["CA_PEM"] == b"\n".join(certs) + b"\n"
    assert ns["TLS_VERIFY"] is True                  # a verifying board always stamps True


def test_a_multi_core_board_freezes_the_ota_modules_into_the_main_core_only(make_project,
                                                                            monkeypatch):
    """The AE3's helper core has no mbedtls, never verifies a signature and is never
    updated on its own -- and it was carrying an 18 KB installer it cannot run, which is
    how it came to overflow its FLASH_TEXT by 480 bytes. The port builds both cores from
    one manifest, so the choice has to be made inside it, through the `$(MCU_CORE)` path
    variable the port sets per core."""
    monkeypatch.setattr(fw, "_run_make", _fake_make(["bin/firmware_M55_HP.bin",
                                                     "bin/firmware_M55_HE.bin"]))
    root, repo, _app = make_project(ota=True, boards=["OPENMV_AE3"])
    r = fw.build_firmware(root, firmware=repo, keep_build_dir=True)[0]

    manifest = (r.build_dir / "manifest.py").read_text()
    assert manifest.count("freeze(") == 2                  # two directories, not nine files
    # the tool's modules at opt=3, as on every other board (no line numbers: ~3 KB of the AE3's
    # main core, which was 5.7 KB over on 2026-12-03); the project's editable ones at their own
    assert '/$(MCU_CORE)", opt=3)' in manifest
    assert '/dev/$(MCU_CORE)")' in manifest
    # the modules are in the main core's directories, and the helper core's are empty
    assert (r.build_dir / "hp" / "boot.py").exists()
    assert (r.build_dir / "hp" / "openmv_installer.py").exists()
    assert (r.build_dir / "hp" / "openmv_slot_engine.py").exists()     # this firmware keys its engine
    assert (r.build_dir / "hp" / "_ota_config.py").exists()
    assert (r.build_dir / "dev" / "hp" / "openmv_wdt.py").exists()
    assert (r.build_dir / "dev" / "hp" / "openmv_log.py").exists()
    assert not (r.build_dir / "hp" / "openmv_wdt.py").exists()      # the project's: not at opt=3
    assert (r.build_dir / "hp" / "openmv_rtc.py").exists()          # the tool's: at opt=3
    assert not (r.build_dir / "dev" / "hp" / "openmv_rtc.py").exists()
    assert list((r.build_dir / "he").iterdir()) == []
    assert list((r.build_dir / "dev" / "he").iterdir()) == []


def test_a_single_core_board_freezes_by_name_as_before(make_project, monkeypatch):
    monkeypatch.setattr(fw, "_run_make", _fake_make(["bin/firmware.bin"]))
    root, repo, _app = make_project(ota=True)              # OPENMV_N6 -> stm32
    r = fw.build_firmware(root, firmware=repo, keep_build_dir=True)[0]
    manifest = (r.build_dir / "manifest.py").read_text()
    assert "$(MCU_CORE)" not in manifest
    assert (r.build_dir / "boot.py").exists() and not (r.build_dir / "hp").exists()
    assert not (r.build_dir / "openmv_slot_engine.py").exists()       # the N6's stub keys its engine


# --- boards whose OTA firmware drops imlib features to fit (the H7): an OVERLAY board dir --

def test_h7_ota_build_overlays_the_board_dir_with_the_drops_off(make_project, monkeypatch):
    """OPENMV4's OTA firmware cannot hold zbar + the datamatrix decoder as well as the frozen
    OTA machinery, so the build hands make a COPY of boards/OPENMV4 with those defines
    commented out (OMV_BOARD_CONFIG_DIR) -- the firmware tree itself is never touched."""
    fake = _fake_make(["bin/firmware.bin"])
    monkeypatch.setattr(fw, "_run_make", fake)
    monkeypatch.setattr(fw, "_ensure_mpy_cross", lambda repo: None)
    root, repo, _app = make_project(boards=("OPENMV4",), ota=True, ca="tiny")
    src_cfg = Path(repo) / "boards" / "OPENMV4" / "imlib_config.h"
    before = src_cfg.read_text()
    seen = {}

    def spy(repo_, args):
        if "clean" in args:
            return fake(repo_, args)
        overlay = next(a.split("=", 1)[1] for a in args if a.startswith("OMV_BOARD_CONFIG_DIR="))
        seen["overlay"] = overlay
        seen["cfg"] = (Path(overlay) / "imlib_config.h").read_text()
        seen["files"] = sorted(p.name for p in Path(overlay).iterdir())
        return fake(repo_, args)
    monkeypatch.setattr(fw, "_run_make", spy)

    fw.build_firmware(root, firmware=repo, boards=["OPENMV4"], keep_build_dir=False)
    assert seen["overlay"].endswith("/board/")             # a trailing slash, like the Makefile's own
    assert "#define IMLIB_ENABLE_QRCODES" in seen["cfg"]   # untouched neighbours
    assert "// #define IMLIB_ENABLE_BARCODES" in seen["cfg"]
    assert "// #define IMLIB_ENABLE_DATAMATRICES" in seen["cfg"]
    assert "// #define IMLIB_ENABLE_FIND_DISPLACEMENT" in seen["cfg"]
    assert "// #define IMLIB_ENABLE_FIND_LBP" in seen["cfg"]
    assert "// #define IMLIB_ENABLE_AGAST" in seen["cfg"]           # find_keypoints() with it
    assert "// #define IMLIB_ENABLE_DESCRIPTOR" in seen["cfg"]
    assert not any(line.lstrip().startswith("#define IMLIB_ENABLE_BARCODES")
                   for line in seen["cfg"].splitlines())
    assert "board_config.mk" in seen["files"]              # the whole board dir, not one file
    assert src_cfg.read_text() == before                   # firmware source untouched
    assert Path(seen["overlay"]).parent.parent == repo / "build"   # the wrapper dir, in the build tree


def test_a_board_that_drops_nothing_builds_from_its_own_board_dir(make_project, monkeypatch):
    fake = _fake_make(["bin/firmware.bin"])
    monkeypatch.setattr(fw, "_run_make", fake)
    monkeypatch.setattr(fw, "_ensure_mpy_cross", lambda repo: None)
    # a stock (non-OTA) build: nothing to drop, nothing to relink, whatever the board
    root, repo, _app = make_project(boards=("OPENMV_AE3",))
    fw.build_firmware(root, firmware=repo, boards=["OPENMV_AE3"])
    assert not any(a.startswith("OMV_BOARD_CONFIG_DIR=") for a in fake.calls[-1])


def test_n6_ota_build_relinks_the_firmware_for_the_boot_stub(make_project, monkeypatch):
    """The stub takes the first 64 KiB of the N6's firmware area, so an OTA firmware is linked
    at 0x70090000 with 3516K to grow into: the overlaid board config carries the new origin,
    length and vector-table base; the firmware tree is never touched."""
    fake = _fake_make(["bin/firmware.bin"])
    monkeypatch.setattr(fw, "_run_make", fake)
    monkeypatch.setattr(fw, "_ensure_mpy_cross", lambda repo: None)
    root, repo, _app = make_project(ota=True)
    src_h = Path(repo) / "boards" / "OPENMV_N6" / "board_config.h"
    before = src_h.read_text()
    seen = {}

    def spy(repo_, args):
        if "clean" in args:
            return fake(repo_, args)
        overlay = Path(next(a.split("=", 1)[1] for a in args if a.startswith("OMV_BOARD_CONFIG_DIR=")))
        seen["h"] = (overlay / "board_config.h").read_text()
        seen["mk"] = (overlay / "board_config.mk").read_text()
        return fake(repo_, args)
    monkeypatch.setattr(fw, "_run_make", spy)

    fw.build_firmware(root, firmware=repo, keep_build_dir=False)
    assert "#define OMV_FLASH_TXT_ORIGIN                0x70090000\n" in seen["h"]
    assert "#define OMV_FLASH_TXT_LENGTH                3516K\n" in seen["h"]
    assert "#define OMV_ROMFS_PART0_ORIGIN 0x70800000" in seen["h"]       # untouched neighbours
    assert "OMV_FIRM_ADDR=0x70090000\n" in seen["mk"] and "OMV_FIRM_BASE=0x70000000" in seen["mk"]
    # the bootloader is built from the same config and must still jump to the stub, not past it
    assert "\nOMV_BOOT_CFLAGS += -UOMV_BOOT_JUMP -DOMV_BOOT_JUMP=0x70080000\n" in seen["mk"]
    assert src_h.read_text() == before


def _overlay_spy(monkeypatch):
    """Stand in for the firmware's make, keeping what the overlay and the wrapper dir held."""
    fake = _fake_make(["bin/firmware.bin"])
    monkeypatch.setattr(fw, "_ensure_mpy_cross", lambda repo: None)
    seen = {}

    def spy(repo_, args):
        if "clean" not in args:
            overlay = Path(next(a.split("=", 1)[1] for a in args
                                if a.startswith("OMV_BOARD_CONFIG_DIR=")))
            seen["h"] = (overlay / "board_config.h").read_text()
            seen["mk"] = (overlay / "board_config.mk").read_text()
            seen["boot"] = (overlay / "boot_config.h").read_text()
            seen["tmp"] = {f.name: f.read_bytes() for f in overlay.parent.iterdir() if f.is_file()}
        return fake(repo_, args)
    monkeypatch.setattr(fw, "_run_make", spy)
    return seen


def test_the_n6_bootloader_checks_the_stub_before_it_jumps(make_project, monkeypatch):
    """The bootloader an N6 OTA build makes calls the stub check (stub/common/boot_verify.c)
    instead of jumping: built with the project's roots, linked from the overlay's board_config.h
    (only the bootloader's link script defines both guards, once), and the jump target turned
    into the call -- after the relink's own redefinition, so this one wins."""
    from openmv_ota.build import stub as stub_mod
    made = []
    real = stub_mod._run_make
    monkeypatch.setattr(stub_mod, "_run_make", lambda args: (made.append(list(args)), real(args)))
    seen = _overlay_spy(monkeypatch)
    root, repo, _app = make_project(ota=True)
    fw.build_firmware(root, firmware=repo, keep_build_dir=False)
    [check] = [a for a in made if "boot_verify" in a]
    assert "BOARD=OPENMV_N6" in check and check[:2] == ["-C", str(stub_mod.STUB_DIR)]
    assert seen["tmp"]["boot_verify.o"] == b"\x7fELF boot check"
    assert seen["tmp"]["omv_ota_boot.h"].endswith(b"uint32_t omv_ota_boot_check(void);\n")
    obj = next(line for line in seen["h"].splitlines() if line.startswith("INPUT("))
    assert obj.endswith("/boot_verify.o)")
    assert ("#if defined(LINKER_SCRIPT) && defined(BOOTLOADER) && !defined(OMV_OTA_BOOT_CHECK)\n"
            "#define OMV_OTA_BOOT_CHECK\n" + obj + "\n#endif\n") in seen["h"]
    relink = seen["mk"].index("-DOMV_BOOT_JUMP=0x70080000")
    call = seen["mk"].index("'-DOMV_BOOT_JUMP=(omv_ota_boot_check())'")
    assert relink < call
    assert "OMV_BOOT_CFLAGS += -include " in seen["mk"][relink:]
    # a DFU upload reaches the check first: the bootloader's own answer takes another name
    assert seen["boot"].endswith("\n#define tud_dfu_upload_cb omv_ota_tree_upload\n")


def test_the_h7_plus_bootloader_checks_the_stub_and_keeps_its_keys(make_project, monkeypatch):
    """The H7 Plus has no boot ROM check: readout protection is its gate. Its bootloader gets the
    N6's check of the stub (built for the H7 Plus, with the gate), gives out nothing over DFU on a
    closed chip, and its DFU partition ends where the camera's keys begin."""
    from openmv_ota.build import stub as stub_mod
    made = []
    real = stub_mod._run_make
    monkeypatch.setattr(stub_mod, "_run_make", lambda args: (made.append(list(args)), real(args)))
    monkeypatch.setattr(fw, "_relink_text2", lambda *a: None)
    seen = _overlay_spy(monkeypatch)
    root, repo, _app = make_project(boards=("OPENMV4P",), ota=True, ca="tiny")
    fw.build_firmware(root, firmware=repo, boards=["OPENMV4P"], keep_build_dir=False)
    [check] = [a for a in made if "boot_verify" in a]
    assert "BOARD=OPENMV4P" in check
    assert seen["tmp"]["boot_verify.o"] == b"\x7fELF boot check"
    assert seen["mk"].endswith("'-DOMV_BOOT_JUMP=(omv_ota_boot_check())'\n")
    assert seen["boot"].endswith("\n#define tud_dfu_upload_cb omv_ota_tree_upload\n")
    assert ".rdonly = 1, .start = 0x08000000, .limit = 0x0801F000" in seen["boot"]


def test_a_bootloader_without_the_checks_dfu_request_is_refused(tmp_path):
    """The check asks the bootloader for DFU the way the tree's bootloader listens; a tree that
    moved the request would loop on a stub it refuses, so the build stops first."""
    overlay, repo = tmp_path / "board", tmp_path / "fw"
    overlay.mkdir()
    (repo / "boot" / "include").mkdir(parents=True)
    (overlay / "boot_config.h").write_text("#define OMV_BOOT_MAGIC_ADDR (0x3401FFF8U)\n")
    (repo / "boot" / "include" / "header.h").write_text("#define OMV_BOOT_MAGIC_VALUE (0xB00710AD)\n")
    with pytest.raises(BuildError, match=r"asks for DFU with 0xb00710ad at 0x3401fff8.*written for "
                                         r"0xb00710ad at 0x3401fffc"):
        fw._bootloader_checks_stub(None, repo, "OPENMV_N6", overlay, tmp_path, 1)
    (overlay / "boot_config.h").unlink()
    (repo / "boot" / "include" / "header.h").write_text("// moved\n")
    with pytest.raises(BuildError, match="asks for DFU with nothing at nothing"):
        fw._bootloader_checks_stub(None, repo, "OPENMV_N6", overlay, tmp_path, 1)


def test_a_stub_board_without_the_check_keeps_its_plain_jump(tmp_path):
    """No STUB_BOOT_MAGIC_ADDR in a board's stub config: its bootloader jumps as it always has."""
    overlay = tmp_path / "board"
    overlay.mkdir()
    (overlay / "board_config.mk").write_text("PORT=stm32\n")
    (overlay / "board_config.h").write_text("#define X 1\n")
    fw._bootloader_checks_stub(None, tmp_path, "ARDUINO_GIGA", overlay, tmp_path, 1)
    assert (overlay / "board_config.mk").read_text() == "PORT=stm32\n"
    assert (overlay / "board_config.h").read_text() == "#define X 1\n"
    assert sorted(f.name for f in tmp_path.iterdir()) == ["board"]


def test_ae3_ota_build_relinks_the_hp_core_behind_the_stub(make_project, monkeypatch):
    """The AE3 spells its text windows OMV_FLASH_ORIGIN / OMV_FLASH_LENGTH, once per core: the
    relink moves the one that starts where the stub goes (the HP core's) and leaves the HE
    core's alone. The HE image is a second component the same stub installs, and the record
    sits at the end of the HE partition."""
    fake = _fake_make(["bin/firmware_M55_HP.bin", "bin/firmware_M55_HE.bin"])
    monkeypatch.setattr(fw, "_run_make", fake)
    monkeypatch.setattr(fw, "_ensure_mpy_cross", lambda repo: None)
    root, repo, _app = make_project(ota=True, boards=("OPENMV_AE3",))
    seen = {}

    def spy(repo_, args):
        if "clean" not in args:
            overlay = Path(next(a.split("=", 1)[1] for a in args if a.startswith("OMV_BOARD_CONFIG_DIR=")))
            seen["h"] = (overlay / "board_config.h").read_text()
            seen["mk"] = (overlay / "board_config.mk").read_text()
        return fake(repo_, args)
    monkeypatch.setattr(fw, "_run_make", spy)

    [r] = fw.build_firmware(root, firmware=repo, keep_build_dir=False)
    assert "#define OMV_FLASH_ORIGIN                0x80028000\n" in seen["h"]
    assert "#define OMV_FLASH_LENGTH                3040K      /* 3MB */\n" in seen["h"]   # 0x2F8000
    assert "#define OMV_FLASH_ORIGIN                0x80320000\n" in seen["h"]     # the HE core's
    assert "#define OMV_FLASH_LENGTH                0x0015E000      /* 1.4MB */\n" in seen["h"]
    assert "OMV_FIRM_ADDR=0x80028000\n" in seen["mk"] and "OMV_BOOT_ADDR=0x80000000\n" in seen["mk"]
    assert "\nOMV_BOOT_CFLAGS += -UOMV_BOOT_JUMP -DOMV_BOOT_JUMP=0x80020000\n" in seen["mk"]
    # the slot cipher's module replaces the main core's /flash read at link time
    assert "ifeq ($(MCU_CORE),M55_HP)\nLIBS += -Wl,--wrap=ospi_flash_read\nendif\n" in seen["mk"]
    # and the bootloader jumps through its check of the stub (gated on the SE's life cycle)
    assert seen["mk"].endswith("-UOMV_BOOT_JUMP '-DOMV_BOOT_JUMP=(omv_ota_boot_check())'\n")
    names = sorted(o.name for o in r.outputs)
    assert names == ["OPENMV_AE3-firmware-M55_HE.bin", "OPENMV_AE3-firmware-M55_HP.bin", "OPENMV_AE3-stub.bin"]
    assert fw._stub_record_addr("OPENMV_AE3") == 0x8047D000


def test_rt1060_ota_build_relinks_the_image_and_its_text_behind_the_stub(make_project, monkeypatch):
    """The RT1062's image is a header block (FCB, IVT, vectors at +0x2000) and then the text at
    +0x3000, two origin defines: the relink moves the one that starts where the stub goes
    (OMV_FLASH_APP_ORIGIN) and every origin inside the stub's old span with it, each keeping
    its offset and ending where the firmware window ends. The part's own origin and /flash,
    outside the span, stay put."""
    fake = _fake_make(["bin/firmware.bin"])
    monkeypatch.setattr(fw, "_run_make", fake)
    monkeypatch.setattr(fw, "_ensure_mpy_cross", lambda repo: None)
    root, repo, _app = make_project(ota=True, boards=("OPENMV_RT1060",))
    seen = {}

    def spy(repo_, args):
        if "clean" not in args:
            overlay = Path(next(a.split("=", 1)[1] for a in args if a.startswith("OMV_BOARD_CONFIG_DIR=")))
            seen["h"] = (overlay / "board_config.h").read_text()
            seen["mk"] = (overlay / "board_config.mk").read_text()
        return fake(repo_, args)
    monkeypatch.setattr(fw, "_run_make", spy)

    [r] = fw.build_firmware(root, firmware=repo, keep_build_dir=False)
    assert "#define OMV_FLASH_APP_ORIGIN            0x60050000   // 256K reserved for bootloader\n" in seen["h"]
    assert "#define OMV_FLASH_APP_LENGTH            3772K\n" in seen["h"]        # 0x3AF000, to the record
    assert "#define OMV_FLASH_TXT_ORIGIN            0x60053000\n" in seen["h"]   # +0x3000, as before
    assert "#define OMV_FLASH_TXT_LENGTH            3760K\n" in seen["h"]        # 0x3AF000 - 0x3000
    assert "#define OMV_FLASH_ORIGIN                0x60000000\n" in seen["h"]   # the part: untouched
    assert "#define OMV_FLASH_LENGTH                0x00800000\n" in seen["h"]
    assert "#define OMV_FLASH_FFS_ORIGIN            0x60400000\n" in seen["h"]   # /flash: untouched
    assert "#define OMV_FLASH_FFS_LENGTH            0x00400000\n" in seen["h"]
    assert "OMV_FIRM_BASE=0x60000000\nOMV_FIRM_ADDR=0x60050000\n" in seen["mk"]
    assert "\nOMV_BOOT_CFLAGS += -UOMV_BOOT_JUMP -DOMV_BOOT_JUMP=0x60040000\n" in seen["mk"]
    assert sorted(o.name for o in r.outputs) == ["OPENMV_RT1060-bootloader.bin",
                                                 "OPENMV_RT1060-firmware.bin", "OPENMV_RT1060-stub.bin"]
    # ...the flashloader, linked with the stub's check, as the ROM boots it (an IVT first)
    assert (r.outputs[0].parent / "OPENMV_RT1060-bootloader.bin").read_bytes()[:4] == b"\xd1\x00\x20\x40"
    assert fw._stub_record_addr("OPENMV_RT1060") == 0x603FF000


def test_an_rt1060_project_with_hab_keys_gets_its_bootloader_signed_by_hab(make_project, monkeypatch):
    """The RT's ROM keys are a HAB PKI (project.hab_keys) in the same keys/secure_boot/ file the
    N6's table uses: the N6's signing step leaves it alone, and the flashloader is signed with
    HAB."""
    from openmv_ota.flash import tools as ftools
    from openmv_ota.project import hab_keys
    monkeypatch.setattr(fw, "_run_make", _fake_make(["bin/firmware.bin"]))
    monkeypatch.setattr(fw, "_ensure_mpy_cross", lambda repo: None)
    root, repo, _app = make_project(ota=True, boards=("OPENMV_RT1060",))
    hab_keys.table_path(root, "OPENMV_RT1060").parent.mkdir(parents=True, exist_ok=True)
    hab_keys.table_path(root, "OPENMV_RT1060").write_text('{"scheme": "imxrt-hab4-rsa2048"}')
    monkeypatch.setattr(hab_keys, "read", lambda r, name: object())
    monkeypatch.setattr(hab_keys, "sign_bootloader", lambda *a, **k: b"HAB-SIGNED")
    monkeypatch.setattr(ftools, "find_spsdk", lambda name, sdk_home=None: "/sdk/" + name)
    [r] = fw.build_firmware(root, firmware=repo, keep_build_dir=False)
    assert (root / "build" / "OPENMV_RT1060-bootloader.bin").read_bytes() == b"HAB-SIGNED"


def test_h7_plus_ota_build_relinks_behind_the_stub_and_gets_its_second_region(make_project, monkeypatch):
    """One 128 KiB sector for the stub, 1660K for the firmware (the record takes the last 4 KiB
    of the last sector) and the spare 0x08020000 sector as a second text region, relinked after
    the build's own link. The LAB lookup table stays (it goes to the second region); only
    find_datamatrices() is dropped, in the same overlay."""
    fake = _fake_make(["bin/firmware.bin"])
    monkeypatch.setattr(fw, "_run_make", fake)
    monkeypatch.setattr(fw, "_ensure_mpy_cross", lambda repo: None)
    relinked = []
    monkeypatch.setattr(fw, "_relink_text2",
                        lambda repo, name, args, layout, sdk: relinked.append((name, layout.text2_dest)))
    root, repo, _app = make_project(boards=("OPENMV4P",), ota=True, ca="tiny")
    seen = {}

    def spy(repo_, args):
        if "clean" in args:
            return fake(repo_, args)
        overlay = Path(next(a.split("=", 1)[1] for a in args if a.startswith("OMV_BOARD_CONFIG_DIR=")))
        seen["h"] = (overlay / "board_config.h").read_text()
        seen["mk"] = (overlay / "board_config.mk").read_text()
        seen["cfg"] = (overlay / "imlib_config.h").read_text()
        return fake(repo_, args)
    monkeypatch.setattr(fw, "_run_make", spy)

    fw.build_firmware(root, firmware=repo, boards=["OPENMV4P"], keep_build_dir=False)
    assert "#define OMV_FLASH_TXT_ORIGIN                  0x08060000\n" in seen["h"]
    # the build's own link only measures: both regions' worth of room, so an oversize firmware
    # still links and maps; the relink puts FLASH_TEXT back to its true 1660K
    assert "#define OMV_FLASH_TXT_LENGTH                  1788K\n" in seen["h"]
    assert "#define OMV_ROMFS_PART0_ORIGIN                0x91800000\n" in seen["h"]   # untouched
    assert "OMV_FIRM_ADDR=0x08060000\n" in seen["mk"] and "OMV_FIRM_BASE=0x08000000" in seen["mk"]
    assert "#define IMLIB_ENABLE_LAB_LUT\n" in seen["cfg"]                        # kept
    assert "// #define IMLIB_ENABLE_DATAMATRICES  // dropped by openmv-ota" in seen["cfg"]
    assert relinked == [("OPENMV4P", 0x08020000)]
    assert fw._stub_record_addr("OPENMV4P") == 0x081FF000


def test_a_stock_build_of_a_second_region_board_is_not_relinked(make_project, monkeypatch):
    fake = _fake_make(["bin/firmware.bin"])
    monkeypatch.setattr(fw, "_run_make", fake)
    monkeypatch.setattr(fw, "_ensure_mpy_cross", lambda repo: None)
    monkeypatch.setattr(fw, "_relink_text2", lambda *a: pytest.fail("relinked a stock build"))
    root, repo, _app = make_project(boards=("OPENMV4P",))
    fw.build_firmware(root, firmware=repo, boards=["OPENMV4P"])


MAP = """
Discarded input sections
 .text.unused   0x00000000       0x40 /b/lib/imlib/zbar.o

Memory Configuration

Linker script and memory map

LOAD /b/lib/imlib/zbar.o
.text           0x08040000   0x191d6c
 *(.isr_vector)
 .isr_vector    0x08040000      0x298 /b/lib/cmsis/src/st/startup_stm32h747xx.o
                0x08040000                g_pfnVectors
 *(.text*)
 .text.Reset_Handler
                0x08040298       0x4c /b/lib/cmsis/src/st/startup_stm32h747xx.o
 .text.zbar_scan
                0x08040300     0x1000 /b/lib/imlib/zbar.o
 .text.zbar_decode 0x08041300    0x800 /b/lib/imlib/zbar.o
 .text.dmtx_go  0x08041b00      0x600 /b/lib/imlib/dmtx.o
 .text.py_image_fn
                0x08042100      0x400 /b/lib/libmicropython.a(py_image.o)
 *fill*         0x08042500        0x4
 .text.tiny     0x08042504       0x10 /b/lib/imlib/small.o
 *(.rodata*)
 .rodata.zbar_tab
                0x08042520      0x200 /b/lib/imlib/zbar.o
 .rodata.str1.4 0x08042720       0x20 /b/lib/imlib/dmtx.o
 .rodata.mp_bluetooth_hci_uart_write.str1.1
                0x08042740    0x16f3a /b/lib/libmicropython.a(mpbthciport.o)
                                 0x3a (size before relaxing)
 .text.hci_tiny 0x0805967a        0x8 /b/lib/libmicropython.a(mpbthciport.o)
.ARM.extab      0x0805967a        0x0
 .ARM.extab     0x08042740       0x80 /b/lib/imlib/zbar.o
.data           0x20000000      0x460 load address 0x08042740
 .data.x        0x20000000       0x20 /b/lib/imlib/zbar.o
"""


def test_map_text_objects_sums_each_objects_text_and_rodata_inside_the_text_section():
    sizes = fw._map_text_objects(MAP)
    assert sizes == {
        "/b/lib/cmsis/src/st/startup_stm32h747xx.o": 0x4c,        # text/rodata only, not the vector table
        "/b/lib/imlib/zbar.o": 0x1000 + 0x800 + 0x200,        # not the discarded, extab or data bytes
        "/b/lib/imlib/dmtx.o": 0x600 + 0x20,                   # its merged strings, at their own size
        "/b/lib/libmicropython.a(py_image.o)": 0x400,          # an archive member, as the map names it
        "/b/lib/imlib/small.o": 0x10,
        # the merged pool ld prints on the first contributor is not this object's: the
        # "(size before relaxing)" line that follows is
        "/b/lib/libmicropython.a(mpbthciport.o)": 0x3a + 0x8,
    }


def test_pack_text2_is_first_fit_decreasing_with_preference_and_exclusions():
    sizes = fw._map_text_objects(MAP)
    # biggest first; the startup object never moves; whatever no longer fits is skipped
    assert fw._pack_text2(sizes, 0x1a00 + 0x620) == ["/b/lib/imlib/zbar.o", "/b/lib/imlib/dmtx.o"]
    assert fw._pack_text2(sizes, 0x1a00 + 0x500) == ["/b/lib/imlib/zbar.o", "/b/lib/libmicropython.a(py_image.o)",
                                                     "/b/lib/libmicropython.a(mpbthciport.o)",
                                                     "/b/lib/imlib/small.o"]
    # a preferred pattern goes first even when smaller; an excluded one never goes
    assert fw._pack_text2(sizes, 0x1a00 + 0x620, prefer=("dmtx",)) == ["/b/lib/imlib/dmtx.o", "/b/lib/imlib/zbar.o"]
    assert fw._pack_text2(sizes, 0x10000, exclude=("zbar",)) == [
        "/b/lib/imlib/dmtx.o", "/b/lib/libmicropython.a(py_image.o)",
        "/b/lib/libmicropython.a(mpbthciport.o)", "/b/lib/imlib/small.o"]
    assert fw._pack_text2({}, 0x10000) == []


LDS = """MEMORY
{
  FLASH_TEXT (rx)   : ORIGIN = 0x08060000, LENGTH = 1660K
  SRAM1 (xrw)       : ORIGIN = 0x30000000, LENGTH = 256K
}
SECTIONS
{
  .text : ALIGN(4)
  {
    KEEP(*(.isr_vector))
    *(.text*)
  } >FLASH_TEXT
}
"""


def test_patch_linker_script_adds_the_region_and_claims_the_objects_before_text():
    out = fw._patch_linker_script(LDS, 0x08020000, 0x20000,
                                  ["/b/lib/imlib/zbar.o", "/b/lib/libmicropython.a(py_image.o)"])
    assert "  FLASH_TEXT (rx)   : ORIGIN = 0x08060000, LENGTH = 1660K\n" \
           "  FLASH_TEXT2 (rx)  : ORIGIN = 0x08020000, LENGTH = 0x20000\n" in out
    text2 = out.index(".text2 : ALIGN(4)")
    assert text2 < out.index(".text : ALIGN(4)")                        # claims its objects first
    assert "    /b/lib/imlib/zbar.o(.text .text.* .rodata .rodata.*)\n" in out
    assert "    /b/lib/libmicropython.a:py_image.o(.text .text.* .rodata .rodata.*)\n" in out
    assert "  } >FLASH_TEXT2\n" in out and out.count("KEEP(*(.isr_vector))") == 1
    with pytest.raises(BuildError, match="no FLASH_TEXT region or .text section"):
        fw._patch_linker_script("MEMORY { }", 0x08020000, 0x20000, [])
    # the measuring link was given room for both regions; the relink restores the real window
    wide = LDS.replace("LENGTH = 1660K", "LENGTH = 1788K")
    out = fw._patch_linker_script(wide, 0x08020000, 0x20000, [], main_length=0x19F000)
    assert "  FLASH_TEXT (rx)   : ORIGIN = 0x08060000, LENGTH = 0x19F000\n" \
           "  FLASH_TEXT2 (rx)  : ORIGIN = 0x08020000, LENGTH = 0x20000\n" in out
    with pytest.raises(BuildError, match="without a LENGTH"):
        fw._patch_linker_script(LDS.replace(", LENGTH = 1660K", ""), 0x08020000, 0x20000, [],
                                main_length=0x19F000)


def test_relink_text2_relinks_with_the_patched_script_and_splits_the_image(tmp_path, monkeypatch, capsys):
    from openmv_ota.romfs.boards import StubLayout
    repo = tmp_path / "fw"
    bdir = repo / "build" / "OPENMV4P"
    (bdir / "bin").mkdir(parents=True)
    (bdir / "stm.lds").write_text(LDS)
    (bdir / "firmware.map").write_text(MAP)
    link = ("arm-none-eabi-gcc -mthumb -Wl,--gc-sections -Wl,-T%s -Wl,-Map=%s -Wl,--wrap=x "
            "a.o b.o -o %s -lm" % (bdir / "stm.lds", bdir / "firmware.map", bdir / "bin" / "firmware.elf"))
    monkeypatch.setattr(fw, "_make_output", lambda repo_, args: "GEN linker script\npython3 gen.py\n%s\nobjcopy ...\n" % link)
    ran = []
    monkeypatch.setattr(fw, "_run_link", lambda repo_, argv, env: ran.append((argv, env)) and {})
    monkeypatch.setattr(fw, "_run_cmd", lambda repo_, argv, env: ran.append((argv, env)))
    sdk = tmp_path / "sdk"
    (sdk / "gcc" / "bin").mkdir(parents=True)
    layout = StubLayout(0x08040000, 0x08060000, 0x19F000, 0x08020000, 0x20000)
    fw._relink_text2(repo, "OPENMV4P", ["TARGET=OPENMV4P"], layout, sdk)
    relink, cut_main, cut_text2 = ran
    patched = bdir / "stm_text2.lds"
    assert "-Wl,-T%s" % patched in relink[0] and "-Wl,-T%s" % (bdir / "stm.lds") not in relink[0]
    assert relink[0][:2] == ["arm-none-eabi-gcc", "-mthumb"] and relink[0][-1] == "-lm"
    assert relink[1]["PATH"].startswith(str(sdk / "gcc" / "bin"))          # the SDK's toolchain
    assert ".text2 : ALIGN(4)" in patched.read_text() and "/b/lib/imlib/zbar.o(" in patched.read_text()
    assert "FLASH_TEXT (rx)   : ORIGIN = 0x08060000, LENGTH = 0x19F000" in patched.read_text()
    elf = str(bdir / "bin" / "firmware.elf")
    assert cut_main[0] == ["arm-none-eabi-objcopy", "-Obinary", "--remove-section=.text2", elf,
                           str(bdir / "bin" / "firmware.bin")]
    assert cut_text2[0] == ["arm-none-eabi-objcopy", "-Obinary", "--only-section=.text2", elf,
                            str(bdir / "bin" / "firmware_text2.bin")]
    out = capsys.readouterr().out
    assert "OPENMV4P: second text region at 0x08020000 holds 5 objects" in out and "zbar.o" in out


def _relink_fixture(tmp_path, monkeypatch, link_results):
    """A fake OPENMV4P build whose relinks answer ``link_results`` in turn; returns
    (repo, layout, links) where ``links`` collects every patched script's object list."""
    repo = tmp_path / "fw"
    bdir = repo / "build" / "OPENMV4P"
    (bdir / "bin").mkdir(parents=True, exist_ok=True)
    (bdir / "stm.lds").write_text(LDS)
    (bdir / "firmware.map").write_text(MAP)
    link = ("arm-none-eabi-gcc -Wl,-T%s -Wl,-Map=%s a.o -o %s"
            % (bdir / "stm.lds", bdir / "firmware.map", bdir / "bin" / "firmware.elf"))
    monkeypatch.setattr(fw, "_make_output", lambda repo_, args: link + "\n")
    monkeypatch.setattr(fw, "_run_cmd", lambda repo_, argv, env: None)
    results = list(link_results)
    links = []

    def run_link(repo_, argv, env):
        links.append((bdir / "stm_text2.lds").read_text().count("/b/x.o("))
        return results.pop(0)
    monkeypatch.setattr(fw, "_run_link", run_link)
    from openmv_ota.romfs.boards import StubLayout
    return repo, StubLayout(0x08040000, 0x08060000, 0x19F000, 0x08020000, 0x20000), links


def test_relink_text2_repacks_with_less_slack_when_the_main_window_is_short(tmp_path, monkeypatch, capsys):
    """The 36-byte case: the packer's 2 KiB alignment margin is the only room left, so a
    main window short by less than that margin gets a second plan with the margin shrunk by
    the shortfall, and the linker decides."""
    repo, layout, links = _relink_fixture(tmp_path, monkeypatch, [{"FLASH_TEXT": 36}, {}])
    monkeypatch.setattr(fw, "_pack_text2",
                        lambda sizes, budget, prefer=(), exclude=(): ["/b/x.o"] * (budget - 129000))
    monkeypatch.setattr(fw, "_map_text_objects", lambda text: {"/b/x.o": 1})
    fw._relink_text2(repo, "OPENMV4P", ["TARGET=OPENMV4P"], layout, tmp_path)
    assert links == [24, 124]                # 129024 - 129000, then (129024 + 36 + 64) - 129000
    out = capsys.readouterr().out
    assert ("FLASH_TEXT short by 36 bytes -- repacking the second region with %d bytes of slack"
            % (fw.TEXT2_MARGIN - 36 - fw.TEXT2_STEP)) in out
    assert out.count("second text region plan") == 2 and "holds" in out


def test_relink_text2_gives_up_when_the_firmware_truly_does_not_fit(tmp_path, monkeypatch):
    # The second region itself overflowed: shrinking the margin cannot help.
    repo, layout, _ = _relink_fixture(tmp_path, monkeypatch, [{"FLASH_TEXT": 10, "FLASH_TEXT2": 4}])
    with pytest.raises(BuildError, match="does not fit its window even with the second text region "
                                         r"\(FLASH_TEXT over by 10 bytes, FLASH_TEXT2 over by 4 bytes\)"):
        fw._relink_text2(repo, "OPENMV4P", ["TARGET=OPENMV4P"], layout, tmp_path)
    # Short by the whole margin (less the step) or more: nothing left to give.
    repo, layout, _ = _relink_fixture(tmp_path, monkeypatch, [{"FLASH_TEXT": fw.TEXT2_MARGIN - fw.TEXT2_STEP}])
    with pytest.raises(BuildError, match="FLASH_TEXT over by %d bytes" % (fw.TEXT2_MARGIN - fw.TEXT2_STEP)):
        fw._relink_text2(repo, "OPENMV4P", ["TARGET=OPENMV4P"], layout, tmp_path)
    # Still short after every allowed relink.
    repo, layout, links = _relink_fixture(tmp_path, monkeypatch, [{"FLASH_TEXT": 8}] * fw.TEXT2_RELINKS)
    with pytest.raises(BuildError, match="FLASH_TEXT over by 8 bytes"):
        fw._relink_text2(repo, "OPENMV4P", ["TARGET=OPENMV4P"], layout, tmp_path)
    assert len(links) == fw.TEXT2_RELINKS


def test_run_link_reports_overflowed_regions_and_other_failures(tmp_path, capsys):
    ld = tmp_path / "ld.sh"
    ld.write_text("#!/bin/sh\necho linking\n"
                  "echo \"ld: region \\`FLASH_TEXT' overflowed by 36 bytes\" >&2\n"
                  "echo \"ld: region \\`FLASH_TEXT2' overflowed by 4 bytes\" >&2\nexit 1\n")
    ld.chmod(0o755)
    assert fw._run_link(tmp_path, [str(ld)], None) == {"FLASH_TEXT": 36, "FLASH_TEXT2": 4}
    out, err = capsys.readouterr()
    assert out == "linking\n" and "overflowed by 36 bytes" in err         # the link's output is echoed
    assert fw._run_link(tmp_path, ["true"], None) == {}
    with pytest.raises(BuildError, match="firmware relink failed"):
        fw._run_link(tmp_path, ["false"], None)                          # a failure that is not a fit
    with pytest.raises(BuildError, match="not found - the firmware's toolchain is required"):
        fw._run_link(tmp_path, [str(tmp_path / "nope")], None)


def test_relink_text2_refuses_a_build_it_does_not_recognise(tmp_path, monkeypatch):
    from openmv_ota.romfs.boards import StubLayout
    layout = StubLayout(0x08040000, 0x08060000, 0x19F000, 0x08020000, 0x20000)
    monkeypatch.setattr(fw, "_make_output", lambda repo_, args: "CC foo.c\nld -o firmware.elf x.o\n")
    with pytest.raises(BuildError, match="could not find the firmware link command"):
        fw._relink_text2(tmp_path, "OPENMV4P", ["TARGET=OPENMV4P"], layout, tmp_path)
    monkeypatch.setattr(fw, "_make_output",
                        lambda repo_, args: "gcc -Wl,-Tx.lds a.o -o bin/firmware.elf\n")   # no map
    with pytest.raises(BuildError, match="names no linker script, map or output"):
        fw._relink_text2(tmp_path, "OPENMV4P", ["TARGET=OPENMV4P"], layout, tmp_path)


def test_make_output_and_run_cmd_report_their_failures(tmp_path, monkeypatch):
    import subprocess
    monkeypatch.setattr(fw, "MAKE", str(tmp_path / "nope"))
    with pytest.raises(BuildError, match="make not found"):
        fw._make_output(tmp_path, ["-n"])
    monkeypatch.setattr(fw, "MAKE", "false")
    with pytest.raises(BuildError, match="make -n failed"):
        fw._make_output(tmp_path, ["-n"])
    with pytest.raises(BuildError, match="not found - the firmware's toolchain is required"):
        fw._run_cmd(tmp_path, [str(tmp_path / "nope"), "x"], None)
    with pytest.raises(BuildError, match="firmware relink failed"):
        fw._run_cmd(tmp_path, ["false"], None)
    assert fw._make_output(tmp_path, ["-v"]) if fw.MAKE == "make" else True
    monkeypatch.setattr(fw, "MAKE", "echo")
    assert fw._make_output(tmp_path, ["hi"]) == "hi\n"
    fw._run_cmd(tmp_path, ["true"], None)
    _ = subprocess


def test_relink_refuses_a_board_config_that_disagrees_with_the_table(tmp_path):
    from openmv_ota.romfs.boards import StubLayout
    overlay = tmp_path / "board"
    overlay.mkdir()
    stub = StubLayout(0x70080000, 0x70090000, 0x36F000)
    with pytest.raises(BuildError, match="board_config.h not found"):
        fw._relink_for_stub(overlay, "OPENMV_N6", stub)
    (overlay / "board_config.h").write_text("#define OMV_FLASH_TXT_ORIGIN 0x70000000\n")   # not the stub's
    with pytest.raises(BuildError, match="does not place the firmware text at 0x70080000 exactly once"):
        fw._relink_for_stub(overlay, "OPENMV_N6", stub)
    (overlay / "board_config.h").write_text(                                      # twice is no better
        "#define OMV_FLASH_TXT_ORIGIN 0x70080000\n#define OMV_FLASH_ORIGIN 0x70080000\n")
    with pytest.raises(BuildError, match="exactly once"):
        fw._relink_for_stub(overlay, "OPENMV_N6", stub)
    (overlay / "board_config.h").write_text("#define OMV_FLASH_TXT_ORIGIN 0x70080000\n")
    with pytest.raises(BuildError, match="no OMV_FLASH_TXT_LENGTH define after OMV_FLASH_TXT_ORIGIN"):
        fw._relink_for_stub(overlay, "OPENMV_N6", stub)
    (overlay / "board_config.h").write_text(               # a sub-region inside the span, no LENGTH of its own
        "#define OMV_FLASH_TXT_ORIGIN 0x70080000\n#define OMV_FLASH_TXT_LENGTH 3584K\n"
        "#define OMV_FLASH_APP_ORIGIN 0x70088000\n")
    with pytest.raises(BuildError, match="no OMV_FLASH_APP_LENGTH define after OMV_FLASH_APP_ORIGIN"):
        fw._relink_for_stub(overlay, "OPENMV_N6", stub)
    (overlay / "board_config.h").write_text(               # two origins, one LENGTH between them
        "#define OMV_FLASH_TXT_ORIGIN 0x70080000\n#define OMV_FLASH_TXT_ORIGIN 0x70088000\n"
        "#define OMV_FLASH_TXT_LENGTH 3584K\n")
    with pytest.raises(BuildError, match="pairs two origins with one OMV_FLASH"):
        fw._relink_for_stub(overlay, "OPENMV_N6", stub)
    (overlay / "board_config.h").write_text(
        "#define OMV_FLASH_TXT_ORIGIN 0x70080000\n#define OMV_FLASH_TXT_LENGTH 3584K\n")
    with pytest.raises(BuildError, match="board_config.mk not found"):
        fw._relink_for_stub(overlay, "OPENMV_N6", stub)
    (overlay / "board_config.mk").write_text("PORT=stm32\n")
    with pytest.raises(BuildError, match="does not set OMV_FIRM_ADDR once"):
        fw._relink_for_stub(overlay, "OPENMV_N6", stub)
    (overlay / "board_config.mk").write_text("PORT=stm32\nOMV_FIRM_ADDR ?= 0x70080000")      # no final newline
    fw._relink_for_stub(overlay, "OPENMV_N6", StubLayout(0x70080000, 0x70090000, 0x36F001))  # not a whole K
    assert "OMV_FLASH_TXT_LENGTH 0x36F001" in (overlay / "board_config.h").read_text()
    mk = (overlay / "board_config.mk").read_text()
    assert "OMV_FIRM_ADDR ?= 0x70090000\n" in mk
    assert mk.endswith("OMV_BOOT_CFLAGS += -UOMV_BOOT_JUMP -DOMV_BOOT_JUMP=0x70080000\n")


def test_board_overlay_refuses_a_firmware_that_disagrees_with_the_table(tmp_path):
    repo = tmp_path / "fw"
    bd = repo / "boards" / "OPENMV4"
    bd.mkdir(parents=True)
    (bd / "board_config.mk").write_text("PORT=stm32\n")
    with pytest.raises(BuildError, match="imlib_config.h not found"):
        fw._board_overlay(repo, "OPENMV4", tmp_path / "t1")
    (bd / "imlib_config.h").write_text(                                       # no datamatrices
        "#define IMLIB_ENABLE_BARCODES\n#define IMLIB_ENABLE_FIND_DISPLACEMENT\n"
        "#define IMLIB_ENABLE_FIND_LBP\n")
    with pytest.raises(BuildError, match="does not define IMLIB_ENABLE_DATAMATRICES"):
        fw._board_overlay(repo, "OPENMV4", tmp_path / "t2")
    bd = repo / "boards" / "OPENMV_RT1060"                 # drops nothing, but has a stub: relinked only
    bd.mkdir()
    (bd / "board_config.h").write_text("#define OMV_FLASH_APP_ORIGIN 0x60040000\n"
                                       "#define OMV_FLASH_APP_LENGTH 0x007C0000\n"
                                       "#define OMV_FLASH_TXT_ORIGIN 0x60043000\n"
                                       "#define OMV_FLASH_TXT_LENGTH 0x00380000\n")
    (bd / "board_config.mk").write_text("PORT=mimxrt\nOMV_FIRM_ADDR=0x60000000\n")
    (bd / "imlib_config.h").write_text("#define IMLIB_ENABLE_LAB_LUT\n")
    overlay = fw._board_overlay(repo, "OPENMV_RT1060", tmp_path / "t3")
    assert overlay is not None and "0x60050000" in (overlay / "board_config.h").read_text()
    assert (overlay / "imlib_config.h").read_text() == "#define IMLIB_ENABLE_LAB_LUT\n"


def test_speed_options_with_no_port_config_file(tmp_path):
    """A port without its own mbedtls config file is judged on the common config alone."""
    from types import SimpleNamespace
    proj = SimpleNamespace(board=lambda name: SimpleNamespace(role="main", mbedtls=True))
    repo = _fake_fw(tmp_path, port="mimxrt", port_cfg=False)
    assert fw._mbedtls_speed_arg(proj, repo, "OPENMV_N6", tmp_path) is not None


def test_install_key_store_module_is_for_boards_that_keep_their_own_keys(tmp_path):
    repo = tmp_path / "fw"
    repo.mkdir()
    assert fw._install_key_store_module(repo, "ARDUINO_NANO_RP2040_CONNECT") is None  # no keys
    assert fw._install_key_store_module(repo, "OPENMV_RT1060") is None  # a secure element
    ae3 = fw._install_key_store_module(repo, "OPENMV_AE3")             # MRAM, past its bootloader
    assert "#define OMV_KEY_AREA_ADDR (0x8001F000UL)" in ae3.read_text()
    assert "#define OMV_FLASH_KEY_BIND (1)\n" in ae3.read_text()        # its own flash key: bound
    ae3.unlink()
    for name in ("OPENMV4P", "OPENMVPT"):                               # the H7s that encrypt
        h7 = fw._install_key_store_module(repo, name)
        assert "#define OMV_FLASH_KEY_BIND (1)\n" in h7.read_text()
        h7.unlink()
    dst = fw._install_key_store_module(repo, "OPENMV4")
    assert dst == repo / "modules" / "key_store.c"
    text = dst.read_text()
    assert text.startswith("// Added by `openmv-ota build firmware`: OPENMV4's key area")
    assert "#define OMV_KEY_AREA_ADDR (0x0801F000UL)\n" in text
    assert "OMV_FLASH_KEY_BIND" not in text.split("\n\n")[0]           # no flash key to bind
    assert fw._KEY_STORE_C.read_text() in text                        # the module, unchanged
    assert fw._install_key_store_module(repo, "OPENMV4") is None       # not clobbered


def test_an_ota_build_of_a_board_with_a_key_area_compiles_the_key_store(make_project,
                                                                        monkeypatch):
    fake = _fake_make(["bin/firmware.bin", "bin/bootloader.bin"])
    monkeypatch.setattr(fw, "_ensure_mpy_cross", lambda repo: None)
    root, repo, _app = make_project(boards=("OPENMV4",), ota=True, ca="tiny")
    kmod = Path(repo) / "modules" / "key_store.c"
    seen = {}

    def spy(repo_, args):
        if "clean" not in args:
            seen["present"] = kmod.exists()
        return fake(repo_, args)
    monkeypatch.setattr(fw, "_run_make", spy)
    fw.build_firmware(root, firmware=repo, boards=["OPENMV4"])
    assert seen["present"] is True and not kmod.exists()             # in for the build, then out


def test_a_bootloader_that_reaches_the_key_area_fails_the_build(make_project, monkeypatch):
    fake = _fake_make(["bin/firmware.bin"])
    monkeypatch.setattr(fw, "_ensure_mpy_cross", lambda repo: None)
    root, repo, _app = make_project(boards=("OPENMV4",), ota=True, ca="tiny")

    def big_boot(repo_, args):
        fake(repo_, args)
        if "clean" not in args:
            boot = Path(repo_) / "build" / "OPENMV4" / "bin" / "bootloader.bin"
            boot.write_bytes(b"\0" * (0x1F000 + 1))                  # one byte too many
    monkeypatch.setattr(fw, "_run_make", big_boot)
    with pytest.raises(BuildError, match="must stay within 126976.*0x0801F000"):
        fw.build_firmware(root, firmware=repo, boards=["OPENMV4"])
    assert not (Path(repo) / "modules" / "key_store.c").exists()     # tree restored all the same


def test_a_stub_boards_ota_firmware_build_also_builds_the_stub(make_project, monkeypatch):
    """The OTA firmware is linked to run behind the stub, so neither is flashable alone:
    `build firmware` emits <board>-stub.bin beside <board>-firmware.bin on a stub board."""
    fake = _fake_make(["bin/firmware.bin"])
    monkeypatch.setattr(fw, "_run_make", fake)
    root, repo, _app = make_project(ota=True)                      # OPENMV_N6: has a stub layout
    [r] = fw.build_firmware(root, firmware=repo)
    names = sorted(o.name for o in r.outputs)
    assert "OPENMV_N6-stub.bin" in names and "OPENMV_N6-firmware.bin" in names
    sealed = (root / "build" / "OPENMV_N6-stub.bin").read_bytes()
    assert sealed[:256] == b"STUB" * 64 and len(sealed) == 0x10000   # sealed: the whole sector
    from openmv_ota.ota import stub_footer
    from openmv_ota.ota.keys import read_root_keys
    from openmv_ota.project.project import ProjectPaths
    assert stub_footer.verify(sealed, read_root_keys(ProjectPaths(root).root_keys))[0]


def test_a_non_ota_firmware_build_has_no_stub(make_project, monkeypatch):
    """No root keys to bake in, and stock firmware runs at the stock address."""
    monkeypatch.setattr(fw, "_run_make", _fake_make(["bin/firmware.bin"]))
    root, repo, _app = make_project()
    [r] = fw.build_firmware(root, firmware=repo)
    assert not any(o.name.endswith("-stub.bin") for o in r.outputs)


def test_an_ota_board_without_a_stub_layout_builds_no_stub(make_project, monkeypatch):
    monkeypatch.setattr(fw, "_run_make", _fake_make(["bin/firmware.bin"]))
    root, repo, _app = make_project(ota=True, boards=("OPENMV4",))       # app-only updates there
    [r] = fw.build_firmware(root, firmware=repo)
    assert not any(o.name.endswith("-stub.bin") for o in r.outputs)


def test_a_board_that_gives_nothing_up_gets_no_overlay(tmp_path):
    # nothing dropped, no stub, the full TFLM op set: built from the firmware's own board directory
    assert fw._board_overlay(tmp_path / "fw", "ARDUINO_NANO_RP2040_CONNECT", tmp_path / "t") is None
    assert not (tmp_path / "t").exists()


def test_board_overlay_asks_for_the_small_tflm_op_set_and_takes_a_feature_already_off(tmp_path):
    """Two things the firmware's larger TFLM library (2026-11) brought: boards that fit only
    with MICROPY_PY_ML_TFLM_SMALL, and a board whose stock config already ships a feature
    off that the table drops (the H7's find_datamatrices) -- which is agreement, not the
    disagreement the overlay refuses."""
    repo = tmp_path / "fw"
    bd = repo / "boards" / "OPENMV3"
    bd.mkdir(parents=True)
    (bd / "board_config.mk").write_text("PORT=stm32\nMICROPY_PY_ML_TFLM = 1\n")
    (bd / "imlib_config.h").write_text("#define IMLIB_ENABLE_DATAMATRICES\n"
                                       "#define IMLIB_ENABLE_FIND_DISPLACEMENT\n"
                                       "#define IMLIB_ENABLE_FIND_LBP\n")
    overlay = fw._board_overlay(repo, "OPENMV3", tmp_path / "t1")
    assert (overlay / "board_config.mk").read_text().endswith("\nMICROPY_PY_ML_TFLM_SMALL = 1\n")
    assert "// #define IMLIB_ENABLE_DATAMATRICES  // dropped by openmv-ota" in (
        overlay / "imlib_config.h").read_text()
    assert (overlay / "imlib_config.h").read_text().count("dropped by openmv-ota") == 3
    assert (bd / "board_config.mk").read_text() == "PORT=stm32\nMICROPY_PY_ML_TFLM = 1\n"   # tree untouched

    bd = repo / "boards" / "OPENMV4"
    bd.mkdir()
    (bd / "board_config.mk").write_text("PORT=stm32\n")
    (bd / "imlib_config.h").write_text(
        "// Enable find_datamatrices() (26 KB)\n// #define IMLIB_ENABLE_DATAMATRICES\n"
        "#define IMLIB_ENABLE_BARCODES\n#define IMLIB_ENABLE_FIND_DISPLACEMENT\n"
        "#define IMLIB_ENABLE_FIND_LBP\n#define IMLIB_ENABLE_LINPOLAR\n"
        "#define IMLIB_ENABLE_LOGPOLAR\n#define IMLIB_ENABLE_GET_SIMILARITY\n"
        "#define IMLIB_ENABLE_AGAST\n#define IMLIB_ENABLE_DESCRIPTOR\n")
    overlay = fw._board_overlay(repo, "OPENMV4", tmp_path / "t2")
    cfg = (overlay / "imlib_config.h").read_text()
    assert "// #define IMLIB_ENABLE_DATAMATRICES\n" in cfg                 # left as the firmware has it
    assert cfg.count("dropped by openmv-ota") == 8
    assert "TFLM_SMALL" not in (overlay / "board_config.mk").read_text()   # not a board the table names


def test_a_project_file_frozen_into_firmware_is_a_file_of_the_project(tmp_path):
    """What these paths name is frozen into an image that leaves the build machine. An
    `[ota].ca` of `/proc/self/environ` put the build's environment (its key passphrase, its
    token) in the firmware; so did a `certs/ca.pem`, or a `device/` module, that was a link."""
    from openmv_ota.build.errors import BuildError
    from openmv_ota.build.firmware import _project_bytes, _recovery_ca

    secret = tmp_path / "secret.txt"
    secret.write_text("PASSPHRASE=hunter2\n")
    root = tmp_path / "proj"
    (root / "certs").mkdir(parents=True)
    (root / "device").mkdir()
    (root / "certs" / "notes.txt").write_text("not a certificate\n")
    (root / "certs" / "link.pem").symlink_to(secret)
    (root / "device" / "openmv_log.py").symlink_to(secret)
    for ca in (str(secret), "../secret.txt", "certs/link.pem", "certs/../../secret.txt"):
        with pytest.raises(BuildError, match="must be a file inside the project"):
            _recovery_ca(_FakeProj(root, ca=ca), _FakeTarget())
    with pytest.raises(BuildError, match="does not look like a PEM certificate bundle"):
        _recovery_ca(_FakeProj(root, ca="certs/notes.txt"), _FakeTarget())
    (root / "certs" / "ca.pem").symlink_to(secret)                  # the default bundle too
    with pytest.raises(BuildError, match="must be a file inside the project"):
        _recovery_ca(_FakeProj(root), _FakeTarget(recovery_ca_bundle=True))
    with pytest.raises(BuildError, match="must be a file inside the project"):
        _project_bytes(_FakeProj(root), "device/openmv_log.py", "device/openmv_log.py")
    (root / "device" / "openmv_wdt.py").mkdir()                      # a directory of that name
    with pytest.raises(BuildError, match=r"device/openmv_wdt.py \('device/openmv_wdt.py'\) is a directory, not a file"):
        _project_bytes(_FakeProj(root), "device/openmv_wdt.py", "device/openmv_wdt.py")


def test_a_linked_device_module_fails_the_firmware_build(make_project, monkeypatch, tmp_path):
    from openmv_ota.build.errors import BuildError
    monkeypatch.setattr(fw, "_run_make", _fake_make(["bin/firmware.bin"]))
    root, repo, _app = make_project(ota=True)
    secret = tmp_path / "client.toml"
    secret.write_text('[server]\ntoken = "t"\n')
    log = Path(root) / "device" / "openmv_log.py"
    log.unlink()
    log.symlink_to(secret)
    with pytest.raises(BuildError, match="is a link"):
        fw.build_firmware(root, firmware=repo, keep_build_dir=True)



# --- the project's device modules against this tool's frozen code -----------------------------

def _drop_def(text, name):
    """``text`` without its top-level ``def name``: the copy an older openmv-ota scaffolded."""
    import re
    out, n = re.subn(r"(?ms)^def %s\(.*?(?=^\S)" % re.escape(name), "", text, count=1)
    assert n == 1, name
    return out


def test_a_device_module_older_than_boot_py_fails_the_firmware_build(make_project, monkeypatch):
    # Measured on the bench: a project made with 1.0.12 built under 1.0.14 froze its own
    # openmv_wdt (no stub_running) next to 1.0.14's boot.py, and every boot of that firmware
    # stopped on an AttributeError before the factory keys window opened.
    make = _fake_make(["bin/firmware.bin"])
    monkeypatch.setattr(fw, "_run_make", make)
    root, repo, _app = make_project(ota=True)
    wdt = Path(root) / "device" / "openmv_wdt.py"
    wdt.write_text(_drop_def(wdt.read_text(), "stub_running"))
    with pytest.raises(BuildError, match=r"^device/openmv_wdt.py has no stub_running, which boot.py "
                                         r"uses\. The project's copy is older than openmv-ota "
                                         r"\S+'s.*`openmv-ota project lib update` brings it up"):
        fw.build_firmware(root, firmware=repo)
    assert not any("clean" not in c for c in make.calls)            # refused before make ran


def test_every_stale_device_module_is_named(make_project, monkeypatch):
    monkeypatch.setattr(fw, "_run_make", _fake_make(["bin/firmware.bin"]))
    root, repo, _app = make_project(ota=True)
    wdt = Path(root) / "device" / "openmv_wdt.py"
    wdt.write_text(_drop_def(_drop_def(wdt.read_text(), "arm_for_install"), "stub_running"))
    log = Path(root) / "device" / "openmv_log.py"
    log.write_text(log.read_text().replace("\nlog = ", "\nlogger = "))
    with pytest.raises(BuildError) as e:
        fw.build_firmware(root, firmware=repo)
    msg = str(e.value)
    for gap in ("device/openmv_log.py has no log, which boot.py uses",
                "device/openmv_wdt.py has no stub_running, which boot.py uses",
                "device/openmv_wdt.py has no arm_for_install, which openmv_installer.py uses",
                "The project's copies are older", "brings them up to date"):
        assert gap in msg, (gap, msg)


def test_a_device_module_edited_but_complete_still_builds(make_project, monkeypatch):
    # The device modules are the project's own: an edit that keeps what this tool calls builds.
    monkeypatch.setattr(fw, "_run_make", _fake_make(["bin/firmware.bin"]))
    root, repo, _app = make_project(ota=True)
    wdt = Path(root) / "device" / "openmv_wdt.py"
    wdt.write_text(wdt.read_text().replace("ENABLED = False", "ENABLED = True")
                   + "\n\ndef my_own_helper():\n    return 1\n")
    r = fw.build_firmware(root, firmware=repo, keep_build_dir=True)[0]
    assert "def my_own_helper" in next(r.build_dir.rglob("openmv_wdt.py")).read_text()


def test_module_names_reads_what_import_reaches():
    names = fw._module_names(b"""
import os, a.b as ab
from x import y as z, w
A = 1
B: int = 2
C += 3
(D, [E]) = 4, [5]
def f():
    global G
class K:
    def method(self):
        pass
if A:
    H = 1
else:
    I = 2
try:
    J = 1
except ImportError:
    L = 2
finally:
    M = 3
for N in ():
    pass
with open(\"f\") as fh:
    O = 1
""")
    assert names == {"os", "ab", "z", "w", "A", "B", "C", "D", "E", "f", "G", "K", "H", "I", "J",
                     "L", "M", "N", "fh", "O"}                 # not `method`, not `y`, not `a`


@pytest.mark.parametrize("src", [
    b"from m import *\n",
    b"if X:\n    from m import *\n",
    b"try:\n    pass\nexcept Exception:\n    from m import *\n",
    b"def broken(:\n",
])
def test_module_names_does_not_guess(src):
    # A star import or a module that does not parse: nothing can be said, so nothing is refused
    # (mpy-cross reports the syntax error itself, with its line).
    assert fw._module_names(src) is None


def test_module_calls_follows_aliases_and_skips_what_is_asked_first():
    calls = fw._module_calls(b"""
import openmv_wdt as w, os
from openmv_log import log
w.feed()
if hasattr(w, "newer"):
    w.newer()
os.sep
""", {"openmv_wdt", "openmv_log"})
    assert calls == {"openmv_wdt": {"feed"}, "openmv_log": {"log"}}


def test_check_device_modules_with_nothing_or_unparsable_to_check(tmp_path):
    caller = tmp_path / "boot.py"
    caller.write_text("import openmv_wdt\nopenmv_wdt.feed()\n")
    fw._check_device_modules({}, [("boot.py", caller)])                  # nothing of the project's
    fw._check_device_modules({"openmv_wdt.py": b"def (:\n"}, [("boot.py", caller)])   # mpy-cross's
    with pytest.raises(BuildError, match="has no feed, which boot.py uses"):
        fw._check_device_modules({"openmv_wdt.py": b"X = 1\n"}, [("boot.py", caller)])

# --- the stub link guard ---------------------------------------------------------------------

def _elf(sections):
    """A 32-bit little-endian ELF that is only a section header table: ``sections`` are
    ``(flags, addr, size)``. Enough for the guard, which reads nothing else."""
    import struct
    shoff, shentsize = 52, 40
    header = bytearray(52)
    header[:6] = b"\x7fELF\x01\x01"
    struct.pack_into("<I", header, 32, shoff)
    struct.pack_into("<HH", header, 46, shentsize, len(sections))
    table = b"".join(struct.pack("<10I", 0, 1, flags, addr, 0, size, 0, 0, 4, 0)
                     for flags, addr, size in sections)
    return bytes(header) + table


def test_lowest_flash_address_counts_allocated_sections_in_the_window(tmp_path):
    elf = tmp_path / "f.elf"
    elf.write_bytes(_elf([(0x6, 0x70090000, 0x100),      # text: allocated, in the window
                          (0x2, 0x70090400, 0x40),       # rodata
                          (0x0, 0x70080000, 0x10),       # not allocated (a debug section)
                          (0x2, 0x70080000, 0),          # allocated but empty
                          (0x3, 0x24000000, 0x80)]))     # RAM: outside the window
    assert fw._lowest_flash_address(elf, 0x70080000, 0x70400000) == 0x70090000
    assert fw._lowest_flash_address(elf, 0x08000000, 0x08100000) is None


def test_stub_link_guard_refuses_a_firmware_linked_at_the_stock_origin(tmp_path):
    """openmv's gen_linker without the OMV_BOARD_CONFIG_DIR fix links the OTA firmware where the
    stock one goes, under the stub: the stub would jump into code shifted by its own size."""
    from openmv_ota.romfs.boards import get_board
    stub = get_board("OPENMV_N6").stub
    bdir = tmp_path / "build" / "OPENMV_N6" / "bin"
    fw._check_stub_link(tmp_path, "OPENMV_N6", stub)              # no ELF: nothing to check
    bdir.mkdir(parents=True)
    (bdir / "firmware.elf").write_bytes(_elf([(0x6, stub.firmware_dest, 0x1000)]))
    fw._check_stub_link(tmp_path, "OPENMV_N6", stub)              # linked where the stub runs it
    (bdir / "firmware.elf").write_bytes(_elf([(0x6, stub.origin, 0x1000)]))
    with pytest.raises(BuildError, match="linked at 0x%08X, but the boot stub runs it from 0x%08X"
                       % (stub.origin, stub.firmware_dest)) as e:
        fw._check_stub_link(tmp_path, "OPENMV_N6", stub)
    assert "OMV_BOARD_CONFIG_DIR" in str(e.value)


def test_stub_link_guard_reads_the_main_core_on_the_ae3(tmp_path):
    """The AE3 builds one ELF per core: the main (HP) core's is the one the stub runs."""
    from openmv_ota.romfs.boards import get_board
    stub = get_board("OPENMV_AE3").stub
    bdir = tmp_path / "build" / "OPENMV_AE3" / "bin"
    bdir.mkdir(parents=True)
    (bdir / "firmware_M55_HP.elf").write_bytes(_elf([(0x6, stub.origin, 0x1000)]))
    (bdir / "firmware.elf").write_bytes(_elf([(0x6, stub.firmware_dest, 0x1000)]))
    with pytest.raises(BuildError, match="OPENMV_AE3: the OTA firmware is linked at"):
        fw._check_stub_link(tmp_path, "OPENMV_AE3", stub)


def test_dfu_gate_guard_refuses_a_gate_the_tinyusb_object_bypasses(tmp_path):
    """The read block gates DFU uploads through boot_verify.o's tud_dfu_upload_cb. If the
    overlay's rename reached TinyUSB's own dfu_device.c, its callback would be the renamed
    reader (omv_ota_tree_upload) and a locked camera would read its flash back over USB.
    Refused after the build; a board without a DFU gate, or a build with no TinyUSB DFU object,
    is nothing to check."""
    boot = tmp_path / "build" / "OPENMV_N6" / "boot" / "lib" / "tinyusb" / "src" / "class" / "dfu"
    fw._check_dfu_gate_links(tmp_path, "ARDUINO_GIGA")       # no DFU gate on this bootloader
    fw._check_dfu_gate_links(tmp_path, "OPENMV_N6")          # no object built yet
    boot.mkdir(parents=True)
    obj = boot / "dfu_device.o"
    obj.write_bytes(b"\x7fELF\x00\x00tud_dfu_upload_cb\x00rest")   # the gate's callback, as today
    fw._check_dfu_gate_links(tmp_path, "OPENMV_N6")
    obj.write_bytes(b"\x7fELF\x00\x00omv_ota_tree_upload\x00rest")  # the rename leaked into TinyUSB
    with pytest.raises(BuildError, match="OPENMV_N6: the bootloader's DFU upload gate is bypassed"):
        fw._check_dfu_gate_links(tmp_path, "OPENMV_N6")
    obj.write_bytes(b"\x7fELF\x00\x00some_other_cb\x00rest")        # TinyUSB's callback renamed away
    with pytest.raises(BuildError, match="does not reference tud_dfu_upload_cb"):
        fw._check_dfu_gate_links(tmp_path, "OPENMV_N6")


def test_the_m4_dfu_gate_guard_checks_downloads_too(tmp_path):
    """The M4's gate takes both of TinyUSB's DFU callbacks (boot_gate.o): a rename that leaked into
    TinyUSB's object bypasses the download gate as surely as the upload's."""
    boot = tmp_path / "build" / "OPENMV2" / "boot" / "lib" / "tinyusb" / "src" / "class" / "dfu"
    boot.mkdir(parents=True)
    obj = boot / "dfu_device.o"
    obj.write_bytes(b"\x7fELF\x00tud_dfu_upload_cb\x00tud_dfu_download_cb\x00")
    fw._check_dfu_gate_links(tmp_path, "OPENMV2")
    obj.write_bytes(b"\x7fELF\x00tud_dfu_upload_cb\x00omv_ota_tree_download\x00")
    with pytest.raises(BuildError, match="OPENMV2: the bootloader's DFU download gate is bypassed"):
        fw._check_dfu_gate_links(tmp_path, "OPENMV2")
    obj.write_bytes(b"\x7fELF\x00tud_dfu_upload_cb\x00")
    with pytest.raises(BuildError, match="does not reference tud_dfu_download_cb"):
        fw._check_dfu_gate_links(tmp_path, "OPENMV2")


def test_the_m4_bootloader_gates_dfu_and_its_firmware_locks_down(make_project, monkeypatch):
    """The M4 has no stub to check: its bootloader gets the DFU gate (boot_gate.o, linked into
    the bootloader alone, both callbacks renamed behind it), keeps its jump, and still ends its DFU
    partition where the keys begin; its firmware asks the stub tree for the lockdown."""
    from openmv_ota.build import stub as stub_mod
    made = []
    real = stub_mod._run_make
    monkeypatch.setattr(stub_mod, "_run_make", lambda args: (made.append(list(args)), real(args)))
    seen = _overlay_spy(monkeypatch)
    root, repo, _app = make_project(boards=("OPENMV2",), ota=True, ca="tiny")
    fw.build_firmware(root, firmware=repo, boards=["OPENMV2"], keep_build_dir=False)
    [gate] = [a for a in made if a[-1] == "boot_gate"]
    assert "BOARD=OPENMV2" in gate
    assert [a for a in made if a[-1] == "lockdown"]                 # no stub, and still locks down
    assert not [a for a in made if a[-1] == "boot_verify"]
    assert seen["tmp"]["boot_gate.o"] == b"\x7fELF boot gate"
    obj = next(line for line in seen["h"].splitlines() if line.startswith("INPUT("))
    assert obj.endswith("/boot_gate.o)")
    assert ("#if defined(LINKER_SCRIPT) && defined(BOOTLOADER) && !defined(OMV_OTA_BOOT_GATE)\n"
            "#define OMV_OTA_BOOT_GATE\n" + obj + "\n#endif\n") in seen["h"]
    assert seen["boot"].endswith("#define tud_dfu_download_cb omv_ota_tree_download\n"
                                 "#define tud_dfu_upload_cb omv_ota_tree_upload\n")
    assert ".rdonly = 1, .start = 0x08000000, .limit = 0x08007000" in seen["boot"]
    assert "omv_ota_boot_check" not in seen["mk"]                   # its jump, as it was


def test_an_m4_tree_whose_bootloader_cannot_be_gated_is_refused(tmp_path):
    overlay = tmp_path / "board"
    overlay.mkdir()
    (overlay / "board_config.h").write_text("#define X 1\n")
    fw._bootloader_gates_dfu(None, "OPENMV4P", overlay, tmp_path, 1)    # checks a stub: no gate
    assert (overlay / "board_config.h").read_text() == "#define X 1\n"
    with pytest.raises(BuildError, match="OPENMV2: no boot_config.h"):
        fw._bootloader_gates_dfu(None, "OPENMV2", overlay, tmp_path, 1)


def test_a_mislinked_ota_build_is_refused_before_anything_is_collected(make_project, monkeypatch):
    from openmv_ota.romfs.boards import get_board
    stub = get_board("OPENMV_N6").stub
    fake = _fake_make(["bin/firmware.bin"])

    def make(repo, args):
        fake(repo, args)
        if "clean" not in args:
            (Path(repo) / "build" / "OPENMV_N6" / "bin" / "firmware.elf").write_bytes(
                _elf([(0x6, stub.origin, 0x1000)]))
    monkeypatch.setattr(fw, "_run_make", make)
    monkeypatch.setattr(fw, "_collect_outputs", lambda *a: pytest.fail("collected a mislinked firmware"))
    root, repo, _app = make_project(ota=True)
    with pytest.raises(BuildError, match="the camera would not start"):
        fw.build_firmware(root, firmware=repo)


# --- carrying openmv's gen_linker fix ---------------------------------------------------------

_STOCK_GENLINK = (
    "import argparse\nimport os\nimport sys\n\n\ndef main():\n"
    "    board_dir = f\"boards/{args.board}\"\n"
    "    cpp_flags += [f\"-I{board_dir}\"]\n")


def test_the_build_runs_a_gen_linker_that_follows_the_overlay(tmp_path):
    """openmv's generator read boards/<board>/board_config.h whatever the overlay said; until
    the checkout has the fix, the build runs a corrected copy from its own wrapper dir."""
    repo, tmp = tmp_path / "fw", tmp_path / "fw" / "build" / "openmv-ota-OPENMV_N6"
    (repo / "tools").mkdir(parents=True)
    tmp.mkdir(parents=True)
    assert fw._gen_linker_for_overlay(repo, tmp) is None             # no generator at all
    (repo / "tools" / "gen_linker.py").write_text(_STOCK_GENLINK)
    rel = fw._gen_linker_for_overlay(repo, tmp)
    assert rel == "../build/openmv-ota-OPENMV_N6/gen_linker.py"
    copy = (repo / "tools" / rel).resolve().read_text()
    assert fw._GENLINK_FIXED in copy and fw._GENLINK_STOCK not in copy
    assert (repo / "tools" / "gen_linker.py").read_text() == _STOCK_GENLINK   # the tree untouched


def test_a_gen_linker_that_has_the_fix_runs_as_is(tmp_path):
    (tmp_path / "tools").mkdir()
    (tmp_path / "tools" / "gen_linker.py").write_text(
        _STOCK_GENLINK.replace(fw._GENLINK_STOCK, fw._GENLINK_FIXED))
    assert fw._gen_linker_for_overlay(tmp_path, tmp_path) is None


def test_a_gen_linker_it_does_not_recognize_runs_as_is(tmp_path):
    # the H7 Plus's WINC branch reads the overlay through an argument the port passes: built
    # as it is, and _check_stub_link refuses the firmware only if it links in the wrong place
    (tmp_path / "tools").mkdir()
    (tmp_path / "tools" / "gen_linker.py").write_text(
        "import os\nboard_dir = (args.board_dir or f\"boards/{args.board}\").rstrip(\"/\")\n")
    assert fw._gen_linker_for_overlay(tmp_path, tmp_path) is None
    (tmp_path / "tools" / "gen_linker.py").write_text(_STOCK_GENLINK.replace("import os\n", ""))
    assert fw._gen_linker_for_overlay(tmp_path, tmp_path) is None


def test_an_ota_stub_build_passes_the_corrected_generator_to_make(make_project, monkeypatch):
    fake = _fake_make(["bin/firmware.bin"])
    monkeypatch.setattr(fw, "_run_make", fake)
    monkeypatch.setattr(fw, "_relink_text2", lambda *a: None)
    seen = []
    monkeypatch.setattr(fw, "_gen_linker_for_overlay",
                        lambda repo, tmp: seen.append(tmp) or "../build/x/gen_linker.py")
    root, repo, _app = make_project(ota=True)
    try:
        fw.build_firmware(root, firmware=repo)
    except BuildError:
        pass                    # what follows the make (the stub, ...) is not under test here
    build = next(c for c in fake.calls if "clean" not in c)
    assert "GENLINK=../build/x/gen_linker.py" in build
    assert seen == [repo / "build" / "openmv-ota-OPENMV_N6"]      # written beside the overlay


# --- frozen modules an OTA firmware leaves out ------------------------------------------------

_M4_MANIFEST = ('include("$(MPY_DIR)/extmod/asyncio")\n'
                'freeze ("$(OMV_LIB_DIR)/", "_boot.py")\n'
                'freeze ("$(OMV_LIB_DIR)/", "rpc.py")\n'
                + "".join('freeze ("$(OMV_LIB_DIR)/", "%s.py")\n' % m
                          for m in ("rtsp", "mqtt", "modbus", "ssd1306", "bno055", "vl53l1x",
                                    "tb6612")))


def test_the_m4_ota_firmware_leaves_its_add_on_drivers_out(tmp_path):
    """The OpenMV Cam M4 ran 9.4 KB past its 832 KB code region once the firmware took
    TrueType fonts; its add-on and network drivers come out of a copy of its manifest, rpc and
    the rest stay, and the firmware tree is not touched."""
    repo = tmp_path / "fw"
    (repo / "boards" / "OPENMV2").mkdir(parents=True)
    (repo / "boards" / "OPENMV2" / "manifest.py").write_text(_M4_MANIFEST)
    out = fw._board_manifest(repo, "OPENMV2", tmp_path)
    assert out == tmp_path / "board_manifest.py"
    text = out.read_text()
    for m in ("rtsp", "mqtt", "modbus", "ssd1306", "bno055", "vl53l1x", "tb6612"):
        assert '# freeze ("$(OMV_LIB_DIR)/", "%s.py")  # left out by openmv-ota' % m in text
    assert '\nfreeze ("$(OMV_LIB_DIR)/", "rpc.py")\n' in text
    assert '\nfreeze ("$(OMV_LIB_DIR)/", "_boot.py")\n' in text
    assert (repo / "boards" / "OPENMV2" / "manifest.py").read_text() == _M4_MANIFEST
    # a board that leaves nothing out includes its own manifest
    assert fw._board_manifest(repo, "OPENMV4", tmp_path) == repo / "boards" / "OPENMV4" / "manifest.py"


def test_a_manifest_that_disagrees_with_the_table_or_cannot_move_is_refused(tmp_path):
    repo = tmp_path / "fw"
    bd = repo / "boards" / "OPENMV2"
    bd.mkdir(parents=True)
    with pytest.raises(BuildError, match="manifest.py not found"):
        fw._board_manifest(repo, "OPENMV2", tmp_path)
    (bd / "manifest.py").write_text(_M4_MANIFEST.replace('"mqtt.py"', '"other.py"'))
    with pytest.raises(BuildError, match="does not freeze mqtt.py"):
        fw._board_manifest(repo, "OPENMV2", tmp_path)
    (bd / "manifest.py").write_text('include("manifest_common.py")\n' + _M4_MANIFEST)
    with pytest.raises(BuildError, match="relative to its own directory"):
        fw._board_manifest(repo, "OPENMV2", tmp_path)


def test_the_wrapper_manifest_includes_the_trimmed_copy(make_project):
    root, repo, _app = make_project(boards=("OPENMV2",), ota=True, ca="tiny")
    from openmv_ota.project.project import load_project
    tmp = fw._write_wrapper_manifest(load_project(root, firmware=repo, verify=False), repo,
                                     "OPENMV2", {})
    assert (tmp / "manifest.py").read_text().startswith(
        'include("%s")' % (tmp / "board_manifest.py").as_posix())


def test_the_stub_wdt_module_goes_in_on_a_stub_board_only(tmp_path):
    """``stub_wdt`` (the firmware's view of the watchdog the stub arms) is dropped into
    ``modules/`` on a board with a boot stub, never clobbers a file already there, and is not
    built on a board without one."""
    from openmv_ota.build import firmware as fw
    repo = tmp_path / "openmv"
    assert fw._install_stub_wdt_module(repo, "OPENMV4") is None
    dst = fw._install_stub_wdt_module(repo, "OPENMV_RT1060")
    assert dst == repo / "modules" / "stub_wdt.c"
    assert "MP_REGISTER_MODULE(MP_QSTR_stub_wdt" in dst.read_text()
    assert fw._install_stub_wdt_module(repo, "OPENMV_N6") is None   # not clobbered


def test_the_lockdown_module_goes_in_where_the_lockdown_links_only(tmp_path):
    """``lockdown`` (the lockdown's answer, for the frozen Python) goes into the firmware's
    modules/ only where the firmware links the lockdown it calls; an existing file is kept."""
    from openmv_ota.build import firmware as fw
    repo = tmp_path / "fw"
    assert fw._install_lockdown_module(repo, False) is None
    dst = fw._install_lockdown_module(repo, True)
    assert dst == repo / "modules" / "lockdown_mod.c"
    src = dst.read_text()
    assert "MP_REGISTER_MODULE(MP_QSTR_lockdown" in src
    assert "omv_ota_lockdown_closed()" in src
    assert fw._install_lockdown_module(repo, True) is None   # not clobbered


def test_the_lockdown_object_keeps_the_answer_its_module_asks_for():
    """The lockdown object keeps only the symbols it names global (the stub Makefile's
    LOCKDOWN_ENTRY), so the answer the module calls has to be one of them, or the firmware's
    link finds no such function."""
    from openmv_ota.build import firmware as fw
    from openmv_ota.build import stub as stub_mod
    mk = (stub_mod.STUB_DIR / "Makefile").read_text()
    entry = mk.split("LOCKDOWN_ENTRY :=", 1)[1].split("\nifeq", 1)[0]
    assert "omv_ota_lockdown_closed" in entry.split()
    src = (stub_mod.STUB_DIR / "common" / "lockdown.c").read_text()
    assert "\nbool omv_ota_lockdown_closed(void) {" in src
    assert "bool omv_ota_lockdown_closed(void);" in fw._LOCKDOWN_C.read_text()


def test_a_project_with_a_rom_key_table_gets_a_signed_bootloader(make_project, monkeypatch):
    """`project keys rom create` gives the N6 a boot ROM key table: the build then puts a
    bootloader signed with ROM key 0 where the tree's unsigned one would go. Without a table the
    tree's is collected as it was."""
    import subprocess as sp

    from openmv_ota.flash.errors import FlashError
    from openmv_ota.project import secure_boot
    monkeypatch.setattr(fw, "_run_make", _fake_make(["bin/firmware.bin", "bin/bootloader.bin"]))
    monkeypatch.setattr(fw, "_ensure_mpy_cross", lambda repo: None)
    import openmv_ota.flash.tools as tools
    monkeypatch.setattr(tools, "find_signing_tool", lambda sdk_home: "/sdk/SigningTool")
    signed = []

    def sign(root, board, elf, out, *, tool, objcopy, key_passphrase_file=None):
        signed.append((board, elf, tool, objcopy))
        Path(out).write_bytes(b"SIGNED")
    monkeypatch.setattr(secure_boot, "sign_bootloader", sign)
    root, repo, _app = make_project(ota=True)
    with open(Path(repo) / ".git" / "info" / "exclude", "a") as f:   # as a real tree ignores it
        f.write("/build/\n")               # not the toolkit's own build/
    fw.build_firmware(root, firmware=repo)
    assert signed == [] and (root / "build" / "OPENMV_N6-bootloader.bin").read_bytes() == b"FW"

    secure_boot.create(root, "OPENMV_N6")
    fw.build_firmware(root, firmware=repo)
    [(board, elf, tool, objcopy)] = signed
    assert board == "OPENMV_N6" and elf.as_posix().endswith("/build/OPENMV_N6/bin/bootloader.elf")
    assert tool == "/sdk/SigningTool" and objcopy.endswith("objcopy")
    assert (root / "build" / "OPENMV_N6-bootloader.bin").read_bytes() == b"SIGNED"

    for err, match in ((ProjectError("bad table"), "OPENMV_N6: bad table"),
                       (FlashError("STM32_SigningTool_CLI not found"), "OPENMV_N6: STM32_Signing"),
                       (OSError("no elf"), "signing the bootloader for the boot ROM failed: no elf"),
                       (sp.CalledProcessError(1, ["objcopy"]), "for the boot ROM failed")):
        def boom(*a, _e=err, **k):
            raise _e
        monkeypatch.setattr(secure_boot, "sign_bootloader", boom)
        with pytest.raises(BuildError, match=match):
            fw.build_firmware(root, firmware=repo)


# The start of each board's DFU partition table, as openmv has it (2026-12), and where it must
# end: the boards that keep the camera's private keys in flash, after the bootloader.
_BOOT_PARTITION = {
    "OPENMV2": ("{ .type = PTYPE_AXI_FLASH, .region =  -1, .rdonly = 1, .start = 0x08000000, .limit = 0x08008000, .attr = 0 }, // Boot", "0x08007000"),
    "OPENMV3": ("{ .type = PTYPE_AXI_FLASH, .region =  -1, .rdonly = 1, .start = 0x08000000, .limit = 0x08008000, .attr = 0 }, // Boot", "0x08007000"),
    "OPENMV4": ("{ .type = PTYPE_AXI_FLASH, .region =  -1, .rdonly = 1, .start = 0x08000000, .limit = 0x08020000, .attr = 0 }, // Boot", "0x0801F000"),
    "OPENMV4P": ("{ .type = PTYPE_AXI_FLASH, .region =  -1, .rdonly = 1, .start = 0x08000000, .limit = 0x08020000, .attr = 0 }, // Boot", "0x0801F000"),
    "OPENMVPT": ("{ .type = PTYPE_AXI_FLASH, .region =  -1, .rdonly = 1, .start = 0x08000000, .limit = 0x08020000, .attr = 0 }, // Boot", "0x0801F000"),
    "OPENMV_AE3": ("{ .type = PTYPE_AXI_FLASH, .region= 4, .rdonly = 1, .start = 0x80000000, .limit = 0x80020000, .attr = MEMATTR_NORMAL_RA },", "0x8001F000"),
    "OPENMV_N6": ("{ .type = PTYPE_SPI_FLASH, .region = -1, .rdonly = 1, .start = 0x00000000, .limit = 0x00080000, .attr = 0 }, // Boot", "0x0007F000"),
}


def test_the_boards_that_keep_keys_in_flash_are_the_ones_checked():
    from openmv_ota.romfs.boards import load_boards
    assert {n for n, b in load_boards().items()
            if b.secure_element and b.secure_element["chip"] == "soft"} == set(_BOOT_PARTITION)


@pytest.mark.parametrize("name", _BOOT_PARTITION)
def test_the_bootloader_does_not_give_out_the_cameras_private_keys(tmp_path, name):
    """A DFU upload of the bootloader's partition read them out over USB, locked camera or not."""
    entry, keys = _BOOT_PARTITION[name]
    rest = ("  { .type = PTYPE_AXI_FLASH, .region =  -1, .rdonly = 0, .start = 0x08020000, .limit = 0x08040000, .attr = 0 },\n"
            "  { .type = PTYPE_SPI_FLASH, .region=-1, .rdonly = 0, .start = 0x00800000, .limit = 0x02000000, .attr = 0 },\n")
    xip = ("static const partition_t OMV_BOOT_XIP_PARTITIONS[] = {\n"
           "  { .type = PTYPE_XIP_FLASH, .region = 0, .rdonly = 1, .start = 0x70000000, .limit = 0x78000000, .attr = 0 },\n};\n")
    text = ("#define X 1\nstatic const partition_t OMV_BOOT_DFU_PARTITIONS[] = {\n  " + entry + "\n" + rest
            + "};\n" + xip)
    cfg = tmp_path / "boot_config.h"
    cfg.write_text(text)
    fw._bootloader_keeps_keys(name, tmp_path)
    old = re.search(r"\.limit = (0x\w+)", entry)[1]
    assert int(old, 16) - int(keys, 16) == 0x1000                 # exactly the key area is cut off
    assert cfg.read_text() == text.replace(entry, entry.replace(old, keys))
    fw._bootloader_keeps_keys(name, tmp_path)                     # a tree that already does
    assert cfg.read_text() == text.replace(entry, entry.replace(old, keys))


def test_the_bootloader_key_check_and_its_refusal(tmp_path):
    fw._bootloader_keeps_keys("OPENMV4", tmp_path)                # a tree with no boot_config.h
    cfg = tmp_path / "boot_config.h"
    assert not cfg.exists()
    cfg.write_text("// no table\n")
    fw._bootloader_keeps_keys("OPENMV_RT1060", tmp_path)          # keys in a chip of their own
    with pytest.raises(BuildError, match="OPENMV4: no DFU partitions in boot_config.h"):
        fw._bootloader_keeps_keys("OPENMV4", tmp_path)


def test_an_ota_build_hands_the_bootloader_its_partitions(make_project, monkeypatch):
    """The copy of the board directory make is given has them, and the tree's own does not."""
    fake = _fake_make(["bin/firmware.bin"])
    monkeypatch.setattr(fw, "_ensure_mpy_cross", lambda repo: None)
    root, repo, _app = make_project(boards=("OPENMV_N6",), ota=True)
    seen = []

    def spy(repo_, args):
        for a in args:
            if a.startswith("OMV_BOARD_CONFIG_DIR="):
                seen.append((Path(a.split("=", 1)[1]) / "boot_config.h").read_text())
        return fake(repo_, args)
    monkeypatch.setattr(fw, "_run_make", spy)
    fw.build_firmware(root, firmware=repo)
    assert seen and all(".rdonly = 1, .start = 0x00000000, .limit = 0x0007F000" in t for t in seen)
    assert ".limit = 0x00080000" in (Path(repo) / "boards" / "OPENMV_N6" / "boot_config.h").read_text()


def test_a_rom_signed_bootloader_takes_a_new_one_over_dfu(tmp_path, make_project):
    """Its own DFU partition is writable; the mapped view of the flash, and the tree, are left
    alone. Without a table nothing changes."""
    from types import SimpleNamespace

    from openmv_ota.project import secure_boot
    root, repo, _app = make_project(ota=True)
    p = SimpleNamespace(root=root)
    tree = repo / "boards" / "OPENMV_N6" / "boot_config.h"
    cfg = tmp_path / "boot_config.h"
    before = tree.read_text()
    cfg.write_text(before)
    fw._bootloader_rewritable(p, "OPENMV_N6", tmp_path)
    fw._bootloader_rewritable(p, "OPENMV_RT1060", tmp_path)                # HAB's table, not this one
    assert cfg.read_text() == before

    secure_boot.create(root, "OPENMV_N6")
    fw._bootloader_rewritable(p, "OPENMV_N6", tmp_path)
    assert cfg.read_text() == before.replace(".rdonly = 1, .start = 0x00000000", ".rdonly = 0, .start = 0x00000000")
    assert cfg.read_text().count(".rdonly = 1") == 1                       # the mapped view's
    assert tree.read_text() == before

    for text in (cfg.read_text(),                                          # already writable
                 before.replace(".rdonly = 1, .start = 0x00000000", ".start = 0x00000000, .rdonly = 1"), ""):
        cfg.write_text(text)
        with pytest.raises(BuildError, match="OPENMV_N6: boot_config.h has no read-only DFU partition"):
            fw._bootloader_rewritable(p, "OPENMV_N6", tmp_path)
    secure_boot.table_path(root, "OPENMV_N6").write_text("{")
    with pytest.raises(BuildError, match="OPENMV_N6: "):
        fw._bootloader_rewritable(p, "OPENMV_N6", tmp_path)


# --- AE3: the TOC signed with the project's Alif keys -----------------------------------------

@pytest.fixture(scope="module")
def _alif_rsa():
    from cryptography.hazmat.primitives.asymmetric import rsa
    return [rsa.generate_private_key(public_exponent=65537, key_size=3072) for _ in range(3)]


@pytest.fixture
def alif_keys_for(monkeypatch, _alif_rsa):
    """Make a project's Alif keys from the module's RSA-3072 keys (they are slow to make)."""
    from cryptography.hazmat.primitives.asymmetric import rsa

    from openmv_ota.project import alif_keys

    def make(root):
        pool = iter(_alif_rsa)
        monkeypatch.setattr(rsa, "generate_private_key", lambda **kw: next(pool))
        return alif_keys.create(root, "OPENMV_AE3")
    return make


_AE3_TOC_CFG = {"DEVICE": {"binary": "app-device-config-ae3.json", "signed": False},
                "HP_BOOT": {"binary": "bootloader.bin", "mramAddress": "0x80000000", "signed": False},
                "HP_APP": {"binary": "firmware_M55_HP.bin", "flags": ["deferred"], "signed": False}}
_RULES = {"firewall_components": [{"component_id": 4, "configured_regions": []}]}


def _alif_tree(repo, where="boards/OPENMV_AE3", cfg=_AE3_TOC_CFG, toolkit=True):
    """The firmware tree's TOC config (in the board directory, or ports/alif before that) and
    Alif's toolkit, with its sample key where the copy replaces it."""
    import json
    if cfg is not None:
        (repo / where).mkdir(parents=True, exist_ok=True)
        (repo / where / "alif_cfg.json").write_text(json.dumps(cfg))
    if toolkit:
        tk = repo / "tools" / "alif" / "toolkit"
        (tk / "utils" / "key").mkdir(parents=True, exist_ok=True)
        (tk / "app-gen-toc.py").write_text("#!/usr/bin/env python3\n")
        (tk / "utils" / "key" / "OEMSBContent.pem").write_text("SAMPLE")
        configs = tk / "build" / "config"
        configs.mkdir(parents=True, exist_ok=True)
        (configs / "app-device-config.json").write_text(json.dumps({"firewall": _RULES, "clocks": "E7"}))
        (configs / "app-device-config-ae3.json").write_text(json.dumps(
            {"firewall": {"firewall_components": []}, "clocks": "AE3"}))


def _pin(root, repo, git_cmd):
    """Commit what a test added to the firmware tree and re-peg the project on it."""
    from openmv_ota.project import project as proj
    with open(Path(repo) / ".gitignore", "a") as f:
        f.write("/build/\n")               # not the toolkit's own build/
    git_cmd(repo, "add", "-A")
    git_cmd(repo, "commit", "-q", "-m", "the Alif TOC config and toolkit")
    proj.sync_project(root, firmware=repo, install_sdk=False, allow_dirty=False,
                      sdk_home_override=proj._local_sdk_home(proj.ProjectPaths(root)),
                      now="2026-01-01T00:00:00Z")


def _toolkit_signs(fake, seen, *, sign=True):
    """A make that, on the build call, writes the TOC the way Alif's toolkit does from
    ALIF_TOC_CONFIG, with the key and certificates at ALIF_TOOLS."""
    import json

    from cryptography.hazmat.primitives import serialization

    from openmv_ota.project import alif_keys as ak

    def make(repo_, args):
        fake(repo_, args)
        seen.setdefault("calls", []).append(list(args))
        if "clean" in args:
            return
        kv = dict(a.split("=", 1) for a in args if "=" in a)
        seen["cfg"] = json.loads(Path(kv["ALIF_TOC_CONFIG"]).read_text())
        tk = seen["toolkit"] = Path(kv["ALIF_TOOLS"])
        bdir = Path(repo_) / "build" / "OPENMV_AE3" / "bin"
        boot = bytes(range(256)) * 64
        (bdir / "bootloader.bin").write_bytes(boot)
        config = tk / "build" / "config" / seen["cfg"]["DEVICE"]["binary"]
        seen["device"] = json.loads(config.read_text())
        key = serialization.load_pem_private_key((tk / ak.TOOLKIT_KEYS["content"]).read_bytes(),
                                                 (tk / ak.TOOLKIT_UNLOCK).read_bytes())
        chain = (tk / "cert/OEMSBKey1.crt").read_bytes() + (tk / "cert/OEMSBKey2.crt").read_bytes()
        images = {n: boot if n == "HP_BOOT" else config.read_bytes() for n in seen["cfg"]}
        toc = alif_toc.build(chain, key, images, unsigned=[
            n for n, e in seen["cfg"].items() if not (sign and e["signed"])])
        (bdir / "firmware_pad.toc").write_bytes(toc)
    return make


def test_an_ae3_build_signs_the_toc_with_the_projects_keys(
        make_project, monkeypatch, alif_keys_for, git_cmd):
    """With `project keys rom create -b OPENMV_AE3`, the build hands the firmware's TOC rule a
    config whose every entry is signed and a private copy of the toolkit holding the content key
    and the firewall rules; the TOC it collects is checked against the project's keys, and the
    copy is gone when the build ends. The firmware tree's own toolkit is left as it was. The copy's path is not an input: a second build is still incremental."""
    from openmv_ota.flash import alif
    from openmv_ota.project import alif_keys
    root, repo, _app = make_project(ota=True, boards=("OPENMV_AE3",))
    alif_keys_for(root)
    _alif_tree(repo)
    _pin(root, repo, git_cmd)
    monkeypatch.setattr(fw, "_ensure_mpy_cross", lambda repo: None)
    seen = {}
    monkeypatch.setattr(fw, "_run_make", _toolkit_signs(
        _fake_make(["bin/firmware_M55_HP.bin", "bin/firmware_M55_HE.bin"]), seen))
    [r] = fw.build_firmware(root, firmware=repo, keep_build_dir=False)
    assert {n: e["signed"] for n, e in seen["cfg"].items()} == {"DEVICE": True, "HP_BOOT": True}
    assert seen["device"] == {"firewall": _RULES, "clocks": "AE3"}       # its own, but the rules
    assert "component_id" not in (
        repo / "tools/alif/toolkit/build/config/app-device-config-ae3.json").read_text()
    assert not seen["toolkit"].parent.exists()                    # the signing copy is removed
    assert "OPENMV_AE3-firmware_pad.toc" in {o.name for o in r.outputs}
    # ...and the signature a provisioned SE wants with each image `flash bootloader` writes
    out, keys = root / "build", alif_keys.read(root, "OPENMV_AE3")
    content = alif_keys.content_key(root, "OPENMV_AE3")
    for image, data, addr in (
            ("bootloader.bin", (out / "OPENMV_AE3-bootloader.bin").read_bytes(), 0x80000000),
            ("key_area.bin", bytes(4096), 0x8001F000),
            ("firmware_pad.toc", (out / "OPENMV_AE3-firmware_pad.toc").read_bytes(), 0x8057E000)):
        sig = out / ("OPENMV_AE3-%s.sign" % image)
        assert sig in r.outputs
        unsigned = len(sig.read_bytes()) - 20 - alif_keys.KEY_BYTES     # what comes before the RSA
        want = alif_keys.mram_signature(keys, content, alif.padded(data), addr)
        assert sig.read_bytes()[:unsigned] == want[:unsigned] and sig.read_bytes()[-20:] == want[-20:]
    stamp = repo / "build" / "OPENMV_AE3" / fw._INPUTS_STAMP
    first = stamp.read_text()
    fw.build_firmware(root, firmware=repo, keep_build_dir=False, incremental=True)
    assert stamp.read_text() == first
    assert not any("clean" in c for c in seen["calls"][2:])       # the second build: no clean


def test_an_ae3_build_refuses_a_toc_its_keys_did_not_sign(make_project, monkeypatch, alif_keys_for,
                                                          git_cmd):
    root, repo, _app = make_project(ota=True, boards=("OPENMV_AE3",))
    alif_keys_for(root)
    _alif_tree(repo)
    _pin(root, repo, git_cmd)
    monkeypatch.setattr(fw, "_ensure_mpy_cross", lambda repo: None)
    seen = {}
    monkeypatch.setattr(fw, "_run_make", _toolkit_signs(
        _fake_make(["bin/firmware_M55_HP.bin", "bin/firmware_M55_HE.bin"]), seen, sign=False))
    with pytest.raises(BuildError, match="OPENMV_AE3: the TOC's DEVICE entry does not carry"):
        fw.build_firmware(root, firmware=repo, keep_build_dir=False)
    assert not seen["toolkit"].parent.exists()


def test_the_ae3_toc_config_and_its_refusals(tmp_path, alif_keys_for):
    import json
    from types import SimpleNamespace

    from openmv_ota.project import alif_keys
    root = tmp_path / "proj"
    root.mkdir()
    p = SimpleNamespace(root=root)
    repo, tmp = tmp_path / "fw", tmp_path / "w"
    tmp.mkdir()
    assert fw._alif_signed_toc_config(p, repo, "OPENMV_N6", None, tmp) is None
    assert fw._alif_signed_toc_config(p, repo, "OPENMV_AE3", None, tmp) is None      # no keys
    alif_keys_for(root)
    with pytest.raises(BuildError, match="no alif_cfg.json in boards/OPENMV_AE3 or ports/alif"):
        fw._alif_signed_toc_config(p, repo, "OPENMV_AE3", None, tmp)
    _alif_tree(repo, where="ports/alif", toolkit=False)            # a tree from before boards/
    out = fw._alif_signed_toc_config(p, repo, "OPENMV_AE3", None, tmp)
    # what the SE takes is signed, and the entries it defers are left out
    assert out == tmp / "alif_cfg.json" and json.loads(out.read_text()) == {
        n: {**_AE3_TOC_CFG[n], "signed": True} for n in ("DEVICE", "HP_BOOT")}
    for cfg in ({"HP_APP": {}}, {"HP_BOOT": {}}, {"DEVICE": _AE3_TOC_CFG["DEVICE"]}, {"HP_BOOT": 1}, []):
        _alif_tree(repo, cfg=cfg, toolkit=False)
        with pytest.raises(BuildError, match="has no DEVICE and HP_BOOT entries to sign"):
            fw._alif_signed_toc_config(p, repo, "OPENMV_AE3", None, tmp)
    alif_keys.table_path(root, "OPENMV_AE3").write_text("{")
    with pytest.raises(BuildError, match="OPENMV_AE3: .*OPENMV_AE3.json"):
        fw._alif_signed_toc_config(p, repo, "OPENMV_AE3", None, tmp)


def test_the_ae3_device_config_gets_firewall_rules(tmp_path):
    """A provisioned chip's firewall is on: a TOC whose device config opens nothing leaves a
    camera that cannot reach its own memory."""
    import json
    _alif_tree(tmp_path)
    tk, board = tmp_path / "tools/alif/toolkit", tmp_path / "boards/OPENMV_AE3"
    default, ae3 = (tk / "build/config" / n for n in ("app-device-config.json", "app-device-config-ae3.json"))
    cfg = board / "alif_cfg.json"

    def opened():
        fw._alif_open_firewall("OPENMV_AE3", tk, board, cfg)
        return json.loads(ae3.read_text())
    assert opened() == {"firewall": _RULES, "clocks": "AE3"}
    theirs = {"firewall": {"firewall_components": [{"component_id": 11}]}}     # rules it came with stay
    ae3.write_text(json.dumps(theirs))
    assert opened() == theirs

    ae3.write_text("{}")                                          # no firewall section at all
    default.write_text("{}")                                      # and none to give it
    with pytest.raises(BuildError, match="no firewall rules for the TOC's device config: app-device-config.json"):
        opened()
    default.unlink()
    with pytest.raises(BuildError, match="no firewall rules for the TOC's device config"):
        opened()
    ae3.write_text("[]")
    with pytest.raises(BuildError, match="no firewall rules for the TOC's device config"):
        opened()

    own = board / "app-device-config.json"                        # the firmware's TOC rule takes this one
    own.write_text(json.dumps(theirs))
    fw._alif_open_firewall("OPENMV_AE3", tk, board, cfg)
    assert ae3.read_text() == "[]"                                # so the toolkit's does not matter
    own.write_text(json.dumps({"firewall": {"firewall_components": []}}))
    with pytest.raises(BuildError, match="app-device-config.json has no firewall rules: a camera provisioned"):
        fw._alif_open_firewall("OPENMV_AE3", tk, board, cfg)


def test_the_ae3_toc_signer_and_its_refusals(tmp_path, alif_keys_for):
    from types import SimpleNamespace

    from openmv_ota.project import alif_keys
    from openmv_ota.project.project import ProjectPaths
    root = tmp_path / "proj"
    root.mkdir()
    p = SimpleNamespace(root=root)
    repo = tmp_path / "fw"
    with pytest.raises(BuildError, match="no Alif toolkit at"):
        fw._alif_toc_signer(p, repo, "OPENMV_AE3", None)
    _alif_tree(repo, cfg=None)
    alif_keys_for(root)
    tk = fw._alif_toc_signer(p, repo, "OPENMV_AE3", None)
    assert (tk / alif_keys.TOOLKIT_UNLOCK).exists() and (tk / "cert/OEMSBKey1.crt").exists()
    import shutil
    shutil.rmtree(tk.parent)
    ProjectPaths(root).private_keys_dir.joinpath(alif_keys.private_name("OPENMV_AE3", "content")).unlink()
    import tempfile
    before = set(Path(tempfile.gettempdir()).glob("openmv-ota-alif-*"))
    with pytest.raises(BuildError, match="the key that signs the OPENMV_AE3 TOC"):
        fw._alif_toc_signer(p, repo, "OPENMV_AE3", None)
    assert set(Path(tempfile.gettempdir()).glob("openmv-ota-alif-*")) == before   # nothing left


def test_the_ae3_image_signatures(tmp_path, alif_keys_for):
    from types import SimpleNamespace

    from openmv_ota.project import alif_keys
    from openmv_ota.project.project import ProjectPaths
    root, out = tmp_path / "proj", tmp_path / "out"
    root.mkdir()
    out.mkdir()
    p = SimpleNamespace(root=root)
    assert fw._alif_signatures(p, "OPENMV_N6", out, None, signed=False) == []
    # what an earlier build signed is not left beside the images of one that did not
    stale = out / "OPENMV_AE3-bootloader.bin.sign"
    stale.write_bytes(b"old")
    assert fw._alif_signatures(p, "OPENMV_AE3", out, None, signed=False) == []
    assert not stale.exists()
    # an image that is not a whole number of MRAM lines is signed as it is written: padded
    keys = alif_keys_for(root)
    (out / "OPENMV_AE3-bootloader.bin").write_bytes(b"B" * 33)
    (out / "OPENMV_AE3-firmware_pad.toc").write_bytes(bytes(8192))
    sigs = fw._alif_signatures(p, "OPENMV_AE3", out, None, signed=True)
    assert sorted(s.name for s in sigs) == ["OPENMV_AE3-bootloader.bin.sign", "OPENMV_AE3-firmware_pad.toc.sign",
                                            "OPENMV_AE3-key_area.bin.sign"]
    import hashlib
    assert hashlib.sha256(b"B" * 33 + bytes(15)).digest() in stale.read_bytes()
    assert keys.certs["key1"] in stale.read_bytes()
    ProjectPaths(root).private_keys_dir.joinpath(alif_keys.private_name("OPENMV_AE3", "content")).unlink()
    with pytest.raises(BuildError, match="the key that signs the OPENMV_AE3 TOC"):
        fw._alif_signatures(p, "OPENMV_AE3", out, None, signed=True)


def test_the_ae3_signed_toc_check_wants_both_files(tmp_path, alif_keys_for):
    from types import SimpleNamespace
    root = tmp_path / "proj"
    root.mkdir()
    alif_keys_for(root)
    with pytest.raises(BuildError, match="the signed TOC or its bootloader is missing"):
        fw._check_alif_signed_toc(SimpleNamespace(root=root), "OPENMV_AE3", tmp_path)
