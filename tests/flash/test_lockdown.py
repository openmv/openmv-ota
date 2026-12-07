"""``flash lockdown`` (openmv_ota.flash.lockdown): the device script run against a simulated BSEC
-- unshadowed words that read back only after a reload and clear on the read, word-once words,
permanent locks -- and the host flow around it. Nothing here touches a fuse."""

from __future__ import annotations

import contextlib
import io
import sys
import types

import pytest

from openmv_ota.flash import device, lockdown as L
from openmv_ota.flash.errors import FlashError
from openmv_ota.project import secure_boot as sb

B = L.BSEC
SHADOWED = set(range(0, 10)) | {11} | set(range(13, 17)) | set(range(120, 128))


class Chip:
    """The parts of an N6's BSEC the lockdown touches, as RM0486 and the bench say they act."""

    def __init__(self, table: bytes, *, verdict=2):
        self.fuses = {5: 0x160008, 18: 0, 124: 0x1C000}
        self.locked = {5}
        self.fvr = {w: v for w, v in self.fuses.items() if w in SHADOWED}
        self.reg = {0xC04: 0, 0xC08: 0, 0xE44: 0x12, 0xE40: 0x3400FF02, 0xE00: 0x4F4D0000 | verdict,
                    0xE8C: 0xB4B4B400, 0x880: 0x400, 0x814: 0}
        self.header = bytearray(table)
        self.writes = []                                 # every fuse programmed: (word, value)

    def __getitem__(self, addr):
        off = addr - B
        if 0x70000114 <= addr < 0x70000214:
            i = addr - 0x70000114
            return int.from_bytes(self.header[i:i + 4], "little")
        if 0 <= off < 0x600:
            w = off // 4
            v = self.fvr.get(w, 0)
            if w not in SHADOWED:
                self.fvr.pop(w, None)                    # an unshadowed word clears on the read
            return v - (1 << 32) if v & 0x80000000 else v    # MicroPython's mem32 is signed
        return self.reg.get(off, 0)

    def __setitem__(self, addr, value):
        off = addr - B
        value &= 0xFFFFFFFF
        self.reg[off] = value
        if off != 0xC04:
            return
        w, prog, lock = value & 0x1FF, value & 0x2000, value & 0x4000
        status = 0x12
        if prog and lock:
            self.locked.add(w)
        elif prog:
            old = self.fuses.get(w, 0)
            if w in self.locked or (w >= 128 and old != 0):
                status |= 0x10000                         # PROGFAIL
            else:
                self.fuses[w] = old | self.reg[0xC08]
                self.writes.append((w, self.reg[0xC08]))
        else:
            self.fvr[w] = self.fuses.get(w, 0)
            if w in self.locked:
                status |= 1 << 20                         # PPLF
        self.reg[0xE44] = status


@pytest.fixture
def project(tmp_path):
    t = sb.create(tmp_path, "OPENMV_N6")
    return tmp_path, L.plan_for(tmp_path, "OPENMV_N6"), t


def _run(chip, script):
    machine = types.SimpleNamespace(mem32=chip, unique_id=lambda: b"\x01\x02\xab")
    out = io.StringIO()
    old = sys.modules.get("machine")
    sys.modules["machine"] = machine
    try:
        with contextlib.redirect_stdout(out):
            exec(compile(script, "<lockdown>", "exec"), {})    # noqa: S102 -- the device script, as shipped
    finally:
        if old is None:
            del sys.modules["machine"]
        else:
            sys.modules["machine"] = old
    return L.parse(out.getvalue())


def test_status_reloads_every_word_it_reads(project):
    _root, plan, _t = project
    chip = Chip(plan.table)
    chip.fuses.update({18: 0x12, 160: 0xAB})
    r = _run(chip, L.device_script("status", plan))
    s = r["state"]
    assert r["ok"] and s["otp18"] == 0x12 and s["rot"][0] == 0xAB and s["uid"] == "0102ab"
    assert s["scratch0"] == L.VERIFIED and s["header_table"] == plan.table.hex()
    assert chip[B + 4 * 18] == 0                         # what it read is gone again
    assert chip.writes == []


def test_hash_burns_and_locks_the_table_hash(project):
    _root, plan, _t = project
    chip = Chip(plan.table)
    r = _run(chip, L.device_script("hash", plan))
    assert r["ok"], r
    assert [chip.fuses[160 + i] for i in range(8)] == plan.words
    assert set(range(160, 168)) <= chip.locked
    assert [w for w, _ in chip.writes] == list(range(160, 168))
    # again: nothing left to do, and nothing more programmed
    r = _run(chip, L.device_script("hash", plan))
    assert r["ok"] and len(chip.writes) == 8


def test_hash_finishes_what_an_interruption_left(project):
    _root, plan, _t = project
    chip = Chip(plan.table)
    for i in range(3):
        chip.fuses[160 + i] = plan.words[i]
    assert _run(chip, L.device_script("hash", plan))["ok"]
    assert [w for w, _ in chip.writes] == list(range(163, 168))
    assert [chip.fuses[160 + i] for i in range(8)] == plan.words


@pytest.mark.parametrize("setup, why", [
    (lambda c, p: c.fuses.update({18: 0xF}), "secure boot is already on"),
    (lambda c, p: c.fuses.update({161: p.words[1] ^ 1}), "hold another table"),
    (lambda c, p: c.reg.update({0xE00: 0x4F4D0001}), "did not accept the bootloader's signature"),
    (lambda c, p: c.reg.update({0xE00: 0}), "did not accept the bootloader's signature"),
    (lambda c, p: c.header.__setitem__(0, c.header[0] ^ 1), "does not carry this project's table"),
])
def test_hash_refuses_before_it_burns_anything(project, setup, why):
    _root, plan, _t = project
    chip = Chip(plan.table)
    setup(chip, plan)
    r = _run(chip, L.device_script("hash", plan))
    assert not r["ok"] and why in r["why"]
    assert chip.writes == [] and not (set(range(160, 168)) & chip.locked)


def test_close_burns_the_life_cycle_and_dft_once_the_hash_is_burned(project):
    _root, plan, _t = project
    chip = Chip(plan.table)
    assert _run(chip, L.device_script("hash", plan))["ok"]
    r = _run(chip, L.device_script("close", plan))
    assert r["ok"], r
    assert chip.fuses[18] == 0x1FF and chip.fuses[124] == 0x1C000 | (1 << 20)
    assert 18 not in chip.locked                          # debug_lock still to come, last
    r = _run(chip, L.device_script("close", plan))
    assert not r["ok"] and "already on" in r["why"]


@pytest.mark.parametrize("setup, why", [
    (lambda c, p: None, "run --step hash"),                                     # nothing burned
    (lambda c, p: (c.fuses.update({160 + i: w for i, w in enumerate(p.words)})), "run --step hash"),  # unlocked
])
def test_close_refuses_an_unproven_hash(project, setup, why):
    _root, plan, _t = project
    chip = Chip(plan.table)
    setup(chip, plan)
    r = _run(chip, L.device_script("close", plan))
    assert not r["ok"] and why in r["why"] and not [w for w, _ in chip.writes if w in (18, 124)]


@pytest.mark.parametrize("setup, why", [
    (lambda c: c.reg.update({0xE00: 0x4F4D0001}), "did not accept the bootloader's signature"),
    (lambda c: c.header.__setitem__(0, c.header[0] ^ 1), "does not carry this project's table"),
])
def test_close_refuses_a_bootloader_the_closed_rom_would_not_run(project, setup, why):
    _root, plan, _t = project
    chip = Chip(plan.table)
    assert _run(chip, L.device_script("hash", plan))["ok"]
    setup(chip)
    r = _run(chip, L.device_script("close", plan))
    assert not r["ok"] and why in r["why"] and chip.fuses[18] == 0


def test_a_word_that_cannot_be_reloaded_stops_the_script(project):
    _root, plan, _t = project
    chip = Chip(plan.table)
    chip.reg[0x880 + 4 * 5] = 1                          # word 160 reload-locked
    with pytest.raises(OSError, match="word 160 cannot be reloaded"):
        _run(chip, L.device_script("hash", plan))
    assert chip.writes == []


def test_parse_wants_the_mark_line():
    assert L.parse("noise\nLOCKDOWN {\"ok\": true}\n") == {"ok": True}
    for out in ("Traceback ...\nOSError: x", "LOCKDOWN {nope", ""):
        with pytest.raises(FlashError, match="did not answer the lockdown script"):
            L.parse(out)


def test_plan_needs_an_n6_with_a_table(tmp_path):
    with pytest.raises(FlashError, match="flash lockdown is for OPENMV_N6"):
        L.plan_for(tmp_path, "OPENMV4P")
    with pytest.raises(FlashError, match="project keys rom create -b OPENMV_N6"):
        L.plan_for(tmp_path, "OPENMV_N6")
    with pytest.raises(FlashError, match="unknown lockdown step"):
        L.device_script("debug", L.Plan([0] * 8, b""))
    sb.table_path(tmp_path, "OPENMV_N6").parent.mkdir(parents=True)
    sb.table_path(tmp_path, "OPENMV_N6").write_text("{")
    with pytest.raises(FlashError, match="OPENMV_N6.json"):
        L.plan_for(tmp_path, "OPENMV_N6")


def test_describe_says_where_the_camera_is(project):
    _root, plan, _t = project
    chip = Chip(plan.table)
    s = _run(chip, L.device_script("status", plan))["state"]
    text = "\n".join(L.describe(s, plan))
    assert "fuse words 160-167  blank" in text and "verified (2)" in text and "debug               open" in text
    chip.fuses[160] = plan.words[0]
    assert "part of this project's" in "\n".join(L.describe(_run(chip, L.device_script("status", plan))["state"], plan))
    chip.fuses[161] = 5
    assert "ANOTHER table" in "\n".join(L.describe(_run(chip, L.device_script("status", plan))["state"], plan))
    chip.reg[0xE00] = 7
    chip.header[0] ^= 1
    text = "\n".join(L.describe(_run(chip, L.device_script("status", plan))["state"], plan))
    assert "unknown" in text and "not this project's" in text


@pytest.fixture
def camera(project, monkeypatch):
    """`run` against a simulated camera: exec runs the script on the chip."""
    root, plan, _t = project
    chip = Chip(plan.table)
    from openmv_ota.flash import runner
    monkeypatch.setattr(device, "select", lambda raw, serial: device.Camera("/dev/ttyACM9", "SN")
                        if not getattr(chip, "gone", False) else None)
    calls = []

    def run_quiet(argv):
        calls.append(argv)
        code = argv[-1]
        machine = types.SimpleNamespace(mem32=chip, unique_id=lambda: b"\x01\x02\xab")
        out = io.StringIO()
        sys.modules["machine"] = machine
        try:
            with contextlib.redirect_stdout(out):
                exec(compile(code, "<lockdown>", "exec"), {})    # noqa: S102
        finally:
            del sys.modules["machine"]
        return 0, out.getvalue()
    monkeypatch.setattr(runner, "run_quiet", run_quiet)
    monkeypatch.setattr(L.time, "sleep", lambda s: None)
    return root, plan, chip, calls


def test_run_status_burns_nothing(camera, capsys):
    root, _plan, chip, _calls = camera
    assert L.run(root, "OPENMV_N6", "status") == 0
    assert "camera 0102ab" in capsys.readouterr().out and chip.writes == []


def test_run_needs_the_cameras_id_to_burn(camera):
    root, _plan, chip, _calls = camera
    with pytest.raises(FlashError, match="pass --confirm 0102ab"):
        L.run(root, "OPENMV_N6", "hash")
    with pytest.raises(FlashError, match="pass --confirm 0102ab"):
        L.run(root, "OPENMV_N6", "hash", confirm="ffff")
    assert chip.writes == []


def test_run_hash_then_close(camera, capsys):
    root, plan, chip, calls = camera
    assert L.run(root, "OPENMV_N6", "hash", confirm="0102ab") == 0
    assert "read back as this project's table hash" in capsys.readouterr().out
    assert L.run(root, "OPENMV_N6", "close", confirm="0102ab") == 0
    assert "unplug the camera" in capsys.readouterr().out and chip.fuses[18] == 0x1FF


def test_run_reports_a_refusal_and_a_missing_camera(camera):
    root, _plan, chip, _calls = camera
    chip.fuses[18] = 0xF
    with pytest.raises(FlashError, match="refused on the camera, nothing more burned: secure boot"):
        L.run(root, "OPENMV_N6", "hash", confirm="0102ab")
    chip.gone = True
    with pytest.raises(FlashError, match="no running OPENMV_N6 attached with serial X"):
        L.run(root, "OPENMV_N6", "status", serial="X")


def test_the_cli_runs_a_step_and_reports_a_refusal(camera, capsys):
    from openmv_ota.cli import main
    root, _plan, chip, _calls = camera
    assert main(["flash", "lockdown", str(root), "-b", "OPENMV_N6", "--step", "status"]) == 0
    assert "camera 0102ab" in capsys.readouterr().out
    assert main(["flash", "lockdown", str(root), "-b", "OPENMV_N6", "--step", "hash"]) != 0
    assert "pass --confirm 0102ab" in capsys.readouterr().err
    assert chip.writes == []


def test_a_repl_that_is_not_ready_is_asked_again_and_only_then(camera, monkeypatch):
    from openmv_ota.flash import runner
    root, _plan, chip, calls = camera
    real = runner.run_quiet
    busy = {"n": 2}

    def flaky(argv):
        if busy["n"]:
            busy["n"] -= 1
            calls.append(argv)
            return 1, "mpremote.transport.TransportError: could not enter raw repl"
        return real(argv)
    monkeypatch.setattr(runner, "run_quiet", flaky)
    assert L.run(root, "OPENMV_N6", "status") == 0
    busy["n"] = 3
    with pytest.raises(FlashError, match="could not enter raw repl"):
        L.run(root, "OPENMV_N6", "status")
    monkeypatch.setattr(runner, "run_quiet", lambda argv: (1, "Traceback\nOSError: other"))
    with pytest.raises(FlashError, match="OSError: other"):
        L.run(root, "OPENMV_N6", "status")
