"""Tests for board-config loading."""

from __future__ import annotations

import pytest

from openmv_ota.romfs import boards as boards_mod


def test_load_boards_has_expected_entries():
    boards = boards_mod.load_boards()
    for name in ("OPENMV_N6", "OPENMV_AE3", "ARDUINO_NICLA_VISION"):
        assert name in boards


def test_n6_partition_and_alignment():
    b = boards_mod.get_board("OPENMV_N6")
    p = b.partition()
    assert p.index == 0
    assert p.size == 25165824  # 24 MiB
    assert p.erase_size == 4096  # external XSPI NOR
    rules = {r["extension"]: r["alignment"] for r in p.alignment_rules}
    assert rules["tflite"] == 32  # N6 uses 32-byte alignment


def test_ae3_has_two_partitions():
    b = boards_mod.get_board("OPENMV_AE3")
    assert len(b.partitions) == 2
    assert {p.index for p in b.partitions} == {0, 1}
    assert b.partition(1).size == 1048576  # 1 MiB MRAM (HE core)
    assert b.partition(0).erase_size == 4096  # OSPI NOR
    assert b.partition(1).erase_size == 16    # MRAM (byte-writable)


def test_internal_flash_boards_have_large_erase():
    # Single-sector internal flash -> not OTA-capable (proven by geometry).
    assert boards_mod.get_board("OPENMV4").partition().erase_size == 131072
    assert boards_mod.get_board("OPENMV3").partition().erase_size == 262144


def test_stub_layout_is_parsed_where_a_board_has_one():
    from openmv_ota.romfs import boards as B
    n6 = B.get_board("OPENMV_N6").stub
    assert n6 is not None
    # the N6's FIRMWARE partition is 0x80000..0x400000 of the XIP flash at 0x70000000: the stub
    # takes its first 64 KiB, the install record its last 4 KiB, the firmware the rest
    assert (n6.origin, n6.firmware_dest, n6.firmware_max) == (
        0x70080000, 0x70090000, 0x703FF000 - 0x70090000)
    assert n6.stub_max == 0x10000                              # one 64 KiB erase block
    assert n6.record_addr == 0x703FF000 and n6.coproc_dest is None and n6.record is None
    assert B.get_board("OPENMV4") .stub is None                # 128 KiB romfs: no room for a firmware


def test_the_rt1060_stub_layout_keeps_the_images_header_block():
    """The RT1062's resident bootloader jumps to the vectors at +0x2000 of the image that
    started at 0x60040000, so the stub's region starts there (its head 8 KiB in) and the
    firmware moves up one 64 KiB region with its header block intact. The record takes the
    sector after the firmware window, the default, so boards.json names none."""
    from openmv_ota.romfs import boards as B
    rt = B.get_board("OPENMV_RT1060").stub
    assert (rt.origin, rt.firmware_dest, rt.firmware_max) == (0x60040000, 0x60050000, 0x603FF000 - 0x60050000)
    assert rt.stub_max == 0x10000
    assert rt.record_addr == 0x603FF000 == rt.firmware_dest + rt.firmware_max
    assert rt.text2_dest is None and rt.coproc_dest is None
    assert B.firmware_image_name("OPENMV_RT1060") == "OPENMV_RT1060-firmware.bin"


def test_the_ae3_stub_layout_spans_both_cores():
    """MRAM has no erase blocks, so the stub takes 32 KiB of the HP partition and the HP
    firmware follows it; the HE image is a second component in its own partition, and the
    install record takes the last 4 KiB of the HE partition (the last install window), so
    firmware_dest + firmware_max is NOT where it lives."""
    from openmv_ota.romfs import boards as B
    ae3 = B.get_board("OPENMV_AE3").stub
    assert (ae3.origin, ae3.firmware_dest, ae3.firmware_max) == (
        0x80020000, 0x80028000, 0x80320000 - 0x80028000)
    assert ae3.stub_max == 0x8000
    assert (ae3.coproc_dest, ae3.coproc_max) == (0x80320000, 0x8047D000 - 0x80320000)
    assert ae3.record_addr == 0x8047D000 == ae3.coproc_dest + ae3.coproc_max
    assert ae3.text2_dest is None
    assert B.firmware_image_name("OPENMV_AE3") == "OPENMV_AE3-firmware-M55_HP.bin"
    assert B.coprocessor_image_name("OPENMV_AE3") == "OPENMV_AE3-firmware-M55_HE.bin"
    assert B.firmware_image_name("OPENMV_N6") == "OPENMV_N6-firmware.bin"
    assert B.coprocessor_image_name("OPENMV_N6") == "OPENMV_N6-firmware-M55_HE.bin"   # the default name
    assert B.firmware_image_name("ARDUINO_GIGA") == "ARDUINO_GIGA-firmware.bin"     # no flash.file map


def test_a_stub_coprocessor_window_and_record_are_validated():
    from openmv_ota.romfs import boards as B
    base = {"origin": "0x80020000", "firmware_dest": "0x80028000", "firmware_max": "0x2F8000",
            "wdt_max_ms": 10737}
    ok = B._stub("X", {**base, "coprocessor": {"dest": "0x80320000", "max": "0x15D000"},
                       "record": "0x8047D000"})
    assert (ok.coproc_dest, ok.coproc_max, ok.record_addr) == (0x80320000, 0x15D000, 0x8047D000)
    with pytest.raises(ValueError, match="bad stub coprocessor window"):
        B._stub("X", {**base, "coprocessor": {"dest": "0x80320000"}})
    with pytest.raises(ValueError, match="must follow the firmware window"):
        B._stub("X", {**base, "coprocessor": {"dest": "0x80300000", "max": "0x1000"}})
    with pytest.raises(ValueError, match="must follow the firmware window"):
        B._stub("X", {**base, "coprocessor": {"dest": "0x80320000", "max": "0"}})
    with pytest.raises(ValueError, match="bad stub record address"):
        B._stub("X", {**base, "record": "x"})
    for bad in ("0x80028100",      # not a sector
                "0x80010000",      # below the stub
                "0x80100000",      # inside the firmware window
                "0x80400000"):     # inside the coprocessor window
        with pytest.raises(ValueError, match="outside the stub and the install windows"):
            B._stub("X", {**base, "coprocessor": {"dest": "0x80320000", "max": "0x15D000"},
                          "record": bad})
    assert B._stub("X", {**base, "record": "0x80320000"}).record_addr == 0x80320000   # no coprocessor


def test_the_stm32h7_boards_share_one_stub_layout():
    """Internal flash in 128 KiB sectors: the stub takes the FIRMWARE area's first sector
    (0x08040000), the firmware moves up one sector, and the install record takes the last
    4 KiB of the last sector -- firmware_max stops short of it, as on the N6."""
    from openmv_ota.romfs import boards as B
    for name in ("OPENMV4P", "OPENMVPT", "ARDUINO_PORTENTA_H7", "ARDUINO_GIGA",
                 "ARDUINO_NICLA_VISION"):
        stub = B.get_board(name).stub
        assert stub is not None, name
        assert (stub.origin, stub.firmware_dest, stub.firmware_max) == (
            0x08040000, 0x08060000, 0x081FF000 - 0x08060000), name
        assert stub.stub_max == 0x20000                                 # one 128 KiB sector
        assert stub.firmware_dest + stub.firmware_max == 0x081FF000     # the record's 4 KiB
        # the sector the bootloader jumps past (the unused internal filesystem's) is the
        # firmware's second text region; only the H7 Plus, whose stock firmware already
        # fills both, drops a feature to fit behind the stub
        assert (stub.text2_dest, stub.text2_max) == (0x08020000, 0x20000), name
        assert stub.text2_prefer == () and stub.text2_exclude == ()
        drops = B.get_board(name).ota_firmware_drops
        if name == "OPENMV4P":
            assert drops == {"IMLIB_ENABLE_DATAMATRICES": "find_datamatrices",
                             "IMLIB_ENABLE_FIND_DISPLACEMENT": "find_displacement",
                             "IMLIB_ENABLE_FIND_LBP": "find_lbp"}
        else:
            assert drops == {}, name
    # the boards whose OTA firmware stopped fitting when the firmware's TFLM library grew
    # (2026-11): the firmware's own small op set, and on the M7 one decoder besides -- and
    # two more on the M7 once its frozen code grew 80 bytes past it again (2026-12-06)
    small = {n for n in B.board_names() if B.get_board(n).ota_firmware_small_tflm}
    assert small == {"OPENMV3", "OPENMV4P", "OPENMVPT", "ARDUINO_PORTENTA_H7", "ARDUINO_GIGA"}
    assert B.get_board("OPENMV3").ota_firmware_drops == {
        "IMLIB_ENABLE_DATAMATRICES": "find_datamatrices",
        "IMLIB_ENABLE_FIND_DISPLACEMENT": "find_displacement", "IMLIB_ENABLE_FIND_LBP": "find_lbp"}
    # the M4 was 88 bytes over once the boot script reset the import path
    assert B.get_board("OPENMV2").ota_firmware_drops == {"IMLIB_ENABLE_LENS_CORR": "lens_corr"}
    # the AE3's main core, 9 KB over once openmv master took ml_ops and a ulab update (2026-11-28),
    # 3.3 KB more once it took TrueType fonts (2026-12-01), as was the H7 Plus (3.7 KB), and
    # 5.7 KB more once it took 3D surface and voxel drawing (2026-12-03): keypoints (ORB, 7.8 KB)
    # go, and the descriptors that only keypoints and LBP made
    assert B.get_board("OPENMV_AE3").ota_firmware_drops == {
        "IMLIB_ENABLE_DATAMATRICES": "find_datamatrices",
        "IMLIB_ENABLE_FIND_DISPLACEMENT": "find_displacement", "IMLIB_ENABLE_FIND_LBP": "find_lbp",
        "IMLIB_ENABLE_FIND_KEYPOINTS": "find_keypoints",
        "IMLIB_ENABLE_DESCRIPTOR": "match_descriptor load_descriptor save_descriptor"}
    # the M4, 9.4 KB over with TrueType fonts and nothing left in imlib it can do without: its
    # add-on and network drivers come out of the frozen set instead (an app ships its own)
    assert B.get_board("OPENMV2").ota_frozen_drops == {
        "rtsp.py": "rtsp", "mqtt.py": "mqtt", "modbus.py": "modbus", "ssd1306.py": "ssd1306",
        "bno055.py": "bno055", "vl53l1x.py": "vl53l1x", "tb6612.py": "tb6612"}
    assert not any(B.get_board(n).ota_frozen_drops for n in B.board_names() if n != "OPENMV2")
    # the H7, 24 bytes over once the frozen installer's byte reads stopped allocating (2026-11-29):
    # AGAST goes, and find_keypoints() with it, and the descriptors (kept alone, without
    # keypoints, they do not compile)
    drops = B.get_board("OPENMV4").ota_firmware_drops
    assert drops["IMLIB_ENABLE_AGAST"] == "find_keypoints"
    assert drops["IMLIB_ENABLE_DESCRIPTOR"] == "match_descriptor load_descriptor save_descriptor"
    assert B.get_board("OPENMV_N6").stub.text2_dest is None            # one window is plenty there


def test_a_stub_text2_region_is_validated():
    from openmv_ota.romfs import boards as B
    base = {"origin": "0x08040000", "firmware_dest": "0x08060000", "firmware_max": "0x19F000",
            "wdt_max_ms": 32768}
    ok = B._stub("X", {**base, "text2": {"dest": "0x08020000", "max": "0x20000",
                                         "prefer": ["lib/imlib/"], "exclude": ["main.o"]}})
    assert (ok.text2_dest, ok.text2_max, ok.text2_prefer, ok.text2_exclude) == (
        0x08020000, 0x20000, ("lib/imlib/",), ("main.o",))
    with pytest.raises(ValueError, match="bad stub text2 region"):
        B._stub("X", {**base, "text2": {"dest": "0x08020000"}})
    with pytest.raises(ValueError, match="must not overlap"):
        B._stub("X", {**base, "text2": {"dest": "0x08050000", "max": "0x1000"}})   # the stub's sector
    with pytest.raises(ValueError, match="must not overlap"):
        B._stub("X", {**base, "text2": {"dest": "0x08020000", "max": "0"}})
    with pytest.raises(ValueError, match="non-empty strings"):
        B._stub("X", {**base, "text2": {"dest": "0x08020000", "max": "0x20000", "prefer": [""]}})
    assert B._stub("X", None) is None
    with pytest.raises(ValueError, match="bad stub layout"):
        B._stub("X", {"firmware_dest": "0x10"})
    with pytest.raises(ValueError, match="origin < firmware_dest"):
        B._stub("X", {"origin": "0x20", "firmware_dest": "0x10", "firmware_max": 4})


def test_partition_bad_index():
    b = boards_mod.get_board("OPENMV_N6")
    with pytest.raises(LookupError):
        b.partition(5)


def test_unknown_board_lists_known():
    with pytest.raises(KeyError) as ei:
        boards_mod.get_board("NOPE")
    assert "OPENMV_N6" in str(ei.value)


def test_board_names_sorted():
    names = boards_mod.board_names()
    assert names == sorted(names)
    assert "OPENMV_N6" in names


def test_unsupported_reason():
    # retired boards carry a reason; supported and unknown boards return None
    assert "crashes at boot" in boards_mod.unsupported_reason("ARDUINO_NANO_RP2040_CONNECT")
    assert boards_mod.unsupported_reason("OPENMV4") is None
    assert boards_mod.unsupported_reason("NOPE") is None        # unknown -> None, not a crash


def test_cloud_capability_per_board():
    """The hosted-cloud level the website's board picker shows. The six boards proven on the
    hosted cloud plus the H7 Plus (WINC1500 shield) and the discontinued H7 run all of it with
    QVGA Live video. The M7 drops Live to fit its RAM ("no-live", pending its bench results);
    the M4's runtime drops the network stack, so it has no cloud level."""
    from openmv_ota.romfs.boards import CLOUD_LEVELS, load_boards

    boards = load_boards()
    qvga = {"OPENMV_N6", "OPENMV_AE3", "OPENMV_RT1060", "OPENMV4P", "ARDUINO_NICLA_VISION",
            "ARDUINO_GIGA", "ARDUINO_PORTENTA_H7", "OPENMV4"}
    assert {n for n, b in boards.items() if b.cloud == "full"} == qvga
    assert all(b.cloud in CLOUD_LEVELS + (None,) for b in boards.values())
    assert all(boards[n].live_framesize == "QVGA" for n in qvga)
    assert boards["OPENMV3"].cloud is None and boards["OPENMV3"].live_framesize is None   # heap: no TLS
    assert boards["OPENMVPT"].cloud is None and boards["OPENMVPT"].live_framesize is None
    assert boards["OPENMV2"].cloud is None


def test_only_the_discontinued_classics_skip_tls_verification():
    """tls_verify false is the M4/M7/H7 and nothing else: every other board verifies, and a
    board with no entry defaults to verifying."""
    from openmv_ota.romfs.boards import load_boards

    boards = load_boards()
    assert {n for n, b in boards.items() if not b.tls_verify} == {"OPENMV2", "OPENMV3", "OPENMV4"}
    assert boards_mod.BoardConfig("X", "X", "", [], []).tls_verify is True


def test_an_unknown_cloud_level_is_refused():
    from openmv_ota.romfs import boards as boards_mod

    assert boards_mod._cloud_level("X", None) is None
    assert boards_mod._cloud_level("X", "no-live") == "no-live"
    with pytest.raises(ValueError, match="X has cloud 'live'"):
        boards_mod._cloud_level("X", "live")


def test_live_framesize_belongs_to_full_boards_only():
    """Only a "full" board streams Live, so only it names a Live frame size -- and it must
    name one the device SDK knows how to scale to."""
    from openmv_ota.romfs import boards as boards_mod

    assert boards_mod._live_framesize("X", "full", "QQVGA") == "QQVGA"
    assert boards_mod._live_framesize("X", "no-live", None) is None
    assert boards_mod._live_framesize("X", None, None) is None
    with pytest.raises(ValueError, match="X has live_framesize 'QVGA' but cloud 'no-live'"):
        boards_mod._live_framesize("X", "no-live", "QVGA")
    with pytest.raises(ValueError, match="X is cloud \"full\" and needs live_framesize"):
        boards_mod._live_framesize("X", "full", None)
    with pytest.raises(ValueError, match="needs live_framesize"):
        boards_mod._live_framesize("X", "full", "HD")


def test_update_capability_is_read_off_the_board_table():
    """Nothing a project chooses: a boot stub means the release carries the firmware, two
    slots fitting the partition means a fallback, and the M4's runtime has no network."""
    from openmv_ota.romfs import boards as B
    n6 = B.update_capability("OPENMV_N6")
    assert n6.firmware and n6.ab and n6.network and n6.slot_bytes > 10 << 20
    h7 = B.update_capability("OPENMV4")
    assert not h7.firmware and not h7.ab and h7.network and h7.slot_bytes == 128 * 1024 - 8192
    m4 = B.update_capability("OPENMV2")
    assert not m4.firmware and not m4.ab and not m4.network
    assert B.update_capability("ARDUINO_NANO_33_BLE_SENSE") is None   # retired: no OTA partition
    mps2 = B.update_capability("MPS2_AN500")                          # the QEMU target hosts OTA
    assert mps2.ab and not mps2.firmware
    assert B.capability_line("OPENMV_N6").startswith("app + firmware, A/B slots of ")
    assert B.capability_line("OPENMV4") == "app only, one 120 KiB slot (no fallback); firmware over USB"
    assert B.capability_line("OPENMV2") == ("app only, one 120 KiB slot (no fallback); firmware over USB; "
                                            "no network, so the app updates over USB too")
    assert B.capability_line("OPENMV3") == "app only, one 248 KiB slot (no fallback); firmware over USB"
    assert B.capability_line("ARDUINO_NANO_33_BLE_SENSE") == "no OTA partition"
    assert B._size_text(12 << 20) == "12 MiB" and B._size_text((12 << 20) - 8192) == "12.0 MiB"


def test_update_capability_needs_a_main_partition_with_a_known_erase_block(monkeypatch):
    from openmv_ota.romfs import boards as B
    n6 = B.get_board("OPENMV_N6")
    coproc_only = B.BoardConfig(name="X", display_name="x", arch="x", mpy_args=[],
                                partitions=[B.Partition("ROMFS1", 1, 1 << 20, 4096, role="coprocessor")])
    no_erase = B.BoardConfig(name="Y", display_name="y", arch="y", mpy_args=[],
                             partitions=[B.Partition("ROMFS", 0, 1 << 20, 0)])
    table = {"X": coproc_only, "Y": no_erase, "OPENMV_N6": n6}
    monkeypatch.setattr(B, "get_board", lambda name: table[name])
    assert B.update_capability("X") is None and B.update_capability("Y") is None
    assert B.update_capability("OPENMV_N6").firmware


def test_the_stubs_that_keep_the_firmware_area_encrypted_say_so_in_both_places():
    """``stub.encrypted`` is what the tool and the fleet harness read; the stub's own switch is
    ``STUB_CRYPT_START`` in the board's stub_config.h. The two must say the same thing."""
    from openmv_ota.build import stub as stub_mod
    from openmv_ota.romfs import boards as B
    encrypted = {name for name, b in B.load_boards().items() if b.stub and b.stub.encrypted}
    assert encrypted == {"OPENMV_N6", "OPENMV_RT1060"}     # the boards with a cipher engine in the read path
    for name, b in B.load_boards().items():
        cfg = stub_mod.STUB_DIR / "boards" / name / "stub_config.h"
        if b.stub is None or not cfg.is_file():
            continue
        assert ("#define STUB_CRYPT_START" in cfg.read_text()) == b.stub.encrypted, name
        assert ("#define STUB_SLOT_CRYPT" in cfg.read_text()) == b.stub.slot_crypt, name
        assert ("#define STUB_CRYPT_KEY_LATE" in cfg.read_text()) == b.stub.slots_encrypted, name
    # the boards whose firmware is inside the chip, in the clear, and whose slots are ciphered under
    # a key the camera makes: the AE3 (an engine on its OSPI part), and the H7 Plus and the Pure
    # Thermal (no engine: the booted slot is read into RAM)
    slots_only = {name for name, b in B.load_boards().items() if b.stub and b.stub.slots_encrypted}
    assert slots_only == {"OPENMV_AE3", "OPENMV4P", "OPENMVPT"}
    ae3 = B.get_board("OPENMV_AE3")
    cfg = (stub_mod.STUB_DIR / "boards" / "OPENMV_AE3" / "stub_config.h").read_text()
    # ...under a key in the key area, which the stub finds at the address the table gives
    assert "#define STUB_KEY_AREA               0x%08X\n" % ae3.secure_element["key_area"] in cfg


def test_a_stub_encrypted_flag_is_validated():
    from openmv_ota.romfs import boards as B
    raw = {"origin": "0x70080000", "firmware_dest": "0x70090000", "firmware_max": "0x1000",
           "wdt_max_ms": 131072}
    assert B._stub("X", raw).encrypted is False
    assert B._stub("X", dict(raw, encrypted=True)).encrypted is True
    with pytest.raises(ValueError, match="stub encrypted must be true or false"):
        B._stub("X", dict(raw, encrypted="yes"))
    assert B._stub("X", raw).slot_crypt is False and B._stub("X", dict(raw, encrypted=True)).slot_crypt is True
    slots = B._stub("X", dict(raw, slots_encrypted=True))
    assert slots.slots_encrypted is True and slots.encrypted is False and slots.slot_crypt is True
    for bad in (dict(raw, slots_encrypted="yes"), dict(raw, encrypted=True, slots_encrypted=True)):
        with pytest.raises(ValueError, match="slots_encrypted must be true or false"):
            B._stub("X", bad)


def test_inflate_wbits_is_a_deflate_window_or_absent():
    from openmv_ota.romfs.boards import _inflate_wbits
    assert _inflate_wbits("X", None) is None
    assert _inflate_wbits("X", 12) == 12
    for bad in (8, 16, True, "12", 12.0):
        with pytest.raises(ValueError, match="X has inflate_wbits"):
            _inflate_wbits("X", bad)


def test_a_stub_states_how_long_its_watchdog_counts():
    """``wdt_max_ms`` is required of every stub: the build checks STUB_TIMEOUT_MS against it."""
    from openmv_ota.romfs import boards as B
    raw = {"origin": "0x70080000", "firmware_dest": "0x70090000", "firmware_max": "0x1000"}
    assert B._stub("X", dict(raw, wdt_max_ms=131072)).wdt_max_ms == 131072
    for bad in (None, 0, -1, True, "32768", 1.5):
        with pytest.raises(ValueError, match="wdt_max_ms"):
            B._stub("X", raw if bad is None else dict(raw, wdt_max_ms=bad))
    for name in ("OPENMV_N6", "OPENMV_AE3", "OPENMV_RT1060", "ARDUINO_GIGA"):
        assert B.get_board(name).stub.wdt_max_ms > 0



def test_the_registrar_s_one_row_is_one_camera():
    """The H7 Plus and the Pure Thermal register as the H7 (one STM32H743 die-id space)."""
    unit = boards_mod.registry_unit
    assert unit("OPENMV4P:3c00") == unit("OPENMVPT:3c00") == unit("OPENMV4:3c00") == "OPENMV4:3c00"
    for own in ("OPENMV_N6:3c00", "OPENMV2:3c00", "NOPE:3c00", "3c00"):
        assert unit(own) == own
    assert [n for n, b in boards_mod.load_boards().items() if b.registers_as] == [
        "OPENMV4P", "OPENMVPT"]


def test_registers_as_names_a_board_that_registers_as_itself(monkeypatch):
    raw = boards_mod._load_raw()
    for to in ("NOPE", "OPENMV4P"):        # unknown; a board that itself registers as another
        bad = {**raw, "boards": {**raw["boards"],
                                 "OPENMVPT": {**raw["boards"]["OPENMVPT"], "registers_as": to}}}
        monkeypatch.setattr(boards_mod, "_load_raw", lambda bad=bad: bad)
        with pytest.raises(ValueError, match="OPENMVPT registers_as %r" % to):
            boards_mod.load_boards()
