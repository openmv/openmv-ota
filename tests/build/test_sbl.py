"""The i.MX RT bootloader a project's cameras boot (openmv_ota.build.sbl): OpenMV's flashloader
linked with the project's check of the boot stub, wrapped as the ROM boots it."""

from __future__ import annotations

import shutil
import struct
import subprocess
from pathlib import Path

import pytest

from openmv_ota.build import sbl
from openmv_ota.build.errors import BuildError

RT = "OPENMV_RT1060"
ARM_GCC = shutil.which("arm-none-eabi-gcc")


def test_the_image_is_wrapped_as_the_packaged_flashloader_is():
    """The flashloader the package has always flashed, rebuilt from its own code: the same IVT,
    boot data and padding, byte for byte."""
    shipped = (sbl._data(RT) / "blhost_flash_loader.bin").read_bytes()
    assert sbl.boot_image(shipped[0x1000:]) == shipped


def test_the_image_names_the_reset_vector_and_the_whole_copy():
    code = struct.pack("<2I", 0x2020D200, sbl.CODE_ADDR + 0x201) + b"\xaa" * 0x3F8
    img = sbl.boot_image(code)
    ivt = struct.unpack_from("<8I", img)
    assert ivt == (0x402000D1, sbl.CODE_ADDR + 0x201, 0, 0, 0x20001020, 0x20001000, 0, 0)
    assert struct.unpack_from("<3I", img, 0x20) == (0x20000000, 0x2000 + len(code), 0)
    assert img[0x1000:] == code and not any(img[0x2C:0x1000])


@pytest.mark.parametrize("code, why", [
    (b"\x00" * 4, "no vector table"),
    (struct.pack("<2I", 0, 0x60002001) + b"\x00" * 8, "not in its image"),
])
def test_an_image_without_a_reset_vector_in_it_is_refused(code, why):
    with pytest.raises(BuildError, match=why):
        sbl.boot_image(code)


def test_only_a_board_whose_stub_asks_for_it_gets_one():
    assert sbl.for_board(RT)
    assert not sbl.for_board("OPENMV_N6")             # its bootloader is OpenMV's (boot/)
    assert not sbl.for_board("NO_SUCH_BOARD")


def test_the_linker_script_is_the_flashloaders_less_mcuxpressos_library():
    text = (sbl._data(RT) / "flashloader.ld").read_text()
    assert "libcr_newlib_none.a" not in text.split("*/", 1)[1]
    assert "ORIGIN = 0x20002000" in text and "libc_nano.a" in text


def test_build_for_firmware_links_the_projects_check(tmp_path, monkeypatch):
    from openmv_ota.build import stub as stub_mod
    seen = {}

    def check(p, name, dest, jobs):
        dest.write_bytes(b"check")
        seen["check"] = name
        return dest

    def link(cross, data, obj, tmp):
        seen["link"] = (cross, data.name, obj.read_bytes())
        return struct.pack("<2I", 0x2020D200, sbl.CODE_ADDR + 0x401) + b"\x00" * 0x800

    monkeypatch.setattr(stub_mod, "build_boot_verify", check)
    monkeypatch.setattr(stub_mod, "_cross_compile", lambda home: "/sdk/gcc/bin/arm-none-eabi-")
    monkeypatch.setattr(sbl, "_link", link)
    p = type("P", (), {"sdk_home": tmp_path, "root": tmp_path})()   # no HAB keys: unsigned
    out = sbl.build_for_firmware(p, RT, tmp_path, 2)
    assert out == [tmp_path / ("%s-bootloader.bin" % RT)]
    assert seen == {"check": RT, "link": ("/sdk/gcc/bin/arm-none-eabi-", RT, b"check")}
    assert out[0].read_bytes()[:4] == struct.pack("<I", 0x402000D1)
    assert sbl.build_for_firmware(p, "OPENMV_N6", tmp_path, 2) == []


def test_a_failed_or_missing_toolchain_says_so(monkeypatch):
    def missing(*a, **k):
        raise FileNotFoundError
    monkeypatch.setattr(sbl.subprocess, "run", missing)
    with pytest.raises(BuildError, match="needs nope-gcc"):
        sbl._run(["nope-gcc"], "link")
    monkeypatch.setattr(sbl.subprocess, "run", lambda argv, **k: subprocess.CompletedProcess(
        argv, 1, "", "a\nb\nundefined reference to `x'\n"))
    with pytest.raises(BuildError, match="link failed:\na\nb\nundefined reference"):
        sbl._run(["gcc"], "link")


def test_a_link_that_kept_the_weak_hooks_is_refused(monkeypatch, tmp_path):
    monkeypatch.setattr(sbl, "_run", lambda argv, what: (
        "20002f14 T omv_sbl_app_ok\n20002f50 W omv_sbl_command_allowed\n" if what == "nm" else ""))
    with pytest.raises(BuildError, match="no strong omv_sbl_command_allowed"):
        sbl._check_hooks("x-", tmp_path / "f.elf")


@pytest.mark.skipif(ARM_GCC is None, reason="needs arm-none-eabi-gcc")
def test_the_packaged_flashloader_links_with_a_check(tmp_path):
    """A real link: two hooks of the stub's shape, the packaged object and script."""
    src = tmp_path / "hooks.c"
    src.write_text("#include <stdbool.h>\n#include <stdint.h>\n"
                   "bool omv_sbl_app_ok(uint32_t a) { return a != 0; }\n"
                   "bool omv_sbl_command_allowed(const uint8_t *p, uint32_t n) "
                   "{ return n > 4 && p[0] == 7; }\n")
    obj = tmp_path / "hooks.o"
    subprocess.run([ARM_GCC, *sbl.CPU_FLAGS, "-Os", "-ffunction-sections", "-c", str(src),
                    "-o", str(obj)], check=True)
    cross = str(Path(ARM_GCC).with_name("arm-none-eabi-"))
    code = sbl._link(cross, sbl._data(RT), obj, tmp_path)
    img = sbl.boot_image(code)
    assert 0x4000 < len(code) < 0x1DC00                # fits the flashloader's DTCM region
    assert struct.unpack_from("<I", img, 4)[0] == struct.unpack_from("<I", code, 4)[0]


def test_a_project_with_hab_keys_gets_its_bootloader_signed(tmp_path, monkeypatch):
    from openmv_ota.build import stub as stub_mod
    from openmv_ota.flash import tools as ftools
    from openmv_ota.project import hab_keys
    from openmv_ota.project.errors import ProjectError
    code = struct.pack("<2I", 0x2020D200, sbl.CODE_ADDR + 0x401) + b"\x00" * 0x800
    monkeypatch.setattr(stub_mod, "build_boot_verify", lambda p, n, dest, j: dest)
    monkeypatch.setattr(stub_mod, "_cross_compile", lambda home: None)
    monkeypatch.setattr(sbl, "_link", lambda cross, data, obj, tmp: code)
    monkeypatch.setattr(ftools, "find_spsdk", lambda name, sdk_home=None: "/sdk/python/bin/" + name)
    monkeypatch.setattr(hab_keys, "read", lambda root, name: object())
    seen = {}

    def sign(root, name, c, entry, *, nxpimage, key_passphrase_file=None, layout):
        seen.update(root=root, name=name, entry=entry, nxpimage=nxpimage, pf=key_passphrase_file)
        assert c == code
        return b"SIGNED for 0x%08x" % layout.ivt
    monkeypatch.setattr(hab_keys, "sign_bootloader", sign)
    p = type("P", (), {"sdk_home": tmp_path, "root": tmp_path / "proj"})()
    out = sbl.build_for_firmware(p, RT, tmp_path, 1, key_passphrase_file="pf")
    # the bootloader as the ROM boots it from flash, and the same code for its serial download
    assert [o.name for o in out] == ["OPENMV_RT1060-bootloader.bin", "OPENMV_RT1060-sdp-loader.bin"]
    assert out[0].read_bytes() == b"SIGNED for 0x20001000"
    assert out[1].read_bytes() == b"SIGNED for 0x20001c00"
    assert seen == {"root": tmp_path / "proj", "name": RT, "entry": sbl.CODE_ADDR + 0x401,
                    "nxpimage": "/sdk/python/bin/nxpimage", "pf": "pf"}

    def refuse(*a, **k):
        raise ProjectError("no hab-OPENMV_RT1060-csf0.pem")
    monkeypatch.setattr(hab_keys, "sign_bootloader", refuse)
    with pytest.raises(BuildError, match="hab-OPENMV_RT1060-csf0.pem"):
        sbl.build_for_firmware(p, RT, tmp_path, 1)


def test_link_runs_gcc_checks_the_hooks_then_takes_the_binary(tmp_path, monkeypatch):
    """The link without a toolchain: gcc, nm and objcopy as the steps CI cannot run for real."""
    ran = []

    def run(argv, **kw):
        ran.append(Path(argv[0]).name)
        if argv[0].endswith("gcc"):
            Path(argv[argv.index("-o") + 1]).write_bytes(b"\x7fELF")
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[0].endswith("nm"):
            return subprocess.CompletedProcess(
                argv, 0, "20002f14 T omv_sbl_app_ok\n20002f50 T omv_sbl_command_allowed\n", "")
        Path(argv[-1]).write_bytes(b"CODE")                 # objcopy -O binary elf raw
        return subprocess.CompletedProcess(argv, 0, "", "")
    monkeypatch.setattr(sbl.subprocess, "run", run)
    code = sbl._link("/sdk/arm-none-eabi-", sbl._data(RT), tmp_path / "check.o", tmp_path)
    assert code == b"CODE"
    assert ran == ["arm-none-eabi-gcc", "arm-none-eabi-nm", "arm-none-eabi-objcopy"]
