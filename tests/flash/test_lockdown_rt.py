"""``flash lockdown`` on the RT1062 (openmv_ota.flash.lockdown_rt): the device script run against a
simulated fuse controller -- shadows that show a burn only after a reload, the write unlock key,
the timing the burn needs -- and HAB's verdict as the bootloader leaves it. Nothing here touches a
fuse."""

from __future__ import annotations

import contextlib
import io
import struct
import sys
import time
import types

import pytest

from openmv_ota.flash import device
from openmv_ota.flash import lockdown as L
from openmv_ota.flash import lockdown_rt as R
from openmv_ota.flash.errors import FlashError

OC = R.OCOTP
TABLE = bytes([0xD7, 0x00, 0x14, 0x40]) + bytes([0xE1, 0x00, 0x10, 0x21]) + bytes(range(12))
WORDS = [0x0A76F56C, 0x847707DB, 0xC1246CCC, 0xF5D1A7A7, 0xA8D0FEEF, 0x5A782AE2, 0xC5B8BC82, 0x979DB3F5]


def _flash(table: bytes | None) -> bytes:
    """The flash from 0x60000000: an FCB sector, the bootloader's IVT, its CSF with the SRK
    table it installs (or no CSF)."""
    img = bytearray(0xC000)
    csf = 0x2000A000 if table is not None else 0
    struct.pack_into("<8I", img, 0x1000, 0x402000D1, 0x20002401, 0, 0, 0x20001020, 0x20001000, csf, 0)
    if table is not None:
        c = 0xA000
        ins_srk = bytes([0xBE, 0x00, 0x0C, 0x00, 0x03, 0x17, 0x00, 0x00]) + struct.pack(">I", 0x20)
        aut = bytes([0xCA, 0x00, 0x0C, 0x00, 0x01, 0xC5, 0, 0, 0, 0, 0x01, 0x00])
        body = aut + ins_srk                  # the SRK install is found wherever it is
        img[c:c + 4] = bytes([0xD4]) + struct.pack(">H", 4 + len(body)) + b"\x43"
        img[c + 4:c + 4 + len(body)] = body
        img[c + 0x20:c + 0x20 + len(table)] = table
    return bytes(img)


class RtChip:
    """The parts of an RT1062 the lockdown touches, as the reference manual and the bench say."""

    def __init__(self, *, table=TABLE, cfg5=0x18, verdict=None):
        self.fuses = {0: 0x40B28003, 6: cfg5, 0x2F: 0}
        self.shadows = dict(self.fuses)
        self.ctrl = 0
        self.timing = 0
        self.ccgr2 = 0
        self.gpr = {7: 0x4833F066, 8: 0x330CA000} if verdict is None else verdict
        self.flash = _flash(table)
        self.writes = []
        self.fail_word = None

    def boot(self, words):
        """A reset: HAB checks the bootloader against the SRK words; the bootloader notes it."""
        ok = [self.fuses.get(0x18 + i, 0) for i in range(8)] == words
        self.gpr = {7: 0x48F0F066, 8: 0} if ok else {7: 0x4833F066, 8: 0x331DC000}
        self.shadows = dict(self.fuses)

    def __getitem__(self, addr):
        if 0x60000000 <= addr < 0x60000000 + len(self.flash):
            v = struct.unpack_from("<I", self.flash, addr - 0x60000000)[0]
        elif addr == OC:
            v = self.ctrl
        elif addr == OC + 0x10:
            v = self.timing
        elif OC + 0x400 <= addr < OC + 0x800:
            v = self.shadows.get((addr - OC - 0x400) // 0x10, 0)
        elif addr == R.CCM_CBCDR:
            v = 3 << 8                                       # IPG = AHB / 4
        elif addr == R.CCM_CCGR2:
            v = self.ccgr2
        elif addr == R.SRC_GPR7:
            v = self.gpr[7]
        elif addr == R.SRC_GPR8:
            v = self.gpr[8]
        else:
            raise AssertionError("read of 0x%08x" % addr)
        return v - (1 << 32) if v & 0x80000000 else v      # MicroPython's mem32 is signed

    def __setitem__(self, addr, value):
        value &= 0xFFFFFFFF
        if addr == OC + 0x4:                                  # CTRL_SET
            if value & 0x400:
                self.shadows = dict(self.fuses)
            else:
                self.ctrl |= value
        elif addr == OC + 0x8:                                # CTRL_CLR
            self.ctrl &= ~value
        elif addr == OC + 0x10:
            self.timing = value
        elif addr == OC + 0x20:                               # DATA: the burn
            w = self.ctrl & 0x3F
            assert self.ctrl >> 16 == 0x3E77, "no write unlock key"
            assert self.timing & 0xFFF == 1531, "not the programming strobe for 150 MHz"
            if w == self.fail_word:
                self.ctrl |= 0x200
                return
            self.fuses[w] = self.fuses.get(w, 0) | value
            self.writes.append((w, value))
        elif addr == R.CCM_CCGR2:
            self.ccgr2 = value
        else:
            raise AssertionError("write of 0x%08x to 0x%08x" % (value, addr))


PLAN = R.Plan(WORDS, TABLE)


@pytest.fixture(autouse=True)
def _micropython_time(monkeypatch):
    monkeypatch.setattr(time, "ticks_ms", lambda: 0, raising=False)
    monkeypatch.setattr(time, "ticks_diff", lambda a, b: a - b, raising=False)


def _machine(chip, hz=600_000_000):
    return types.SimpleNamespace(mem32=chip, unique_id=lambda: b"\x9d\x7b", freq=lambda: hz)


def _run(chip, script, hz=600_000_000):
    out = io.StringIO()
    old = sys.modules.get("machine")
    sys.modules["machine"] = _machine(chip, hz)
    try:
        with contextlib.redirect_stdout(out):
            exec(compile(script, "<lockdown-rt>", "exec"), {})    # noqa: S102 -- as shipped
    finally:
        if old is None:
            del sys.modules["machine"]
        else:
            sys.modules["machine"] = old
    return L.parse(out.getvalue())


def test_status_reads_the_words_the_verdict_and_the_bootloaders_table():
    chip = RtChip()
    chip.fuses[0x18] = 0x0A76F56C                        # burned, but the shadow not reloaded
    s = _run(chip, R.device_script("status", PLAN))["state"]
    assert s["srk"][0] == 0x0A76F56C and s["cfg5"] == 0x18 and s["uid"] == "9d7b"
    assert s["gpr7"] == 0x4833F066 and s["gpr8"] == 0x330CA000 and s["table"] == TABLE.hex()
    assert chip.ccgr2 & 0x3000 and chip.writes == []


def test_hash_burns_the_blank_words_and_reads_them_back():
    chip = RtChip()
    r = _run(chip, R.device_script("hash", PLAN))
    assert r["ok"], r
    assert [chip.fuses[0x18 + i] for i in range(8)] == WORDS
    assert [w for w, _ in chip.writes] == list(range(0x18, 0x20))
    assert 0 not in chip.fuses or chip.fuses[0] == 0x40B28003    # no lock burned
    r = _run(chip, R.device_script("hash", PLAN))                 # again: nothing more burned
    assert r["ok"] and len(chip.writes) == 8


def test_hash_finishes_what_an_interruption_left():
    chip = RtChip()
    chip.fuses[0x18] = WORDS[0]
    chip.fuses[0x19] = WORDS[1] & 0xFFFF0000                     # a word cut short
    assert _run(chip, R.device_script("hash", PLAN))["ok"]
    assert chip.writes[0] == (0x19, WORDS[1] & 0x0000FFFF)
    assert [chip.fuses[0x18 + i] for i in range(8)] == WORDS


@pytest.mark.parametrize("setup, why", [
    (lambda c: c.fuses.update({6: 0x1A}), "HAB is already closed"),
    (lambda c: c.fuses.update({0x1B: 0x8}), "hold another SRK hash"),   # a bit 0xf5d1a7a7 lacks
    (lambda c: c.gpr.update({7: 0}), "does not report HAB's verdict"),
    (lambda c: setattr(c, "flash", _flash(TABLE[:-1] + b"\x00")), "not signed with this project's SRK table"),
    (lambda c: setattr(c, "flash", _flash(None)), "not signed with this project's SRK table"),
])
def test_hash_refuses_before_it_burns_anything(setup, why):
    chip = RtChip()
    setup(chip)
    chip.shadows = dict(chip.fuses)
    r = _run(chip, R.device_script("hash", PLAN))
    assert not r["ok"] and why in r["why"] and chip.writes == []


def test_close_burns_sec_config_once_hab_verified_this_boot():
    chip = RtChip()
    assert _run(chip, R.device_script("hash", PLAN))["ok"]
    chip.boot(WORDS)
    r = _run(chip, R.device_script("close", PLAN))
    assert r["ok"], r
    assert chip.fuses[6] == 0x1A and chip.writes[-1] == (6, 0x2)
    r = _run(chip, R.device_script("close", PLAN))
    assert not r["ok"] and "already closed" in r["why"]


@pytest.mark.parametrize("setup, why", [
    (lambda c: None, "run --step hash"),                                      # nothing burned
    (lambda c: (c.fuses.update({0x18 + i: w for i, w in enumerate(WORDS)}), c.fuses.update({6: 0x08}),
                c.gpr.update({7: 0x48F0F066, 8: 0})), "boot-from-fuses bit"),
    (lambda c: c.fuses.update({0x18 + i: w for i, w in enumerate(WORDS)}), "did not verify the bootloader cleanly"),
    (lambda c: (c.fuses.update({0x18 + i: w for i, w in enumerate(WORDS)}),
                c.gpr.update({7: 0x48F0F066, 8: 0x330CA000})), "did not verify the bootloader cleanly"),
])
def test_close_refuses_a_chip_hab_has_not_verified(setup, why):
    chip = RtChip()
    setup(chip)
    chip.shadows = dict(chip.fuses)
    r = _run(chip, R.device_script("close", PLAN))
    assert not r["ok"] and why in r["why"] and not [w for w, _ in chip.writes if w == 6]


def test_a_burn_the_controller_refuses_stops_the_script():
    chip = RtChip()
    chip.fail_word = 0x1A
    with pytest.raises(OSError, match="word 26 failed to program"):
        _run(chip, R.device_script("hash", PLAN))
    assert [w for w, _ in chip.writes] == [0x18, 0x19]


def test_an_unworked_clock_burns_nothing():
    chip = RtChip()
    with pytest.raises(OSError, match="no fuse timing for an IPG clock"):
        _run(chip, R.device_script("hash", PLAN), hz=2_000_000_000)
    assert chip.writes == []


def test_describe_says_where_the_camera_is():
    chip = RtChip()
    s = _run(chip, R.device_script("status", PLAN))["state"]
    text = "\n".join(R.describe(s, PLAN))
    assert "SRK hash (0x18-0x1F)   blank" in text and "HAB (word 6 bit 1)     open" in text
    assert "FAILED (status 0x33; first event 0x330ca000)" in text and "this project's" in text
    assert "boot from fuses        set" in text and "debug                  open" in text
    s.update(srk=WORDS, gpr7=0x48F0F066, gpr8=0, cfg5=0x1A | (1 << 20), table="")
    text = "\n".join(R.describe(s, PLAN))
    assert "this project's SRK hash" in text and "CLOSED" in text and "success, no event" in text
    assert "none (unsigned)" in text and "closed (fused)" in text
    s.update(srk=[WORDS[0]] + [0] * 7, gpr7=0, cfg5=0x08 | (1 << 22), table="00")
    text = "\n".join(R.describe(s, PLAN))
    assert "part of this project's" in text and "unknown" in text and "NOT set" in text
    assert "secure JTAG" in text and "not this project's" in text
    s.update(srk=[1] * 8)
    assert "ANOTHER SRK hash" in "\n".join(R.describe(s, PLAN))


def test_plan_needs_the_projects_hab_keys(tmp_path, monkeypatch):
    from openmv_ota.project import hab_keys
    from openmv_ota.project.errors import ProjectError
    with pytest.raises(FlashError, match="no HAB keys for OPENMV_RT1060"):
        R.plan_for(tmp_path, "OPENMV_RT1060")
    monkeypatch.setattr(hab_keys, "read", lambda root, board: types.SimpleNamespace(
        otp={0x18 + i: w for i, w in enumerate(WORDS)}, srk_table=TABLE))
    assert R.plan_for(tmp_path, "OPENMV_RT1060") == PLAN

    def bad(root, board):
        raise ProjectError("bad key set")
    monkeypatch.setattr(hab_keys, "read", bad)
    with pytest.raises(FlashError, match="bad key set"):
        R.plan_for(tmp_path, "OPENMV_RT1060")
    with pytest.raises(FlashError, match="unknown lockdown step"):
        R.device_script("debug", PLAN)


@pytest.fixture
def rt_camera(tmp_path, monkeypatch):
    """`run` against a simulated RT camera: exec runs the script on the chip, a reset boots it."""
    from openmv_ota.flash import runner
    monkeypatch.setattr(R, "plan_for", lambda root, board: PLAN)
    chip = RtChip()
    monkeypatch.setattr(device, "select", lambda raw, serial: device.Camera("/dev/ttyACM9", "SN"))
    calls = []

    def run_quiet(argv):
        calls.append(argv)
        code = argv[-1]
        if code == "import machine; machine.reset()":
            chip.boot(chip.hab_words)
            return 1, "EIO"
        out = io.StringIO()
        sys.modules["machine"] = _machine(chip)
        try:
            with contextlib.redirect_stdout(out):
                exec(compile(code, "<lockdown-rt>", "exec"), {})    # noqa: S102
        finally:
            del sys.modules["machine"]
        return 0, out.getvalue()
    chip.hab_words = WORDS                                # what HAB accepts: the right hash
    monkeypatch.setattr(runner, "run_quiet", run_quiet)
    monkeypatch.setattr(L.time, "sleep", lambda s: None)
    return tmp_path, chip, calls


def test_run_hash_proves_the_burned_hash_then_close(rt_camera, capsys):
    root, chip, calls = rt_camera
    assert L.run(root, "OPENMV_RT1060", "status") == 0
    assert "camera 9d7b" in capsys.readouterr().out and chip.writes == []
    with pytest.raises(FlashError, match="pass --confirm 9d7b"):
        L.run(root, "OPENMV_RT1060", "hash")
    assert L.run(root, "OPENMV_RT1060", "hash", confirm="9d7b") == 0
    out = capsys.readouterr().out
    assert "HAB verified the bootloader against the burned SRK hash" in out
    assert any(a[-1] == "import machine; machine.reset()" for a in calls)
    assert L.run(root, "OPENMV_RT1060", "close", confirm="9d7b") == 0
    out = capsys.readouterr().out
    assert "HAB is closed from the next boot" in out and "plug it back in" in out and chip.fuses[6] & 0x2


def test_run_hash_stops_when_hab_refuses_the_burned_hash(rt_camera):
    root, chip, _calls = rt_camera
    chip.hab_words = [w ^ 1 for w in WORDS]                # HAB reads them otherwise
    with pytest.raises(FlashError, match="HAB did NOT verify .*FAILED .*do not close it"):
        L.run(root, "OPENMV_RT1060", "hash", confirm="9d7b")
    with pytest.raises(FlashError, match="refused on the camera.*did not verify the bootloader cleanly"):
        L.run(root, "OPENMV_RT1060", "close", confirm="9d7b")
    assert not chip.fuses[6] & 0x2


def test_await_gives_up(monkeypatch):
    monkeypatch.setattr(L.time, "sleep", lambda s: None)
    t = iter(range(0, 1000, 10))
    monkeypatch.setattr(L.time, "monotonic", lambda: next(t))

    def read():
        raise FlashError("not yet")
    with pytest.raises(FlashError, match="did not come back within 30 s .not yet"):
        L._await(read, 30)
