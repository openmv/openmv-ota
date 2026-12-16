"""The boot stub's lock floor (stub/common/lockfloor.c), compiled for the host: the entries a
locked camera keeps in its key area's second slot, out of DFU's reach, and what the stub reads
and appends there. A Python twin of the entry here pins the layout byte for byte.

Skipped without gcc and gcov.
"""
from __future__ import annotations

import re
import shutil
import struct
import subprocess

import pytest

from openmv_ota.build import stub as stub_mod
from openmv_ota.flash.targets import flash_config
from openmv_ota.romfs.boards import load_boards

COMMON = stub_mod.STUB_DIR / "common"
pytestmark = pytest.mark.skipif(not (shutil.which("gcc") and shutil.which("gcov")),
                                reason="needs gcc and gcov")

ENTRY, ENTRIES = 32, 8
PIN_ENTRY, PIN_ENTRIES, PIN_HASH = 64, 4, 24


def entry(key, epoch):
    """An entry as lockfloor.h lays it out."""
    return (b"OMVF" + struct.pack("<QQII", key, key ^ (2**64 - 1), epoch, epoch ^ (2**32 - 1))
            + bytes(4))


def pin_entry(digest):
    """A stub pin entry as lockfloor.h lays it out: the first 24 bytes of the stub's code hash."""
    h = digest[:PIN_HASH]
    return b"OMVP" + h + bytes(4) + bytes(b ^ 0xFF for b in h) + bytes(8)


_HARNESS_C = r"""
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "lockfloor.h"

// parse <area file> <unreadable mask> <blank> -> "<key> <epoch> <free>"
// entry <key> <epoch>                         -> its 32 bytes, hex
// raise <key> <epoch> <want key> <want epoch> -> "<raised> <key> <epoch>"
// fallback <keyA> <epochA> <keptA> <keyB> <epochB> <keptB> -> "<any> <key> <epoch>"
// pinparse <area file> <unreadable mask> <blank> -> "<pinned> <pin hex> <free>"
// pinentry <hash hex>                         -> its 64 bytes, hex
int main(int argc, char **argv) {
    if (argc > 1 && !strcmp(argv[1], "pinparse") && argc == 5) {
        uint8_t area[LOCK_PIN_SIZE];
        FILE *f = fopen(argv[2], "rb");
        if (!f || fread(area, 1, sizeof area, f) != sizeof area) return 1;
        fclose(f);
        bool readable[LOCK_PIN_ENTRIES], pinned;
        unsigned mask = (unsigned) strtoul(argv[3], NULL, 0);
        for (int i = 0; i < LOCK_PIN_ENTRIES; i++) readable[i] = !(mask & (1U << i));
        uint8_t pin[LOCK_PIN_HASH];
        memset(pin, 0xEE, sizeof pin);
        int free_at = lock_pin_parse(area, readable, (uint8_t) strtoul(argv[4], NULL, 0), pin, &pinned);
        printf("%d ", pinned);
        for (int i = 0; i < LOCK_PIN_HASH; i++) printf("%02x", pin[i]);
        printf(" %d\n", free_at);
        return 0;
    }
    if (argc > 1 && !strcmp(argv[1], "pinentry") && argc == 3) {
        uint8_t h[LOCK_PIN_HASH], e[LOCK_PIN_ENTRY];
        for (int i = 0; i < LOCK_PIN_HASH; i++) sscanf(argv[2] + 2 * i, "%2hhx", &h[i]);
        lock_pin_entry(e, h);
        for (int i = 0; i < LOCK_PIN_ENTRY; i++) printf("%02x", e[i]);
        printf("\n");
        return 0;
    }
    if (argc > 1 && !strcmp(argv[1], "parse") && argc == 5) {
        uint8_t area[LOCK_FLOOR_SIZE];
        FILE *f = fopen(argv[2], "rb");
        if (!f || fread(area, 1, sizeof area, f) != sizeof area) return 1;
        fclose(f);
        bool readable[LOCK_FLOOR_ENTRIES];
        unsigned mask = (unsigned) strtoul(argv[3], NULL, 0);
        for (int i = 0; i < LOCK_FLOOR_ENTRIES; i++) readable[i] = !(mask & (1U << i));
        lock_floor_t fl;
        int free_at = lock_floor_parse(area, readable, (uint8_t) strtoul(argv[4], NULL, 0), &fl);
        printf("%llu %u %d\n", (unsigned long long) fl.key, fl.epoch, free_at);
        return 0;
    }
    if (argc > 1 && !strcmp(argv[1], "entry") && argc == 4) {
        lock_floor_t fl = { strtoull(argv[2], NULL, 0), (uint32_t) strtoul(argv[3], NULL, 0) };
        uint8_t e[LOCK_FLOOR_ENTRY];
        lock_floor_entry(e, &fl);
        for (int i = 0; i < LOCK_FLOOR_ENTRY; i++) printf("%02x", e[i]);
        printf("\n");
        return 0;
    }
    if (argc > 1 && !strcmp(argv[1], "raise") && argc == 6) {
        lock_floor_t cur = { strtoull(argv[2], NULL, 0), (uint32_t) strtoul(argv[3], NULL, 0) };
        lock_floor_t want = { strtoull(argv[4], NULL, 0), (uint32_t) strtoul(argv[5], NULL, 0) };
        lock_floor_t next;
        bool raised = lock_floor_raise(&cur, &want, &next);
        printf("%d %llu %u\n", raised, (unsigned long long) next.key, next.epoch);
        return 0;
    }
    if (argc > 1 && !strcmp(argv[1], "fallback") && argc == 8) {
        lock_floor_t of[2] = { { strtoull(argv[2], NULL, 0), (uint32_t) strtoul(argv[3], NULL, 0) },
                               { strtoull(argv[5], NULL, 0), (uint32_t) strtoul(argv[6], NULL, 0) } };
        bool kept[2] = { atoi(argv[4]) != 0, atoi(argv[7]) != 0 };
        lock_floor_t want;
        bool any = lock_floor_fallback(of, kept, &want);
        printf("%d %llu %u\n", any, (unsigned long long) want.key, want.epoch);
        return 0;
    }
    return 2;
}
"""


def _build(d):
    """The harness over lockfloor.c, built in ``d`` with gcov's counters: the callable runs it."""
    shutil.copy2(COMMON / "lockfloor.c", d / "lockfloor.c")
    shutil.copy2(COMMON / "lockfloor.h", d / "lockfloor.h")
    (d / "harness.c").write_text(_HARNESS_C)
    subprocess.run(["gcc", "--coverage", "-O0", "-Wall", "-Werror", "-c", "lockfloor.c"],
                   cwd=d, check=True)
    subprocess.run(["gcc", "-O0", "-Wall", "-Werror", "-c", "harness.c"], cwd=d, check=True)
    subprocess.run(["gcc", "--coverage", "lockfloor.o", "harness.o", "-o", "floor"], cwd=d, check=True)

    def run(*args):
        return subprocess.run([str(d / "floor"), *map(str, args)], check=True, capture_output=True,
                              text=True).stdout.split()

    def parse(area, unreadable=0, blank=0xFF):
        (d / "area.bin").write_bytes(area)
        key, epoch, free_at = run("parse", d / "area.bin", unreadable, blank)
        return int(key), int(epoch), int(free_at)

    def pin_parse(area, unreadable=0, blank=0xFF):
        (d / "pins.bin").write_bytes(area)
        pinned, pin, free_at = run("pinparse", d / "pins.bin", unreadable, blank)
        return pinned == "1", bytes.fromhex(pin) if pinned == "1" else None, int(free_at)

    run.parse = parse
    run.pin_parse = pin_parse
    return run


@pytest.fixture(scope="module")
def floor(tmp_path_factory):
    return _build(tmp_path_factory.mktemp("lockfloor"))


def _area(*entries, blank=0xFF):
    body = b"".join(entries)
    return body + bytes([blank]) * (ENTRY * ENTRIES - len(body))


def test_an_entry_is_laid_out_as_the_header_says(floor):
    [hexed] = floor("entry", 0x0102030405060708, 9)
    assert bytes.fromhex(hexed) == entry(0x0102030405060708, 9)


def test_a_blank_slot_is_no_floor_and_the_first_entry_is_free(floor):
    assert floor.parse(_area()) == (0, 0, 0)
    assert floor.parse(_area(blank=0x00), blank=0x00) == (0, 0, 0)          # MRAM: blank is zero
    assert floor.parse(_area(blank=0x00)) == (0, 0, -1)                      # ...not 0xFF's blank


def test_the_floor_is_the_highest_valid_entry_each_way(floor):
    area = _area(entry(5 << 24, 1), entry(7 << 24, 0), entry(6 << 24, 3))
    assert floor.parse(area) == (7 << 24, 3, 3)


def test_a_torn_entry_is_none_and_is_never_written_again(floor):
    torn = bytearray(entry(9 << 24, 2))
    torn[10] ^= 0x01                                                         # the key, not its check
    area = _area(entry(5 << 24, 1), bytes(torn))
    assert floor.parse(area) == (5 << 24, 1, 2)
    bad_epoch = bytearray(entry(9 << 24, 2))
    bad_epoch[26] ^= 0x01
    assert floor.parse(_area(bytes(bad_epoch))) == (0, 0, 1)
    assert floor.parse(_area(b"XXXX" + entry(9 << 24, 2)[4:])) == (0, 0, 1)  # not the magic


def test_a_word_that_faults_is_no_entry_and_not_free(floor):
    area = _area(entry(5 << 24, 1), entry(8 << 24, 1))
    assert floor.parse(area, unreadable=0b10) == (5 << 24, 1, 2)
    assert floor.parse(_area(), unreadable=0b1) == (0, 0, 1)


def test_a_full_slot_has_no_entry_left(floor):
    area = b"".join(entry(i << 24, i) for i in range(1, ENTRIES + 1))
    assert floor.parse(area) == (ENTRIES << 24, ENTRIES, -1)


@pytest.mark.parametrize("cur, want, out", [
    ((5, 1), (7, 1), "1 7 1"),       # a newer fallback
    ((5, 1), (5, 2), "1 5 2"),       # a key retired since
    ((7, 2), (5, 1), "0 7 2"),       # never lower
    ((5, 1), (5, 1), "0 5 1"),       # already there
])
def test_the_floor_only_rises(floor, cur, want, out):
    assert " ".join(floor("raise", *cur, *want)) == out


@pytest.mark.parametrize("a, b, out", [
    ((7, 2, 1), (5, 1, 1), "1 5 1"),     # both confirmed: the older, the fallback
    ((7, 2, 1), (5, 3, 1), "1 5 2"),     # ...each field its own lower
    ((7, 2, 1), (9, 3, 0), "1 7 2"),     # a trial is not kept: the confirmed one
    ((7, 2, 0), (9, 3, 0), "0"),         # nothing confirmed: no floor asked for
])
def test_the_floor_asked_for_is_what_a_fallback_could_still_boot(floor, a, b, out):
    got = floor("fallback", *a, *b)
    assert " ".join(got if got[0] == "1" else got[:1]) == out


def _pins(*entries, blank=0xFF):
    body = b"".join(entries)
    return body + bytes([blank]) * (PIN_ENTRY * PIN_ENTRIES - len(body))


A, B = bytes(range(32)), bytes(range(100, 132))         # two stubs' code hashes


def test_a_pin_entry_is_laid_out_as_the_header_says(floor):
    [hexed] = floor("pinentry", A[:PIN_HASH].hex())
    assert bytes.fromhex(hexed) == pin_entry(A)
    assert len(pin_entry(A)) == PIN_ENTRY


def test_a_blank_pin_slot_pins_nothing_and_its_first_entry_is_free(floor):
    assert floor.pin_parse(_pins()) == (False, None, 0)
    assert floor.pin_parse(_pins(blank=0x00), blank=0x00) == (False, None, 0)    # MRAM
    assert floor.pin_parse(_pins(blank=0x00)) == (False, None, -1)               # not 0xFF's blank


def test_the_pin_is_the_last_valid_entry(floor):
    assert floor.pin_parse(_pins(pin_entry(A))) == (True, A[:PIN_HASH], 1)
    assert floor.pin_parse(_pins(pin_entry(A), pin_entry(B))) == (True, B[:PIN_HASH], 2)
    assert floor.pin_parse(_pins(pin_entry(B), pin_entry(A))) == (True, A[:PIN_HASH], 2)


def test_a_torn_pin_is_none_and_is_never_written_again(floor):
    half = pin_entry(B)[:32] + b"\xff" * 32                  # its second write unit never landed
    assert floor.pin_parse(_pins(pin_entry(A), half)) == (True, A[:PIN_HASH], 2)
    flipped = bytearray(pin_entry(B))
    flipped[10] ^= 0x01                                       # the hash, not its complement
    assert floor.pin_parse(_pins(bytes(flipped))) == (False, None, 1)
    assert floor.pin_parse(_pins(b"XXXX" + pin_entry(A)[4:])) == (False, None, 1)   # not the magic


def test_a_pin_word_that_faults_is_no_entry_and_not_free(floor):
    assert floor.pin_parse(_pins(pin_entry(A), pin_entry(B)), unreadable=0b10) == (True, A[:PIN_HASH], 2)
    assert floor.pin_parse(_pins(), unreadable=0b1) == (False, None, 1)


def test_a_full_pin_slot_has_no_entry_left_and_keeps_its_last_pin(floor):
    area = b"".join(pin_entry(bytes([i]) * 32) for i in range(1, PIN_ENTRIES + 1))
    assert floor.pin_parse(area) == (True, bytes([PIN_ENTRIES]) * PIN_HASH, -1)


def test_every_line_of_the_lock_floor_runs(tmp_path):
    """The cases above, in one process tree, under gcov: each of lockfloor.c's lines runs."""
    run = _build(tmp_path)
    test_a_pin_entry_is_laid_out_as_the_header_says(run)
    test_a_blank_pin_slot_pins_nothing_and_its_first_entry_is_free(run)
    test_the_pin_is_the_last_valid_entry(run)
    test_a_torn_pin_is_none_and_is_never_written_again(run)
    test_a_pin_word_that_faults_is_no_entry_and_not_free(run)
    test_a_full_pin_slot_has_no_entry_left_and_keeps_its_last_pin(run)
    test_an_entry_is_laid_out_as_the_header_says(run)
    test_a_blank_slot_is_no_floor_and_the_first_entry_is_free(run)
    test_the_floor_is_the_highest_valid_entry_each_way(run)
    test_a_torn_entry_is_none_and_is_never_written_again(run)
    test_a_word_that_faults_is_no_entry_and_not_free(run)
    test_a_full_slot_has_no_entry_left(run)
    test_the_floor_only_rises(run, (5, 1), (7, 1), "1 7 1")
    test_the_floor_only_rises(run, (7, 2), (5, 1), "0 7 2")
    test_the_floor_asked_for_is_what_a_fallback_could_still_boot(run, (7, 2, 1), (9, 3, 0), "1 7 2")
    test_the_floor_asked_for_is_what_a_fallback_could_still_boot(run, (7, 2, 0), (9, 3, 0), "0")
    test_the_floor_asked_for_is_what_a_fallback_could_still_boot(run, (7, 2, 1), (5, 3, 1), "1 5 2")
    gcov = subprocess.run(["gcov", "-n", "lockfloor.c"], cwd=tmp_path, capture_output=True, text=True)
    m = re.search(r"Lines executed:([\d.]+)% of \d+", gcov.stdout)
    assert m and m.group(1) == "100.00", gcov.stdout + gcov.stderr


def test_each_locking_board_keeps_its_floor_in_its_key_areas_second_slot():
    """The stub's address for the lock floor is its board's key area (boards.json) plus one
    256-byte slot -- the one openmv_se.soft leaves to it -- on every board that keeps its keys
    in a key area and boots through a stub; and the AE3's MRAM reads blank as zeros. The RT1062,
    whose keys are in its secure element, keeps the floor in a sector of its own: the last of
    its bootloader's region, before the stub, past the bootloader the host writes."""
    boards = load_boards()
    found = {}
    for d in sorted((stub_mod.STUB_DIR / "boards").iterdir()):
        text = (d / "stub_config.h").read_text()
        m = re.search(r"#define STUB_LOCK_FLOOR_ADDR\s+(0x[0-9A-Fa-f]+)", text)
        if m:
            found[d.name] = int(m.group(1), 16)
            blank = re.search(r"#define STUB_LOCK_FLOOR_BLANK\s+\((0x[0-9A-Fa-f]+)\)", text)
            assert (int(blank.group(1), 16) if blank else 0xFF) == (0 if d.name == "OPENMV_AE3" else 0xFF)
    want = {name: b.secure_element["key_area"] + 0x100 for name, b in boards.items()
            if b.stub is not None and b.secure_element and b.secure_element["chip"] == "soft"}
    rt = found.pop("OPENMV_RT1060")
    assert found == want and set(found) == {"OPENMV4P", "OPENMVPT", "OPENMV_N6", "OPENMV_AE3"}
    blhost = flash_config("OPENMV_RT1060").raw["blhost"]
    stub_origin = int(re.search(r"#define STUB_FLASH_ORIGIN\s+(0x[0-9A-Fa-f]+)",
                                (stub_mod.STUB_DIR / "boards" / "OPENMV_RT1060" / "stub_config.h")
                                .read_text()).group(1), 16)
    assert rt % 0x1000 == 0 and rt + 0x1000 == stub_origin == int(blhost["firmware_addr"], 16)
    assert rt - int(blhost["sbl_addr"], 16) >= 0x30000          # room for a bootloader 4x today's
