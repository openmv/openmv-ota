"""AE3 bootloader via the Alif Security Toolkit: update-system-package -> replug -> MRAM write."""

from __future__ import annotations

from collections import namedtuple
from pathlib import Path

import pytest

from openmv_ota.flash import alif
from openmv_ota.flash import flash as fl
from openmv_ota.flash import tools
from openmv_ota.flash.errors import FlashError
from tests import built

Port = namedtuple("Port", "device vid pid serial_number")
VARIANTS = [{"name": "SBL", "bridge": "0403:6015", "cfg_part": "AE302F80F55D5AE"},
            {"name": "SBL2", "bridge": "1a86:55d3", "cfg_part": "AE302F80F55D5LE"}]


# --- pure planner ---------------------------------------------------------------------------

def test_find_se_uart_none_one_and_multiple():
    with pytest.raises(FlashError, match="no AE3 in SE-UART"):
        alif.find_se_uart(VARIANTS, [])
    se = alif.find_se_uart(VARIANTS, [Port("/dev/ttyUSB1", 0x1A86, 0x55D3, None)])
    assert se.port == "/dev/ttyUSB1" and se.cfg_part == "AE302F80F55D5LE" and se.name == "SBL2"
    with pytest.raises(FlashError, match="multiple AE3"):
        alif.find_se_uart(VARIANTS, [Port("/d0", 0x0403, 0x6015, None),
                                     Port("/d1", 0x1A86, 0x55D3, None)])


def test_argv_builders_and_images_string():
    se = alif.SeUart("/dev/ttyUSB0", "AE302F80F55D5AE", "SBL")
    usp = alif.update_system_package_argv("py", "/TK", se, "B4")
    assert usp == ["py", "/TK/updateSystemPackage.py", "--port", "/dev/ttyUSB0",
                   "--cfg-part", "AE302F80F55D5AE", "--cfg-rev", "B4"]
    images = alif.images_arg(
        [{"file": "bootloader.bin", "addr": "0x80000000"},
         {"file": "firmware_pad.toc", "addr": "0x8057e000"}],
        {"bootloader.bin": Path("/o/b.bin"), "firmware_pad.toc": Path("/o/p.toc")})
    assert images == "/o/b.bin 0x80000000 /o/p.toc 0x8057e000"
    w = alif.write_bootloader_argv("py", "/TK", se, "B4", images)
    assert w[1] == "/TK/app-write-mram.py" and "--pad" in w
    assert w[-2:] == ["--images", images] and "--erase" not in w


def test_signed_images_are_written_authenticated():
    se = alif.SeUart("/dev/ttyUSB0", "AE302F80F55D5AE", "SBL")
    w = alif.write_bootloader_argv("py", "/TK", se, "B4", "/o/b.bin 0x80000000", signed=True)
    assert w[-4:] == ["-a", "--pad", "--images", "/o/b.bin 0x80000000"]
    assert alif.signature_path(Path("/o/b.bin")) == Path("/o/b.bin.sign")     # where the toolkit looks
    assert alif.padded(b"x" * 33) == b"x" * 33 + bytes(15) and alif.padded(b"x" * 32) == b"x" * 32


# What the toolkit printed on the AE3 secure node: three signed images written to a camera whose
# TOC did not boot, then the port lost as the new one did (exit 1); and the same with the first
# image's signature altered (the toolkit still says Done for it).
_OK = "Verify Image\nDone\n       1.82 seconds\n"
_REFUSED = ("Verify Image\nRX<--  length=   4 command= COMMAND_NAK            chksum= 0xc error= "
            "ISP_IMAGE_VERIFICATION_FAILED\nDone\n       0.59 seconds\n")
_GONE = "[ERROR] /dev/ttyUSB1 readSerial reporting disconnected\n"


def test_check_written_reads_what_the_toolkit_said():
    alif.check_written(0, _OK * 3, 3)
    alif.check_written(1, _OK * 3 + _GONE, 3)                     # the repaired camera started
    for rc, out in ((1, _OK * 2 + _GONE),                         # lost before the last image
                    (1, _OK * 3), (1, ""), (2, "[ERROR] Command NAK\n")):
        with pytest.raises(FlashError, match="flashing failed .app-write-mram.py.: exit %d" % rc):
            alif.check_written(rc, out, 3)
    with pytest.raises(FlashError, match="flashing failed .updateSystemPackage.py.: exit 1"):
        alif.check_written(1, "", 2, "updateSystemPackage.py")
    for rc, tail in ((0, ""), (1, _GONE)):                        # a refusal is one however it ends
        with pytest.raises(FlashError, match="Secure Enclave refused what was written"):
            alif.check_written(rc, _REFUSED + _OK * 2 + tail, 3)


# SE firmware 1.112 at the toolkit's 55000 baud, and an SE that says nothing at all.
_MALFORMED = "[ERROR] Malformed packet received from target\n"
_SILENT = "[ERROR] Target did not respond\n"


def test_unanswered_is_the_speed_and_nothing_else():
    assert alif.unanswered(1, _MALFORMED) and alif.unanswered(1, _SILENT)
    assert not alif.unanswered(0, _OK) and not alif.unanswered(1, _OK + _GONE)
    assert not alif.unanswered(1, "[ERROR] Command NAK\n")        # it answered: it said no


def test_a_speed_goes_to_the_toolkit():
    se = alif.SeUart("/dev/ttyUSB0", "AE302F80F55D5AE", "SBL")
    usp = alif.update_system_package_argv("py", "/TK", se, "B4", 57600)
    assert usp[-2:] == ["-b", "57600"]
    w = alif.write_bootloader_argv("py", "/TK", se, "B4", "/o/b.bin 0x80000000", True, 57600)
    assert w[w.index("-b") + 1] == "57600" and w[-4:] == ["-a", "--pad", "--images", "/o/b.bin 0x80000000"]


def test_find_alif_toolkit_prefers_board_path_then_micropython(tmp_path):
    with pytest.raises(FlashError, match="not found"):
        tools.find_alif_toolkit(tmp_path, "tools/alif/toolkit")
    tk = tmp_path / "tools/alif/toolkit"
    tk.mkdir(parents=True)
    (tk / "app-write-mram.py").write_text("")
    assert tools.find_alif_toolkit(tmp_path, "tools/alif/toolkit") == str(tk)

    p2 = tmp_path / "p2"
    mp = p2 / "lib/micropython/lib/alif-security-toolkit/toolkit"
    mp.mkdir(parents=True)
    (mp / "app-write-mram.py").write_text("")
    assert tools.find_alif_toolkit(p2, "tools/alif/toolkit") == str(mp)


def test_the_toolkit_is_the_firmware_checkouts(tmp_path):
    """A project is not the firmware tree: the toolkit is in the checkout it builds from."""
    bl = {"toolkit": "tools/alif/toolkit"}
    proj, repo = tmp_path / "proj", tmp_path / "openmv"
    proj.mkdir()
    with pytest.raises(FlashError, match="Alif Security Toolkit not found under .*proj "):
        fl._alif_toolkit(str(proj), bl, dry_run=False)
    local = proj / "openmv-ota.local.toml"
    local.write_text('[firmware]\npath = "%s"\n[sdk]\nhome = ""\n' % repo.as_posix())
    with pytest.raises(FlashError, match="Alif Security Toolkit not found under .*openmv "):
        fl._alif_toolkit(str(proj), bl, dry_run=False)
    assert fl._alif_toolkit(str(proj), bl, dry_run=True) == str(repo / "tools/alif/toolkit")
    for where in (repo, proj):                                    # a tree named itself comes first
        tk = where / "tools/alif/toolkit"
        tk.mkdir(parents=True)
        (tk / "app-write-mram.py").write_text("")
        assert fl._alif_toolkit(str(proj), bl, dry_run=False) == str(tk)
    local.write_text("not toml [")
    with pytest.raises(FlashError):
        fl._alif_toolkit(str(proj), bl, dry_run=False)


# --- orchestration --------------------------------------------------------------------------

@pytest.fixture
def ae3_project(tmp_path, monkeypatch):
    out = tmp_path / "build"
    out.mkdir()
    (out / "OPENMV_AE3-bootloader.bin").write_bytes(b"BL")
    (out / "OPENMV_AE3-firmware_pad.toc").write_bytes(b"TOC")
    built.record(out.parent, out / "OPENMV_AE3-bootloader.bin", out / "OPENMV_AE3-firmware_pad.toc")
    ran: list = []
    monkeypatch.setattr(fl.runner, "run_shown", lambda argv: ran.append(argv) or (0, "Done\n" * 3))
    monkeypatch.setattr(fl.tools, "find_alif_toolkit", lambda project, rel: "/TK")
    monkeypatch.setattr(fl.history, "record", lambda *a, **k: None)
    return tmp_path, ran


def test_ae3_updates_system_package_then_replug_then_writes(ae3_project, monkeypatch, capsys):
    root, ran = ae3_project
    monkeypatch.setattr(fl.device, "_comports",
                        lambda: [Port("/dev/ttyUSB0", 0x0403, 0x6015, None)])
    prompts: list = []
    monkeypatch.setattr("builtins.input", lambda *a: prompts.append(1) or "")

    steps = fl.flash_bootloader(str(root), board="OPENMV_AE3")

    # update the system package first (coupled to the bootloader), on the detected port + part
    assert ran[0][1].endswith("updateSystemPackage.py")
    assert ran[0][ran[0].index("--port") + 1] == "/dev/ttyUSB0"
    assert ran[0][ran[0].index("--cfg-part") + 1] == "AE302F80F55D5AE"
    # the operator is told to power-cycle between the two steps (mandatory on a virgin part)
    assert prompts == [1]
    # then the SBL + padded TOC are written to MRAM -- never the APP mass-erase
    assert ran[1][1].endswith("app-write-mram.py") and "--pad" in ran[1] and "--erase" not in ran[1]
    img = ran[1][ran[1].index("--images") + 1]
    assert "OPENMV_AE3-bootloader.bin 0x80000000" in img
    assert "OPENMV_AE3-firmware_pad.toc 0x8057e000" in img
    assert [s.label for s in steps] == ["update system package", "write bootloader"]
    assert "SE-UART maintenance mode" in capsys.readouterr().err


def test_ae3_sbl2_variant_uses_ch340_part(ae3_project, monkeypatch):
    root, ran = ae3_project
    monkeypatch.setattr(fl.device, "_comports",
                        lambda: [Port("/dev/ttyUSB9", 0x1A86, 0x55D3, None)])
    monkeypatch.setattr("builtins.input", lambda *a: "")
    fl.flash_bootloader(str(root), board="OPENMV_AE3")
    assert ran[0][ran[0].index("--cfg-part") + 1] == "AE302F80F55D5LE"
    assert ran[1][ran[1].index("--port") + 1] == "/dev/ttyUSB9"


def test_ae3_dry_run_shows_both_commands_needs_no_hardware(tmp_path, monkeypatch):
    out = tmp_path / "build"
    out.mkdir()
    (out / "OPENMV_AE3-bootloader.bin").write_bytes(b"BL")
    (out / "OPENMV_AE3-firmware_pad.toc").write_bytes(b"TOC")
    built.record(out.parent, out / "OPENMV_AE3-bootloader.bin", out / "OPENMV_AE3-firmware_pad.toc")
    ran: list = []
    monkeypatch.setattr(fl.runner, "run_shown", lambda *a: ran.append(a))
    monkeypatch.setattr(fl.tools, "find_alif_toolkit",       # dry-run tolerates a missing toolkit
                        lambda *a: (_ for _ in ()).throw(FlashError("no toolkit")))
    called: list = []
    monkeypatch.setattr("builtins.input", lambda *a: called.append(1))

    steps = fl.flash_bootloader(str(tmp_path), board="OPENMV_AE3", dry_run=True)

    assert ran == [] and called == []           # nothing runs, no operator prompt
    assert steps[0].argv[1].endswith("updateSystemPackage.py")
    assert steps[1].argv[1].endswith("app-write-mram.py")
    assert "<se-uart-port>" in steps[0].argv     # placeholder port (no hardware probed)


def test_ae3_missing_artifact_fails_fast(tmp_path, monkeypatch):
    (tmp_path / "build").mkdir()
    monkeypatch.setattr(fl.tools, "find_alif_toolkit", lambda *a: "/TK")
    monkeypatch.setattr(fl.device, "_comports",
                        lambda: [Port("/dev/ttyUSB0", 0x0403, 0x6015, None)])
    with pytest.raises(FlashError, match="OPENMV_AE3-bootloader.bin"):
        fl.flash_bootloader(str(tmp_path), board="OPENMV_AE3")


# --- a project with Alif keys: the images are signed ----------------------------------------

@pytest.fixture
def signed_project(ae3_project, monkeypatch):
    root, ran = ae3_project
    out = root / "build"
    (out / "OPENMV_AE3-bootloader.bin").write_bytes(b"B" * 33)
    for image in ("bootloader.bin", "firmware_pad.toc", "key_area.bin"):
        (out / ("OPENMV_AE3-%s.sign" % image)).write_bytes(b"signature of " + image.encode())
    built.record(root, *(out / ("OPENMV_AE3-" + f) for f in (
        "bootloader.bin", "bootloader.bin.sign", "firmware_pad.toc", "firmware_pad.toc.sign",
        "key_area.bin.sign")))
    monkeypatch.setattr(fl.device, "_comports", lambda: [Port("/dev/ttyUSB0", 0x0403, 0x6015, None)])
    monkeypatch.setattr("builtins.input", lambda *a: "")
    wrote: list = []

    def run_shown(argv):
        if "app-write-mram.py" not in argv[1]:
            ran.append(argv)
            return 0, "Done\n" * 2
        images = argv[argv.index("--images") + 1].split(" ")[::2]
        wrote.append((argv, {Path(i).name: (Path(i).read_bytes(), Path(i + ".sign").read_bytes())
                             for i in images}))
        return 0, "Done\n" * 3
    monkeypatch.setattr(fl.runner, "run_shown", run_shown)
    return root, ran, wrote


def test_ae3_signed_images_go_with_their_signatures(signed_project):
    """Each with its signature where the toolkit reads it, the image in the whole lines it was
    signed as."""
    root, ran, wrote = signed_project
    fl.flash_bootloader(str(root), board="OPENMV_AE3")
    assert [Path(a[1]).name for a in ran] == ["updateSystemPackage.py"]
    [(argv, images)] = wrote
    assert argv[1].endswith("app-write-mram.py") and "-a" in argv
    assert images["OPENMV_AE3-bootloader.bin"] == (b"B" * 33 + bytes(15), b"signature of bootloader.bin")
    assert images["OPENMV_AE3-key_area.bin"] == (bytes(4096), b"signature of key_area.bin")
    assert images["OPENMV_AE3-firmware_pad.toc"][1] == b"signature of firmware_pad.toc"
    assert (root / "build" / "OPENMV_AE3-bootloader.bin").read_bytes() == b"B" * 33    # the build's is as it was


def test_ae3_signed_dry_run_shows_the_signed_write(signed_project):
    root, ran, wrote = signed_project
    steps = fl.flash_bootloader(str(root), board="OPENMV_AE3", dry_run=True)
    assert "-a" in steps[1].argv and ran == [] and wrote == []
    assert (root / "build" / "OPENMV_AE3-bootloader.bin").read_bytes() == b"B" * 33


@pytest.mark.parametrize("gone", ["bootloader.bin", "firmware_pad.toc", "key_area.bin"])
def test_ae3_a_signature_missing_is_refused(signed_project, gone):
    root, ran, wrote = signed_project
    (root / "build" / ("OPENMV_AE3-%s.sign" % gone)).unlink()
    with pytest.raises(FlashError, match="missing OPENMV_AE3-%s.sign -- run `build firmware` again" % gone):
        fl.flash_bootloader(str(root), board="OPENMV_AE3")
    assert ran == [] and wrote == []


def test_ae3_a_planted_signature_is_refused(signed_project):
    root, ran, wrote = signed_project
    (root / "build" / "OPENMV_AE3-bootloader.bin.sign").write_bytes(b"planted")
    with pytest.raises(FlashError, match="bootloader.bin.sign"):
        fl.flash_bootloader(str(root), board="OPENMV_AE3")
    assert ran == [] and wrote == []


def test_ae3_a_refused_write_fails_the_flash(signed_project, monkeypatch):
    root, ran, wrote = signed_project
    monkeypatch.setattr(fl.runner, "run_shown", lambda argv: (
        0, "Done\n" * 2 if "updateSystemPackage" in argv[1] else _REFUSED + _OK * 2))
    noted: list = []
    monkeypatch.setattr(fl.history, "record", lambda *a, **k: noted.append(a))
    with pytest.raises(FlashError, match="Secure Enclave refused what was written"):
        fl.flash_bootloader(str(root), board="OPENMV_AE3")
    assert noted == []                                            # and is not recorded as one


@pytest.mark.parametrize("said", [_MALFORMED, _SILENT])
def test_ae3_an_se_that_does_not_answer_is_tried_at_another_speed(ae3_project, monkeypatch, capsys, said):
    """SE firmware 1.112, which the first step installs, does not answer at the toolkit's speed:
    the first step ran (the camera had older firmware) and the second could not."""
    root, _ran = ae3_project
    monkeypatch.setattr(fl.device, "_comports", lambda: [Port("/dev/ttyUSB0", 0x0403, 0x6015, None)])
    monkeypatch.setattr("builtins.input", lambda *a: "")
    tried: list = []

    def run_shown(argv):
        tried.append((Path(argv[1]).name, argv[argv.index("-b") + 1] if "-b" in argv else None))
        if tried[-1] == ("app-write-mram.py", None):
            return 1, said
        return 0, "Done\n" * 3
    monkeypatch.setattr(fl.runner, "run_shown", run_shown)
    fl.flash_bootloader(str(root), board="OPENMV_AE3")
    assert tried == [("updateSystemPackage.py", None), ("app-write-mram.py", None),
                     ("app-write-mram.py", "57600")]
    assert "did not answer: trying 57600 baud" in capsys.readouterr().out

    # an SE that answers at neither fails the step, whichever it is, and nothing more is tried
    tried.clear()
    monkeypatch.setattr(fl.runner, "run_shown", lambda argv: tried.append(argv) or (1, said))
    with pytest.raises(FlashError, match="updateSystemPackage.py.: exit 1"):
        fl.flash_bootloader(str(root), board="OPENMV_AE3")
    assert len(tried) == 2


def test_ae3_a_write_the_se_refuses_is_not_tried_again(ae3_project, monkeypatch):
    root, _ran = ae3_project
    monkeypatch.setattr(fl.device, "_comports", lambda: [Port("/dev/ttyUSB0", 0x0403, 0x6015, None)])
    tried: list = []
    monkeypatch.setattr(fl.runner, "run_shown", lambda argv: tried.append(argv) or (1, "[ERROR] Command NAK\n"))
    with pytest.raises(FlashError, match="updateSystemPackage.py.: exit 1"):
        fl.flash_bootloader(str(root), board="OPENMV_AE3")
    assert len(tried) == 1
