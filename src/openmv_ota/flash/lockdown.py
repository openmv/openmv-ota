"""``flash lockdown``: close a camera's boot chain, one irreversible step at a time (OPENMV_N6
here; the RT1062's HAB steps are in ``lockdown_rt``, the AE3's Secure Enclave in ``lockdown_alif``, and
the H7 Plus's, the Pure Thermal's and the M4's readout protection, the one lock that comes back,
in ``lockdown_stm32``).

The N6's boot ROM checks the bootloader against the project's ROM key table (``project keys
rom``) once the table's hash is in fuse words 160-167, and enforces the check once the life
cycle in fuse word 18 says so. Nothing in fuses comes back, so each step is its own command,
checks everything it depends on, on the camera, immediately before it burns, and is safe to
run again after an interruption:

``status``  Reads only: the BSEC state, words 18, 124 and 160-167 (each reloaded: none of them
            is shadowed), the ROM's verdict on the bootloader that booted (kept by the
            bootloader in BSEC_SCRATCHR0), and the key table in the bootloader's header in flash.
``hash``    Burns words 160-167 with the table hash, locks them and reads them back.
``close``   Burns DFT_DISABLE (word 124 bit 20) and the life cycle (word 18 |= 0x1FF, as ST's
            own provisioning scripts write it: UM3234's CLOSED_LOCKED_PROVD) in one go. After the
            next power cycle the ROM runs only a bootloader the table signs.

Both burning steps need ``--confirm`` with the camera's unique id, as ``status`` prints it.
Nothing on an open chip shows whether the burned hash is right: until the chip is closed, the
ROM's verdict (authStatus) covers only the bootloader's signature against the key in its own
header, not the fuse words (a bootloader signed with keys the fuses never saw reads 2 as well),
and a chip closed on a wrong hash runs no bootloader at all. So the words are exactly what ST's
own provisioning burns for the same hash file (``RomKeys.otp``: big-endian words), and an N6
closed with them on the bench boots its signed bootloader.
Locking the debug port (word 18's debug_lock) is not a step here: it is the last thing ever
burned on a chip. Until then a closed chip's debug port is open, whatever ``[ota].debug`` says.
"""

from __future__ import annotations

import json
import sys
import time
from dataclasses import dataclass

from .errors import FlashError

BSEC = 0x56009000            # BSEC's secure alias
ROT_WORD = 160
ROT_WORDS = 8
LIFECYCLE_WORD = 18
LIFECYCLE_CLOSE = 0x1FF      # secure_boot [3:0], prov_done [8:5]: STM32CubeN6's enable_secure_boot
DFT_WORD = 124
DFT_DISABLE = 1 << 20
VERIFIED = 0x4F4D0002        # BSEC_SCRATCHR0 as the bootloader leaves it: 'OM', authStatus 2
HEADER = 0x70000000          # the bootloader's header in the memory-mapped flash
HEADER_TABLE = HEADER + 0x114
MARK = "LOCKDOWN "
STEPS = ("status", "hash", "close")
REPL_TRIES = 3
REPL_RETRY_S = 3.0
N6_BOARDS = ("OPENMV_N6",)
RT_BOARDS = ("OPENMV_RT1060",)
ALIF_BOARDS = ("OPENMV_AE3",)      # status, rehearse, close: lockdown_alif
STM32_BOARDS = ("OPENMV4P", "OPENMVPT", "OPENMV2")   # readout protection: lockdown_stm32
BOARDS = N6_BOARDS + RT_BOARDS + ALIF_BOARDS + STM32_BOARDS

# The device side: MicroPython, run with `mpremote exec`, and plain Python too, so the tests run
# the same text against a simulated BSEC. Everything it decides is decided on the camera, right
# before the burn; it prints one MARK line of JSON and nothing else.
_COMMON = """
import machine, json, binascii
m = machine.mem32
B = %(bsec)d
def u(a):
    return m[a] & 0xFFFFFFFF
def busy():
    n = 0
    while u(B + 0xE44) & 1:
        n += 1
        if n > 1000000:
            raise OSError("BSEC stays busy")
def reload(w):
    if u(B + 0x880 + 4 * (w // 32)) & (1 << (w %% 32)):
        raise OSError("word %%d cannot be reloaded" %% w)
    m[B + 0xC04] = (u(B + 0xC04) & ~0x61FF) | w
    busy()
    if u(B + 0xE44) & 0x460000:
        raise OSError("word %%d reloads with an error" %% w)
    v = u(B + 4 * w)
    return v, (u(B + 0xE44) >> 20) & 1
def program(w, v, lock):
    m[B + 0xC08] = 0 if lock else v
    m[B + 0xC04] = (u(B + 0xC04) & ~0x61FF) | w | 0x2000 | (0x4000 if lock else 0)
    busy()
    if u(B + 0xE44) & 0x10000:
        raise OSError("word %%d failed to program" %% w)
def state():
    rot = [reload(%(rot)d + i) for i in range(%(n)d)]
    head = b"".join(u(%(taddr)d + 4 * i).to_bytes(4, "little") for i in range(64))
    return {"uid": binascii.hexlify(machine.unique_id()).decode(),
            "sr": u(B + 0xE40), "otp18": reload(%(lc)d)[0], "otp124": reload(%(dft)d)[0],
            "rot": [r[0] for r in rot], "rot_locked": [r[1] for r in rot],
            "splock5": u(B + 0x814), "scratch0": u(B + 0xE00), "dbgcr": u(B + 0xE8C),
            "header_table": binascii.hexlify(head).decode()}
def done(**d):
    print("%(mark)s" + json.dumps(d))
"""

_STATUS = "done(ok=True, state=state())\n"

_HASH = """
def burn():
    s = state()
    want = %(words)r
    if s["otp18"] & 0xF:
        return done(ok=False, why="secure boot is already on", state=s)
    for got, w in zip(s["rot"], want):
        if got not in (0, w):
            return done(ok=False, why="fuse words %(rot)d-%(last)d hold another table", state=s)
    if s["scratch0"] != %(verified)d:
        return done(ok=False, why="the ROM did not accept the bootloader's signature this boot", state=s)
    if s["header_table"] != %(table)r:
        return done(ok=False, why="the bootloader in flash does not carry this project's table", state=s)
    for i, w in enumerate(want):
        if s["rot"][i] == 0 and w != 0:
            program(%(rot)d + i, w, False)
    for i in range(%(n)d):
        if not s["rot_locked"][i]:
            program(%(rot)d + i, 0, True)
    s = state()
    if s["rot"] != want or not all(s["rot_locked"]):
        return done(ok=False, why="the words read back wrong after the burn", state=s)
    done(ok=True, state=s)
burn()
"""

_CLOSE = """
def burn():
    s = state()
    want = %(words)r
    if s["otp18"] & 0xF:
        return done(ok=False, why="secure boot is already on", state=s)
    if s["rot"] != want or not all(s["rot_locked"]):
        return done(ok=False, why="fuse words %(rot)d-%(last)d do not hold this table, locked: run --step hash", state=s)
    if s["scratch0"] != %(verified)d:
        return done(ok=False, why="the ROM did not accept the bootloader's signature this boot", state=s)
    if s["header_table"] != %(table)r:
        return done(ok=False, why="the bootloader in flash does not carry this project's table", state=s)
    program(%(dft)d, s["otp124"] | %(dft_bit)d, False)
    program(%(lc)d, s["otp18"] | %(close)d, False)
    s = state()
    if s["otp124"] & %(dft_bit)d != %(dft_bit)d or s["otp18"] & %(close)d != %(close)d:
        return done(ok=False, why="words %(lc)d and %(dft)d read back wrong after the burn", state=s)
    done(ok=True, state=s)
burn()
"""


@dataclass
class Plan:
    """What a project's table asks of a camera's fuses."""
    words: list[int]           # words 160-167
    table: bytes               # the eight key hashes, as the bootloader header carries them


def plan_for(root, board: str) -> Plan:
    from openmv_ota.project import secure_boot
    from openmv_ota.project.errors import ProjectError
    if board not in N6_BOARDS:
        raise FlashError("flash lockdown is for %s; %s has no boot chain this tool can close"
                         % (", ".join(BOARDS), board))
    try:
        t = secure_boot.read(root, board)
    except ProjectError as e:
        raise FlashError(str(e)) from None
    if t is None:
        raise FlashError("no boot ROM key table for %s: `openmv-ota project keys rom create -b %s`,"
                         " then `build firmware` and `flash bootloader` before a lockdown"
                         % (board, board))
    return Plan([t.otp[ROT_WORD + i] for i in range(ROT_WORDS)], t.table)


def device_script(step: str, plan: Plan) -> str:
    """The MicroPython the camera runs for ``step``."""
    if step not in STEPS:
        raise FlashError("unknown lockdown step %r (%s)" % (step, ", ".join(STEPS)))
    values = {"bsec": BSEC, "rot": ROT_WORD, "n": ROT_WORDS, "last": ROT_WORD + ROT_WORDS - 1,
              "taddr": HEADER_TABLE, "lc": LIFECYCLE_WORD, "dft": DFT_WORD, "mark": MARK,
              "words": plan.words, "verified": VERIFIED, "dft_bit": DFT_DISABLE,
              "close": LIFECYCLE_CLOSE, "table": plan.table.hex()}
    body = {"status": _STATUS, "hash": _HASH, "close": _CLOSE}[step]
    return _COMMON % values + body % values


def parse(output: str) -> dict:
    """The camera's one MARK line, decoded; an error naming what it printed instead."""
    for line in output.splitlines():
        if line.startswith(MARK):
            try:
                return json.loads(line[len(MARK):])
            except ValueError:
                break
    tail = " / ".join(output.strip().splitlines()[-3:]) or "nothing"
    raise FlashError("the camera did not answer the lockdown script (it printed: %s)" % tail)


def describe(s: dict, plan: Plan) -> list[str]:
    """``status`` for a person: where this camera is on the way to locked."""
    rot = s["rot"]
    if rot == plan.words and all(s["rot_locked"]):
        hash_state = "this project's table hash, locked"
    elif not any(rot):
        hash_state = "blank"
    elif all(w in (0, x) for w, x in zip(rot, plan.words, strict=True)):
        hash_state = "part of this project's table hash (run --step hash to finish it)"
    else:
        hash_state = "ANOTHER table's hash: this project's bootloader can never run locked here"
    verdict = {VERIFIED: "signature verified (2)", 0x4F4D0001: "FAILED (1)",
               0x4F4D0000: "not checked (0)"}
    return [
        "camera %s" % s["uid"],
        "  fuse words 160-167  %s" % hash_state,
        "  life cycle (18)     0x%08x%s" % (s["otp18"], ", secure boot ON" if s["otp18"] & 0xF else ""),
        "  DFT (124 bit 20)    %s" % ("disabled" if s["otp124"] & DFT_DISABLE else "enabled"),
        "  ROM verdict         %s" % verdict.get(s["scratch0"], "unknown (the bootloader does not "
                                                               "report it: flash this project's)"),
        "  bootloader table    %s" % ("this project's" if s["header_table"] == plan.table.hex()
                                     else "not this project's"),
        "  debug               %s" % ("open" if (s["dbgcr"] >> 8) & 0xFF == 0xB4 else "closed"),
    ]


def run(root, board: str, step: str, *, serial: str | None = None, mpremote: str | None = None,
        confirm: str | None = None, wait_s: float = 120.0, dfu_util: str | None = None,
        sdk_home=None) -> int:
    from . import device, lockdown_alif, lockdown_rt, lockdown_stm32, runner
    from .flash import _mpremote
    from .targets import flash_config

    if step == "open":                           # from the ROM's DFU: no REPL, no plan
        return lockdown_stm32.open_chip(root, board, confirm=confirm, dfu_util=dfu_util,
                                        sdk_home=sdk_home, serial=serial)
    rt = board in RT_BOARDS
    stm32 = board in STM32_BOARDS
    chip = lockdown_rt if rt else lockdown_alif if board in ALIF_BOARDS \
        else lockdown_stm32 if stm32 else sys.modules[__name__]
    plan = chip.plan_for(root, board)
    chip.device_script(step, plan)               # a step this chip does not take is refused here
    read = getattr(chip, "parse", parse)
    raw = flash_config(board).raw
    mp = _mpremote(mpremote)

    def camera():
        cam = device.select(raw, serial)
        if cam is None:
            raise FlashError("no running %s attached%s"
                             % (board, " with serial %s" % serial if serial else ""))
        return cam

    def on_camera(which: str) -> dict:
        # A camera that has just booted can turn the REPL down while its app starts. That
        # failure means the script never ran, so it is the one worth another try.
        for attempt in range(REPL_TRIES):
            rc, out = runner.run_quiet([*mp, "connect", camera().port, "exec",
                                        chip.device_script(which, plan)])
            if "could not enter raw repl" not in out or attempt == REPL_TRIES - 1:
                return read(out)
            time.sleep(REPL_RETRY_S)

    first = on_camera("status")
    s = first["state"]
    for line in chip.describe(s, plan):
        print(line)
    if step == "status":
        return 0
    if chip is lockdown_alif:
        if step == "close" and confirm != s["uid"]:
            raise FlashError("--step close burns camera %s's HBK1, its OEM keys and its SE life "
                             "cycle, and shuts its debug port: nothing of it comes back. Pass "
                             "--confirm %s to do it" % (s["uid"], s["uid"]))
        from .flash import _alif_toolkit
        sys.stdout.flush()
        return lockdown_alif.provision(
            root, board, step, s, plan,
            run_on_camera=lambda script: runner.run_quiet([*mp, "connect", camera().port, "exec",
                                                           script]),
            toolkit=_alif_toolkit(str(root), raw["bootloader"], False),
            comports=device._comports)
    if confirm != s["uid"]:
        what = ("sets readout protection on camera %s, which only erasing its whole flash, keys "
                "and all, takes back" if stm32 else
                "burns fuses on camera %s, and nothing burned comes back") % s["uid"]
        raise FlashError("--step %s %s: pass --confirm %s to do it" % (step, what, s["uid"]))
    sys.stdout.flush()      # the status above, before the burn, also when stdout is a pipe
    print("%s (%s)..." % ("locking" if stm32 else "burning", step), file=sys.stderr)
    r = on_camera(step)
    if not r.get("ok"):
        raise FlashError("refused on the camera, nothing more burned: %s" % r.get("why"))
    if step == "hash" and rt:
        # HAB checks on an open chip too: the burned hash is proven before anything closes.
        print("SRK words burned and read back; resetting the camera to read HAB's verdict...")
        runner.run_quiet([*mp, "connect", camera().port, "exec", "import machine; machine.reset()"])
        s = _await(lambda: on_camera("status")["state"], wait_s)
        if not lockdown_rt.verified(s):
            raise FlashError("HAB did NOT verify the bootloader against the burned SRK hash (%s). "
                             "The chip stays open and boots as before: do not close it."
                             % lockdown_rt.verdict(s))
        print("HAB verified the bootloader against the burned SRK hash, with no event: "
              "--step close is next.")
        return 0
    if step == "hash":
        print("fuse words 160-167 burned, locked and read back as this project's table hash: "
              "--step close is next.")
        return 0
    if stm32:
        print("readout protection is at level 1: the debug port and the ROM's DFU no longer "
              "reach this camera's flash%s, and from its next boot its firmware has no REPL. Only "
              "--step open (BOOT0 held at power-on) takes it back, and that erases the camera."
              % (" from its next reset" if board == "OPENMV2" else ""))
        return 0
    if rt:
        print("SEC_CONFIG[1] burned: HAB is closed from the next boot, and the boot ROM runs only "
              "a bootloader this project's SRK table signs. Unplug the camera and plug it back "
              "in: a closed chip whose debug port has been used since power-on (a probe) fails "
              "that boot until a power cycle.")
        return 0
    print("life cycle burned: unplug the camera and plug it back in. From then on its boot ROM "
          "runs only a bootloader this project's ROM table signs.")
    return 0


def _await(read, wait_s: float, poll_s: float = 2.0):
    """``read()`` once the camera answers again (it is rebooting), within ``wait_s``."""
    deadline = time.monotonic() + wait_s
    last: Exception | None = None
    while time.monotonic() < deadline:
        time.sleep(poll_s)
        try:
            return read()
        except FlashError as e:
            last = e
    raise FlashError("the camera did not come back within %d s (%s)" % (wait_s, last))

