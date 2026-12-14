"""`flash erase`: download a 4 KB sector of zeros to each erase target (the IDE eraseCommands)."""

from __future__ import annotations

from pathlib import Path

import pytest

from openmv_ota.cli import main
from openmv_ota.flash import dfu
from openmv_ota.flash import flash as fl
from openmv_ota.flash.errors import FlashError


def test_erase_argv_alt_only_and_address_forms():
    a = dfu.erase_argv("dfu-util", "37c5:9204", {"alt": 1}, Path("z.bin"))
    assert a == ["dfu-util", "-w", "-d", ",37c5:9204", "-a", "1", "-D", "z.bin"]
    # alt-only leave -> --reset; serial pins the board
    a2 = dfu.erase_argv("dfu-util", "37c5:9204", {"alt": 1}, Path("z.bin"), leave=True, serial="SN")
    assert a2[4:6] == ["-S", "SN"] and "--reset" in a2 and ":leave" not in " ".join(a2)
    # address-based (arduino) leave -> :leave on the addr, never --reset
    b = dfu.erase_argv("dfu-util", "2341:035b", {"alt": 1, "addr": "0x90000000"}, Path("z.bin"),
                       leave=True)
    assert b[b.index("-s") + 1] == "0x90000000:leave" and "--reset" not in b


@pytest.fixture
def erase_project(tmp_path, monkeypatch):
    ran: list = []
    monkeypatch.setattr(fl.runner, "run", lambda argv, **k: ran.append(argv))
    monkeypatch.setattr(fl.tools, "find_dfu_util", lambda override, sdk_home: override or "DFU")
    monkeypatch.setattr(fl.history, "record", lambda *a, **k: None)
    monkeypatch.setattr(fl.device, "select", lambda raw, serial: None)   # already in bootloader
    return tmp_path, ran


def test_erase_openmv_downloads_zeros_to_the_fs_alt(erase_project):
    root, ran = erase_project
    steps = fl.flash_erase(str(root), board="OPENMV4")
    assert len(ran) == 1
    assert ran[0][:3] == ["DFU", "-d", ",37c5:9204"]   # first step: no -w (the device is listed)
    assert ran[0][3:6] == ["-a", "1", "--reset"]      # H7 filesystem alt 1, reset on the last step
    assert ran[0][-2] == "-D"
    assert [s.label for s in steps] == ["erase alt 1"]


def test_an_erase_write_reads_its_own_reset_failure(erase_project, monkeypatch):
    root, _ran = erase_project
    said: list = []
    monkeypatch.setattr(fl.runner, "run", lambda argv, **k: said.append(k))
    fl.flash_erase(str(root), board="OPENMV4")
    assert said == [{"dfu": True}]

def test_erase_downloads_a_4kb_zero_sector(erase_project, monkeypatch):
    root, _ran = erase_project
    seen: dict = {}
    monkeypatch.setattr(fl.runner, "run",
                        lambda argv, **k: seen.update(data=Path(argv[-1]).read_bytes()))
    fl.flash_erase(str(root), board="OPENMV_AE3")
    assert seen["data"] == b"\x00" * 4096


def test_erase_arduino_leaves_the_firmware_alone(erase_project):
    # 0x08020000 was the stock firmware's internal filesystem; an OTA firmware keeps code there
    # (its second text region), so the only erase target is the QSPI filesystem.
    root, ran = erase_project
    steps = fl.flash_erase(str(root), board="ARDUINO_PORTENTA_H7")
    assert len(ran) == 1
    assert ran[0][3:7] == ["-a", "1", "-s", "0x90000000:leave"]
    assert [s.label for s in steps] == ["erase alt 1"]
    for board in ("ARDUINO_PORTENTA_H7", "ARDUINO_GIGA", "ARDUINO_NICLA_VISION"):
        raw = fl.flash_config(board).raw
        assert raw["text2"]["addr"] not in [t.get("addr") for t in raw["erase"]]


def test_erase_walks_every_target_leave_on_last(erase_project, monkeypatch):
    root, ran = erase_project
    cfg = fl.flash_config("ARDUINO_PORTENTA_H7")
    cfg.raw["erase"] = [{"alt": 1, "addr": "0x90000000"}, {"alt": 1, "addr": "0x90001000"}]
    monkeypatch.setattr(fl, "flash_config", lambda board: cfg)
    steps = fl.flash_erase(str(root), board="ARDUINO_PORTENTA_H7")
    assert len(ran) == 2
    assert ran[0][3:7] == ["-a", "1", "-s", "0x90000000"] and "--reset" not in ran[0]
    assert ran[1][4:8] == ["-a", "1", "-s", "0x90001000:leave"]
    assert [s.label for s in steps] == ["erase alt 1", "erase alt 1"]


def test_erase_no_reset_leaves_board_in_bootloader(erase_project):
    root, ran = erase_project
    fl.flash_erase(str(root), board="OPENMV4", reset=False)
    assert "--reset" not in ran[0] and ":leave" not in " ".join(ran[0])


def test_erase_dry_run_runs_nothing(erase_project):
    root, ran = erase_project
    steps = fl.flash_erase(str(root), board="OPENMV_N6", dry_run=True)
    assert ran == []
    assert steps[0].argv[:3] == ["DFU", "-d", ",37c5:9206"]
    assert steps[0].argv[3:6] == ["-a", "2", "--reset"]


def test_erase_rt1060_blhost_erases_the_disk_mbr_sector(tmp_path, monkeypatch):
    ran: list = []
    monkeypatch.setattr(fl.runner, "run", lambda argv, **k: ran.append(argv))
    monkeypatch.setattr(fl.tools, "find_spsdk", lambda name, sdk_home: name.upper())
    monkeypatch.setattr(fl.history, "record", lambda *a, **k: None)
    monkeypatch.setattr(fl, "_imx_catch_and_reset", lambda *a, **k: None)   # hardware step; stub
    steps = fl.flash_erase(str(tmp_path), board="OPENMV_RT1060")
    flat = " ".join(" ".join(a) for a in ran)
    assert "flash-erase-region 0x60400000 0x1000" in flat      # the disk MBR sector, not romfs
    assert "0x60800000" not in flat and "write-memory" not in flat and "efuse" not in flat
    assert ran[-1][-1] == "reset"
    assert any("erase disk 0x60400000" in s.label for s in steps)


def test_erase_rt1060_romfs_erases_the_whole_ota_region(tmp_path, monkeypatch):
    ran: list = []
    monkeypatch.setattr(fl.runner, "run", lambda argv, **k: ran.append(argv))
    monkeypatch.setattr(fl.tools, "find_spsdk", lambda name, sdk_home: name.upper())
    monkeypatch.setattr(fl.history, "record", lambda *a, **k: None)
    monkeypatch.setattr(fl, "_imx_catch_and_reset", lambda *a, **k: None)   # hardware step; stub
    steps = fl.flash_erase(str(tmp_path), board="OPENMV_RT1060", romfs=True)
    flat = " ".join(" ".join(a) for a in ran)
    assert "flash-erase-region 0x60800000 0x800000" in flat     # the whole OTA romfs region (both slots)
    assert "0x60400000" not in flat                             # NOT the disk MBR sector
    assert ran[-1][-1] == "reset"
    assert any("erase romfs 0x60800000" in s.label for s in steps)


def test_erase_romfs_only_supported_on_imx(tmp_path):
    with pytest.raises(FlashError, match="only supported on the imx backend"):
        fl.flash_erase(str(tmp_path), board="OPENMV_N6", romfs=True, dry_run=True)


def test_erase_refused_for_retired_nano():
    with pytest.raises(FlashError, match="no longer supported"):
        fl.flash_erase(board="ARDUINO_NANO_RP2040_CONNECT")


def test_erase_missing_target_configured(monkeypatch):
    from openmv_ota.flash.targets import FlashConfig
    monkeypatch.setattr(fl, "flash_config",                   # a dfu board with no erase block
                        lambda b: FlashConfig(board=b, backend="dfu", raw={"backend": "dfu"}))
    with pytest.raises(FlashError, match="no erase target configured"):
        fl.flash_erase(board="SOMEBOARD")


def test_erase_cli_dry_run(erase_project, capsys):
    root, _ran = erase_project
    assert main(["flash", "erase", str(root), "-b", "OPENMV4", "--dry-run"]) == 0
    assert "would run: DFU -d ,37c5:9204 -a 1 --reset -D" in capsys.readouterr().out


def test_erase_cli_error_returns_exit_code(capsys):
    assert main(["flash", "erase", "-b", "ARDUINO_NANO_RP2040_CONNECT"]) == 2
    assert "no longer supported" in capsys.readouterr().err


# -- flash read: the same resident-SBL session, nothing written ------------------------------

def test_read_rt1060_enters_the_sbl_and_reads_the_partition(tmp_path, monkeypatch):
    ran: list = []
    entered: list = []
    monkeypatch.setattr(fl.runner, "run", lambda argv, **k: ran.append(argv))
    monkeypatch.setattr(fl.tools, "find_spsdk", lambda name, sdk_home: name.upper())
    monkeypatch.setattr(fl, "_prepare", lambda raw, **k: "SN1")
    monkeypatch.setattr(fl, "_imx_catch_and_reset", lambda *a, **k: entered.append(a[3]))
    out = tmp_path / "fw.bin"
    steps = fl.flash_read(str(tmp_path), board="OPENMV_RT1060", part="firmware", file=str(out))
    assert entered == ["SN1"]                                   # the SBL is claimed before the read
    assert ran[0][-4:] == ["read-memory", "0x60040000", "0x3C0000", str(out)]
    assert ran[-1][-1] == "reset" and len(ran) == len(steps) == 2


def test_read_dry_run_touches_no_camera(tmp_path, monkeypatch):
    monkeypatch.setattr(fl.runner, "run", lambda argv, **k: pytest.fail("ran %r" % (argv,)))
    monkeypatch.setattr(fl.tools, "find_spsdk", lambda name, sdk_home: name)
    monkeypatch.setattr(fl, "_imx_catch_and_reset", lambda *a, **k: pytest.fail("entered the SBL"))
    steps = fl.flash_read(str(tmp_path), board="OPENMV_RT1060", part="romfs",
                          file=str(tmp_path / "r.bin"), dry_run=True)
    assert "read-memory" in steps[0].argv


def test_read_only_supported_on_imx(tmp_path):
    with pytest.raises(FlashError, match="only supported on the imx backend"):
        fl.flash_read(str(tmp_path), board="OPENMV_N6", part="firmware", file="x", dry_run=True)
