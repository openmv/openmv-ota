"""``build stub``: the boot stub's keys header and build driver (openmv_ota.build.stub)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from openmv_ota.build import stub as stub_mod
from openmv_ota.build.errors import BuildError
from openmv_ota.cli import main


def _fake_make(monkeypatch, *, produce=True):
    """Stand in for make: record the args, read the generated keys header while it still
    exists, and drop a stub.bin in BUILD."""
    calls: list[dict] = []

    def fake(args):
        kv = dict(a.split("=", 1) for a in args if "=" in a)
        kv["args"] = list(args)
        kv["header"] = (Path(kv["KEYS_DIR"]) / stub_mod.KEYS_HEADER).read_text()
        calls.append(kv)
        if produce:
            Path(kv["BUILD"]).mkdir(parents=True)
            (Path(kv["BUILD"]) / "stub.bin").write_bytes(b"STUB" * 100)

    monkeypatch.setattr(stub_mod, "_run_make", fake)
    return calls


def test_build_stub_generates_the_keys_header_and_copies_the_binary(make_project, monkeypatch):
    from openmv_ota.ota.keys import read_root_keys
    from openmv_ota.project.config import derive_product_id
    from openmv_ota.project.project import ProjectPaths

    calls = _fake_make(monkeypatch)
    root, repo, _app = make_project(ota=True)
    [r] = stub_mod.build_stub(root, firmware=repo, jobs=2)
    assert r.board == "OPENMV_N6" and r.output == root / "build" / "OPENMV_N6-stub.bin"
    sealed = r.output.read_bytes()
    assert (r.size, r.sector, r.key_id) == (400, 0x10000, 0x0001)      # code, sector, factory key
    assert len(sealed) == 0x10000 and sealed[:400] == b"STUB" * 100
    assert set(sealed[400:-512]) == {0xFF}
    # the footer: the stub's version and product id, signed under the project's roots
    from openmv_ota.ota import stub_footer
    ok, why = stub_footer.verify(sealed, read_root_keys(ProjectPaths(root).root_keys))
    assert ok, why
    f = stub_footer.parse(stub_footer.footer_of(sealed))
    assert f.stub_version == stub_mod.stub_version() >= 1

    [c] = calls
    assert c["BOARD"] == "OPENMV_N6" and c["OMV_DIR"] == str(repo.resolve()) and "-j2" in c["args"]
    assert c["args"][:2] == ["-C", str(stub_mod.STUB_DIR)]
    h = c["header"]
    roots = read_root_keys(ProjectPaths(root).root_keys)
    assert "#define STUB_PRODUCT_ID %dULL" % derive_product_id("proj", "OPENMV_N6") in h \
        or "#define STUB_PRODUCT_ID " in h
    assert "#define STUB_PRODUCT_ID %dULL" % f.product_id in h       # footer == header
    assert "#define STUB_MAX_ATTEMPTS 3" in h
    assert "#define STUB_ROOT_KEY_COUNT %d" % len(roots) in h
    for k in roots:                                   # X || Y of each root, in root_id order
        point = bytes.fromhex(k.pubkey)[1:]
        assert "0x%02x, 0x%02x" % (point[0], point[1]) in h
    assert h.count("{ 0x") == len(roots)


def test_build_stub_names_the_sdk_toolchain_when_installed(make_project, monkeypatch):
    """The stub's Makefile has no SDK path of its own (the firmware's Makefile exports one),
    so the build passes the project SDK's arm-none-eabi- prefix when that gcc exists."""
    from openmv_ota.project.project import load_project

    calls = _fake_make(monkeypatch)
    root, repo, _app = make_project(ota=True)
    sdk = load_project(root, firmware=repo).sdk_home
    [c] = (stub_mod.build_stub(root, firmware=repo), calls)[1]
    assert not any(a.startswith("CROSS_COMPILE=") for a in c["args"])   # no gcc in the SDK dir
    gcc = sdk / "gcc" / "bin" / "arm-none-eabi-gcc"
    gcc.parent.mkdir(parents=True, exist_ok=True)
    gcc.write_text("#!/bin/sh\n")
    stub_mod.build_stub(root, firmware=repo)
    assert "CROSS_COMPILE=%s" % (str(gcc)[:-3]) in calls[-1]["args"]


def test_build_stub_forces_the_secure_path_only_when_the_project_says_always(make_project, monkeypatch):
    """[ota].secure_boot = "always" builds the stub that refuses unsigned firmware on any
    chip; left alone, the stub asks the chip's fuses (where its port can read them)."""
    calls = _fake_make(monkeypatch)
    root, repo, _app = make_project(ota=True)
    stub_mod.build_stub(root, firmware=repo)
    assert not any(a.startswith("SECURE_BOOT_FORCE") for a in calls[-1]["args"])
    cfg = root / "openmv-ota.toml"
    text = cfg.read_text()
    assert text.count("[ota]\n") == 1
    cfg.write_text(text.replace("[ota]\n", '[ota]\nsecure_boot = "always"\n'))
    stub_mod.build_stub(root, firmware=repo)
    assert "SECURE_BOOT_FORCE=1" in calls[-1]["args"]


def test_the_bootloader_check_opens_debug_only_when_the_project_says_open(make_project, monkeypatch):
    calls = _fake_make(monkeypatch)
    root, repo, _app = make_project(ota=True)
    stub_mod.build_stub(root, firmware=repo)
    assert not any(a.startswith("BOOT_DEBUG_OPEN") for a in calls[-1]["args"])
    cfg = root / "openmv-ota.toml"
    cfg.write_text(cfg.read_text().replace("[ota]\n", '[ota]\ndebug = "open"\n'))
    stub_mod.build_stub(root, firmware=repo)
    assert "BOOT_DEBUG_OPEN=1" in calls[-1]["args"]


def test_build_stub_honours_output_and_board_filters(make_project, monkeypatch):
    _fake_make(monkeypatch)
    root, repo, _app = make_project(ota=True)
    out = root / "elsewhere"
    [r] = stub_mod.build_stub(root, firmware=repo, output=out, boards=["OPENMV_N6"])
    assert r.output.parent == out


def test_build_stub_rejects_a_non_ota_project(make_project, monkeypatch):
    _fake_make(monkeypatch)
    root, repo, _app = make_project()
    with pytest.raises(BuildError, match="not an OTA project"):
        stub_mod.build_stub(root, firmware=repo)


def test_build_stub_rejects_unknown_boards_and_non_projects(make_project, monkeypatch, tmp_path):
    _fake_make(monkeypatch)
    root, repo, _app = make_project(ota=True)
    with pytest.raises(BuildError, match="no matching boards"):
        stub_mod.build_stub(root, firmware=repo, boards=["NOPE"])
    with pytest.raises(BuildError):                         # not a project at all
        stub_mod.build_stub(tmp_path / "nope", firmware=repo)


def test_build_stub_needs_a_stub_layout_and_root_keys(make_project, monkeypatch):
    from openmv_ota.project.project import ProjectPaths

    _fake_make(monkeypatch)
    root, repo, _app = make_project(boards=("OPENMV_N6", "OPENMV4"), ota=True)
    with pytest.raises(BuildError, match="OPENMV4 has no boot-stub layout"):
        stub_mod.build_stub(root, firmware=repo, boards=["OPENMV4"])
    ProjectPaths(root).root_keys.unlink()
    with pytest.raises(BuildError, match="root_keys"):
        stub_mod.build_stub(root, firmware=repo, boards=["OPENMV_N6"])


def test_build_stub_fails_when_make_leaves_no_binary(make_project, monkeypatch):
    _fake_make(monkeypatch, produce=False)
    root, repo, _app = make_project(ota=True)
    with pytest.raises(BuildError, match="produced no stub.bin"):
        stub_mod.build_stub(root, firmware=repo)


def test_stub_keys_header_checks_the_roots():
    from openmv_ota.ota.keys import RootKey

    good = "04" + "11" * 64
    with pytest.raises(BuildError, match="numbered 0..n-1"):
        stub_mod.stub_keys_header([RootKey(root_id=1, alg=-7, pubkey=good)], 1, 3)
    with pytest.raises(BuildError, match="numbered 0..n-1"):
        stub_mod.stub_keys_header([], 1, 3)
    with pytest.raises(BuildError, match="not an uncompressed P-256 point"):
        stub_mod.stub_keys_header([RootKey(root_id=0, alg=-7, pubkey="02" + "11" * 32)], 1, 3)
    h = stub_mod.stub_keys_header([RootKey(root_id=0, alg=-7, pubkey=good)], 5, 2)
    assert "#define STUB_PRODUCT_ID 5ULL" in h and "#define STUB_MAX_ATTEMPTS 2" in h
    assert h.count("0x11") == 64


def test_run_make_errors_become_build_errors(monkeypatch):
    def missing(*_a, **_k):
        raise FileNotFoundError("make")
    monkeypatch.setattr(subprocess, "run", missing)
    with pytest.raises(BuildError, match="make not found") as e:
        stub_mod._run_make(["-C", "x"])
    assert e.value.exit_code == 2

    def failing(*_a, **_k):
        raise subprocess.CalledProcessError(3, ["make"])
    monkeypatch.setattr(subprocess, "run", failing)
    with pytest.raises(BuildError, match="stub build failed") as e:
        stub_mod._run_make(["-C", "x"])
    assert e.value.exit_code == 3

    seen = []
    monkeypatch.setattr(subprocess, "run", lambda cmd, check: seen.append((cmd, check)))
    stub_mod._run_make(["-C", "x"])
    assert seen == [([stub_mod.MAKE, "-C", "x"], True)]


def test_build_stub_cli(make_project, monkeypatch, capsys):
    _fake_make(monkeypatch)
    root, repo, _app = make_project(ota=True)
    assert main(["build", "stub", str(root), "-f", str(repo), "-b", "OPENMV_N6", "-j", "1"]) == 0
    assert ("Built OPENMV_N6-stub.bin  (400 bytes of stub in a 65536-byte sector, footer signed "
            "by key 0x0001)") in capsys.readouterr().out
    rc = main(["build", "stub", str(root), "-f", str(repo), "-b", "NOPE"])
    assert rc != 0 and "no matching boards" in capsys.readouterr().err


def test_the_stub_sources_ship_as_package_data():
    """The C tree must be inside the package (pyproject package-data) or an installed
    tool cannot build it."""
    assert (stub_mod.STUB_DIR / "Makefile").is_file()
    assert (stub_mod.STUB_DIR / "boards" / "OPENMV_N6" / "stub_config.h").is_file()
    assert (stub_mod.STUB_DIR / "common" / "stub.h").is_file()
    for port, board in (("stm32", "OPENMV4P"), ("alif", "OPENMV_AE3"), ("mimxrt", "OPENMV_RT1060")):
        assert (stub_mod.STUB_DIR / "ports" / port / "port.c").is_file()
        assert (stub_mod.STUB_DIR / "boards" / board / "board.mk").is_file()


def test_compose_image_pads_the_stub_to_the_firmwares_destination():
    from openmv_ota.romfs.boards import StubLayout

    layout = StubLayout(0x70080000, 0x70090000, 0x36F000)
    img = stub_mod.compose_image(b"S" * 100, b"F" * 1000, layout)
    assert len(img) == 0x10000 + 1000
    assert img[:100] == b"S" * 100 and img[100:0x10000] == b"\xff" * (0x10000 - 100)
    assert img[0x10000:] == b"F" * 1000
    with pytest.raises(BuildError, match="stub is 65537 bytes but its sector holds 65536"):
        stub_mod.compose_image(b"S" * 65537, b"F", layout)


def test_combined_image_is_written_for_stub_boards_only(tmp_path):
    assert stub_mod.combined_image("OPENMV4", tmp_path) is None        # no stub layout
    with pytest.raises(BuildError, match="OPENMV_N6-stub.bin -- `build firmware` produces it"):
        stub_mod.combined_image("OPENMV_N6", tmp_path)
    (tmp_path / "OPENMV_N6-stub.bin").write_bytes(b"S" * 10)
    with pytest.raises(BuildError, match="OPENMV_N6-firmware.bin"):
        stub_mod.combined_image("OPENMV_N6", tmp_path)
    (tmp_path / "OPENMV_N6-firmware.bin").write_bytes(b"F" * 20)
    out = stub_mod.combined_image("OPENMV_N6", tmp_path)
    assert out == tmp_path / "OPENMV_N6-firmware-with-stub.bin"
    data = out.read_bytes()
    assert data[:10] == b"S" * 10 and data[0x10000:] == b"F" * 20 and len(data) == 0x10000 + 20


def test_combined_image_takes_the_boards_own_firmware_name(tmp_path):
    """The AE3's main image is firmware-M55_HP.bin (its flash.file map), its stub 32 KiB."""
    (tmp_path / "OPENMV_AE3-stub.bin").write_bytes(b"S" * 10)
    with pytest.raises(BuildError, match="OPENMV_AE3-firmware-M55_HP.bin"):
        stub_mod.combined_image("OPENMV_AE3", tmp_path)
    (tmp_path / "OPENMV_AE3-firmware-M55_HP.bin").write_bytes(b"H" * 20)
    data = stub_mod.combined_image("OPENMV_AE3", tmp_path).read_bytes()
    assert data[:10] == b"S" * 10 and data[0x8000:] == b"H" * 20 and len(data) == 0x8000 + 20


def test_the_sealed_stub_is_refused_when_its_code_leaves_no_room_for_the_footer(make_project, monkeypatch):
    def fake(args):
        kv = dict(a.split("=", 1) for a in args if "=" in a)
        Path(kv["BUILD"]).mkdir(parents=True)
        (Path(kv["BUILD"]) / "stub.bin").write_bytes(b"\0" * (0x10000 - 511))   # 1 byte too many
    monkeypatch.setattr(stub_mod, "_run_make", fake)
    root, repo, _app = make_project(ota=True)
    with pytest.raises(BuildError, match="OPENMV_N6: stub is 65025 bytes but its sector holds 65024"):
        stub_mod.build_stub(root, firmware=repo)


def test_stub_version_comes_from_the_stub_sources(monkeypatch, tmp_path):
    # 2: the first H7 stub that reads readout protection; 3: the lock floor everywhere and the
    # stub pin -- no bootloader built now runs an older one
    assert stub_mod.stub_version() >= 3
    (tmp_path / "common").mkdir()
    (tmp_path / "common" / "stub.h").write_text("#define STUB_OTHER (3)\n")
    monkeypatch.setattr(stub_mod, "STUB_DIR", tmp_path)
    with pytest.raises(BuildError, match="does not define STUB_VERSION"):
        stub_mod.stub_version()
    (tmp_path / "common" / "stub.h").write_text("#define STUB_VERSION 7\n")
    assert stub_mod.stub_version() == 7


def test_a_dev_key_seals_the_stub_only_when_allowed(make_project, monkeypatch, capsys):
    """The footer is a production signature like the factory image's: a --dev project's
    throwaway key is refused unless the build says it is a throwaway build."""
    _fake_make(monkeypatch)
    root, repo, _app = make_project(ota=True, dev=True)
    rc = main(["build", "stub", str(root), "-f", str(repo), "-b", "OPENMV_N6"])
    assert rc == 1 and "refusing to sign a production image with a dev signing key" in capsys.readouterr().err
    rc = main(["build", "stub", str(root), "-f", str(repo), "-b", "OPENMV_N6",
               "--allow-dev-key", "--factory-key", "0x0001"])
    assert rc == 0 and "footer signed by key 0x0001" in capsys.readouterr().out
    with pytest.raises(BuildError, match="key 0x0002 is not in keys/trusted_keys.json"):
        stub_mod.build_stub(root, firmware=repo, factory_key=2, allow_dev_key=True)


def test_a_broken_trusted_keys_file_is_a_build_error(make_project, monkeypatch):
    from openmv_ota.project.project import ProjectPaths
    _fake_make(monkeypatch)
    root, repo, _app = make_project(ota=True)
    ProjectPaths(root).trusted_keys.write_text("{not json")
    with pytest.raises(BuildError, match="trusted_keys"):
        stub_mod.build_stub(root, firmware=repo)


def test_the_stub_parks_the_cortex_m4_on_every_h747_board_and_only_there():
    """A Giga ships with the STM32H747's BCM4 option bit set: its Cortex-M4 booted into the middle
    of the firmware the stub was installing, and every firmware update failed. The stub clears the
    bit on the H747 boards (port.c park_cm4); a board without an M4 has no such bit."""
    import re
    boards = stub_mod.STUB_DIR / "boards"
    parked = sorted(d.name for d in boards.iterdir()
                    if re.search(r"(?m)^#define STUB_PARK_CM4\s+\(1\)",
                                 (d / "stub_config.h").read_text()))
    assert parked == ["ARDUINO_GIGA", "ARDUINO_NICLA_VISION", "ARDUINO_PORTENTA_H7"]
    port = (stub_mod.STUB_DIR / "ports" / "stm32" / "port.c").read_text()
    body = port.split("static void park_cm4(void) {", 1)[1].split("\n}\n", 1)[0]
    assert "FLASH->OPTSR_PRG = cur & ~FLASH_OPTSR_BCM4;" in body           # that bit, nothing else
    assert "!= 0xAAU" in body and "FLASH_OPTSR_OPT_BUSY" in body           # RDP 0, nothing pending
    assert "NVIC_SystemReset();" in body                                   # this boot's M4 runs
    init = port.split("int port_init(void) {", 1)[1]
    assert init.index("park_cm4();") < init.index("for (size_t i = 0; i < STUB_PINS_COUNT")


def _boot_make(monkeypatch, *, produce=True):
    """make for the bootloader's check: record the args and keys header, drop boot_verify.o."""
    calls: list[dict] = []

    def fake(args):
        kv = dict(a.split("=", 1) for a in args if "=" in a)
        kv["args"] = list(args)
        kv["header"] = (Path(kv["KEYS_DIR"]) / stub_mod.KEYS_HEADER).read_text()
        calls.append(kv)
        if produce:
            Path(kv["BUILD"]).mkdir(parents=True)
            (Path(kv["BUILD"]) / "boot_verify.o").write_bytes(b"\x7fELF check")

    monkeypatch.setattr(stub_mod, "_run_make", fake)
    return calls


def test_build_boot_verify_builds_the_check_with_the_stubs_trust(make_project, monkeypatch, tmp_path):
    """The bootloader's check is built from the stub's sources with the stub's keys header and
    the stub's make arguments, so the two can never trust different roots."""
    from openmv_ota.project.project import load_project
    calls = _boot_make(monkeypatch)
    root, repo, _app = make_project(ota=True)
    p = load_project(root, firmware=repo)
    out = stub_mod.build_boot_verify(p, "OPENMV_N6", tmp_path / "check.o", 3)
    assert out == tmp_path / "check.o" and out.read_bytes() == b"\x7fELF check"
    [c] = calls
    assert c["args"][-1] == "boot_verify" and c["BOARD"] == "OPENMV_N6" and "-j3" in c["args"]
    assert "#define STUB_ROOT_KEY_COUNT" in c["header"]
    assert not Path(c["KEYS_DIR"]).exists()                   # its scratch is gone
    stub_calls = _fake_make(monkeypatch)
    stub_mod.build_stub(root, firmware=repo)
    assert stub_calls[0]["header"] == c["header"]             # the stub bakes the same trust


def test_build_boot_verify_needs_root_keys_and_an_object(make_project, monkeypatch, tmp_path):
    from openmv_ota.project.project import ProjectPaths, load_project
    _boot_make(monkeypatch, produce=False)
    root, repo, _app = make_project(ota=True)
    p = load_project(root, firmware=repo)
    with pytest.raises(BuildError, match="produced no boot_verify.o for OPENMV_N6"):
        stub_mod.build_boot_verify(p, "OPENMV_N6", tmp_path / "check.o", 1)
    ProjectPaths(root).root_keys.unlink()
    with pytest.raises(BuildError, match="root_keys"):
        stub_mod.build_boot_verify(p, "OPENMV_N6", tmp_path / "check.o", 1)


def test_boot_magic_needs_both_halves(monkeypatch, tmp_path):
    d = tmp_path / "boards" / "X"
    d.mkdir(parents=True)
    (d / "stub_config.h").write_text("#define STUB_BOOT_MAGIC_ADDR        0x10\n")
    monkeypatch.setattr(stub_mod, "STUB_DIR", tmp_path)
    with pytest.raises(BuildError, match="STUB_BOOT_MAGIC_ADDR but no STUB_BOOT_MAGIC_VALUE"):
        stub_mod.boot_magic("X")
    (d / "stub_config.h").write_text("#define STUB_BOOT_MAGIC_ADDR (0x10U)\n#define STUB_BOOT_MAGIC_VALUE 7\n")
    assert stub_mod.boot_magic("X") == (0x10, 7)
