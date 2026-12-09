"""The i.MX RT bootloader a project's cameras boot, with the project's check of the boot stub.

The RT1062's ROM boots a bootloader from flash (0x60001000): NXP's MCU flashloader, as
openmv_rt_bootloader keeps it, with two hooks this package adds (``bl_omv_hooks.h``). It
serves the host's blhost commands and, once the host is quiet, jumps to the boot stub.
Before each it asks the hooks, and
the stub's ``common/boot_verify.c`` answers them (``STUB_BOOT_SBL``): on a chip with a secure
boot key it runs only a stub sealed under the project's roots, and answers only what
flashing a camera takes. So ``build firmware`` links the flashloader once per project:

``data/flashloaders/<board>/flashloader.o``
    Every object of the flashloader's Release build, in one relocatable object with the
    hooks weak, debug info stripped.
``data/flashloaders/<board>/flashloader.ld``
    Its linker script (DTCM at 0x20002000), less MCUXpresso's own stub library.

Both come from ``data/flashloaders/<board>/source/``, with no change committed to
openmv_rt_bootloader: ``build.sh`` takes upstream at a pinned commit, applies
``bl_omv_hooks.patch`` to a throwaway copy and builds it with that directory's Makefile and
the SDK's toolchain; run again, it gives both files back byte for byte.

The link takes the project's ``boot_verify.o``, whose hooks replace the weak ones, and the
image is wrapped as the ROM boots it: an IVT at 0x20001000 and its boot data, the code at
0x20002000, copied from flash 0x60000000 on (:func:`boot_image`). The result is
``build/<board>-bootloader.bin``, which ``flash`` writes where the packaged flashloader went.

With the project's HAB keys both are signed, and the same code is signed a second time as the
ROM's serial download runs it from RAM (the IVT at 0x20001C00): ``build/<board>-sdp-loader.bin``,
which a chip with HAB closed takes in place of NXP's unsigned RAM flashloader when it is
recovered over USB in its ROM's serial-download mode.
"""

from __future__ import annotations

import re
import shutil
import struct
import subprocess
import tempfile
from importlib.resources import files
from pathlib import Path

from .errors import BuildError

LOAD_ADDR = 0x20000000          # what flash 0x60000000 is copied to (the FCB's sector first)
IVT_ADDR = 0x20001000           # the IVT, at flash 0x60001000
CODE_ADDR = 0x20002000          # the vector table, at file offset 0x1000
IVT_HEADER = 0x402000D1         # tag 0xD1, length 0x20, version 0x40
CPU_FLAGS = ["-mcpu=cortex-m7", "-mfpu=fpv5-d16", "-mfloat-abi=hard", "-mthumb"]

_SBL_RE = re.compile(r"(?m)^[ \t]*#define[ \t]+STUB_BOOT_SBL\b")


def _data(name: str) -> Path:
    return Path(str(files("openmv_ota").joinpath("data/flashloaders", name)))


def for_board(name: str) -> bool:
    """Whether ``name`` boots OpenMV's flashloader, asking the stub's check (its stub config
    defines ``STUB_BOOT_SBL``) -- and the package carries the flashloader to link."""
    from .stub import STUB_DIR
    config = STUB_DIR / "boards" / name / "stub_config.h"
    try:
        text = config.read_text(encoding="utf-8")
    except FileNotFoundError:
        return False
    return bool(_SBL_RE.search(text)) and (_data(name) / "flashloader.o").is_file()


def boot_image(code: bytes) -> bytes:
    """``code`` (linked at CODE_ADDR, its vector table first) as the ROM boots it from
    0x60001000: the IVT naming the reset vector, the boot data naming the copy from flash
    0x60000000 to LOAD_ADDR, zeros to CODE_ADDR, then the code."""
    if len(code) < 8:
        raise BuildError("the flashloader image has no vector table")
    _sp, entry = struct.unpack_from("<2I", code)
    if not CODE_ADDR < entry < CODE_ADDR + len(code):
        raise BuildError("the flashloader's reset vector 0x%08x is not in its image" % entry)
    head = CODE_ADDR - IVT_ADDR
    ivt = struct.pack("<8I", IVT_HEADER, entry, 0, 0, IVT_ADDR + 0x20, IVT_ADDR, 0, 0)
    boot = struct.pack("<3I", LOAD_ADDR, (IVT_ADDR - LOAD_ADDR) + head + len(code), 0)
    return (ivt + boot).ljust(head, b"\0") + code


def build_for_firmware(p, name: str, out_dir: Path, jobs, *, key_passphrase_file=None) -> list[Path]:
    """``out_dir/<name>-bootloader.bin`` for a board that boots OpenMV's flashloader, else
    nothing. With the project's HAB keys (``project keys rom create``) it is signed for the
    ROM (``openmv_ota.project.hab_keys``): what a chip with HAB closed runs; and
    ``out_dir/<name>-sdp-loader.bin`` is the same code signed for the ROM's serial download."""
    if not for_board(name):
        return []
    from . import stub as stub_mod
    cross = stub_mod._cross_compile(p.sdk_home) or "arm-none-eabi-"
    tmp = Path(tempfile.mkdtemp(prefix="openmv-ota-sbl-"))
    try:
        check = stub_mod.build_boot_verify(p, name, tmp / "boot_verify.o", jobs)
        code = _link(cross, _data(name), check, tmp)
        out = out_dir / ("%s-bootloader.bin" % name)
        signed = _signed(p, name, code, key_passphrase_file)
        out.write_bytes(signed or boot_image(code))
        if signed is None:
            return [out]
        from openmv_ota.project import hab_keys
        sdp = out_dir / ("%s-sdp-loader.bin" % name)
        sdp.write_bytes(_signed(p, name, code, key_passphrase_file, hab_keys.SERIAL_DOWNLOAD))
        return [out, sdp]
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _signed(p, name: str, code: bytes, key_passphrase_file, layout=None) -> bytes | None:
    """``code`` signed with the project's HAB keys (as it boots from flash, or ``layout``), or
    None when it has none."""
    from openmv_ota.flash.errors import FlashError
    from openmv_ota.flash.tools import find_spsdk
    from openmv_ota.project import hab_keys
    from openmv_ota.project.errors import ProjectError
    try:
        if hab_keys.read(p.root, name) is None:
            return None
        boot_image(code)                                # a vector table, its reset vector in it
        nxpimage = find_spsdk("nxpimage", p.sdk_home)
        return hab_keys.sign_bootloader(p.root, name, code, struct.unpack_from("<I", code, 4)[0],
                                        nxpimage=nxpimage, key_passphrase_file=key_passphrase_file,
                                        layout=layout or hab_keys.FLASH_BOOT)
    except (ProjectError, FlashError) as e:
        raise BuildError(str(e), exit_code=2) from None


def _link(cross: str, data: Path, check: Path, tmp: Path) -> bytes:
    """The flashloader in ``data`` linked with the stub's ``check`` (in ``tmp``): its code, as
    loaded at CODE_ADDR."""
    elf = tmp / "flashloader.elf"
    _run([cross + "gcc", *CPU_FLAGS, "-nostdlib", "-specs=nano.specs",
          "-T", str(data / "flashloader.ld"), "-Wl,--gc-sections",
          "-Wl,-Map=%s" % (tmp / "flashloader.map"),
          "-o", str(elf), str(check), str(data / "flashloader.o")], "link")
    _check_hooks(cross, elf)
    raw = tmp / "flashloader.bin"
    _run([cross + "objcopy", "-O", "binary", str(elf), str(raw)], "objcopy")
    return raw.read_bytes()


def _check_hooks(cross: str, elf: Path) -> None:
    """The project's hooks, not the flashloader's weak ones, are what the image calls."""
    out = _run([cross + "nm", str(elf)], "nm")
    for hook in ("omv_sbl_app_ok", "omv_sbl_command_allowed"):
        if not re.search(r"(?m)^[0-9a-f]+ T %s$" % hook, out):
            raise BuildError("the flashloader link kept no strong %s: the stub's check is not "
                             "in it" % hook)


def _run(argv: list[str], what: str) -> str:
    try:
        r = subprocess.run(argv, capture_output=True, text=True)
    except FileNotFoundError:
        raise BuildError("the flashloader %s needs %s (the SDK's toolchain)" % (what, argv[0]),
                         exit_code=2) from None
    if r.returncode != 0:
        tail = "\n".join((r.stderr or r.stdout).strip().splitlines()[-5:])
        raise BuildError("the flashloader %s failed:\n%s" % (what, tail))
    return r.stdout
