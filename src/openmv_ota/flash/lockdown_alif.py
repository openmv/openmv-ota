"""``flash lockdown`` on the Alif AE3: where the Secure Enclave stands, read only.

The AE3's SE checks the bootloader's TOC entry against the chain the project's Alif keys make
(``project keys rom``). It enforces that, and the root's hash, once the chip is provisioned:
HBK1 burned and the part moved from its DM life cycle to SE. Provisioning also closes the debug
port (the SE life cycle blocks debug but for a per-boot certificate), so it is the last step a
chip takes and not a step here: on the AE3 ``flash lockdown`` only reads.

``status``  The SE's view, as the firmware's ``alif.info()`` prints it (the SE firmware, the
            life cycle, HBK1), and whether the TOC in MRAM is signed whole with this project's
            keys and names the bootloader in MRAM: the TOC is read on the camera and checked
            here, against the bootloader's SHA-256, which the camera computes over the size the
            TOC gives it. An entry left unsigned is one a provisioned SE does not take.
"""

from __future__ import annotations

import binascii

from .errors import FlashError

BOARDS = ("OPENMV_AE3",)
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
    if step != "status":
        raise FlashError("flash lockdown burns nothing on the AE3: provisioning its Secure Enclave "
                         "(HBK1, the SE life cycle) also closes its debug port, so it is the last "
                         "step a chip takes; --step status reads where the chip stands")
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
