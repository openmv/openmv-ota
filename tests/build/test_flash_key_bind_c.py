"""The flash key's binding (stub/lib/aes/flash_key.c), compiled for the host: the newest key
record's word 6, found as openmv_se.soft finds the record, and whether the firmware may cipher
under a flash key -- one the newest record binds, or one no record binds. A key written into the
key area by someone who cannot read the camera's keys (the AE3's Secure Enclave UART lands MRAM
images before it checks them) binds to no record they can make.

Skipped without gcc and gcov.
"""
from __future__ import annotations

import hashlib
import random
import re
import shutil
import subprocess
import sys
import types

import pytest

from openmv_ota.build import stub as stub_mod
from openmv_ota.ota import slot_crypt

for _name in ("key_store", "ecdsa_verify"):         # the device's C modules: patched per test
    sys.modules.setdefault(_name, types.ModuleType(_name))
from openmv_ota.build.device.openmv_se import soft  # noqa: E402

LIB = stub_mod.STUB_DIR / "lib"
pytestmark = pytest.mark.skipif(not (shutil.which("gcc") and shutil.which("gcov")),
                                reason="needs gcc and gcov")

SIZE, SLOT, WORD = 4096, 256, 32

_HARNESS_C = r"""
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "flash_key.h"
#include "sha256.h"

static uint8_t area[FLASH_KEY_RECORD_AREA];
static long bad[64];
static int nbad;

static int rd(uint32_t off, uint8_t *dst, uint32_t len) {
    for (int i = 0; i < nbad; i++) {
        if (bad[i] >= (long) off && bad[i] < (long) (off + len)) return -1;
    }
    memcpy(dst, area + off, len);
    return 0;
}

static void sha(const uint8_t *m, uint32_t n, uint8_t out[32]) {
    CRYAL_SHA256_CTX c;
    sha256_init(&c);
    sha256_update(&c, m, n);
    sha256_final(&c, out);
}

static void hex(const char *s, uint8_t *out, int n) {
    for (int i = 0; i < n; i++) sscanf(s + 2 * i, "%2hhx", &out[i]);
}

static void show(const uint8_t *p, int n) {
    for (int i = 0; i < n; i++) printf("%02x", p[i]);
    printf("\n");
}

static int load(const char *path) {
    FILE *f = fopen(path, "rb");
    if (!f || fread(area, 1, sizeof area, f) != sizeof area) return 1;
    fclose(f);
    return 0;
}

// word6 <area> <blank> [unreadable word offsets...]          -> "<r> <word hex>"
// bound <area> <blank> <key hex> [unreadable word offsets...] -> 1 or 0
// input <key hex>                                             -> the binding's input, hex
// read <area>                                                 -> the flash key, hex, or none
// load <area> [unreadable byte offsets...]                     -> the same, a place at a time
int main(int argc, char **argv) {
    if (argc >= 4 && !strcmp(argv[1], "word6")) {
        if (load(argv[2])) return 1;
        for (int i = 4; i < argc; i++) bad[nbad++] = strtol(argv[i], NULL, 0);
        uint8_t w[FLASH_KEY_RECORD_WORD];
        memset(w, 0xEE, sizeof w);
        int r = flash_key_record_word6(rd, sha, (uint8_t) strtoul(argv[3], NULL, 0), w);
        printf("%d ", r);
        show(w, sizeof w);
        return 0;
    }
    if (argc >= 5 && !strcmp(argv[1], "bound")) {
        if (load(argv[2])) return 1;
        for (int i = 5; i < argc; i++) bad[nbad++] = strtol(argv[i], NULL, 0);
        uint8_t key[16];
        hex(argv[4], key, 16);
        printf("%d\n", flash_key_bound(key, rd, sha, (uint8_t) strtoul(argv[3], NULL, 0)));
        return 0;
    }
    if (argc == 3 && !strcmp(argv[1], "input")) {
        uint8_t key[16], in[32];
        hex(argv[2], key, 16);
        flash_key_bind_input(key, in);
        show(in, sizeof in);
        return 0;
    }
    if (argc == 3 && !strcmp(argv[1], "read")) {
        if (load(argv[2])) return 1;
        uint8_t key[16];
        if (flash_key_read(area, key)) show(key, 16); else printf("none\n");
        return 0;
    }
    if (argc >= 3 && !strcmp(argv[1], "load")) {
        if (load(argv[2])) return 1;
        for (int i = 3; i < argc; i++) bad[nbad++] = strtol(argv[i], NULL, 0);
        uint8_t key[16];
        if (flash_key_load(rd, key)) show(key, 16); else printf("none\n");
        return 0;
    }
    return 2;
}
"""


def _build(d):
    for f in ("aes/flash_key.c", "aes/flash_key.h", "sha256/sha256.c", "sha256/sha256.h"):
        shutil.copy2(LIB / f, d / f.split("/")[1])
    (d / "harness.c").write_text(_HARNESS_C)
    subprocess.run(["gcc", "--coverage", "-O0", "-Wall", "-Werror", "-c", "flash_key.c"], cwd=d,
                   check=True)
    subprocess.run(["gcc", "-O0", "-Wall", "-Werror", "-c", "harness.c", "sha256.c"], cwd=d,
                   check=True)
    subprocess.run(["gcc", "--coverage", "flash_key.o", "harness.o", "sha256.o", "-o", "bind"],
                   cwd=d, check=True)

    def run(*args):
        return subprocess.run([str(d / "bind"), *map(str, args)], check=True, capture_output=True,
                              text=True).stdout.split()

    def word6(flash, blank=0xFF, bad=()):
        (d / "area.bin").write_bytes(bytes(flash))
        r, w = run("word6", d / "area.bin", blank, *bad)
        return int(r), bytes.fromhex(w)

    def bound(flash, key, blank=0xFF, bad=()):
        (d / "area.bin").write_bytes(bytes(flash))
        return run("bound", d / "area.bin", blank, key.hex(), *bad) == ["1"]

    def read(flash):
        (d / "area.bin").write_bytes(bytes(flash))
        return run("read", d / "area.bin")

    def load_key(flash, bad=()):
        (d / "area.bin").write_bytes(bytes(flash))
        return run("load", d / "area.bin", *bad)

    run.word6, run.bound, run.read, run.load = word6, bound, read, load_key
    return run


@pytest.fixture(scope="module")
def kb(tmp_path_factory):
    return _build(tmp_path_factory.mktemp("flashbind"))


def _place(key, magic=b"OMVF\x01", blank=0xFF):
    """A flash key place (flash_key.h): the commit word, then the key and its complement."""
    return magic + bytes([blank]) * (32 - len(magic)) + key + bytes(b ^ 0xFF for b in key)


def _record(word6=None, keys=(b"\x11" * 32, b"\x22" * 32), blank=0xFF):
    """A plain key record as openmv_se.soft writes one, its word 6 ``word6`` (blank if None)."""
    b = bytes([blank])
    desc = b"OMVK" + bytes([1, 0, len(keys)]) + b + bytes([1, 2][:len(keys)])
    body = desc + b * (WORD - len(desc)) + b"".join(keys)
    body += b * (6 * WORD - len(body)) + (word6 if word6 is not None else b * WORD)
    return body + hashlib.sha256(body).digest()


def _area(*records, key=None, blank=0xFF):
    """A key area: ``key``'s place at the bottom, ``records`` from the top slot down (None leaves
    a slot blank)."""
    flash = bytearray([blank]) * SIZE
    if key is not None:
        flash[:64] = _place(key, blank=blank)
    for i, rec in enumerate(records):
        if rec is not None:
            off = SIZE - (i + 1) * SLOT
            flash[off:off + SLOT] = rec
    return flash


K, OTHER = bytes(range(16)), bytes(range(100, 116))


def test_the_binding_is_the_hosts(kb):
    [hexed] = kb("input", K.hex())
    assert bytes.fromhex(hexed) == slot_crypt.FLASH_KEY_BIND_LABEL + K
    assert slot_crypt.flash_key_binding(K) == hashlib.sha256(bytes.fromhex(hexed)).digest()
    assert kb.read(_area(key=K)) == [K.hex()]                           # the place still reads
    assert kb.read(_area()) == ["none"]


def test_a_place_that_cannot_be_read_costs_only_itself(kb):
    """On the H7 a flash word a power cut tore while boot.py made the key fails its ECC: that
    place never counts, and the key boot.py then made in the next one is the key. Read in one
    call, the one bad word took the whole area with it, and the camera never had a key."""
    flash = bytearray(_area())
    flash[32:64] = b"\x5a" * 32                                         # the key word, torn
    flash[64:128] = _place(K)
    assert kb.load(flash, bad=[32]) == [K.hex()]
    assert kb.load(flash, bad=[0]) == [K.hex()]                         # its commit word, torn
    assert kb.load(_area(key=OTHER), bad=[100]) == [OTHER.hex()]        # a bad place after it
    assert kb.load(_area(key=K)) == kb.read(_area(key=K)) == [K.hex()]  # the same key either way
    assert kb.load(flash, bad=[32, 64]) == ["none"]                     # the key's place, torn too
    assert kb.load(_area(key=K), bad=[0, 64, 128, 192]) == ["none"]


def test_the_h7s_stub_and_firmware_read_the_key_a_place_at_a_time():
    """Both find the H7's key through flash_key_load, never in one read of the whole area."""
    port = (stub_mod.STUB_DIR / "ports" / "stm32" / "port.c").read_text()
    crypt = (stub_mod.STUB_DIR.parent / "flash_crypt.c").read_text()
    assert "flash_key_load(key_area_read, crypt_flash_key)" in port
    assert crypt.count("flash_key_load(flash_crypt_area_read, key)") == 2   # the key, its binding
    for src in (port, crypt):
        assert "sizeof(area)) == 0 && flash_key_read" not in src


def test_a_key_the_newest_record_binds_is_used_and_one_it_does_not_is_not(kb):
    bind = slot_crypt.flash_key_binding(K)
    area = _area(_record(bind), key=K)
    assert kb.word6(area) == (1, bind)
    assert kb.bound(area, K)
    assert not kb.bound(area, OTHER)            # a key swapped in by someone who cannot read the keys


def test_a_key_no_record_binds_is_used(kb):
    assert kb.word6(_area(key=K)) == (0, b"\xee" * 32)                  # no record yet: before a desk
    assert kb.bound(_area(key=K), OTHER)
    assert kb.bound(_area(_record(), key=K), OTHER)                     # a record from before bindings


def test_the_newest_record_is_the_one_that_binds(kb):
    old, new = slot_crypt.flash_key_binding(OTHER), slot_crypt.flash_key_binding(K)
    area = _area(_record(old), _record(new), key=K)                     # written top down
    assert kb.word6(area) == (1, new)
    assert kb.bound(area, K) and not kb.bound(area, OTHER)


def test_mram_reads_blank_as_zeros(kb):
    bind = slot_crypt.flash_key_binding(K)
    area = _area(_record(bind, blank=0), key=K, blank=0)
    assert kb.word6(area, blank=0) == (1, bind)
    assert kb.bound(area, K, blank=0) and not kb.bound(area, OTHER, blank=0)
    assert kb.bound(_area(_record(blank=0), key=K, blank=0), OTHER, blank=0)


def test_a_damaged_or_unreadable_newest_record_is_no_keys_and_binds_nothing(kb):
    bind = slot_crypt.flash_key_binding(K)
    damaged = bytearray(_record(bind))
    damaged[40] ^= 1                                                    # a key byte: the check fails
    assert kb.word6(_area(bytes(damaged), key=K))[0] == -1
    assert kb.bound(_area(bytes(damaged), key=K), OTHER)                # soft opens no keys there
    area = _area(_record(bind), key=K)
    assert kb.word6(area, bad=[SIZE - SLOT + 7 * WORD])[0] == -1        # its check word faults
    assert kb.word6(area, bad=[SIZE - SLOT])[0] == -1                   # its description faults


def test_a_record_cut_off_before_its_check_is_skipped(kb):
    bind = slot_crypt.flash_key_binding(K)
    cut = _record(slot_crypt.flash_key_binding(OTHER))[:7 * WORD] + b"\xff" * WORD
    area = _area(_record(bind), cut, key=K)
    assert kb.word6(area) == (1, bind)
    assert kb.bound(area, K) and not kb.bound(area, OTHER)


def test_the_lowest_three_slots_are_never_records(kb):
    flash = _area(key=K)
    flash[2 * SLOT:3 * SLOT] = _record(slot_crypt.flash_key_binding(OTHER))  # the stub pin's slot
    assert kb.word6(flash) == (0, b"\xee" * 32)


class _Store:
    """``key_store`` over ``flash`` for openmv_se.soft's own scan: the reference."""

    SIZE = SIZE

    def __init__(self, flash, blank, bad):
        self.flash, self.BLANK, self.bad = bytes(flash), blank, set(bad)

    def read(self, off, n):
        if any(off <= w < off + n for w in self.bad):
            raise OSError(5)
        return self.flash[off:off + n]

    def digest(self, off, n):
        try:
            data = self.read(off, n)
        except OSError:
            return False, None
        return data == bytes([self.BLANK]) * n, hashlib.sha256(data).digest()


def _soft_newest(monkeypatch, flash, blank, bad):
    monkeypatch.setattr(soft, "key_store", _Store(flash, blank, bad))
    try:
        newest, _ = soft._scan()
    except OSError:
        return -1
    return newest


@pytest.mark.parametrize("seed", range(40))
def test_the_record_found_is_the_one_soft_finds(kb, monkeypatch, seed):
    """Random areas, slot by slot from the top: blank, a record, one cut off before its check,
    one damaged, one with an unreadable word. C and openmv_se.soft find the same newest record
    (or none, or call the newest damaged) -- the C is the one the firmware ciphers by."""
    rng = random.Random(seed)
    blank = rng.choice((0xFF, 0x00))
    flash = bytearray([blank]) * SIZE
    bad = []
    for i in range(rng.randrange(0, 14)):
        off = SIZE - (i + 1) * SLOT
        kind = rng.choice(("record", "record", "cut", "damaged", "unreadable", "blank"))
        rec = bytearray(_record(rng.randbytes(32), keys=(rng.randbytes(32),), blank=blank))
        if kind == "cut":
            rec[7 * WORD:] = bytes([blank]) * WORD
        elif kind == "damaged":
            rec[rng.randrange(0, 7 * WORD)] ^= 1
        elif kind == "unreadable":
            bad.append(off + WORD * rng.randrange(0, 8))
        elif kind == "blank":
            continue
        flash[off:off + SLOT] = rec
    want = _soft_newest(monkeypatch, flash, blank, bad)
    r, word = kb.word6(flash, blank=blank, bad=bad)
    if want == -1:
        assert r == -1
    elif want is None:
        assert r == 0
    else:
        assert (r, word) == (1, bytes(flash[want + 6 * WORD:want + 7 * WORD]))


def test_every_line_of_the_flash_key_runs(tmp_path, monkeypatch):
    """The cases above, in one process tree, under gcov: each of flash_key.c's lines runs."""
    run = _build(tmp_path)
    test_the_binding_is_the_hosts(run)
    test_a_place_that_cannot_be_read_costs_only_itself(run)
    test_a_key_the_newest_record_binds_is_used_and_one_it_does_not_is_not(run)
    test_a_key_no_record_binds_is_used(run)
    test_a_damaged_or_unreadable_newest_record_is_no_keys_and_binds_nothing(run)
    test_a_record_cut_off_before_its_check_is_skipped(run)
    flash = bytearray(_area(key=K))
    flash[:5] = b"XXXXX"                                                # no whole place: no key
    flash[64:128] = _place(OTHER)[:48] + b"\x00" * 16                   # a key whose check fails
    assert run.read(flash) == ["none"]
    gcov = subprocess.run(["gcov", "-n", "flash_key.c"], cwd=tmp_path, capture_output=True, text=True)
    m = re.search(r"Lines executed:([\d.]+)% of \d+", gcov.stdout)
    assert m and m.group(1) == "100.00", gcov.stdout + gcov.stderr
