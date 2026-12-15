"""``flash lockdown`` on the STM32H743 boards (OPENMV4P, OPENMVPT): readout protection.

The H743 has no boot ROM that checks a bootloader and no fuse to keep a key in. What keeps a
locked camera's keys (the last 4 KiB of the bootloader's sector) to itself is readout protection
(RDP) level 1, an option byte: at level 1 neither the debug port nor the ROM's DFU reaches the
flash, to read it or to write it. The bootloader `build firmware` makes keeps its own sector out
of DFU's reach and checks the stub before it jumps; on a closed chip it gives out nothing over
DFU. The stub and the firmware read the same option byte as their gate
(``stub/ports/stm32/secure_gate.c``): the stub boots only a slot it verified, and the firmware
has no REPL and takes no script over the IDE protocol.

``status``  Reads only: the option bytes (the RDP level, a change still pending) and the SHA-256
            of the bootloader in flash over the length of the project's, which the host compares
            with the project's ``build/<board>-bootloader.bin``.
``close``   Sets RDP level 1, once the bootloader in flash is this project's: a stock bootloader
            writes and runs any stub over USB, and the lock would keep nothing. The camera runs
            on; from its next boot its firmware has no REPL.
``open``    Takes RDP back to level 0 from the ROM's DFU (BOOT0 held at power-on). The chip
            erases its whole flash to do it: the bootloader, the firmware and the camera's keys.
            It then needs ``flash bootloader`` and ``flash``, and comes back a new camera, to be
            registered again.

Level 2 (no debug port and no ROM DFU, ever again) is not a step here.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path

from .errors import FlashError

BOARDS = ("OPENMV4P", "OPENMVPT")
STEPS = ("status", "close")
FLASH = 0x52002000               # the flash interface (RM0433 4.9): OPTKEYR +0x08, OPTCR +0x18,
OPTKEY = (0x08192A3B, 0x4C5D6E7F)  # OPTSR_CUR +0x1C, OPTSR_PRG +0x20, OPTCCR +0x24
BOOT = 0x08000000                # the bootloader
KEY_AREA = 0x0801F000            # ...whose sector ends with the camera's keys
RDP_OPEN = 0xAA
RDP_LOCKED = 0xBB                # level 1: any value but 0xAA and 0xCC
RDP_PERMANENT = 0xCC

# The device side, as lockdown.py's: MicroPython run with `mpremote exec`, plain Python in the
# tests. It decides everything on the camera, right before it writes, and prints one MARK line.
_COMMON = """
import machine, json, binascii, hashlib, uctypes
m = machine.mem32
F = %(flash)d
def u(a):
    return m[a] & 0xFFFFFFFF
def state():
    boot = hashlib.sha256(uctypes.bytearray_at(%(boot)d, %(boot_len)d)).digest()
    return {"uid": binascii.hexlify(machine.unique_id()).decode(), "optsr": u(F + 0x1C),
            "optsr_prg": u(F + 0x20), "boot_sha256": binascii.hexlify(boot).decode()}
def done(**d):
    print("%(mark)s" + json.dumps(d))
"""

_STATUS = "done(ok=True, state=state())\n"

_CLOSE = """
def wait():
    n = 0
    while u(F + 0x1C) & 1:
        n += 1
        if n > 1000000:
            raise OSError("the option bytes stay busy")
def close():
    s = state()
    if (s["optsr"] >> 8) & 0xFF != %(open)d:
        return done(ok=False, why="readout protection is already on", state=s)
    if s["optsr_prg"] != s["optsr"]:
        return done(ok=False, why="an option byte change is already pending", state=s)
    if s["boot_sha256"] != %(boot_sha256)r:
        return done(ok=False, why="the bootloader in flash is not this project's: flash bootloader first", state=s)
    wait()
    if u(F + 0x18) & 1:
        m[F + 0x08] = %(key1)d
        m[F + 0x08] = %(key2)d
    if u(F + 0x18) & 1:
        return done(ok=False, why="the option bytes stay locked", state=s)
    m[F + 0x20] = (s["optsr_prg"] & ~0xFF00) | (%(locked)d << 8)
    m[F + 0x18] = u(F + 0x18) | 2
    wait()
    err = u(F + 0x1C) & 0x40000000
    if err:
        m[F + 0x24] = 0x40000000
    m[F + 0x18] = u(F + 0x18) | 1
    s = state()
    if err or (s["optsr"] >> 8) & 0xFF != %(locked)d:
        return done(ok=False, why="the option bytes read back wrong after the change", state=s)
    done(ok=True, state=s)
close()
"""


@dataclass
class Plan:
    """The bootloader the project built, as the camera's flash must hold it."""
    boot_len: int
    boot_sha256: str


def plan_for(root, board: str, output: str | None = None) -> Plan:
    from .flash import _bootloader_bin
    if board not in BOARDS:
        raise FlashError("%s's readout protection is not a step of flash lockdown" % board)
    data = Path(_bootloader_bin(str(root), output, board)).read_bytes()
    if not data or len(data) > KEY_AREA - BOOT:
        raise FlashError("build/%s-bootloader.bin is %d bytes: not a bootloader that leaves the "
                         "camera's keys alone" % (board, len(data)))
    return Plan(len(data), hashlib.sha256(data).hexdigest())


def device_script(step: str, plan: Plan) -> str:
    """The MicroPython the camera runs for ``step``."""
    from .lockdown import MARK
    if step not in STEPS:
        raise FlashError("unknown lockdown step %r on the STM32H7 (%s, and open from the ROM's "
                         "DFU)" % (step, ", ".join(STEPS)))
    values = {"flash": FLASH, "boot": BOOT, "boot_len": plan.boot_len, "mark": MARK,
              "boot_sha256": plan.boot_sha256, "open": RDP_OPEN, "locked": RDP_LOCKED,
              "key1": OPTKEY[0], "key2": OPTKEY[1]}
    return _COMMON % values + {"status": _STATUS, "close": _CLOSE}[step] % values


def level(optsr: int) -> str:
    rdp = (optsr >> 8) & 0xFF
    if rdp == RDP_OPEN:
        return "level 0: open"
    if rdp == RDP_PERMANENT:
        return "level 2: PERMANENT (no debug port, no ROM DFU)"
    return "level 1 (0x%02X): locked, undone only by erasing the whole flash" % rdp


def describe(s: dict, plan: Plan) -> list[str]:
    """``status`` for a person: where this camera's readout protection stands."""
    return [
        "camera %s" % s["uid"],
        "  readout protection  %s" % level(s["optsr"]),
        "  option bytes        %s" % ("nothing pending" if s["optsr_prg"] == s["optsr"]
                                     else "a change is pending (0x%08x)" % s["optsr_prg"]),
        "  bootloader          %s" % ("this project's" if s["boot_sha256"] == plan.boot_sha256
                                     else "not this project's: flash bootloader"),
    ]


PROBE = 16                       # bytes the ROM's DFU reads back once the chip is open


def _rom(board: str) -> dict:
    from .targets import flash_config
    return flash_config(board).raw["bootloader"]


def _rom_argv(tool: str, board: str, serial: str | None) -> list[str]:
    bl = _rom(board)
    argv = [tool, "-w", "-d", ",%s" % bl["usb"]]
    return argv + (["-S", serial] if serial else []) + ["-a", str(bl["alt"])]


def open_argv(tool: str, board: str, serial: str | None = None) -> list[str]:
    """dfu-util's read-unprotect, sent to the ROM's DFU: the chip erases its flash and resets.
    dfu-util sends it in place of a download, which needs a file it never writes."""
    return _rom_argv(tool, board, serial) + ["-s", "%s:unprotect:force" % _rom(board)["addr"],
                                             "-D", "/dev/null"]


def probe_argv(tool: str, board: str, to: Path, serial: str | None = None) -> list[str]:
    """A read of the flash's first bytes through the ROM's DFU, which a locked chip refuses."""
    return _rom_argv(tool, board, serial) + ["-s", "%s:%d" % (_rom(board)["addr"], PROBE),
                                             "-U", str(to)]


def open_chip(root, board: str, *, confirm: str | None, dfu_util: str | None = None,
              sdk_home: Path | None = None, serial: str | None = None,
              dry_run: bool = False) -> int:
    """``--step open``: RDP back to level 0, the whole flash erased with it."""
    import tempfile

    from openmv_ota.project import history

    from . import runner
    from .flash import _resolve_dfu_util
    if board not in BOARDS:
        raise FlashError("--step open is for %s, whose lock is an option byte; %s's are fuses, "
                         "and nothing burned comes back" % (", ".join(BOARDS), board))
    if confirm != "erase" and not dry_run:
        raise FlashError("--step open erases the camera's whole flash -- its bootloader, its "
                         "firmware and its keys: pass --confirm erase to do it")
    tool = _resolve_dfu_util(dfu_util, sdk_home, dry_run)
    argv = open_argv(tool, board, serial)
    if dry_run:
        print(" ".join(argv))
        return 0
    print(_rom(board)["instructions"] + " Keep BOOT0 held until this is done.")
    # The ROM drops off the bus to erase, so how dfu-util exits says little: the read after it
    # is the proof. A locked chip refuses it; an open one has nothing left to give.
    runner.run(argv, tolerate_fail=True)
    with tempfile.TemporaryDirectory(prefix="openmv-ota-rdp-") as d:
        to = Path(d) / "probe.bin"
        rc, out = runner.run_quiet(probe_argv(tool, board, to, serial))
        got = to.read_bytes() if rc == 0 and to.is_file() else b""
    if got != b"\xff" * PROBE:
        raise FlashError("the chip did not come back open: its ROM's DFU %s. Power-cycle it with "
                         "BOOT0 held and run --step open again"
                         % ("read back %s, not erased flash" % got.hex() if got
                            else "refused to read the flash (exit %d)" % rc))
    history.record(str(root), "flash-lockdown-open", board=board)
    print("readout protection is back at level 0 and the flash is erased. Release BOOT0, then "
          "`flash bootloader` and `flash`: the camera comes back with new keys, to be "
          "registered again.")
    return 0
