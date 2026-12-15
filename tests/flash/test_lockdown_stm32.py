"""``flash lockdown`` on the STM32H743 boards (openmv_ota.flash.lockdown_stm32): the device script
run against a simulated flash interface -- option bytes that unlock only with both keys in order,
a change that lands only at OPTSTART, the change-error flag -- and the ROM-side ``open``, with
dfu-util faked. Nothing here touches a camera."""

from __future__ import annotations

import contextlib
import hashlib
import io
import sys
import types

import pytest

from openmv_ota.flash import device, flash as flash_mod, lockdown as L, lockdown_stm32 as S, runner
from openmv_ota.flash.errors import FlashError

F = S.H7.flash
G = S.F4.flash
OPEN_WORD = 0x0B86AAF0              # the OPTSR an H743 leaves the factory with: level 0
BOOT = bytes(range(256)) * 160      # the project's bootloader, 40 KiB


class H7Chip:
    """The H743's option bytes as RM0433 4.9 has them act, and its flash from 0x08000000."""

    def __init__(self, *, optsr=OPEN_WORD, boot=BOOT, change_error=False, keys=S.OPTKEY):
        self.cur = optsr
        self.prg = optsr
        self.optcr = 1                                   # OPTLOCK, from reset
        self.flash = bytes(boot) + b"\xff" * 0x100
        self.change_error = change_error
        self.keys = list(keys)
        self.key_seen = []
        self.writes = []
        self.starts = 0

    def __getitem__(self, addr):
        v = {F + 0x18: self.optcr, F + 0x1C: self.cur, F + 0x20: self.prg}.get(addr)
        if v is None:
            raise AssertionError("read of 0x%08x" % addr)
        return v - (1 << 32) if v & 0x80000000 else v   # MicroPython's mem32 is signed

    def __setitem__(self, addr, value):
        value &= 0xFFFFFFFF
        self.writes.append((addr, value))
        if addr == F + 0x08:                             # OPTKEYR
            self.key_seen.append(value)
            if self.key_seen[-2:] == self.keys:
                self.optcr &= ~1
        elif addr == F + 0x18:                           # OPTCR
            assert not self.optcr & 1 or value & 1, "OPTCR written while locked"
            if value & 2:
                self.starts += 1
                if self.change_error:
                    self.cur |= 0x40000000
                else:
                    self.cur = self.prg
            self.optcr = value & ~2
        elif addr == F + 0x20:                           # OPTSR_PRG
            assert not self.optcr & 1, "OPTSR_PRG written while locked"
            self.prg = value
        elif addr == F + 0x24:                           # OPTCCR
            if value & 0x40000000:
                self.cur &= ~0x40000000
        else:
            raise AssertionError("write of 0x%08x to 0x%08x" % (value, addr))

    @property
    def rdp(self):
        return (self.cur >> 8) & 0xFF


PLAN = S.Plan(len(BOOT), hashlib.sha256(BOOT).hexdigest())
M4_BOOT = bytes(range(256)) * 80     # the M4's bootloader, 20 KiB of its 28
M4_PLAN = S.Plan(len(M4_BOOT), hashlib.sha256(M4_BOOT).hexdigest(), S.F4)
F4_WORD = 0x0FFFAAED                 # FLASH_OPTCR as an F427 resets to it: level 0, locked


class F4Chip:
    """The F427's option bytes as RM0090 3.9 has them act: one OPTCR holds the RDP byte, OPTLOCK
    and OPTSTRT; SR has BSY and the write-1-to-clear error flags."""

    def __init__(self, *, optcr=F4_WORD, boot=M4_BOOT, error=0, keys=S.OPTKEY):
        self.optcr = optcr
        self.sr = 0
        self.flash = bytes(boot) + b"\xff" * 0x100
        self.error = error                              # flags OPTSTRT leaves set in SR
        self.keys = list(keys)
        self.key_seen = []
        self.writes = []
        self.starts = 0
        self.programmed = optcr                         # what the option bytes hold

    def __getitem__(self, addr):
        v = {G + 0x0C: self.sr, G + 0x14: self.optcr}.get(addr)
        if v is None:
            raise AssertionError("read of 0x%08x" % addr)
        return v - (1 << 32) if v & 0x80000000 else v

    def __setitem__(self, addr, value):
        value &= 0xFFFFFFFF
        self.writes.append((addr, value))
        if addr == G + 0x08:                             # OPTKEYR
            self.key_seen.append(value)
            if self.key_seen[-2:] == self.keys:
                self.optcr &= ~1
        elif addr == G + 0x0C:                           # SR: write 1 to clear
            self.sr &= ~value
        elif addr == G + 0x14:                           # OPTCR
            assert not self.optcr & 1 or value & 1, "OPTCR written while locked"
            if value & 2:
                self.starts += 1
                if self.error:
                    self.sr |= self.error
                else:
                    self.programmed = value & ~3
            self.optcr = value & ~2
        else:
            raise AssertionError("write of 0x%08x to 0x%08x" % (value, addr))

    @property
    def rdp(self):
        return (self.programmed >> 8) & 0xFF


def test_the_m4_close_writes_optcr_and_starts_it():
    chip = F4Chip()
    r = _run(chip, "close", M4_PLAN)
    assert r["ok"] and chip.rdp == 0xBB and chip.starts == 1
    assert chip.programmed == (F4_WORD & ~0xFF03) | 0xBB00         # the rest as it was
    assert chip.optcr & 1 and chip.key_seen == list(S.OPTKEY)       # locked again
    assert (G + 0x0C, 0xF0) in chip.writes                          # stale errors cleared first


def test_the_m4_close_reports_an_error_the_flash_left_and_clears_it():
    chip = F4Chip(error=0x10)                                       # WRPERR
    r = _run(chip, "close", M4_PLAN)
    assert not r["ok"] and "read back wrong" in r["why"]
    assert chip.rdp == 0xAA and chip.sr == 0 and chip.optcr & 1


@pytest.mark.parametrize("setup, why", [
    (dict(optcr=(F4_WORD & ~0xFF00) | 0xBB00), "already on"),
    (dict(boot=b"stock bootloader"), "not this project's"),
    (dict(keys=[1, 2]), "stay locked"),
])
def test_the_m4_close_refuses_before_it_changes_anything(setup, why):
    chip = F4Chip(**setup)
    r = _run(chip, "close", M4_PLAN)
    assert not r["ok"] and why in r["why"] and chip.starts == 0
    assert not any(a in (G + 0x14,) for a, _v in chip.writes)


def test_the_m4_status_reads_optcr_for_both():
    chip = F4Chip()
    s = _run(chip, "status", M4_PLAN)["state"]
    assert s["optsr"] == s["optsr_prg"] == F4_WORD and chip.writes == []
    with pytest.raises(FlashError, match="unknown lockdown step 'hash' on the STM32F427"):
        S.device_script("hash", M4_PLAN)


def test_the_m4_flash_stays_busy():
    chip = F4Chip()
    chip.sr = 1 << 16                                               # BSY, for good
    with pytest.raises(OSError, match="stay busy"):
        _exec(chip, S.device_script("close", M4_PLAN))


def _modules(chip):
    machine = types.SimpleNamespace(mem32=chip, unique_id=lambda: b"\x31\x00\x47")
    uctypes = types.SimpleNamespace(
        bytearray_at=lambda a, n: chip.flash[a - S.BOOT:a - S.BOOT + n])
    return {"machine": machine, "uctypes": uctypes}


def _exec(chip, script) -> str:
    out = io.StringIO()
    saved = {k: sys.modules.get(k) for k in ("machine", "uctypes")}
    sys.modules.update(_modules(chip))
    try:
        with contextlib.redirect_stdout(out):
            exec(compile(script, "<lockdown-stm32>", "exec"), {})    # noqa: S102 -- as shipped
    finally:
        for k, v in saved.items():
            if v is None:
                del sys.modules[k]
            else:
                sys.modules[k] = v
    return out.getvalue()


def _run(chip, step, plan=None):
    plan = plan or PLAN
    return L.parse(_exec(chip, S.device_script(step, plan)))


def test_status_reads_the_option_bytes_and_the_bootloader_and_writes_nothing():
    chip = H7Chip()
    r = _run(chip, "status")
    assert r["ok"] and chip.writes == []
    assert r["state"] == {"uid": "310047", "optsr": OPEN_WORD, "optsr_prg": OPEN_WORD,
                          "boot_sha256": PLAN.boot_sha256}


def test_close_sets_level_1_and_only_that():
    chip = H7Chip()
    r = _run(chip, "close")
    assert r["ok"] and chip.rdp == 0xBB and chip.starts == 1
    assert chip.cur == (OPEN_WORD & ~0xFF00) | 0xBB00          # every other option as it was
    assert chip.optcr & 1                                       # locked again
    assert chip.key_seen == list(S.OPTKEY)


@pytest.mark.parametrize("setup, why", [
    (dict(optsr=0x0B86BBF0), "already on"),
    (dict(optsr=0x0B86CCF0), "already on"),
    (dict(boot=b"stock bootloader"), "not this project's: flash bootloader first"),
    (dict(keys=[1, 2]), "stay locked"),
])
def test_close_refuses_before_it_changes_anything(setup, why):
    chip = H7Chip(**setup)
    r = _run(chip, "close")
    assert not r["ok"] and why in r["why"]
    assert chip.starts == 0 and not any(a in (F + 0x18, F + 0x20) for a, _v in chip.writes)


def test_close_refuses_a_change_already_pending():
    chip = H7Chip()
    chip.prg = OPEN_WORD ^ 0x10
    r = _run(chip, "close")
    assert not r["ok"] and "pending" in r["why"] and chip.writes == []


def test_close_reports_a_change_the_chip_refused_and_clears_the_flag():
    chip = H7Chip(change_error=True)
    r = _run(chip, "close")
    assert not r["ok"] and "read back wrong" in r["why"]
    assert chip.rdp == 0xAA and not chip.cur & 0x40000000 and chip.optcr & 1


def test_option_bytes_that_stay_busy_stop_the_script():
    chip = H7Chip()
    chip.cur |= 1                                               # OPT_BUSY, for good
    chip.prg = chip.cur
    with pytest.raises(OSError, match="stay busy"):
        _exec(chip, S.device_script("close", PLAN))


def test_steps_this_chip_does_not_take():
    with pytest.raises(FlashError, match="unknown lockdown step 'hash' on the STM32H7"):
        S.device_script("hash", PLAN)


def test_plan_is_the_projects_bootloader(tmp_path, monkeypatch):
    f = tmp_path / "OPENMV4P-bootloader.bin"
    monkeypatch.setattr(flash_mod, "_bootloader_bin", lambda project, output, board: f)
    f.write_bytes(BOOT)
    assert S.plan_for(tmp_path, "OPENMV4P") == PLAN
    for bad in (b"", b"\0" * (S.H7.key_area - S.BOOT + 1)):
        f.write_bytes(bad)
        with pytest.raises(FlashError, match="not a bootloader that leaves the camera's keys"):
            S.plan_for(tmp_path, "OPENMVPT")
    with pytest.raises(FlashError, match="OPENMV4's readout protection is not a step"):
        S.plan_for(tmp_path, "OPENMV4")
    f.write_bytes(M4_BOOT)
    assert S.plan_for(tmp_path, "OPENMV2") == M4_PLAN
    f.write_bytes(b"\0" * (S.F4.key_area - S.BOOT + 1))            # the M4's keys at 0x08007000
    with pytest.raises(FlashError, match="not a bootloader that leaves the camera's keys"):
        S.plan_for(tmp_path, "OPENMV2")


def test_describe_says_where_the_camera_is():
    s = {"uid": "310047", "optsr": OPEN_WORD, "optsr_prg": OPEN_WORD,
         "boot_sha256": PLAN.boot_sha256}
    text = "\n".join(S.describe(s, PLAN))
    assert "camera 310047" in text and "level 0: open" in text
    assert "nothing pending" in text and "this project's" in text
    s.update(optsr=0x0B86BBF0, optsr_prg=0x0B86CCF0, boot_sha256="00")
    text = "\n".join(S.describe(s, PLAN))
    assert "level 1 (0xBB): locked" in text and "pending (0x0b86ccf0)" in text
    assert "not this project's: flash bootloader" in text
    assert "level 2: PERMANENT" in S.level(0xCC00)


@pytest.fixture
def h7_camera(tmp_path, monkeypatch):
    """`run` against a simulated H7 Plus: exec runs the script on the chip."""
    chip = H7Chip()
    monkeypatch.setattr(S, "plan_for", lambda root, board: PLAN)
    monkeypatch.setattr(device, "select", lambda raw, serial: device.Camera("/dev/ttyACM9", "SN"))
    monkeypatch.setattr(runner, "run_quiet", lambda argv: (0, _exec(chip, argv[-1])))
    return tmp_path, chip


def test_run_status_then_close(h7_camera, capsys):
    root, chip = h7_camera
    assert L.run(root, "OPENMV4P", "status") == 0
    assert "readout protection  level 0: open" in capsys.readouterr().out and chip.writes == []
    with pytest.raises(FlashError, match="sets readout protection on camera 310047, which only "
                                         "erasing its whole flash.*pass --confirm 310047"):
        L.run(root, "OPENMV4P", "close")
    assert chip.writes == []
    assert L.run(root, "OPENMVPT", "close", confirm="310047") == 0
    out = capsys.readouterr()
    assert "readout protection is at level 1" in out.out and "locking (close)" in out.err
    assert chip.rdp == 0xBB
    with pytest.raises(FlashError, match="refused on the camera.*already on"):
        L.run(root, "OPENMV4P", "close", confirm="310047")


def test_run_closes_an_m4(tmp_path, monkeypatch, capsys):
    chip = F4Chip()
    monkeypatch.setattr(S, "plan_for", lambda root, board: M4_PLAN)
    monkeypatch.setattr(device, "select", lambda raw, serial: device.Camera("/dev/ttyACM9", "SN"))
    monkeypatch.setattr(runner, "run_quiet", lambda argv: (0, _exec(chip, argv[-1])))
    assert L.run(tmp_path, "OPENMV2", "status") == 0
    assert "readout protection  level 0: open" in capsys.readouterr().out
    assert L.run(tmp_path, "OPENMV2", "close", confirm="310047") == 0
    out = capsys.readouterr().out
    assert "no longer reach this camera's flash from its next reset" in out and chip.rdp == 0xBB


@pytest.fixture
def rom(tmp_path, monkeypatch):
    """The ROM's DFU, as dfu-util sees it: the unprotect, then the read of the first bytes."""
    seen = {"run": [], "quiet": [], "probe": b"\xff" * S.PROBE, "rc": 0}
    monkeypatch.setattr(flash_mod, "_resolve_dfu_util", lambda tool, home, dry: tool or "dfu-util")
    monkeypatch.setattr(runner, "run", lambda argv, **k: seen["run"].append((argv, k)))

    def quiet(argv):
        seen["quiet"].append(argv)
        if seen["rc"] == 0:
            with open(argv[-1], "wb") as f:
                f.write(seen["probe"])
        return seen["rc"], ""
    monkeypatch.setattr(runner, "run_quiet", quiet)
    return tmp_path, seen


def test_open_unprotects_from_the_rom_and_proves_the_flash_is_erased(rom, capsys):
    root, seen = rom
    assert L.run(root, "OPENMV4P", "open", confirm="erase", serial="X") == 0
    (argv, kw), = seen["run"]
    assert argv == ["dfu-util", "-w", "-d", ",0483:df11", "-S", "X", "-a", "0", "-s",
                    "0x08000000:unprotect:force", "-D", "/dev/null"]
    assert kw == {"tolerate_fail": True}
    probe, = seen["quiet"]
    assert probe[:-1] == ["dfu-util", "-w", "-d", ",0483:df11", "-S", "X", "-a", "0", "-s",
                          "0x08000000:16", "-U"]
    out = capsys.readouterr().out
    assert "Keep BOOT0 held" in out and "back at level 0 and the flash is erased" in out
    assert (root / ".openmv-ota" / "history.jsonl").read_text().count("flash-lockdown-open") == 1


def test_open_says_when_the_chip_did_not_come_back_open(rom):
    root, seen = rom
    seen["probe"] = b"\x00" * S.PROBE
    with pytest.raises(FlashError, match="read back 0000.*not erased flash"):
        L.run(root, "OPENMVPT", "open", confirm="erase")
    seen["rc"] = 74
    with pytest.raises(FlashError, match="refused to read the flash \\(exit 74\\)"):
        L.run(root, "OPENMVPT", "open", confirm="erase")


def test_open_wants_an_stm32_and_the_word(rom, capsys):
    root, seen = rom
    with pytest.raises(FlashError, match="OPENMV_N6's are fuses"):
        L.run(root, "OPENMV_N6", "open", confirm="erase")
    with pytest.raises(FlashError, match="pass --confirm erase"):
        L.run(root, "OPENMV4P", "open", confirm="310047")
    assert seen["run"] == []
    assert S.open_chip(root, "OPENMV4P", confirm=None, dfu_util="/x/dfu-util", dry_run=True) == 0
    assert capsys.readouterr().out.startswith("/x/dfu-util -w -d ,0483:df11 -a 0 -s 0x08000000:unprotect")
    assert seen["run"] == []


def test_the_cli_opens_with_its_dfu_util(rom, monkeypatch):
    from openmv_ota.cli import main
    root, seen = rom
    assert main(["flash", "lockdown", str(root), "-b", "OPENMV4P", "--step", "open",
                 "--confirm", "erase", "--dfu-util", "/opt/dfu-util", "--sdk-home", "/sdk"]) == 0
    assert seen["run"][0][0][0] == "/opt/dfu-util"
