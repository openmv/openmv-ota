"""The i.MX RT1060 backend: drive ``sdphost`` + ``blhost`` (NXP spsdk).

Unlike the DFU boards, the RT1062 has no DFU bootloader. A programmed camera (every one that
ships) carries a resident secure bootloader (SBL) that ``machine.bootloader()`` enters with no
jumper; ``firmware``/``romfs``/``factory``/``erase`` drive that (see ``plan``). A BLANK board is
provisioned through the ROM's serial-download protocol (SDP), the flow mirroring the OpenMV IDE's
``imx.cpp``:

1. ``sdphost`` loads a RAM **flashloader** (``sdphost_flash_loader.bin``) and jumps to it.
2. The flashloader re-enumerates as the MCU-bootloader (blhost) USB device. We **wait** for it
   to appear -- one process that polls spsdk's USB scan internally (like ``dfu-util -w``),
   instead of relaunching ``blhost`` to retry ``get-property`` (a heavy, flaky poll).
3. ``blhost`` configures the FlexSPI NOR, then erases/writes each region. A full ``provision``
   also writes the flash-config block (FCB), the secure bootloader, and burns the boot e-fuse;
   ``firmware``/``romfs``/``factory`` go through the resident SBL and just rewrite their regions.
4. ``blhost reset`` runs the new image.

Every command is a pure argv (testable). The flashloader binaries are prebuilt artifacts
(shipped with the firmware/IDE, not produced by ``build``), resolved from the flashloader dir.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

ERASE_TIMEOUT_MS = 120000        # the floor: the IDE allows 120s for an erase
# ...scaled up for a big region. The resident SBL erases the RT1062's NOR at ~50 KB/s (measured:
# 2.6 MB in 53 s), so the 8 MB romfs region takes ~165 s, and a flat 120 s ran out there: `No
# response packet from target device`, with the firmware written and the romfs not. A third of
# the measured rate leaves room for a slower chip.
ERASE_MIN_BYTES_PER_S = 16 * 1024
WAIT_TIMEOUT_S = 30              # wait for the flashloader to enumerate after the jump
SDP_WAIT_TIMEOUT_S = 120         # wait for the ROM device (the user enters SBL recovery by hand)
_SECTOR = 0x1000                 # FlexSPI NOR erase granularity; round erase lengths up to it

# A single process that waits for an spsdk USB device to enumerate, polling its scan in-process
# -- the dfu-util ``-w`` equivalent. Run with the SDK's python (where spsdk lives); argv:
# <python3> -c <this> <module> <class> <vid,pid> <timeout_s>. Exits 0 once present, 1 on timeout.
_WAIT_SCRIPT = (
    "import sys, time, importlib\n"
    "mod, cls, dev, t = sys.argv[1], sys.argv[2], sys.argv[3], float(sys.argv[4])\n"
    "scan = getattr(importlib.import_module(mod), cls).scan\n"
    "deadline = time.time() + t\n"
    "while time.time() < deadline:\n"
    "    if scan(device_id=dev):\n"
    "        sys.exit(0)\n"
    "    time.sleep(0.2)\n"
    "sys.stderr.write('i.MX device %s did not enumerate within %ss\\n' % (dev, sys.argv[4]))\n"
    "sys.exit(1)\n"
)
_MBOOT_IF = ("spsdk.mboot.interfaces.usb", "MbootUSBInterface")   # the flashloader (post-jump)
_SDP_IF = ("spsdk.sdp.interfaces.usb", "SdpUSBInterface")         # the ROM (serial download)

# The resident SBL's CURRENT_VERSION property (K2.8.0 = 0x4B020800), the flashloader identity the
# IDE's imxGetDevice() accepts. The catcher only reports CLAIMED when get-property returns this.
SBL_EXPECTED_VERSION = 0x4B020800

# The ACTIVE resident-SBL "catcher" -- the openmv-ota port of the OpenMV IDE's IMX_CATCHER_SCRIPT
# (qt-creator .../openmv/tools/imx.cpp). Passive scanning ``after`` a reset misses the SBL: the
# ~1 s idle window closes while spsdk is still importing, and MbootUSBInterface.scan() stalls up to
# 10 s on the spsdk device-DB FileLock. Instead we ARM this BEFORE the reset -- it warms libusbsio,
# prints READY (the slow import happens off the device's critical window), then hot-loops scanning
# by VID:PID DIRECTLY (UsbDevice.scan, no DB, no lock) and, the instant the SBL enumerates, CLAIMS
# it with a get-property so the idle timeout can't drop it back to runtime before we flash. Argv:
# <python3> -c <this> <mode:wait|claim> <vid,pid> <timeout_s> <version>.
_CATCHER_SCRIPT = (
    "import sys, time, importlib\n"
    "mode, dev, t, want = sys.argv[1], sys.argv[2], float(sys.argv[3]), int(sys.argv[4])\n"
    "Mboot = importlib.import_module('spsdk.mboot.mcuboot').McuBoot\n"
    "Iface = importlib.import_module('spsdk.mboot.interfaces.usb').MbootUSBInterface\n"
    "UsbDevice = importlib.import_module('spsdk.utils.interfaces.device.usb_device').UsbDevice\n"
    "def find():\n"
    "    return [Iface(d) for d in UsbDevice.scan(device_id=dev)]\n"
    "try:\n"
    "    find()\n"                                        # warm libusbsio/HIDAPI before READY
    "except Exception:\n"
    "    pass\n"
    "print('READY', flush=True)\n"
    "deadline = (time.time() + t) if t > 0 else None\n"
    "while deadline is None or time.time() < deadline:\n"
    "    ifaces = find()\n"
    "    if ifaces:\n"
    "        if mode == 'wait':\n"
    "            print('FOUND', flush=True); sys.exit(0)\n"
    "        grace = time.time() + 1.0\n"
    "        while time.time() < grace:\n"
    "            try:\n"
    "                with Mboot(ifaces[0]) as mb:\n"
    "                    vals = mb.get_property(1)\n"
    "                    if vals and vals[0] == want:\n"
    "                        print('CLAIMED %d' % vals[0], flush=True); sys.exit(0)\n"
    "            except Exception:\n"
    "                pass\n"
    "            ifaces = find() or ifaces\n"
    "            time.sleep(0.02)\n"
    "    time.sleep(0.05)\n"
    "sys.stderr.write('imx catcher: %s did not enumerate within %ss\\n' % (dev, sys.argv[3]))\n"
    "sys.exit(2)\n"
)


def catcher_argv(python3: str, pidvid: str, mode: str = "claim",
                 timeout_s: float = 30, version: int = SBL_EXPECTED_VERSION) -> list[str]:
    """Argv for the resident-SBL catcher (see ``_CATCHER_SCRIPT``). Arm it, wait for it to print
    READY, THEN reset the board; it prints CLAIMED (mode 'claim', holds the SBL) or FOUND (mode
    'wait') once the SBL enumerates. Run with the SDK python (where spsdk lives)."""
    return [python3, "-P", "-c", _CATCHER_SCRIPT, mode, pidvid, "%g" % timeout_s, str(version)]

# One process that scans (once) for each spsdk USB id and prints ``FOUND <id>`` for those
# present -- the read-only counterpart of the wait script, for ``flash list``. Run with the
# SDK's python; argv: <python3> -c <this> <mod>|<cls>|<id> ...
_SCAN_SCRIPT = (
    "import sys, importlib\n"
    "for spec in sys.argv[1:]:\n"
    "    mod, cls, dev = spec.split('|')\n"
    "    if getattr(importlib.import_module(mod), cls).scan(device_id=dev):\n"
    "        sys.stdout.write('FOUND ' + dev + '\\n')\n"
)


def scan_argv(python3: str, specs: list[tuple[str, str, str]]) -> list[str]:
    """Argv to scan for each ``(module, class, device_id)`` spsdk USB device in one process."""
    return [python3, "-P", "-c", _SCAN_SCRIPT] + ["|".join(s) for s in specs]


# The ops that go through the i.MX ROM's serial download (SDP) -- they need the SBL boot jumper.
# Every other op drives the camera's resident secure bootloader.
ROM_OPS = ("provision", "bootloader")
# The secure bootloader rewritten through itself: it runs from the copy the ROM made in RAM, so
# writing its sector in flash is safe, and the next reset boots the new one.
RESIDENT_SBL_OP = "sbl"


@dataclass(frozen=True)
class ImxStep:
    label: str
    argv: list[str]


def _sdphost(sdphost: str, usb: str, *sub: str) -> list[str]:
    return [sdphost, "-u", usb, "--", *sub]


def _blhost(blhost: str, usb: str, *sub: str, timeout: int | None = None) -> list[str]:
    argv = [blhost, "-u", usb]
    if timeout is not None:
        argv += ["-t", str(timeout)]
    return argv + ["--", *sub]


def _wait_argv(python3: str, usb: str, *, sdp: bool = False) -> list[str]:
    mod, cls = _SDP_IF if sdp else _MBOOT_IF
    timeout = SDP_WAIT_TIMEOUT_S if sdp else WAIT_TIMEOUT_S
    return [python3, "-P", "-c", _WAIT_SCRIPT, mod, cls, usb, "%g" % timeout]


def erase_timeout_ms(length) -> int:
    """blhost's timeout for erasing ``length`` bytes (an int, or a "0x..." / decimal string)."""
    n = int(length, 0) if isinstance(length, str) else int(length)
    return max(ERASE_TIMEOUT_MS, n * 1000 // ERASE_MIN_BYTES_PER_S)


def _aligned(size: int) -> int:
    return (size + _SECTOR - 1) & ~(_SECTOR - 1)


def _write_region(blhost: str, usb: str, addr: str, file: Path) -> list[ImxStep]:
    length = "0x%X" % _aligned(file.stat().st_size)
    return [
        ImxStep("erase %s (%s)" % (addr, length),
                _blhost(blhost, usb, "flash-erase-region", addr, length,
                        timeout=erase_timeout_ms(length))),
        ImxStep("write %s -> %s" % (file.name, addr),
                _blhost(blhost, usb, "write-memory", addr, str(file))),
    ]


READ_PARTS = ("firmware", "romfs")
READ_TIMEOUT_MS = 600000         # one read-memory of a whole partition over USB HID


def read_region(bl: dict, part: str) -> tuple[int, int]:
    """``(address, length)`` of a partition as the flash part stores it: ``firmware`` is the
    whole firmware area (from its start to the user disk), ``romfs`` both slots."""
    if part == "firmware":
        start = int(bl["firmware_addr"], 16)
        return start, int(bl["disk_addr"], 16) - start
    return int(bl["romfs_addr"], 16), int(bl["romfs_size"], 16)


def read_plan(raw: dict, blhost: str, part: str, file: Path) -> list[ImxStep]:
    """Read a partition back through the resident SBL: the stored bytes. The SBL runs before
    anything that turns the chip's flash cipher on, so on a camera that encrypts this is what
    the flash part holds, not what the running firmware sees. The caller has entered and
    claimed the SBL (as for ``plan``'s resident ops); the reset runs the camera again."""
    bl = raw["blhost"]
    usb = bl["usb"]
    addr, length = read_region(bl, part)
    return [
        ImxStep("read %s 0x%08X (0x%X) -> %s" % (part, addr, length, file.name),
                _blhost(blhost, usb, "read-memory", "0x%08X" % addr, "0x%X" % length, str(file),
                        timeout=READ_TIMEOUT_MS)),
        ImxStep("reset", _blhost(blhost, usb, "reset")),
    ]


def _fcb(blhost: str, usb: str, bl: dict) -> list[ImxStep]:
    """Write the flash-config block so the ROM can boot from the FlexSPI NOR."""
    return [
        ImxStep("erase FCB %s" % bl["fcb_addr"],
                _blhost(blhost, usb, "flash-erase-region", bl["fcb_addr"], bl["fcb_len"],
                        timeout=erase_timeout_ms(bl["fcb_len"]))),
        ImxStep("configure FCB",
                _blhost(blhost, usb, "fill-memory", bl["cfg_addr"], "4", bl["cfg_fcb"], "word")),
        ImxStep("apply FCB config",
                _blhost(blhost, usb, "configure-memory", bl["cfg_type"], bl["cfg_addr"])),
    ]


def plan(op: str, raw: dict, sdphost: str, blhost: str, python3: str,
         files: dict[str, Path]) -> list[ImxStep]:
    """The ordered command list for an i.MX ``op``.

    Two entry paths:

    * **Automatable** (``firmware`` / ``romfs`` / ``factory`` / ``erase``) -- drive the board's
      *resident* secure
      bootloader (the MCU-bootloader / blhost device), which ``machine.bootloader()`` enters with NO
      jumper. Because it runs *after* the ROM has already applied the flash-config block (FCB), the
      FlexSPI NOR is configured, so there is no ``sdphost`` flashloader load and no config-register
      writes -- straight to the region op. This is the everyday update path (and what the HIL bench
      uses).
    * **Recovery** (``provision`` / ``bootloader``) -- these rewrite the SBL (and FCB) itself, so they
      cannot rely on the resident SBL. They load a RAM flashloader over the ROM's serial-download
      protocol (SDP); that fresh flashloader starts with FlexSPI *unconfigured*, so it must be
      configured first. SDP requires the board manually in ROM-serial-download (the SBL jumper) --
      inherently not automatable, mirroring the OpenMV IDE, which only writes the config registers on
      a factory provision.

    ``files`` holds the resolved paths the op needs (``sdphost_loader`` + ``blhost_loader`` only for
    the recovery path; ``firmware`` / ``romfs`` as the op requires)."""
    sd, bl = raw["sdphost"], raw["blhost"]
    usb = bl["usb"]
    steps: list[ImxStep] = []

    if op in ROM_OPS:
        steps.append(ImxStep("wait for the ROM (SDP) device",
                             _wait_argv(python3, sd["usb"], sdp=True)))
        steps += [
            ImxStep("load flashloader -> %s" % sd["loader_addr"],
                    _sdphost(sdphost, sd["usb"], "write-file", sd["loader_addr"],
                             str(files["sdphost_loader"]))),
            ImxStep("jump to flashloader",
                    _sdphost(sdphost, sd["usb"], "jump-address", sd["loader_addr"])),
            ImxStep("wait for the flashloader to enumerate",
                    _wait_argv(python3, usb)),
            ImxStep("configure FlexSPI NOR",             # the SDP-loaded flashloader starts unconfigured
                    _blhost(blhost, usb, "fill-memory", bl["cfg_addr"], "4", bl["cfg_spi"], "word")),
            ImxStep("apply FlexSPI config",
                    _blhost(blhost, usb, "configure-memory", bl["cfg_type"], bl["cfg_addr"])),
        ]
        steps += _fcb(blhost, usb, bl)                   # the FCB + the secure bootloader (SBL)
        steps += _write_region(blhost, usb, bl["sbl_addr"], files["blhost_loader"])
        if op == "provision":                            # plus firmware, romfs, and the boot e-fuse
            steps += _write_region(blhost, usb, bl["firmware_addr"], files["firmware"])
            steps += _write_region(blhost, usb, bl["romfs_addr"], files["romfs"])
            steps.append(ImxStep("burn boot e-fuse",
                                 _blhost(blhost, usb, "efuse-program-once",
                                         bl["efuse_addr"], bl["efuse_data"])))
    else:
        # Resident SBL: the caller has already ENTERED + CLAIMED it (the catcher, see flash.py --
        # armed before the reset, holds it against the ~1 s idle timeout), and it's FlexSPI-configured
        # from the FCB. So no SDP load, no wait step here, and no config-register writes -- straight
        # to the region op (then reset). blhost runs back-to-back so the SBL never idles out.
        if op == RESIDENT_SBL_OP:
            steps += _write_region(blhost, usb, bl["sbl_addr"], files["blhost_loader"])
        if op in ("firmware", "factory"):
            steps += _write_region(blhost, usb, bl["firmware_addr"], files["firmware"])
        if op in ("romfs", "factory"):                   # factory: the dual-slot image, same region
            steps += _write_region(blhost, usb, bl["romfs_addr"], files["romfs"])
        elif op == "erase":                              # wipe the user disk's first sector (its MBR)
            steps.append(ImxStep("erase disk %s (%s)" % (bl["disk_addr"], bl["disk_size"]),
                                 _blhost(blhost, usb, "flash-erase-region", bl["disk_addr"],
                                         bl["disk_size"],
                                         timeout=erase_timeout_ms(bl["disk_size"]))))
        elif op == "erase_romfs":                        # wipe the whole OTA romfs region (both slots)
            steps.append(ImxStep("erase romfs %s (%s)" % (bl["romfs_addr"], bl["romfs_size"]),
                                 _blhost(blhost, usb, "flash-erase-region", bl["romfs_addr"],
                                         bl["romfs_size"],
                                         timeout=erase_timeout_ms(bl["romfs_size"]))))

    steps.append(ImxStep("reset", _blhost(blhost, usb, "reset")))
    return steps
