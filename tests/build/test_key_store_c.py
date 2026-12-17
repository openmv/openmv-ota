"""Host test for the key-store C module's checks (``device/key_store.c``).

The firmware build gives it a real flash backend per port; here ``OMV_KEY_STORE_HOST_TEST``
swaps that for a 4 KB buffer, so the part that decides what may be written -- whole flash
words, inside the area, onto blank flash only -- runs and is measured on the host.
"""

from __future__ import annotations

import re
import shutil
import subprocess

import pytest

from openmv_ota.build import firmware as fw

_HAVE_CC = bool(shutil.which("gcc") and shutil.which("gcov"))

_HARNESS_C = r"""
#include <stdint.h>
#include <stdio.h>
#include <string.h>

uint8_t omv_key_store_host_area[4096];
#define AREA omv_key_store_host_area
static int fail_program;
static uintptr_t bad_word = 1;                 /* a flash word whose ECC fails; 1 = none */

int omv_key_store_program(uintptr_t addr, const uint8_t *src, size_t len) {
    if (fail_program) return -1;
    memcpy((void *)addr, src, len);
    return 0;
}

int omv_key_store_copy(uint8_t *dst, uintptr_t addr, size_t len) {
    memcpy(dst, (const void *)addr, len);
    return (bad_word >= addr && bad_word < addr + len) ? -1 : 0;
}

extern int omv_key_store_write(size_t, const uint8_t *, size_t);
extern int omv_key_store_read(size_t, uint8_t *, size_t);
extern int omv_key_store_digest(size_t, size_t, uint8_t *, int *);
extern int omv_key_store_job(int, size_t, size_t, const uint8_t *, size_t, uint8_t *,
                             const uint8_t *, size_t);
extern void omv_key_store_wipe(void *, size_t);

/* ecdsa_verify.c, faked: each job notes the key it was handed; mbedtls refuses what it would */
static uint8_t seen[32];
static int sha_ok = 1;
int omv_ecdsa_sha256(const uint8_t *m, size_t n, uint8_t out[32]) {
    memset(out, 0, 32);
    for (size_t i = 0; i < n; i++) out[i % 32] ^= m[i];
    out[31] = (uint8_t)n;
    return sha_ok;
}
int omv_ecdsa_public_key(const uint8_t *k, size_t kl, uint8_t *pub, const uint8_t *e, size_t el) {
    memcpy(seen, k, 32); memset(pub, 0x04, 65); return kl == 32 && el > 0;
}
int omv_ecdsa_sign(const uint8_t *k, size_t kl, const uint8_t *d, size_t dl, uint8_t *sig,
                   const uint8_t *e, size_t el) {
    memcpy(seen, k, 32); memset(sig, 0x51, 64); return kl == 32 && dl == 32;
}
int omv_ecdh(const uint8_t *k, size_t kl, const uint8_t *p, size_t pl, uint8_t *z,
             const uint8_t *e, size_t el) {
    memcpy(seen, k, 32); memset(z, 0xEC, 32); return kl == 32 && pl == 65;
}

/* a record in the slot at ``off``: protection, key count, then key word i filled with ``fill + i`` */
static void record(size_t off, int prot, int n, int fill) {
    memset(AREA + off, 0xFF, 256);
    memcpy(AREA + off, "OMVK\x01", 5);
    AREA[off + 5] = (uint8_t)prot;
    AREA[off + 6] = (uint8_t)n;
    for (int i = 0; i < n && i < 5; i++) memset(AREA + off + 32 * (1 + i), fill + i, 32);
}

static int is(const uint8_t *b, int v, size_t n) {
    for (size_t i = 0; i < n; i++) if (b[i] != v) return 0;
    return 1;
}

int main(void) {
    uint8_t data[4096];
    memset(AREA, 0xFF, sizeof(AREA));
    memset(data, 0x5A, sizeof(data));
    printf("%d\n", omv_key_store_write(0, data, 0));      // nothing to write
    printf("%d\n", omv_key_store_write(16, data, 32));    // not on a flash word
    printf("%d\n", omv_key_store_write(0, data, 48));     // not whole flash words
    printf("%d\n", omv_key_store_write(4128, data, 32));  // starts past the area
    printf("%d\n", omv_key_store_write(4064, data, 64));  // runs past the area
    printf("%d\n", omv_key_store_write(0, data, 96));     // fine
    printf("%d\n", AREA[0] == 0x5A && AREA[95] == 0x5A && AREA[96] == 0xFF);
    printf("%d\n", omv_key_store_write(64, data, 64));    // over what's written: refused
    printf("%d\n", AREA[96] == 0xFF);                     // ...and nothing written
    fail_program = 1;
    printf("%d\n", omv_key_store_write(128, data, 32));   // the flash refuses
    fail_program = 0;
    uint8_t got[64];
    printf("%d\n", omv_key_store_read(0, got, 64));       // fine
    printf("%d\n", got[0] == 0x5A && got[63] == 0x5A);
    printf("%d\n", omv_key_store_read(4064, got, 64));    // runs past the area
    bad_word = (uintptr_t)AREA + 256;                      // a word whose ECC fails
    printf("%d\n", omv_key_store_read(256, got, 32));     // reads as EIO, not a crash
    printf("%d\n", omv_key_store_read(224, got, 32));     // its neighbour reads fine
    printf("%d\n", omv_key_store_write(256, data, 32));   // can't tell it's blank: EIO

    /* the record jobs: the key read where it lies, handed to the job, wiped */
    uint8_t out[65], dg[32] = { 0 }, peer[65] = { 0 }, ent[8] = { 1 }, sha[32];
    int blank = -1;
    bad_word = 1;
    memset(AREA, 0xFF, sizeof(AREA));
    record(0, 0, 2, 0x11);
    printf("%d\n", omv_key_store_job(0, 0, 0, NULL, 0, out, ent, 8));   // public key: key 0
    printf("%d\n", is(seen, 0x11, 32) && is(out, 0x04, 65));
    printf("%d\n", omv_key_store_job(1, 0, 1, dg, 32, out, ent, 8));    // sign: key 1
    printf("%d\n", is(seen, 0x12, 32) && is(out, 0x51, 64));
    printf("%d\n", omv_key_store_job(2, 0, 1, peer, 65, out, ent, 8));  // ecdh: key 1
    printf("%d\n", is(seen, 0x12, 32) && is(out, 0xEC, 32));
    printf("%d\n", omv_key_store_job(1, 0, 0, dg, 31, out, ent, 8));    // mbedtls refuses it
    printf("%d\n", omv_key_store_job(0, 0, 2, NULL, 0, out, ent, 8));   // no third key
    printf("%d\n", omv_key_store_job(0, 16, 0, NULL, 0, out, ent, 8));  // not a slot
    printf("%d\n", omv_key_store_job(0, 4096, 0, NULL, 0, out, ent, 8)); // past the area
    record(256, 0, 0, 0x21);
    printf("%d\n", omv_key_store_job(0, 256, 0, NULL, 0, out, ent, 8)); // a record of no keys
    record(256, 0, 6, 0x21);
    printf("%d\n", omv_key_store_job(0, 256, 0, NULL, 0, out, ent, 8)); // ...or of too many
    record(256, 1, 2, 0x21);
    printf("%d\n", omv_key_store_job(0, 256, 0, NULL, 0, out, ent, 8)); // sealed: not here
    bad_word = (uintptr_t)AREA + 512;
    printf("%d\n", omv_key_store_job(0, 512, 0, NULL, 0, out, ent, 8)); // its description: EIO
    record(768, 0, 2, 0x31);
    bad_word = (uintptr_t)AREA + 768 + 64;
    printf("%d\n", omv_key_store_job(0, 768, 1, NULL, 0, out, ent, 8)); // its key word: EIO

    /* the record check, hashed where it lies */
    bad_word = 1;
    printf("%d\n", omv_key_store_digest(1024, 224, sha, &blank));      // blank
    printf("%d %d\n", blank, sha[31]);
    printf("%d\n", omv_key_store_digest(0, 224, sha, &blank));         // a record
    printf("%d %d\n", blank, sha[0] == (0x4F ^ 0x11 ^ 0x12));
    printf("%d\n", omv_key_store_digest(0, 257, sha, &blank));         // more than a slot
    bad_word = (uintptr_t)AREA + 1024 + 32;
    printf("%d\n", omv_key_store_digest(1024, 224, sha, &blank));      // a word it can't read
    bad_word = 1;
    sha_ok = 0;
    printf("%d\n", omv_key_store_digest(1024, 224, sha, &blank));      // no SHA-256
    uint8_t w[40];
    memset(w, 0xAA, sizeof(w));
    omv_key_store_wipe(w, sizeof(w));
    printf("%d\n", is(w, 0, sizeof(w)));
    return 0;
}
"""


@pytest.mark.skipif(not _HAVE_CC, reason="needs gcc and gcov")
def test_key_store_writes_only_whole_words_onto_blank_flash_in_the_area(tmp_path):
    shutil.copy2(fw._KEY_STORE_C, tmp_path / "key_store.c")
    (tmp_path / "harness.c").write_text(_HARNESS_C)
    cflags = ["-DOMV_KEY_STORE_HOST_TEST",
              "-DOMV_KEY_AREA_ADDR=((uintptr_t)omv_key_store_host_area)",
              "--coverage", "-O0", "-Wall", "-Werror", "-include", "stdint.h"]
    subprocess.run(["gcc", *cflags, "-c", "key_store.c", "-o", "key_store.o"],
                   cwd=tmp_path, check=True)
    subprocess.run(["gcc", "-O0", "-c", "harness.c", "-o", "harness.o"], cwd=tmp_path, check=True)
    subprocess.run(["gcc", "--coverage", "key_store.o", "harness.o", "-o", "harness"],
                   cwd=tmp_path, check=True)
    out = subprocess.run([str(tmp_path / "harness")], capture_output=True, text=True,
                         check=True).stdout.split()
    assert out == ["-22", "-22", "-22", "-22", "-22", "0", "1", "-17", "1", "-5",
                   "0", "1", "-22", "-5", "0", "-5",
                   # the record jobs
                   "0", "1", "0", "1", "0", "1", "-22", "-22", "-22", "-22", "-22", "-22",
                   "-22", "-5", "-5",
                   # the record check
                   "0", "1", "224", "0", "0", "1", "-22", "-5", "-5",
                   # the wipe
                   "1"]

    gcov = subprocess.run(["gcov", "-n", "key_store.c"], cwd=tmp_path,
                          capture_output=True, text=True)
    m = re.search(r"Lines executed:([\d.]+)% of \d+", gcov.stdout)
    assert m and m.group(1) == "100.00", gcov.stdout + gcov.stderr


def test_key_store_needs_its_area_defined(tmp_path):
    """Built without the address the firmware build adds, it refuses to compile at all."""
    if not shutil.which("gcc"):
        pytest.skip("needs gcc")
    shutil.copy2(fw._KEY_STORE_C, tmp_path / "key_store.c")
    r = subprocess.run(["gcc", "-DOMV_KEY_STORE_HOST_TEST", "-c", "key_store.c"],
                       cwd=tmp_path, capture_output=True, text=True)
    assert r.returncode != 0 and "OMV_KEY_AREA_ADDR not defined" in r.stderr
