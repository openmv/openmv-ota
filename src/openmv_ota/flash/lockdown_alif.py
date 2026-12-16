"""``flash lockdown`` on the Alif AE3: where the Secure Enclave stands, and its provisioning.

The AE3's SE checks the bootloader's TOC entry against the chain the project's Alif keys make
(``project keys rom``). It enforces that, and the root's hash, once the chip is provisioned:
HBK1 burned, with the project's OEM keys Kcp and Kce, and the part moved from its DM life cycle
to SE. Provisioning also closes the debug port for good (the SE life cycle blocks debug but for
a per-boot certificate signed with the project's keys), so it is the last step a chip takes.

``status``    The SE's view, as the firmware's ``alif.info()`` prints it (the SE firmware, the
              life cycle, HBK1), and whether the TOC in MRAM is signed whole with this project's
              keys and names the bootloader in MRAM: the TOC is read on the camera and checked
              here, against the bootloader's SHA-256, which the camera computes over the size the
              TOC gives it. An entry left unsigned is one a provisioned SE does not take.
``rehearse``  Sends the SE the provisioning package in its TEST_MODE: the SE checks it and
              burns nothing ("ran in TEST MODE"; SE firmware 1.112 adds return code
              0xdeadbeef, 1.104 none). Makes the project's
              OEM assets first if it has none (back them up). No ``--confirm``.
``close``     The same package for real: HBK1, Kcp and Kce burned and the life cycle moved to SE
              (return code 0x0), from the camera's next power-on. Only on a camera in DM with a
              blank HBK1 whose TOC this project's keys sign, and with ``--confirm``. The camera
              then boots locked: no REPL, so no more ``status``.

The package goes over the SE's UART. The running firmware hands the camera's USB port to it
(the USB mux, P15_0 low), the toolkit puts the SE in maintenance mode, and the camera stays on
the SE-UART until it is power-cycled.
"""

from __future__ import annotations

import binascii
import re
import sys
import tempfile
import time
from pathlib import Path

from .errors import FlashError

BOARDS = ("OPENMV_AE3",)
STEPS = ("status", "rehearse", "close")
PROVISION_STEPS = ("rehearse", "close")
LCS_DM = 1
USB_MUX = 0x42002000             # LPGPIO's data register: P15_0, the camera's USB mux (low: SE-UART)
SE_UART_WAIT_S = 20.0
# The SE-UART's speed, by the SE firmware the camera reports: 1.112 answers at 56000-59000 and
# not at the toolkit's 55000, where the short replies (the ACKs) still get through and the long
# ones (what it prints) do not -- so it would take a package and answer nothing readable. 1.104
# answers at 55000. One speed, one attempt: a package the SE may have taken is never sent again.
SE_UART_BAUD_NEW, SE_UART_BAUD_OLD = 57600, 55000
SES_VERSION = re.compile(r"v(\d+)\.(\d+)\.\d+")
RETURN_CODE = re.compile(r"APP Provision Return Code: (0x[0-9a-fA-F]+)")
REHEARSED = 0xDEADBEEF
BURNED = 0x0

_TO_SE_UART = """
import machine
machine.mem32[%(mux)d] = machine.mem32[%(mux)d] & ~1
"""

# Alif's toolkit's ISP modules send the package as its `app-provision` does, but with the SE put
# in maintenance mode first and the command's and every chunk's ACK checked: <toolkit> <port>
# <baud> <file>. An SE that does not ACK the command has taken nothing.
_DRIVER = """
import os, sys
os.chdir(sys.argv[1])
sys.path.insert(0, sys.argv[1])
from isp.serialport import serialPort
from isp import isp_core as C, isp_util as U, isp_protocol as P
port, baud, path = sys.argv[2], int(sys.argv[3]), sys.argv[4]
pkg = open(path, "rb").read()
p = serialPort(baud)
p.exit_on_nack = False
p.setPort(port)
if p.openSerial() is False:
    sys.exit("did not respond: no serial port " + port)
p.setBaudRate(baud)
U.put_target_in_maintenance_mode(p, baud, True)
C.isp_start(p)
p.setVerbose(True)
m = C.isp_build_packet(p, P.ISP_COMMAND_DMPU)
if not m or len(m) < 2 or m[1] != P.ISP_COMMAND_ACK:
    sys.exit("the SE did not respond to the provisioning command at %d baud" % baud)
for i in range(0, len(pkg), 16):
    if C.isp_download_data(p, pkg[i:i + 16]) is False:
        sys.exit("the SE refused chunk %d" % i)
C.isp_build_packet(p, P.ISP_COMMAND_DOWNLOAD_DONE, None, 3)
p.setVerbose(False)
C.isp_stop(p)
p.closeSerial()
"""
TOC = 0x8057E000                 # the TOC partition: the last 8 KiB of the OEM MRAM
TOC_SIZE = 0x2000
BOOT = 0x80000000                # the bootloader
BOOT_MAX = 0x20000
# SERVICES_version_data_t, as alif.info() dumps it
HBK0_AT, HBK1_AT, DCU_AT, LCS_AT = 24, 40, 80, 136
LIFE_CYCLES = {0: "CM (0): chip manufacture", 1: "DM (1): not provisioned, debug open",
               5: "SE (5): provisioned, signatures enforced, debug closed",
               7: "RMA (7): returned"}

_STATUS = """
import machine, json, binascii, hashlib, struct, uctypes, alif
alif.info()
toc = bytes(uctypes.bytearray_at(%(toc)d, %(toc_size)d))
i = toc.find(b"HP_BOOT")
size = struct.unpack_from("<I", toc, i - 16)[0] if i >= 16 else 0
boot = hashlib.sha256(uctypes.bytearray_at(%(boot)d, size)).digest() if 0 < size <= %(boot_max)d else b""
print(%(mark)r + json.dumps({"uid": binascii.hexlify(machine.unique_id()).decode(),
    "toc": binascii.hexlify(toc).decode(), "boot_size": size,
    "boot_sha256": binascii.hexlify(boot).decode()}))
"""


def plan_for(root, board: str):
    """The project's Alif keys."""
    from openmv_ota.project import alif_keys
    from openmv_ota.project.errors import ProjectError
    try:
        k = alif_keys.read(root, board)
    except ProjectError as e:
        raise FlashError(str(e)) from None
    if k is None:
        raise FlashError("no Alif secure boot keys for %s: `openmv-ota project keys rom create -b "
                         "%s`, then `build firmware` and `flash bootloader` before a lockdown"
                         % (board, board))
    return k


def device_script(step: str, plan) -> str:
    from .lockdown import MARK
    if step in PROVISION_STEPS:
        return _TO_SE_UART % {"mux": USB_MUX}
    if step != "status":
        raise FlashError("on the AE3 flash lockdown takes --step status, rehearse or close")
    return _STATUS % {"toc": TOC, "toc_size": TOC_SIZE, "boot": BOOT, "boot_max": BOOT_MAX,
                      "mark": MARK}


def parse(output: str) -> dict:
    """The camera's ``alif.info()`` dump and its one MARK line, as one state (``{"state": ...}``,
    as the other chips' scripts answer)."""
    from .lockdown import MARK
    from .lockdown import parse as parse_mark
    state = dict(parse_mark(output))
    lines = output.splitlines()
    ses = next((ln.split(":", 1)[1] for ln in lines if ln.startswith("SE revision:")), None)
    if ses is not None:                  # the firmware prints the SE's buffer past its text
        ses = "".join(c for c in ses if " " <= c <= "~").strip()
    try:
        start = lines.index("Raw device data:") + 1
        raw = bytearray()
        for ln in lines[start:]:
            if ln.startswith(MARK) or not ln.strip():
                break
            raw += binascii.unhexlify(ln.replace(" ", ""))
    except (ValueError, binascii.Error):
        raw = bytearray()
    if ses is None or len(raw) <= LCS_AT:
        raise FlashError("the camera's alif.info() printed no SE device data: flash a firmware "
                         "with the alif module")
    state.update(ses=ses, lcs=raw[LCS_AT], hbk0=raw[HBK0_AT:HBK0_AT + 16].hex(),
                 hbk1=raw[HBK1_AT:HBK1_AT + 16].hex(), dcu=raw[DCU_AT:DCU_AT + 16].hex())
    return {"ok": True, "state": state}


def toc_verdict(s: dict, plan) -> str:
    from openmv_ota.project import alif_keys
    from openmv_ota.project.errors import ProjectError
    if not s["boot_sha256"]:
        return "no HP_BOOT entry in the TOC"
    try:
        alif_keys.check_signed_toc(bytes.fromhex(s["toc"]), bytes.fromhex(s["boot_sha256"]), plan)
    except ProjectError as e:
        return "not signed with this project's keys (%s)" % e
    return "signed with this project's keys (%d bytes)" % s["boot_size"]


def describe(s: dict, plan) -> list[str]:
    """``status`` for a person: where this camera's SE stands."""
    hbk1 = s["hbk1"]
    if hbk1 == plan.hbk1.hex():
        hbk1_state = "this project's root key"
    elif not int(hbk1, 16):
        hbk1_state = "blank"
    else:
        hbk1_state = "ANOTHER root key (%s): this project's TOC can never run provisioned here" % hbk1
    return [
        "camera %s" % s["uid"],
        "  SE firmware       %s" % s["ses"],
        "  life cycle        %s" % LIFE_CYCLES.get(s["lcs"], "unknown (%d)" % s["lcs"]),
        "  HBK1              %s" % hbk1_state,
        "  boot table        %s" % toc_verdict(s, plan),
    ]


def refusal(s: dict, plan, step: str) -> str | None:
    """Why the camera ``s`` (its status) must not be provisioned with this project's keys, or
    None: a burn on any of these is one the chip never takes back."""
    if s["lcs"] != LCS_DM:
        return "its SE is not in DM: %s" % LIFE_CYCLES.get(s["lcs"], "unknown (%d)" % s["lcs"])
    if int(s["hbk1"], 16) and step == "close":
        return "its HBK1 is not blank (%s)" % s["hbk1"]
    verdict = toc_verdict(s, plan)
    if not verdict.startswith("signed with this project's keys"):
        return ("its boot table is %s: provisioned, it would boot nothing. `flash bootloader` "
                "first" % verdict)
    return None


def se_baud(ses: str) -> int:
    """The SE-UART speed for the SE firmware ``ses`` names (as ``alif.info()`` prints it)."""
    m = SES_VERSION.search(ses or "")
    if m is None:
        raise FlashError("cannot tell the camera's SE firmware version from %r: not sending it "
                         "a provisioning package at a guessed speed" % ses)
    return SE_UART_BAUD_NEW if (int(m.group(1)), int(m.group(2))) >= (1, 112) else SE_UART_BAUD_OLD


def _said(output: str) -> str:
    """What the SE printed, for an error: its lines, the toolkit's packet trace left out."""
    lines = [ln.strip() for ln in output.splitlines()]
    return " / ".join(ln for ln in lines if "APP Provision" in ln) or "nothing"


def verdict(output: str, step: str) -> None:
    """``FlashError`` unless the SE said it took the package as ``step`` asks. A rehearsal: "ran
    in TEST MODE" (SE firmware 1.112 also prints return code 0xdeadbeef, 1.104 nothing more). A
    close: return code 0x0, and no TEST MODE. A package the SE rejects gets neither."""
    codes = [int(c, 16) for c in RETURN_CODE.findall(output)]
    tested = "TEST MODE" in output
    if step == "rehearse":
        ok = tested and all(c == REHEARSED for c in codes)
    else:
        ok = not tested and codes[-1:] == [BURNED]
    if ok:
        return
    if "COMMAND_DOWNLOAD_DONE" not in output:
        raise FlashError("the Secure Enclave did not take the package (nothing burned): %s"
                         % (output.strip().splitlines() or ["no answer"])[-1])
    if not codes and not tested:
        if step == "close":
            raise FlashError("the Secure Enclave was sent the package but its answer could not "
                             "be read: it may have burned. Power-cycle the camera and run --step "
                             "status: its life cycle says. Do not send it again before that")
        raise FlashError("the Secure Enclave was sent the rehearsal but its answer could not be "
                         "read (a rehearsal burns nothing)")
    raise FlashError("the Secure Enclave did not take the %s package as asked; it said: %s"
                     % ("rehearsal" if step == "rehearse" else "provisioning", _said(output)))


def provision(root, board: str, step: str, s: dict, plan, *, run_on_camera, toolkit: str,
              comports, python3: str = sys.executable, wait_s: float = SE_UART_WAIT_S) -> int:
    """``--step rehearse`` / ``close`` on the camera whose status is ``s``: the package to the SE
    over its UART. ``run_on_camera`` runs a script on the camera's REPL; ``comports`` lists the
    serial ports (to find the SE-UART); ``toolkit`` is Alif's toolkit, whose ISP modules send it."""
    from openmv_ota.project import alif_keys
    from openmv_ota.project.errors import ProjectError

    from . import alif, runner
    from .targets import flash_config

    why = refusal(s, plan, step)
    if why:
        raise FlashError("camera %s: %s; nothing sent" % (s["uid"], why))
    se_baud(s["ses"])                                   # before the USB is handed over
    try:
        assets, made = alif_keys.assets(root, board, create=step == "rehearse")
    except ProjectError as e:
        raise FlashError(str(e)) from None
    if made:
        print("made this project's Alif OEM assets (Kcp, Kce): a chip provisioned with them keeps "
              "them for good, so back them up now (`openmv-ota project keys backup`)")
    package = alif_keys.provision_package(plan.hbk1, assets["kcp"], assets["kce"],
                                          test=step == "rehearse")
    print("handing the camera's USB to its Secure Enclave's UART...")
    run_on_camera(device_script(step, plan))
    variants = flash_config(board).raw["bootloader"]["variants"]
    deadline = time.monotonic() + wait_s
    while True:
        try:
            se = alif.find_se_uart(variants, comports())
            break
        except FlashError:
            if time.monotonic() > deadline:
                raise
            time.sleep(0.5)
    with tempfile.TemporaryDirectory(prefix="openmv-ota-dmpu-") as tmp:
        pkg = Path(tmp) / "assets.bin"                  # Kcp, Kce: private dir, removed after
        pkg.write_bytes(package)
        rc, out = runner.run_quiet([python3, "-c", _DRIVER, toolkit, se.port,
                                    str(se_baud(s["ses"])), str(pkg)])
    verdict(out, step)
    if step == "rehearse":
        print("the Secure Enclave checked the package and burned nothing (TEST_MODE). Power-cycle "
              "the camera; --step close burns it.")
    else:
        print("HBK1, Kcp and Kce burned: from the camera's next power-on its Secure Enclave is in "
              "SE, boots only what this project's keys sign, and keeps the debug port shut. "
              "Power-cycle it. Its firmware then runs the device lockdown and opens no REPL, so "
              "--step status no longer reaches it: what shows the burn took is that it boots, "
              "and that its bootloader's DFU reads back nothing.")
    return 0
