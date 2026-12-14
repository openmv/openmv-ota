"""`flash bootloader` -- STM32 system-DFU path + the clear messages for the rest."""

from __future__ import annotations

from pathlib import Path

import pytest

from openmv_ota.cli import main
from openmv_ota.flash import dfu
from openmv_ota.flash import flash as fl
from openmv_ota.flash.errors import FlashError
from tests import built


def test_bootloader_argv_address_based_no_reset():
    from pathlib import Path
    argv = dfu.bootloader_argv("dfu-util", "0483:df11", 0, "0x08000000", Path("b.bin"))
    assert argv == ["dfu-util", "-w", "-d", ",0483:df11", "-a", "0", "-s", "0x08000000",
                    "-D", "b.bin"]
    assert "--reset" not in argv and ":leave" not in " ".join(argv)
    pinned = dfu.bootloader_argv("dfu-util", "0483:df11", 0, "0x08000000", Path("b.bin"),
                                 serial="SN1")
    assert pinned[4:6] == ["-S", "SN1"]


@pytest.fixture
def bl_project(tmp_path, monkeypatch):
    (tmp_path / "build").mkdir()
    ran: list = []
    monkeypatch.setattr(fl.runner, "run", lambda argv, **k: ran.append((argv, k)))
    monkeypatch.setattr(fl.tools, "find_dfu_util", lambda override, sdk_home: override or "DFU")
    monkeypatch.setattr(fl.history, "record", lambda *a, **k: None)
    (tmp_path / "build" / "OPENMV4-bootloader.bin").write_bytes(b"BOOT")
    built.record(tmp_path, tmp_path / "build" / "OPENMV4-bootloader.bin")   # as built here
    return tmp_path, ran


def test_bootloader_flash_via_system_dfu(bl_project, capsys):
    root, ran = bl_project
    steps = fl.flash_bootloader(str(root), board="OPENMV4")
    # the system DFU id + 0x08000000, and the ST-ROM exit quirk is tolerated
    assert ran[0][0][:4] == ["DFU", "-w", "-d", ",0483:df11"]
    assert ran[0][0][4:-1] == ["-a", "0", "-s", "0x08000000", "-D"]
    # ...from a private copy of the bytes it checked, not the file in build/
    wrote = Path(ran[0][0][-1])
    assert wrote.name == "OPENMV4-bootloader.bin" and wrote.parent != root / "build"
    assert ran[0][1] == {"tolerate_fail": True}
    assert steps[0].artifact == "bootloader"
    # the manual BOOT0 instruction is shown
    assert "jumper BOOT0 to 3.3V" in capsys.readouterr().err


def test_bootloader_warns_it_erases_the_camera_s_own_keys(bl_project, capsys):
    root, _ran = bl_project
    fl.flash_bootloader(str(root), board="OPENMV4", dry_run=True)       # keys in its sector
    assert "erases this camera's keys" in capsys.readouterr().err
    (root / "build" / "ARDUINO_GIGA-bootloader.bin").write_bytes(b"BOOT")
    built.record(root, root / "build" / "ARDUINO_GIGA-bootloader.bin")
    try:
        fl.flash_bootloader(str(root), board="ARDUINO_GIGA", dry_run=True)  # keys in a chip
    except fl.FlashError:
        pass
    assert "erases this camera's keys" not in capsys.readouterr().err


def test_bootloader_no_auto_reset(bl_project, monkeypatch):
    # bootloader entry is manual (system DFU); never the mpremote/touch path
    root, _ran = bl_project
    monkeypatch.setattr(fl.device, "reset", lambda *a, **k: pytest.fail("must not auto-reset"))
    fl.flash_bootloader(str(root), board="OPENMV4")


def test_bootloader_dry_run_shows_instructions_runs_nothing(bl_project, capsys):
    root, ran = bl_project
    fl.flash_bootloader(str(root), board="OPENMV4", dry_run=True)
    assert ran == []
    assert "jumper BOOT0 to 3.3V" in capsys.readouterr().err


def test_bootloader_missing_artifact(tmp_path, monkeypatch):
    (tmp_path / "build").mkdir()
    monkeypatch.setattr(fl.tools, "find_dfu_util", lambda override, sdk_home: "DFU")
    with pytest.raises(FlashError, match="OPENMV4-bootloader.bin"):
        fl.flash_bootloader(str(tmp_path), board="OPENMV4")


def test_bootloader_unknown_backend_gives_clear_note(monkeypatch):
    from openmv_ota.flash.targets import FlashConfig
    raw = {"backend": "dfu",
           "bootloader": {"backend": "weird", "instructions": "x", "note": "needs a vendor tool"}}
    monkeypatch.setattr(fl, "flash_config",
                        lambda b: FlashConfig(board=b, backend="dfu", raw=raw))
    with pytest.raises(FlashError, match="needs a vendor tool"):
        fl.flash_bootloader(board="WHATEVER")


def test_rt1060_bootloader_runs_the_sdp_sbl_flow(tmp_path, monkeypatch, capsys):
    # no build artifact needed -- the SBL is the bundled flashloader; SDP/blhost write FCB + SBL
    (tmp_path / "build").mkdir()
    ran: list = []
    monkeypatch.setattr(fl.runner, "run", lambda argv, **k: ran.append(argv))
    monkeypatch.setattr(fl.tools, "find_spsdk", lambda name, sdk_home: name.upper())
    monkeypatch.setattr(fl.history, "record", lambda *a, **k: None)
    fl.flash_bootloader(str(tmp_path), board="OPENMV_RT1060")
    assert ran[0][0] == "python3" and "SdpUSBInterface" in ran[0]      # ROM (SDP) wait first
    assert ran[1][0] == "SDPHOST" and ran[-1][-1] == "reset"
    flat = " ".join(" ".join(a) for a in ran)
    assert "0x60001000" in flat and "0x60040000" not in flat          # SBL, not firmware
    assert "jumper SBL to 3.3V" in capsys.readouterr().err


@pytest.fixture
def n6_project(tmp_path, monkeypatch):
    (tmp_path / "build").mkdir()
    (tmp_path / "build" / "OPENMV_N6-bootloader.bin").write_bytes(b"BL")
    built.record(tmp_path, tmp_path / "build" / "OPENMV_N6-bootloader.bin")
    ran: list = []
    monkeypatch.setattr(fl.runner, "run", lambda argv, **k: ran.append(argv))
    monkeypatch.setattr(fl.tools, "find_cubeprog", lambda sdk_home: "CUBE")
    monkeypatch.setattr(fl.history, "record", lambda *a, **k: None)
    return tmp_path, ran


def test_n6_bootloader_stages_static_files_and_runs_cubeprog(n6_project, capsys):
    root, ran = n6_project
    steps = fl.flash_bootloader(str(root), board="OPENMV_N6")
    # CubeProgrammer over USB with the staged FlashLayout.tsv (which pairs the built
    # bootloader.bin with the bundled FSBL/loader binaries)
    assert ran[0][:4] == ["CUBE", "-c", "port=USB1", "-d"]
    assert ran[0][4].endswith("FlashLayout.tsv")
    assert steps[0].artifact == "bootloader"
    assert "jumper BOOT0 to 3.3V" in capsys.readouterr().err


# --- an N6 whose project has a boot ROM key table: the bootloader writes itself -------------

SIGNED = b"STM2" + bytes(0x80) + (0x80000001).to_bytes(4, "little") + b"code"


# ...and as it is written: long enough to have the block with the camera's keys in it erased, and
# no longer than the partition, which ends before them.
WHOLE = SIGNED.ljust(0x71000, b"\xff")


def test_the_n6s_bootloader_write_reaches_the_block_its_keys_are_in_and_not_the_keys():
    from openmv_ota.flash.targets import flash_config
    from openmv_ota.romfs.boards import load_boards
    keys = load_boards()["OPENMV_N6"].secure_element["key_area"] - 0x70000000
    assert keys & -0x10000 < int(flash_config("OPENMV_N6").raw["bootloader"]["write"], 16) <= keys


@pytest.fixture
def n6_signed(n6_project, monkeypatch):
    root, ran = n6_project
    f = root / "build" / "OPENMV_N6-bootloader.bin"
    f.write_bytes(SIGNED)
    built.record(root, f)
    said: list = []
    monkeypatch.setattr(fl.runner, "run", lambda argv, **k: said.append((argv, k)) or
                        said.append(Path(argv[-1]).read_bytes()) if "-D" in argv else said.append((argv, k)))
    monkeypatch.setattr(fl, "_resolve_dfu_util", lambda *a: "DFU")
    monkeypatch.setattr(fl, "_ensure_dfu", lambda tool, usb, board: said.append("wait " + usb))
    monkeypatch.setattr(fl, "_prepare", lambda raw, **k: said.append("to its bootloader"))
    return root, said


def test_n6_signed_bootloader_goes_by_itself_through_the_roms_dfu(n6_signed, capsys):
    """Jumpered into the ROM's DFU: the ROM runs this bootloader from RAM, and it then writes
    itself to the flash. No loader of ST's, which a closed chip refuses, and no CubeProgrammer."""
    root, said = n6_signed
    steps = fl.flash_bootloader(str(root), board="OPENMV_N6")
    f, whole = str(steps[-1].file), steps[-1].argv[-1]
    assert said == [
        "wait 0483:df11",
        (["DFU", "-d", "0483:df11", "-a", "0", "-D", f], {}), SIGNED,
        (["DFU", "-d", "0483:df11", "-a", "0", "-e"], {"tolerate_fail": True}),
        "wait 37c5:9206",
        (["DFU", "-d", ",37c5:9206", "-a", "0", "--reset", "-D", whole], {"dfu": True}), WHOLE]
    assert Path(f).parent == Path(whole).parent != root / "build"        # the checked copy
    err = capsys.readouterr().err
    assert "jumper BOOT0 to 3.3V" in err and "erases this camera's keys" in err


def test_n6_signed_bootloader_resident_needs_no_jumper(n6_signed, capsys, monkeypatch):
    root, said = n6_signed
    steps = fl.flash_bootloader(str(root), board="OPENMV_N6", resident=True)
    assert said == ["to its bootloader", "wait 37c5:9206",
                    (["DFU", "-d", ",37c5:9206", "-a", "0", "--reset", "-D", steps[-1].argv[-1]],
                     {"dfu": True}), WHOLE]
    err = capsys.readouterr().err
    assert "BOOT0" not in err and "erases this camera's keys" in err
    # the bootloader in the camera may be one that keeps its partition to itself
    monkeypatch.setattr(fl.runner, "run", lambda argv, **k: (_ for _ in ()).throw(FlashError("flashing failed")))
    with pytest.raises(FlashError, match="flashing failed -- .* does not rewrite itself: run it without --resident"):
        fl.flash_bootloader(str(root), board="OPENMV_N6", resident=True)
    # ...which one the ROM was sent never is
    monkeypatch.setattr(fl.runner, "run", lambda argv, **k: None if "0483:df11" in argv
                        else (_ for _ in ()).throw(FlashError("flashing failed")))
    with pytest.raises(FlashError, match="^flashing failed$"):
        fl.flash_bootloader(str(root), board="OPENMV_N6")


def test_n6_signed_bootloader_dry_run(n6_signed):
    root, said = n6_signed
    f = str(root / "build" / "OPENMV_N6-bootloader.bin")
    steps = fl.flash_bootloader(str(root), board="OPENMV_N6", dry_run=True)
    assert [s.argv[-1] for s in steps] == [f, "-e", f] and said == []
    assert len(fl.flash_bootloader(str(root), board="OPENMV_N6", dry_run=True, resident=True)) == 1


def test_n6_signed_bootloader_is_the_builds(n6_signed):
    root, said = n6_signed
    (root / "build" / "OPENMV_N6-bootloader.bin").write_bytes(SIGNED + b"planted")
    with pytest.raises(FlashError, match="OPENMV_N6-bootloader.bin"):
        fl.flash_bootloader(str(root), board="OPENMV_N6")
    assert said == []


def test_resident_wants_a_board_and_a_bootloader_it_can_do(n6_project):
    root, ran = n6_project                                      # its bootloader is not signed
    with pytest.raises(FlashError, match="project keys rom create -b OPENMV_N6"):
        fl.flash_bootloader(str(root), board="OPENMV_N6", resident=True)
    with pytest.raises(FlashError, match="--resident is for the i.MX RT boards and the N6: OPENMV4"):
        fl.flash_bootloader(str(root), board="OPENMV4", resident=True)
    assert ran == []


def test_n6_bootloader_dry_run(n6_project):
    root, ran = n6_project
    steps = fl.flash_bootloader(str(root), board="OPENMV_N6", dry_run=True)
    assert ran == []
    assert steps[0].argv == ["CUBE", "-c", "port=USB1", "-d", "FlashLayout.tsv"]


def test_n6_bootloader_missing_artifact(tmp_path, monkeypatch):
    (tmp_path / "build").mkdir()
    monkeypatch.setattr(fl.tools, "find_cubeprog", lambda sdk_home: "CUBE")
    with pytest.raises(FlashError, match="OPENMV_N6-bootloader.bin"):
        fl.flash_bootloader(str(tmp_path), board="OPENMV_N6")


def test_resolve_cubeprog_dry_run_tolerates_missing(monkeypatch):
    monkeypatch.setattr(fl.tools, "find_cubeprog",
                        lambda sdk_home: (_ for _ in ()).throw(FlashError("no")))
    assert fl._resolve_cubeprog(None, dry_run=True) == "STM32_Programmer_CLI"
    with pytest.raises(FlashError):
        fl._resolve_cubeprog(None, dry_run=False)


def test_bootloader_refused_for_arduino_with_reason():
    with pytest.raises(FlashError, match="Arduino boards keep their factory MCUboot"):
        fl.flash_bootloader(board="ARDUINO_PORTENTA_H7")


def test_bootloader_missing_block_is_refused(monkeypatch):
    from openmv_ota.flash.targets import FlashConfig
    monkeypatch.setattr(fl, "flash_config",                  # a flashable board with no bl block
                        lambda b: FlashConfig(board=b, backend="dfu", raw={"backend": "dfu"}))
    with pytest.raises(FlashError, match="no bootloader to flash"):
        fl.flash_bootloader(board="SOMEBOARD")


def test_a_bootloader_this_machine_did_not_build_is_refused(bl_project):
    """`flash bootloader` wrote whatever build/ held to the camera's boot sector; it now takes
    the file only as this machine's `build firmware` wrote it, as `flash factory` does."""
    root, ran = bl_project
    (root / "build" / "OPENMV4-bootloader.bin").write_bytes(b"planted")
    with pytest.raises(FlashError, match="changed since `openmv-ota build firmware` wrote it"):
        fl.flash_bootloader(str(root), board="OPENMV4")
    assert ran == []


def test_bootloader_cli(bl_project, capsys):
    root, _ran = bl_project
    assert main(["flash", "bootloader", str(root), "-b", "OPENMV4", "--dry-run"]) == 0
    out = capsys.readouterr()
    assert "would run: DFU -w -d ,0483:df11" in out.out
    assert "jumper BOOT0 to 3.3V" in out.err


def test_bootloader_cli_error_returns_exit_code(bl_project, capsys):
    root, _ran = bl_project    # the AE3 needs the Alif toolkit submodule, absent under bl_project
    assert main(["flash", "bootloader", str(root), "-b", "OPENMV_AE3"]) == 2
    assert "Alif Security Toolkit not found" in capsys.readouterr().err


def test_the_ae3_bootloader_flash_blanks_its_key_area(tmp_path):
    """The AE3 keeps its keys in MRAM just past the bootloader, and the Alif tools write only
    the bytes they're given: so the flash writes the key area too, as zeros (MRAM's blank), and
    `flash bootloader` erases the keys on the AE3 as it does on the STM32 boards."""
    from openmv_ota.flash.targets import flash_config
    from openmv_ota.romfs.boards import load_boards

    bl = flash_config("OPENMV_AE3").raw["bootloader"]
    for f in ("bootloader.bin", "firmware_pad.toc"):
        (tmp_path / ("OPENMV_AE3-" + f)).write_bytes(b"x")
    files = fl._alif_files("OPENMV_AE3", bl, tmp_path)
    key_area = files["key_area.bin"]
    assert key_area.read_bytes() == bytes(4096)
    addr = {i["file"]: int(i["addr"], 16) for i in bl["images"]}["key_area.bin"]
    assert addr == load_boards()["OPENMV_AE3"].secure_element["key_area"]
    # ...and a dry run, which only shows the commands, writes nothing
    key_area.unlink()
    assert fl._alif_files("OPENMV_AE3", bl, tmp_path, dry_run=True)["key_area.bin"] == key_area
    assert not key_area.exists()
