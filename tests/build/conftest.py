"""Fixtures for the build tests: a pegged project + an app dir."""

from __future__ import annotations

import pytest

NOW = "2026-01-01T00:00:00Z"

FAKE_FIRMWARE = (bytes(range(256)) * 64 + b"\x00" * 4096 + b"OpenMV firmware " * 256)
FAKE_TEXT2 = b"second text region " * 512 + bytes(range(64)) * 16   # the sector `build firmware` fills
FAKE_COPROC = b"second core " * 1024 + bytes(range(128)) * 8         # the AE3's M55_HE image

DEFAULT_APP = {
    "main.py": "print(1)\n",
    "lib/util.py": "U = 1\n",
    "net.tflite": b"\x00" * 100,
}


@pytest.fixture
def make_project(tmp_path, make_firmware, make_sdk):
    """Create a real pegged project + an app dir. Returns (project_dir, repo, app_dir)."""
    def _make(boards=("OPENMV_N6",), app_files=None, with_mpy_cross=True, extra_config="",
              ota=False, product=None, account="acct_test", dev=False, ca=None):
        import os

        from openmv_ota.project import project as proj

        repo = make_firmware(with_mpy_cross=with_mpy_cross)
        home = make_sdk(with_bins=True)
        root = tmp_path / "proj"
        if ca == "tiny":                     # a small --ca of the project's own
            ca_file = tmp_path / "root.pem"
            ca_file.write_text("-----BEGIN CERTIFICATE-----\nMIGa\n-----END CERTIFICATE-----\n")
            ca = str(ca_file)
        proj.create_project(
            root, firmware=repo, boards=list(boards), product=product, vendor=None, ca=ca,
            sdk_home_override=home, install_sdk=False, allow_dirty=True, force=False, now=NOW,
            ota=ota, ota_keys=2, factory_keys=1,  # small pool: these tests don't exercise keys
            # keys are encrypted; non-dev projects sign with the suite's env passphrase, and the
            # build resolver reads the same env, so builds don't hit the dev rail.
            key_passphrase=os.environ.get("OPENMV_OTA_KEY_PASSPHRASE"), dev=dev,
        )
        # Give the project an account by default (pass account="" for the accountless case);
        # inject it as the first [product] key so factory builds clear the account rail.
        cfg = proj.ProjectPaths(root).config
        text = cfg.read_text()
        if account:
            text = text.replace("[product]\n", '[product]\naccount_id = "%s"\n' % account, 1)
        if account or extra_config:
            cfg.write_text(text + extra_config)
            proj.sync_project(root, firmware=repo, sdk_home_override=home,
                              install_sdk=False, allow_dirty=True, now=NOW)

        if ota:
            # A board with a boot stub builds images that carry its firmware: what `build
            # firmware` would have left in build/. Patterned, so it compresses like code does.
            from openmv_ota.romfs.boards import get_board
            for b in boards:
                stub = get_board(b).stub
                if stub is not None:
                    (root / "build").mkdir(exist_ok=True)
                    from openmv_ota.romfs.boards import coprocessor_image_name, firmware_image_name
                    (root / "build" / firmware_image_name(b)).write_bytes(FAKE_FIRMWARE)
                    if stub.text2_dest is not None:
                        (root / "build" / ("%s-firmware-text2.bin" % b)).write_bytes(FAKE_TEXT2)
                    if stub.coproc_dest is not None:
                        (root / "build" / coprocessor_image_name(b)).write_bytes(FAKE_COPROC)
            if (root / "build").is_dir():         # ...and what it records of them, outside it
                from tests import built
                built.record(root, *(root / "build").iterdir())
        app = tmp_path / "appsrc"
        app.mkdir()
        files = dict(DEFAULT_APP if app_files is None else app_files)
        if ota and "settings.json" not in files:
            files["settings.json"] = '{"app_version": "1.0.0", "vendor": "Acme"}\n'
        for rel, content in files.items():
            f = app / rel
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_bytes(content if isinstance(content, (bytes, bytearray)) else content.encode())
        return root, repo, app
    return _make


@pytest.fixture(autouse=True)
def _fresh_cloud_level_caches():
    """The cloud SDK caches its firmware's cloud level and Live cap (fixed per firmware on a
    device). A test that fakes ``_ota_config`` must not leak its answer into the next one."""
    from openmv_ota.build.device.openmv_cloud import _lib, csi
    _lib._lvl, csi._cap = None, 0
    yield
    _lib._lvl, csi._cap = None, 0


@pytest.fixture(autouse=True)
def _fake_stub_make(request, monkeypatch):
    """`build firmware` on a stub board also builds the boot stub (C, via make). No test here
    has a cross toolchain: stand in for the stub's make with one that drops a stub.bin. The
    tests about the stub build itself (test_stub.py) install their own fakes, or test the
    real `_run_make` against a stubbed subprocess, so they are left alone."""
    from pathlib import Path

    from openmv_ota.build import stub as stub_mod
    if request.node.path.name == "test_stub.py":
        return

    def fake(args):
        kv = dict(a.split("=", 1) for a in args if "=" in a)
        Path(kv["BUILD"]).mkdir(parents=True, exist_ok=True)
        if "boot_verify" in args:       # the bootloader's check of the stub (an N6 firmware)
            (Path(kv["BUILD"]) / "boot_verify.o").write_bytes(b"\x7fELF boot check")
            return
        if "boot_gate" in args:         # the bootloader's DFU gate (an M4 firmware: no stub)
            (Path(kv["BUILD"]) / "boot_gate.o").write_bytes(b"\x7fELF boot gate")
            return
        (Path(kv["BUILD"]) / "stub.bin").write_bytes(b"STUB" * 64)
    monkeypatch.setattr(stub_mod, "_run_make", fake)


@pytest.fixture(autouse=True)
def _fake_sbl_link(request, monkeypatch):
    """`build firmware` on an RT board also links its flashloader with the stub's check (an ARM
    toolchain). Stand in for the link with code that has a vector table; test_sbl.py links for
    real where it can."""
    import struct

    from openmv_ota.build import sbl
    if request.node.path.name == "test_sbl.py":
        return
    monkeypatch.setattr(sbl, "_link", lambda cross, data, check, tmp:
                        struct.pack("<2I", 0x2020D200, sbl.CODE_ADDR + 0x401) + b"\x00" * 0x800)

