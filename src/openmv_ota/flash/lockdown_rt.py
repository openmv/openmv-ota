"""``flash lockdown`` on the i.MX RT1062: HAB's SRK hash, then HAB closed.

The RT's ROM checks the bootloader with HAB against the SRK table whose hash is in fuse words
0x18-0x1F, and enforces the check once HAB is closed (SEC_CONFIG[1], word 6 bit 1). Unlike the
N6's ROM, HAB checks and logs on an open chip too, and the bootloader keeps its verdict for the
firmware (SRC_GPR7, its first event in SRC_GPR8): so ``hash`` proves the burned hash before
anything closes.

``status``  Reads only: the SRK words, word 6 (HAB closed, boot from fuses, the debug fuses),
            HAB's verdict this boot, and the SRK table in the bootloader's CSF in flash.
``hash``    Burns the SRK words still blank, reads them back, then resets the camera and wants
            HAB's verdict on its bootloader to be a success with no event. The words are not
            locked: NXP documents no SRK lock bit on the RT1062.
``close``   Burns SEC_CONFIG[1]. Only with this boot's verdict a success, the SRK words this
            project's and the boot-from-fuses bit set. From the next boot the ROM runs only a
            bootloader the SRK table signs.

A closed chip puts the SNVS in its secure state at every boot, and an active debug port is a
security violation there: after a probe has been used on the chip, even only to read it, the
next boot fails (HAB logs an SNVS engine failure at its entry, and the ROM falls back to the
serial downloader) until the chip is power cycled. Measured on the RT1062 secure node.

The fuse controller is driven as the boot stub drives it for its own key (ports/mimxrt/
fuse_key.c): its timing from the IPG clock, the write unlock key, a shadow reload after each
word. The debug fuses (SJC_DISABLE, JTAG_SMODE, KTE, JTAG_HEO) and BOOT_CFG_LOCK are not steps:
they are the last fuses a chip ever gets.
"""

from __future__ import annotations

from dataclasses import dataclass

from .errors import FlashError

OCOTP = 0x401F4000
CCM_CBCDR = 0x400FC014
CCM_CCGR2 = 0x400FC070
SRC_GPR7 = 0x400F8038            # HAB's verdict, as the bootloader leaves it
SRC_GPR8 = 0x400F803C            # HAB's first event
SRK_WORD = 0x18
SRK_WORDS = 8
CFG5_WORD = 0x06
SEC_CONFIG_CLOSED = 1 << 1
BT_FUSE_SEL = 1 << 4
SJC_DISABLE = 1 << 20
JTAG_SMODE = 3 << 22
SRK_REVOKE_WORD = 0x2F
HAB_TAG = 0x48                   # 'H'
HAB_SUCCESS = 0xF0
IVT = 0x60001000                 # the bootloader's IVT in the memory-mapped flash
UNLOCK_KEY = 0x3E77

_COMMON = """
import machine, json, binascii, time
m = machine.mem32
O = %(ocotp)d
def u(a):
    return m[a] & 0xFFFFFFFF
def idle():
    t = time.ticks_ms()
    while u(O) & 0x100:
        if time.ticks_diff(time.ticks_ms(), t) > 100:
            raise OSError("the fuse controller stays busy")
    if u(O) & 0x200:
        m[O + 0x8] = 0x200
def timing(prog):
    hz = machine.freq() // (((u(%(cbcdr)d) >> 8) & 3) + 1)
    wait = (150 * hz + 1000000000) // 1000000000 - 1
    relax = (100 * hz + 1000000000) // 1000000000 - 1
    sprog = (10000 * hz + 500000000) // 1000000000 + 2 * (relax + 1) - 1
    sread = (40 * hz + 1000000000) // 1000000000 + 2 * (relax + 1) - 1
    if hz < 1000000 or wait > 0x3F or relax > 0xF or sprog > 0xFFF or sread > 0x3F:
        raise OSError("no fuse timing for an IPG clock of %%d Hz" %% hz)
    t = (u(O + 0x10) & ~0xFC0F000) | (relax << 12) | (wait << 22)
    if prog:
        t = (t & ~0xFFF) | sprog
    else:
        t = (t & ~0x3F0000) | (sread << 16)
    m[O + 0x10] = t
def reload():
    idle(); timing(False); idle()
    m[O + 0x4] = 0x400
    t = time.ticks_ms()
    while u(O) & 0x500:
        if time.ticks_diff(time.ticks_ms(), t) > 100:
            raise OSError("the fuse shadows do not reload")
def program(w, v):
    idle(); timing(True); idle()
    m[O + 0x8] = 0xFFFF003F
    m[O + 0x4] = (%(unlock)d << 16) | w
    m[O + 0x20] = v
    t = time.ticks_ms()
    while u(O) & 0x100:
        if time.ticks_diff(time.ticks_ms(), t) > 100:
            raise OSError("word %%d: the fuse controller stays busy" %% w)
    if u(O) & 0x200:
        m[O + 0x8] = 0x200
        raise OSError("word %%d failed to program" %% w)
    reload()
def word(w):
    return u(O + 0x400 + 0x10 * w)
def srk_table():
    # the SRK table the bootloader's CSF installs: IVT -> CSF -> its first Install Key (SRK)
    if u(%(ivt)d) & 0xFF != 0xD1:
        return ""
    csf = u(%(ivt)d + 0x18)
    if not csf:
        return ""
    c = 0x60000000 + csf - 0x20000000
    hdr = u(c)
    if hdr & 0xFF != 0xD4:
        return ""
    n = ((hdr >> 8) & 0xFF) << 8 | ((hdr >> 16) & 0xFF)
    off = 4
    while off < n:
        cmd = u(c + off)
        ln = ((cmd >> 8) & 0xFF) << 8 | ((cmd >> 16) & 0xFF)
        if cmd & 0xFF == 0xBE and u(c + off + 4) & 0xFF == 0x03:
            d = u(c + off + 8)
            key = ((d & 0xFF) << 24) | ((d >> 8 & 0xFF) << 16) | ((d >> 16 & 0xFF) << 8) | (d >> 24)
            t = c + key
            th = u(t)
            tl = ((th >> 8) & 0xFF) << 8 | ((th >> 16) & 0xFF)
            if th & 0xFF != 0xD7 or tl > 0x1000:
                return ""
            return binascii.hexlify(b"".join(u(t + i).to_bytes(4, "little") for i in range(0, tl, 4))[:tl]).decode()
        if not ln:
            break
        off += ln
    return ""
def state():
    m[%(ccgr2)d] = u(%(ccgr2)d) | 0x3000
    reload()
    return {"uid": binascii.hexlify(machine.unique_id()).decode(),
            "srk": [word(%(srk)d + i) for i in range(%(n)d)], "cfg5": word(%(cfg5)d),
            "lock": word(0), "revoke": word(%(revoke)d), "gpr7": u(%(gpr7)d), "gpr8": u(%(gpr8)d),
            "table": srk_table()}
def done(**d):
    print("%(mark)s" + json.dumps(d))
"""

_STATUS = "done(ok=True, state=state())\n"

_HASH = """
def burn():
    s = state()
    want = %(words)r
    if s["cfg5"] & %(closed)d:
        return done(ok=False, why="HAB is already closed", state=s)
    for got, w in zip(s["srk"], want):
        if got & ~w:
            return done(ok=False, why="fuse words %(srk)d-%(last)d hold another SRK hash", state=s)
    if s["gpr7"] >> 24 != %(tag)d:
        return done(ok=False, why="the bootloader does not report HAB's verdict: flash this project's (flash bootloader --resident)", state=s)
    if s["table"] != %(table)r:
        return done(ok=False, why="the bootloader in flash is not signed with this project's SRK table", state=s)
    for i, w in enumerate(want):
        if s["srk"][i] != w:
            program(%(srk)d + i, w & ~s["srk"][i])
    s = state()
    if s["srk"] != want:
        return done(ok=False, why="the words read back wrong after the burn", state=s)
    done(ok=True, state=s)
burn()
"""

_CLOSE = """
def burn():
    s = state()
    want = %(words)r
    if s["cfg5"] & %(closed)d:
        return done(ok=False, why="HAB is already closed", state=s)
    if s["srk"] != want:
        return done(ok=False, why="fuse words %(srk)d-%(last)d do not hold this project's SRK hash: run --step hash", state=s)
    if not s["cfg5"] & %(fusesel)d:
        return done(ok=False, why="the boot-from-fuses bit (word 6 bit 4) is not set: provision the camera first", state=s)
    if (s["gpr7"] >> 16) & 0xFFFF != (%(tag)d << 8) | %(success)d or s["gpr8"]:
        return done(ok=False, why="HAB did not verify the bootloader cleanly this boot", state=s)
    program(%(cfg5)d, %(closed)d)
    s = state()
    if not s["cfg5"] & %(closed)d:
        return done(ok=False, why="word %(cfg5)d reads back without SEC_CONFIG[1] after the burn", state=s)
    done(ok=True, state=s)
burn()
"""


@dataclass
class Plan:
    """What a project's HAB keys ask of a camera's fuses."""
    words: list[int]           # SRK words 0x18-0x1F
    table: bytes               # the SRK table the bootloader's CSF must install


def plan_for(root, board: str) -> Plan:
    from openmv_ota.project import hab_keys
    from openmv_ota.project.errors import ProjectError
    try:
        k = hab_keys.read(root, board)
    except ProjectError as e:
        raise FlashError(str(e)) from None
    if k is None:
        raise FlashError("no HAB keys for %s: `openmv-ota project keys rom create -b %s`, then "
                         "`build firmware` and `flash bootloader --resident` before a lockdown"
                         % (board, board))
    return Plan([k.otp[SRK_WORD + i] for i in range(SRK_WORDS)], k.srk_table)


def device_script(step: str, plan: Plan) -> str:
    from .lockdown import MARK, STEPS
    if step not in STEPS:
        raise FlashError("unknown lockdown step %r (%s)" % (step, ", ".join(STEPS)))
    values = {"ocotp": OCOTP, "cbcdr": CCM_CBCDR, "ccgr2": CCM_CCGR2, "unlock": UNLOCK_KEY,
              "ivt": IVT, "srk": SRK_WORD, "n": SRK_WORDS, "last": SRK_WORD + SRK_WORDS - 1,
              "cfg5": CFG5_WORD, "revoke": SRK_REVOKE_WORD, "gpr7": SRC_GPR7, "gpr8": SRC_GPR8,
              "mark": MARK, "words": plan.words, "table": plan.table.hex(),
              "closed": SEC_CONFIG_CLOSED, "fusesel": BT_FUSE_SEL, "tag": HAB_TAG,
              "success": HAB_SUCCESS}
    body = {"status": _STATUS, "hash": _HASH, "close": _CLOSE}[step]
    return _COMMON % values + body % values


def verdict(s: dict) -> str:
    g7, g8 = s["gpr7"], s["gpr8"]
    if g7 >> 24 != HAB_TAG:
        return "unknown (the bootloader does not report it: flash this project's)"
    status = (g7 >> 16) & 0xFF
    if status == HAB_SUCCESS and not g8:
        return "success, no event"
    return "FAILED (status 0x%02x; first event 0x%08x)" % (status, g8)


def verified(s: dict) -> bool:
    return s["gpr7"] >> 24 == HAB_TAG and (s["gpr7"] >> 16) & 0xFF == HAB_SUCCESS and not s["gpr8"]


def describe(s: dict, plan: Plan) -> list[str]:
    srk = s["srk"]
    if srk == plan.words:
        hash_state = "this project's SRK hash"
    elif not any(srk):
        hash_state = "blank"
    elif all(not (g & ~w) for g, w in zip(srk, plan.words, strict=True)):
        hash_state = "part of this project's SRK hash (run --step hash to finish it)"
    else:
        hash_state = "ANOTHER SRK hash: this project's bootloader can never run closed here"
    cfg5 = s["cfg5"]
    if cfg5 & SJC_DISABLE or (cfg5 & JTAG_SMODE) == JTAG_SMODE:
        debug = "closed (fused)"
    elif cfg5 & JTAG_SMODE:
        debug = "secure JTAG (fused)"
    else:
        debug = "open"
    table = s["table"]
    return [
        "camera %s" % s["uid"],
        "  SRK hash (0x18-0x1F)   %s" % hash_state,
        "  HAB (word 6 bit 1)     %s" % ("CLOSED" if cfg5 & SEC_CONFIG_CLOSED else "open"),
        "  boot from fuses        %s" % ("set" if cfg5 & BT_FUSE_SEL else "NOT set"),
        "  HAB verdict this boot  %s" % verdict(s),
        "  bootloader SRK table   %s" % ("this project's" if table == plan.table.hex()
                                        else "none (unsigned)" if not table else "not this project's"),
        "  SRK revoked            0x%x" % (s["revoke"] & 0xF),
        "  debug                  %s" % debug,
    ]
