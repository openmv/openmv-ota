"""The bootloader's check of the boot stub (stub/common/boot_verify.c), compiled for the host and
run on stub sectors the host seals (openmv_ota.ota.stub_footer): on a chip with a secure boot
key, what the bootloader runs and what sends it to DFU instead.

Skipped without gcc.
"""
from __future__ import annotations

import binascii
import re
import shutil
import struct
import subprocess
import types

import pytest

from openmv_ota.build import stub as stub_mod
from openmv_ota.ota import certificate as C
from openmv_ota.ota import keys, sign
from openmv_ota.ota import stub_footer as F
from tests import trust

pytestmark = pytest.mark.skipif(not shutil.which("gcc"), reason="needs gcc to compile boot_verify.c")

COMMON = stub_mod.STUB_DIR / "common"
LIB = stub_mod.STUB_DIR / "lib"
PRODUCT_ID = 0x1234
SECTOR = 0x4000

# A board as far as boot_verify.c reads one on the host: nothing (the target section needs
# STUB_BOOT_MAGIC_ADDR, which only a real board's config has).
_CONFIG_H = "#define STUB_FLASH_ORIGIN 0x08000000\n#define STUB_FLASH_LENGTH 0x4000\n"

_HARNESS_C = r"""
#include <stdio.h>
#include <stdlib.h>
#include "stub.h"

bool omv_ota_stub_ok(const uint8_t *sector, uint32_t sector_size, uint32_t min_stub, const char **why);

// <sector file> <min stub>: prints "ok" or the check the sector fails
int main(int argc, char **argv) {
    static uint8_t sector[0x10000];
    if (argc != 3) return 2;
    FILE *f = fopen(argv[1], "rb");
    if (!f) return 1;
    size_t n = fread(sector, 1, sizeof sector, f);
    fclose(f);
    const char *why = "unset";
    bool ok = omv_ota_stub_ok(sector, (uint32_t) n, (uint32_t) strtoul(argv[2], NULL, 0), &why);
    printf("%s\n", ok ? (why == NULL ? "ok" : "ok-with-reason") : (why ? why : "no-reason"));
    return 0;
}
"""


class _Signer:
    def __init__(self, *, kind=C.KIND_FACTORY, root_priv=trust.ROOT_PRIV, epoch=0):
        self.priv = keys.generate_private_key(trust.SPEC)
        self.key_id = C.key_id_of(trust.pub_bytes(self.priv))
        self.certificate = trust.certificate(self.priv, kind=kind, root_priv=root_priv, epoch=epoch)

    def sign(self, region):
        return sign.sign_region(self.priv, region, trust.SPEC)


def _check_with(d, product_id):
    """Build the check for ``product_id`` into ``d``: the callable runs it on a sector."""
    (d / "stub_config.h").write_text(_CONFIG_H)
    (d / "stub_keys.h").write_text(stub_mod.stub_keys_header(trust.root_keys(), product_id, 3))
    (d / "harness.c").write_text(_HARNESS_C)
    exe = d / "check"
    # As test_stub_verify_c: section names compiled out, p256-m's portable C on any host.
    subprocess.run(["gcc", "-O1", "-Wall", "-Werror", "-Dsection(x)=aligned(32)",
                    "-U__ARM_ARCH_PROFILE",
                    "-I", str(d), "-I", str(COMMON), "-I", str(LIB / "sha256"),
                    "-I", str(LIB / "p256-m"),
                    str(d / "harness.c"), str(COMMON / "boot_verify.c"),
                    str(LIB / "sha256" / "sha256.c"), str(LIB / "p256-m" / "p256-m.c"),
                    "-o", str(exe)], check=True)

    def check(sector, min_stub=1):
        (d / "sector.bin").write_bytes(sector)
        return subprocess.run([str(exe), str(d / "sector.bin"), str(min_stub)],
                              check=True, capture_output=True, text=True).stdout.strip()
    return check


@pytest.fixture(scope="module")
def check(tmp_path_factory):
    return _check_with(tmp_path_factory.mktemp("bootcheck"), PRODUCT_ID)


def _sealed(code=b"\x00\xbf" * 600, *, signer=None, stub_version=None, product_id=PRODUCT_ID):
    signer = signer or _Signer()
    stub_version = stub_mod.stub_version() if stub_version is None else stub_version
    return F.seal(code, SECTOR, stub_version=stub_version, product_id=product_id,
                  certificate=signer.certificate, signer=signer)


def _refooter(sector, edit):
    """``sector`` with its footer edited by ``edit(bytearray)`` and its crc made good again, so
    the check under test is the one after the crc."""
    foot = bytearray(sector[-F.SIZE:])
    edit(foot)
    struct.pack_into("<I", foot, F._CRC_OFFSET,
                     binascii.crc32(bytes(foot[:F._CRC_OFFSET])) & 0xFFFFFFFF)
    return sector[:-F.SIZE] + bytes(foot)


def test_a_stub_sealed_under_the_roots_runs(check):
    sector = _sealed()
    assert F.verify(sector, trust.ROOTS)[0]                      # the host agrees
    assert check(sector) == "ok"
    assert check(_sealed(stub_version=5), min_stub=5) == "ok"


def test_changed_code_is_refused(check):
    sector = bytearray(_sealed())
    sector[100] ^= 1
    assert check(bytes(sector)) == "hash"
    # ...and a byte in the pad after the code is not code: the hash covers what the footer names
    sector = bytearray(_sealed())
    sector[-F.SIZE - 1] ^= 1
    assert check(bytes(sector)) == "ok"


# The stub pin and the lock floor's epoch (lockfloor.h), on the host: the lock area is a
# buffer the harness's port_boot_read serves, an entry of it unreadable where the mask says.
_PIN_CONFIG_H = _CONFIG_H + """#define STUB_LOCK_FLOOR_ADDR 0x10000000
#define STUB_BOOT_READ_PORT 1
"""

_PIN_HARNESS_C = r"""
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "stub.h"
#include "port.h"
#include "lockfloor.h"

bool omv_ota_stub_ok(const uint8_t *sector, uint32_t sector_size, uint32_t min_stub, const char **why);

static uint8_t area[LOCK_AREA_SIZE];
static unsigned unreadable;             // bit i: floor entry i; bit 8 + i: pin entry i

int port_boot_read(uint32_t addr, uint8_t *buf, uint32_t len) {
    uint32_t off = addr - STUB_LOCK_FLOOR_ADDR;
    if (off > sizeof area || len > sizeof area - off) return 2;
    unsigned bit = off < LOCK_PIN_OFFSET ? off / LOCK_FLOOR_ENTRY
                                         : 8 + (off - LOCK_PIN_OFFSET) / LOCK_PIN_ENTRY;
    if (unreadable & (1U << bit)) return -1;
    memcpy(buf, area + off, len);
    return 0;
}

// <sector file> <lock area file> <unreadable mask>: "ok" or the check the sector fails
int main(int argc, char **argv) {
    static uint8_t sector[0x10000];
    if (argc != 4) return 2;
    FILE *f = fopen(argv[1], "rb");
    if (!f) return 1;
    size_t n = fread(sector, 1, sizeof sector, f);
    fclose(f);
    f = fopen(argv[2], "rb");
    if (!f || fread(area, 1, sizeof area, f) != sizeof area) return 1;
    fclose(f);
    unreadable = (unsigned) strtoul(argv[3], NULL, 0);
    const char *why = "unset";
    bool ok = omv_ota_stub_ok(sector, (uint32_t) n, 1, &why);
    printf("%s\n", ok ? "ok" : why);
    return 0;
}
"""


def _floor_entry(key, epoch):
    """A lock floor entry (lockfloor.h)."""
    return (b"OMVF" + struct.pack("<QQII", key, key ^ (2**64 - 1), epoch, epoch ^ (2**32 - 1))
            + bytes(4))


def _pin_entry(sector):
    """The stub pin entry for ``sector``'s stub (lockfloor.h): its footer's code hash."""
    h = sector[-F.SIZE + 32:-F.SIZE + 56]
    return b"OMVP" + h + bytes(4) + bytes(b ^ 0xFF for b in h) + bytes(8)


def _lock_area(floors=(), pins=()):
    fl, pn = b"".join(floors), b"".join(pins)
    return fl + b"\xff" * (256 - len(fl)) + pn + b"\xff" * (256 - len(pn))


@pytest.fixture(scope="module")
def pinned(tmp_path_factory):
    d = tmp_path_factory.mktemp("stubpin")
    (d / "stub_config.h").write_text(_PIN_CONFIG_H)
    (d / "stub_keys.h").write_text(stub_mod.stub_keys_header(trust.root_keys(), PRODUCT_ID, 3))
    (d / "harness.c").write_text(_PIN_HARNESS_C)
    exe = d / "pinned"
    subprocess.run(["gcc", "-O1", "-Wall", "-Werror", "-Dsection(x)=aligned(32)",
                    "-U__ARM_ARCH_PROFILE",
                    "-I", str(d), "-I", str(COMMON), "-I", str(LIB / "sha256"),
                    "-I", str(LIB / "p256-m"),
                    str(d / "harness.c"), str(COMMON / "boot_verify.c"), str(COMMON / "lockfloor.c"),
                    str(LIB / "sha256" / "sha256.c"), str(LIB / "p256-m" / "p256-m.c"),
                    "-o", str(exe)], check=True)

    def run(sector, area, unreadable=0):
        (d / "sector.bin").write_bytes(sector)
        (d / "area.bin").write_bytes(area)
        return subprocess.run([str(exe), str(d / "sector.bin"), str(d / "area.bin"), str(unreadable)],
                              check=True, capture_output=True, text=True).stdout.strip()
    return run


@pytest.fixture(scope="module")
def stubs():
    """The camera's own stub, sealed at epoch 1 before a factory key was retired; another one a
    retired key sealed since, at the same epoch; and one sealed at the project's epoch now, 2."""
    return types.SimpleNamespace(
        own=_sealed(signer=_Signer(epoch=1)),
        rogue=_sealed(code=b"\x01\xbf" * 600, signer=_Signer(epoch=1)),
        current=_sealed(code=b"\x02\xbf" * 600, signer=_Signer(epoch=2)))


def test_with_no_floor_and_no_pin_any_sealed_stub_runs(pinned, stubs):
    assert pinned(stubs.own, _lock_area()) == "ok"
    assert pinned(stubs.rogue, _lock_area()) == "ok"


def test_the_pinned_stub_runs_below_the_floor_and_no_other_does(pinned, stubs):
    """The factory key that sealed the camera's stub is retired (the lock floor's epoch is 2):
    the camera's own stub, pinned, still runs; another one that key sealed does not; one sealed
    at the project's epoch now does."""
    area = _lock_area(floors=[_floor_entry(5 << 24, 2)], pins=[_pin_entry(stubs.own)])
    assert pinned(stubs.own, area) == "ok"
    assert pinned(stubs.rogue, area) == "stub-epoch"
    assert pinned(stubs.current, area) == "ok"


def test_an_unpinned_stub_is_held_to_the_floors_epoch(pinned, stubs):
    area = _lock_area(floors=[_floor_entry(5 << 24, 1), _floor_entry(6 << 24, 2)])
    assert pinned(stubs.own, area) == "stub-epoch"
    assert pinned(stubs.current, area) == "ok"
    assert pinned(stubs.own, _lock_area(floors=[_floor_entry(5 << 24, 1)])) == "ok"   # at it: runs


def test_the_last_pin_is_the_one_that_counts(pinned, stubs):
    area = _lock_area(floors=[_floor_entry(5 << 24, 2)],
                      pins=[_pin_entry(stubs.own), _pin_entry(stubs.current)])
    assert pinned(stubs.current, area) == "ok"
    assert pinned(stubs.own, area) == "stub-epoch"      # replaced at a desk: no way back for it


def test_a_pin_torn_or_unreadable_pins_nothing(pinned, stubs):
    floor = [_floor_entry(5 << 24, 2)]
    torn = _pin_entry(stubs.own)[:32] + b"\xff" * 32
    assert pinned(stubs.own, _lock_area(floors=floor, pins=[torn])) == "stub-epoch"
    area = _lock_area(floors=floor, pins=[_pin_entry(stubs.own)])
    assert pinned(stubs.own, area, unreadable=1 << 8) == "stub-epoch"


def test_a_floor_entry_that_cannot_be_read_is_none_as_in_the_stub(pinned, stubs):
    area = _lock_area(floors=[_floor_entry(5 << 24, 1), _floor_entry(6 << 24, 2)])
    assert pinned(stubs.own, area, unreadable=0b10) == "ok"


def test_the_pin_is_asked_only_of_a_stub_that_passed_everything_else(pinned, stubs):
    sector = bytearray(stubs.own)
    sector[100] ^= 1
    area = _lock_area(floors=[_floor_entry(5 << 24, 2)], pins=[_pin_entry(stubs.own)])
    assert pinned(bytes(sector), area) == "hash"


def test_a_damaged_or_foreign_footer_is_refused(check):
    sector = _sealed()
    foot = bytearray(sector[-F.SIZE:])
    foot[40] ^= 1
    assert check(sector[:-F.SIZE] + bytes(foot)) == "crc"
    assert check(_refooter(sector, lambda f: f.__setitem__(slice(0, 4), b"OMVX"))) == "footer"
    assert check(_refooter(sector, lambda f: struct.pack_into("<I", f, 4, 2))) == "footer"
    assert check(_refooter(sector, lambda f: struct.pack_into("<Q", f, 24, 1))) == "footer"
    assert check(b"\xff" * SECTOR) == "footer"                   # an erased sector
    assert check(b"\x00" * 100) == "sector"                      # shorter than a footer


def test_the_signed_fields_cannot_be_edited(check):
    sector = _sealed()
    # image size, stub version, product id: each is under the signature
    for off, fmt, value in ((8, "<I", 100), (12, "<I", 9), (16, "<Q", 0)):
        assert check(_refooter(sector, lambda f, fmt=fmt, off=off, value=value:
                               struct.pack_into(fmt, f, off, value))) == "sig"


def test_only_a_factory_key_from_the_roots_seals_a_stub(check):
    assert check(_sealed(signer=_Signer(kind=C.KIND_OTA))) == "cert"
    assert check(_sealed(signer=_Signer(kind=C.KIND_DESK))) == "cert"
    other_root = keys.generate_private_key(trust.SPEC)
    assert check(_sealed(signer=_Signer(root_priv=other_root))) == "cert-sig"
    # a root id past the baked roots
    sector = _sealed()
    assert check(_refooter(sector, lambda f: struct.pack_into("<I", f, 64 + 12, 1))) == "root"
    # a key the certificate does not name signed the footer
    signer, impostor = _Signer(), _Signer()
    impostor.certificate = signer.certificate
    assert check(_sealed(signer=impostor)) == "sig"


def test_another_product_or_an_older_stub_is_refused(check):
    assert check(_sealed(product_id=PRODUCT_ID + 1)) == "product"
    assert check(_sealed(stub_version=1), min_stub=2) == "stub-version"


def test_a_platform_bootloader_runs_any_product_of_its_roots(tmp_path):
    """Product id 0 bakes no cross-flash guard, as in the stub."""
    check = _check_with(tmp_path, 0)
    assert check(_sealed(product_id=PRODUCT_ID)) == "ok"
    assert check(_sealed(product_id=0)) == "ok"


def test_a_footer_naming_more_code_than_the_sector_holds_is_refused(check):
    """Sealed honestly by a key it trusts, for a bigger sector: the check is bounded by the sector
    it reads, not by what the footer claims."""
    signer = _Signer()
    big = F.seal(b"\x00" * (SECTOR - F.SIZE), SECTOR * 2, stub_version=1, product_id=PRODUCT_ID,
                 certificate=signer.certificate, signer=signer)
    assert check(big[:SECTOR - F.SIZE] + big[-F.SIZE:]) == "ok"     # fits: same bytes, same hash
    bigger = F.seal(b"\x00" * SECTOR, SECTOR * 2, stub_version=1, product_id=PRODUCT_ID,
                    certificate=signer.certificate, signer=signer)
    assert check(bigger[:SECTOR - F.SIZE] + bigger[-F.SIZE:]) == "size"


def test_the_layout_matches_the_python_footer():
    text = (COMMON / "boot_verify.c").read_text()
    assert "#define FOOTER_SIZE         (%d)" % F.SIZE in text
    assert "(0x%08XU)" % struct.unpack("<I", F.MAGIC)[0] in text
    assert "#define FOOTER_VERSION      (%d)" % F.VERSION in text
    assert F.SIGNED_SIZE == 224 and F._CRC_OFFSET == 288


def test_the_stub_configs_name_their_bootloaders_dfu_request():
    assert stub_mod.boot_magic("OPENMV_N6") == (0x3401FFFC, 0xB00710AD)
    assert stub_mod.boot_magic("OPENMV4P") == (0x2001FFFC, 0xB00710AD)
    assert stub_mod.boot_magic("OPENMVPT") == (0x2001FFFC, 0xB00710AD)
    assert stub_mod.boot_magic("ARDUINO_GIGA") is None          # Arduino's bootloader: no check
    assert stub_mod.boot_magic("NO_SUCH_BOARD") is None


# The H743's gate (stub/ports/stm32/secure_gate.c), on the host: readout protection, read from
# the option status register, which here is a host variable.
_H7_HAL_H = r"""
#include <stdint.h>
#define STM32H7
typedef struct { volatile uint32_t OPTSR_CUR; } FLASH_TypeDef;
extern FLASH_TypeDef host_flash;
#define FLASH (&host_flash)
#define FLASH_OPTSR_RDP_Pos (8U)
#define FLASH_OPTSR_RDP_Msk (0xFFUL << FLASH_OPTSR_RDP_Pos)
"""

_H7_HARNESS_C = r"""
#include <stdio.h>
#include <stdlib.h>
#include "stub.h"
#include "port.h"
#include "h7_hal.h"

FLASH_TypeDef host_flash;
// <OPTSR_CUR> -> "<closed> <secure boot>"
int main(int argc, char **argv) {
    if (argc != 2) return 2;
    host_flash.OPTSR_CUR = (uint32_t) strtoul(argv[1], NULL, 0);
    port_boot_note();
    port_debug_open();
    printf("%d %d\n", port_secure_closed(), port_secure_boot());
    return 0;
}
"""


@pytest.fixture(scope="module")
def h7_gate(tmp_path_factory):
    d = tmp_path_factory.mktemp("h7gate")
    (d / "stub_config.h").write_text(_CONFIG_H + "#define STUB_SECURE_BOOT_FUSES 1\n")
    (d / "stub_keys.h").write_text(stub_mod.stub_keys_header(trust.root_keys(), PRODUCT_ID, 3))
    (d / "h7_hal.h").write_text(_H7_HAL_H)
    (d / "harness.c").write_text(_H7_HARNESS_C)
    exe = d / "gate"
    subprocess.run(["gcc", "-O1", "-Wall", "-Werror", "-I", str(d), "-I", str(COMMON),
                    "-DSTM32_HAL_H=\"h7_hal.h\"", str(d / "harness.c"),
                    str(stub_mod.STUB_DIR / "ports" / "stm32" / "secure_gate.c"), "-o", str(exe)],
                   check=True)
    return lambda optsr: subprocess.run([str(exe), str(optsr)], check=True, capture_output=True,
                                        text=True).stdout.split()


@pytest.mark.parametrize("optsr, closed", [
    (0x0B86AAF0, "0"),      # level 0 (the Portenta's factory word, as read off the bench)
    (0x0B86BBF0, "1"),      # level 1, as `flash lockdown --step close` sets it
    (0x0B8600F0, "1"),      # ...or any other value but 0xAA and 0xCC
    (0x0B86CCF0, "1"),      # level 2
    (0xFFFFAAFF, "0"),      # the rest of the word is not the gate
])
def test_the_h7_gate_is_readout_protection(h7_gate, optsr, closed):
    assert h7_gate(optsr) == [closed, closed]


_F4_HAL_H = r"""
#include <stdint.h>
#define STM32F4
typedef struct { volatile uint32_t OPTCR; } FLASH_TypeDef;
extern FLASH_TypeDef host_flash;
#define FLASH (&host_flash)
#define FLASH_OPTCR_RDP_Pos (8U)
#define FLASH_OPTCR_RDP_Msk (0xFFUL << FLASH_OPTCR_RDP_Pos)
"""


@pytest.mark.parametrize("optcr, closed", [
    (0x0FFFAAED, "0"),      # level 0, as an F427 resets
    (0x0FFFBBED, "1"),      # level 1, as `flash lockdown --step close` writes it
    (0x0FFFCCED, "1"),      # level 2
])
def test_the_f4_gate_is_readout_protection_in_optcr(tmp_path, optcr, closed):
    (tmp_path / "stub_config.h").write_text(_CONFIG_H + "#define STUB_SECURE_BOOT_FUSES 1\n")
    (tmp_path / "stub_keys.h").write_text(stub_mod.stub_keys_header(trust.root_keys(), PRODUCT_ID, 3))
    (tmp_path / "h7_hal.h").write_text(_F4_HAL_H)          # the harness's name for the HAL
    (tmp_path / "harness.c").write_text(_H7_HARNESS_C.replace("OPTSR_CUR", "OPTCR"))
    exe = tmp_path / "gate"
    subprocess.run(["gcc", "-O1", "-Wall", "-Werror", "-I", str(tmp_path), "-I", str(COMMON),
                    "-DSTM32_HAL_H=\"h7_hal.h\"", str(tmp_path / "harness.c"),
                    str(stub_mod.STUB_DIR / "ports" / "stm32" / "secure_gate.c"), "-o", str(exe)],
                   check=True)
    out = subprocess.run([str(exe), str(optcr)], check=True, capture_output=True, text=True)
    assert out.stdout.split() == [closed, closed]


# The M4's bootloader DFU gate (common/boot_gate.c): TinyUSB's two callbacks, the bootloader's own
# behind them, and the gate a flag.
_GATE_HARNESS_C = r"""
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "port.h"

static int g_closed, g_status = -1;
bool port_secure_boot(void) { return g_closed; }
void tud_dfu_finish_flashing(uint8_t status) { g_status = status; }
void omv_ota_tree_download(uint8_t itf, uint16_t block, uint8_t const *buf, uint16_t size) {
    printf("write block=%d size=%d\n", block, size);
}
uint16_t omv_ota_tree_upload(uint8_t itf, uint16_t block, uint8_t *buf, uint16_t size) {
    printf("read block=%d\n", block);
    return size;
}
void tud_dfu_download_cb(uint8_t itf, uint16_t block, uint8_t const *buf, uint16_t size);
uint16_t tud_dfu_upload_cb(uint8_t itf, uint16_t block, uint8_t *buf, uint16_t size);

// <closed>: one download block and one upload block, into a buffer that holds an earlier block
// (0xA5s) -> what the bootloader saw, the download's status ("-1": the bootloader's own to
// give), then the upload's length and the buffer's first five bytes
int main(int argc, char **argv) {
    uint8_t data[64];
    if (argc != 2) return 2;
    memset(data, 0xA5, sizeof data);
    g_closed = atoi(argv[1]);
    tud_dfu_download_cb(0, 3, data, sizeof data);
    printf("%d\n", g_status);
    int sent = tud_dfu_upload_cb(0, 4, data, sizeof data);
    printf("%d %02x%02x%02x%02x %02x\n", sent, data[0], data[1], data[2], data[3], data[4]);
    return 0;
}
"""


def test_a_closed_m4_bootloader_takes_and_gives_nothing_over_dfu(tmp_path):
    (tmp_path / "stub_config.h").write_text("#define STUB_SECURE_BOOT_FUSES 1\n")
    (tmp_path / "harness.c").write_text(_GATE_HARNESS_C)
    exe = tmp_path / "gate"
    subprocess.run(["gcc", "-O1", "-Wall", "-Werror", "-Wno-unused-parameter", "-I", str(tmp_path),
                    "-I", str(COMMON), str(tmp_path / "harness.c"), str(COMMON / "boot_gate.c"),
                    "-o", str(exe)], check=True)

    def dfu(closed):
        return subprocess.run([str(exe), str(closed)], check=True, capture_output=True,
                              text=True).stdout.splitlines()
    assert dfu(0) == ["write block=3 size=64", "-1", "read block=4", "64 a5a5a5a5 a5"]  # open
    # closed: errWRITE, the flash untouched, and an upload of a short frame of zeros -- the end
    # of an empty partition -- with the earlier block's bytes not sent
    assert dfu(1) == ["3", "4 00000000 a5"]


def test_the_m4_stub_config_says_its_bootloader_gates_dfu():
    assert stub_mod.boot_gate("OPENMV2")
    assert not stub_mod.boot_gate("OPENMV4P") and not stub_mod.boot_gate("NO_SUCH_BOARD")
    assert stub_mod.boot_magic("OPENMV2") is None                 # nothing to check: no stub


# A DFU upload, on the host: the harness is the bootloader's own answer and the gate.
_UPLOAD_HARNESS_C = r"""
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "stub.h"

static int g_closed;
bool port_secure_boot(void) { return g_closed; }
void port_boot_note(void) { }
uint16_t tud_dfu_upload_cb(uint8_t alt, uint16_t block, uint8_t *data, uint16_t length);
uint16_t omv_ota_tree_upload(uint8_t alt, uint16_t block, uint8_t *data, uint16_t length) {
    printf("read alt=%d block=%d length=%d\n", alt, block, length);
    data[0] = 0x5A;
    return length;
}

// <closed> [<length>]: one upload (64 bytes) into a buffer that holds an earlier block (0xA5s)
// -> the bootloader's read of it, if any, then "<sent> <first five bytes>"
int main(int argc, char **argv) {
    uint8_t data[64];
    if (argc != 2 && argc != 3) return 2;
    memset(data, 0xA5, sizeof data);
    g_closed = atoi(argv[1]);
    int sent = tud_dfu_upload_cb(2, 7, data, argc == 3 ? atoi(argv[2]) : (int) sizeof data);
    printf("%d %02x%02x%02x%02x %02x\n", sent, data[0], data[1], data[2], data[3], data[4]);
    return 0;
}
"""


def test_a_closed_bootloader_reads_nothing_back_over_dfu(tmp_path):
    (tmp_path / "stub_config.h").write_text(
        _CONFIG_H + "#define STUB_SECURE_BOOT_FUSES 1\n#define STUB_BOOT_MAGIC_ADDR 0x20000000\n"
        "#define STUB_BOOT_MAGIC_VALUE 1\n")
    (tmp_path / "stub_keys.h").write_text(stub_mod.stub_keys_header(trust.root_keys(), PRODUCT_ID, 3))
    (tmp_path / "harness.c").write_text(_UPLOAD_HARNESS_C)
    # boot_verify.c's own jump is ARM code the host cannot assemble: left out, the rest as built
    text = (COMMON / "boot_verify.c").read_text()
    start = text.index("uint32_t omv_ota_boot_check(void) {")
    end = text.index("\n}\n", start) + 3
    (tmp_path / "check.c").write_text(text[:start] + text[end:])
    exe = tmp_path / "upload"
    subprocess.run(["gcc", "-O1", "-Wall", "-Werror", "-Dsection(x)=aligned(32)",
                    "-U__ARM_ARCH_PROFILE", "-I", str(tmp_path), "-I", str(COMMON),
                    "-I", str(LIB / "sha256"), "-I", str(LIB / "p256-m"),
                    str(tmp_path / "harness.c"), str(tmp_path / "check.c"),
                    str(LIB / "sha256" / "sha256.c"), str(LIB / "p256-m" / "p256-m.c"),
                    "-o", str(exe)], check=True)

    def upload(closed, *length):
        return subprocess.run([str(exe), str(closed), *length], check=True, capture_output=True,
                              text=True).stdout
    assert upload(0) == "read alt=2 block=7 length=64\n64 5aa5a5a5 a5\n"   # open: the bootloader answers
    # closed: it is not even asked, and the host gets a short frame of zeros, not an empty one
    # (an empty control IN wedges the AE3's USB driver), with the earlier block's bytes not sent
    assert upload(1) == "4 00000000 a5\n"
    assert upload(1, "2") == "2 0000a5a5 a5\n"                      # never past what the host asked
    assert upload(1, "0") == "0 a5a5a5a5 a5\n"


# The i.MX RT bootloader's hooks (STUB_BOOT_SBL), on the host: the stub's sector is a buffer
# the harness fills, the gate a flag it sets, and the flash map the RT1060's.
def _rt_define(name):
    """A number the RT1060's stub config defines."""
    text = (stub_mod.STUB_DIR / "boards" / "OPENMV_RT1060" / "stub_config.h").read_text()
    return int(re.search(r"(?m)^#define %s\s+(0x[0-9A-Fa-f]+)" % name, text).group(1), 16)


RT_FLOOR, RT_BLOCK = _rt_define("STUB_LOCK_FLOOR_ADDR"), _rt_define("STUB_FLASH_BLOCK")

_SBL_CONFIG_H = r"""
#include <stdint.h>
extern uint8_t host_flash[];
#define STUB_BOOT_SBL               1
#define STUB_SBL_CONFIG_ADDR        0x2000
#define STUB_SECURE_BOOT_FUSES      1
#define STUB_FLASH_ORIGIN           ((uintptr_t) host_flash)
#define STUB_FLASH_LENGTH           0x4000
#define STUB_FLASH_HEAD_OFFSET      0x2000
#define STUB_XIP_BASE               0x60000000
#define STUB_FLASH_SIZE             0x01000000
#define STUB_FLASH_BLOCK            0x%X
#define STUB_LOCK_FLOOR_ADDR        0x%X
#define STUB_BOOT_READ_PORT         1
""" % (RT_BLOCK, RT_FLOOR)

_SBL_HARNESS_C = r"""
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "stub.h"

uint8_t host_flash[0x4000];
static int g_closed, g_notes;
bool port_secure_boot(void) { return g_closed; }
void port_boot_note(void) { g_notes++; }
int port_boot_read(uint32_t addr, uint8_t *buf, uint32_t len) {   // the lock area: untouched
    memset(buf, 0xFF, len);
    return 0;
}
bool omv_sbl_app_ok(uint32_t applicationAddress);
bool omv_sbl_command_allowed(const uint8_t *packet, uint32_t packetLength);

// app <closed> <sector file>                 -> run | stay
// cmd <closed> <hex packet>                  -> allowed | refused
int main(int argc, char **argv) {
    if (argc != 4) return 2;
    g_closed = atoi(argv[2]);
    if (!strcmp(argv[1], "app")) {
        FILE *f = fopen(argv[3], "rb");
        if (!f) return 1;
        memset(host_flash, 0xFF, sizeof host_flash);
        size_t got = fread(host_flash, 1, sizeof host_flash, f);
        fclose(f);
        if (got == 0) return 1;
        bool ok = omv_sbl_app_ok(0x60042000);
        printf("%s notes=%d\n", ok ? "run" : "stay", g_notes);
        return 0;
    }
    uint8_t packet[64];
    size_t n = strlen(argv[3]) / 2;
    for (size_t i = 0; i < n && i < sizeof packet; i++) {
        sscanf(argv[3] + 2 * i, "%2hhx", &packet[i]);
    }
    printf("%s\n", omv_sbl_command_allowed(packet, (uint32_t) n) ? "allowed" : "refused");
    return 0;
}
"""


@pytest.fixture(scope="module")
def sbl(tmp_path_factory):
    d = tmp_path_factory.mktemp("sblcheck")
    (d / "stub_config.h").write_text(_SBL_CONFIG_H)
    (d / "stub_keys.h").write_text(stub_mod.stub_keys_header(trust.root_keys(), PRODUCT_ID, 3))
    (d / "harness.c").write_text(_SBL_HARNESS_C)
    exe = d / "sbl"
    subprocess.run(["gcc", "-O1", "-Wall", "-Werror", "-Dsection(x)=aligned(32)",
                    "-U__ARM_ARCH_PROFILE",
                    "-I", str(d), "-I", str(COMMON), "-I", str(LIB / "sha256"),
                    "-I", str(LIB / "p256-m"),
                    str(d / "harness.c"), str(COMMON / "boot_verify.c"), str(COMMON / "lockfloor.c"),
                    str(LIB / "sha256" / "sha256.c"), str(LIB / "p256-m" / "p256-m.c"),
                    "-o", str(exe)], check=True)

    def run(*args):
        return subprocess.run([str(exe), *map(str, args)], check=True, capture_output=True,
                              text=True).stdout.strip()

    def app(sector, closed=True):
        (d / "sector.bin").write_bytes(sector)
        verdict, notes = run("app", int(closed), d / "sector.bin").split()
        assert notes == "notes=1"                      # HAB's verdict kept, open chip or closed
        return verdict

    def cmd(tag, *params, closed=True, count=None):
        n = len(params) if count is None else count
        packet = struct.pack("<BBBB", tag, 0, 0, n) + b"".join(struct.pack("<I", p) for p in params)
        return run("cmd", int(closed), packet.hex() or "00")
    return types.SimpleNamespace(app=app, cmd=cmd, run=run, dir=d)


def test_the_rt_bootloader_runs_a_sealed_stub_whose_vectors_the_hash_covers(sbl):
    code = b"\x00\xbf" * 0x1100                                    # past +0x2000: vectors hashed
    assert sbl.app(_sealed(code)) == "run"
    assert sbl.app(_sealed(b"\x00\xbf" * 0x800)) == "stay"         # ends before the vectors
    sector = bytearray(_sealed(code))
    sector[0x2004] ^= 1                                            # a changed entry point
    assert sbl.app(bytes(sector)) == "stay"
    assert sbl.app(_sealed(code, signer=_Signer(root_priv=keys.generate_private_key(trust.SPEC)))) == "stay"


def test_a_bootloader_built_now_runs_no_stub_from_before_the_h7_gate(sbl):
    """Version-1 stubs sealed for the H7 Plus treat every chip as open and boot whatever DFU
    wrote: on a chip locked since, a firmware of the holder's that reads the keys out. Version-2
    stubs keep no lock floor on the RT1062 (nor pin themselves anywhere): written back, they let
    a release from before the lockdown install. A bootloader that checks the stub is built with
    STUB_VERSION as its floor (3 and up), so it runs neither, sealed by the project's own factory
    key or not."""
    code = b"\x00\xbf" * 0x1100
    assert stub_mod.stub_version() >= 3
    assert sbl.app(_sealed(code, stub_version=1)) == "stay"
    assert sbl.app(_sealed(code, stub_version=2)) == "stay"
    assert sbl.app(_sealed(code)) == "run"


def test_the_rt_bootloader_runs_anything_on_an_open_chip(sbl):
    assert sbl.app(b"\xff" * SECTOR, closed=False) == "run"
    assert sbl.cmd(0x09, 0x20000000, closed=False) == "allowed"     # execute
    assert sbl.cmd(0x0E, 0x06, 4, 0x10, closed=False) == "allowed"  # efuse-program-once
    assert sbl.cmd(0x03, 0x60040000, 0x10000, closed=False) == "allowed"    # read back the stub
    assert sbl.cmd(0x02, RT_FLOOR, RT_BLOCK, closed=False) == "allowed"     # erase the lock floor
    assert sbl.cmd(0x04, 0x60000000, 0x200, closed=False) == "allowed"      # write an FCB


@pytest.mark.parametrize("tag, params, verdict", [
    (0x07, (1,), "allowed"),                                      # get-property
    (0x0B, (), "allowed"),                                        # reset
    (0x02, (0x60040000, 0x10000), "allowed"),                     # erase the stub
    (0x02, (0x60040000, 0x10000, 9), "allowed"),                  # ... named FlexSPI NOR
    (0x04, (0x60001000, 0x8000), "allowed"),                      # write the bootloader
    (0x04, (0x60FFF000, 0x1000), "allowed"),                      # the flash's last sector
    (0x04, (0x60FFF000, 0x1001), "refused"),                      # one byte past it
    (0x04, (0x20000000, 0x100), "refused"),                       # RAM
    (0x04, (0x401F4000, 4), "refused"),                           # a peripheral (OCOTP)
    (0x04, (0x60040000, 0x100, 1), "refused"),                    # another memory id
    (0x04, (0x60040000,), "refused"),                             # no length
    (0x02, (0xFFFFF000, 0x2000), "refused"),                      # wraps
    (0x03, (0x60040000, 0x10000), "refused"),                     # read the stub
    (0x03, (0x60001000, 0x8000), "refused"),                      # ... the bootloader
    (0x03, (0x60800000, 0x800000), "refused"),                    # ... the romfs slots
    (0x03, (0x60400000, 0x1000), "refused"),                      # ... the filesystem
    (0x03, (0x20200000, 0x100), "refused"),                       # ... RAM
    (0x05, (0x2000, 4, 0xC0000008), "allowed"),                   # the FlexSPI option word
    (0x05, (0x2000, 4, 0xF000000F), "allowed"),                   # ... the FCB's
    (0x05, (0x2000, 8, 0xC0000008), "refused"),                   # ... not a word more
    (0x05, (0x3000, 4, 0xC0000008), "refused"),                   # ... nor elsewhere
    (0x05, (0x2000,), "refused"),                                 # ... with no length
    (0x09, (0x20000000, 0, 0x20010000), "refused"),               # execute
    (0x0A, (0x20000000, 0), "refused"),                           # call
    (0x0C, (10, 1), "refused"),                                   # set-property
    (0x0E, (0x06, 4, 0x10), "refused"),                           # efuse-program-once
    (0x0F, (0x06, 4), "refused"),                                 # efuse-read-once
    (0x01, (0,), "refused"),                                      # flash-erase-all
    (0x08, (0x100,), "refused"),                                  # receive-sb-file
    (0x11, (9, 0x2000), "allowed"),                               # configure the NOR from it
    (0x11, (9, 0x3000), "refused"),                               # ... from elsewhere
    (0x11, (1, 0x2000), "refused"),                               # ... another memory
    (0x11, (9,), "refused"),                                      # ... from nowhere
])
def test_a_closed_rt_bootloader_answers_only_what_flashing_takes(sbl, tag, params, verdict):
    assert sbl.cmd(tag, *params) == verdict


@pytest.mark.parametrize("tag, addr, length, verdict", [
    (0x02, RT_FLOOR, RT_BLOCK, "refused"),                        # erase the lock floor
    (0x04, RT_FLOOR, 0x20, "refused"),                            # program over its first entry
    (0x04, RT_FLOOR + RT_BLOCK - 0x20, 0x20, "refused"),          # ... the sector's last bytes
    (0x04, RT_FLOOR + 0x100, 0, "refused"),                       # an empty write that starts there
    (0x02, RT_FLOOR - RT_BLOCK, RT_BLOCK, "allowed"),             # the sector before it
    (0x02, RT_FLOOR - RT_BLOCK, RT_BLOCK + 1, "refused"),         # ... and one byte into it
    (0x02, RT_FLOOR + RT_BLOCK, RT_BLOCK, "allowed"),             # the sector after it (the stub's)
    (0x02, 0x60001000, RT_FLOOR + RT_BLOCK - 0x60001000, "refused"),   # the bootloader's region whole
    (0x04, 0x60001000, 0xB000, "allowed"),                        # the bootloader as the host writes it
    (0x02, 0x60000000, RT_BLOCK, "allowed"),                      # the FCB's sector, erased for a new one
    (0x04, 0x60000000, 0x200, "refused"),                         # ... but not written by the host
    (0x04, 0x60000000 + RT_BLOCK - 4, 4, "refused"),              # ... to its last word
    (0x04, 0x60000000, 0xC000, "refused"),                        # ... with the bootloader behind it
    (0x04, 0x60000000 + RT_BLOCK, 0x200, "allowed"),              # the next sector (the bootloader's)
])
def test_a_closed_rt_bootloader_keeps_the_host_off_the_lock_floor(sbl, tag, addr, length, verdict):
    """The RT1062 has no key area for its lock floor: the floor has a sector of its own, and
    the closed chip's bootloader refuses any erase or write that reaches it, so a host cannot
    take the floor down and then install an older signed release."""
    assert RT_FLOOR % RT_BLOCK == 0
    assert sbl.cmd(tag, addr, length) == verdict


def test_a_short_rt_command_packet_is_refused(sbl):
    assert sbl.run("cmd", 1, "07") == "refused"                    # no header
    assert sbl.cmd(0x04, 0x60040000, count=2) == "refused"         # claims a word it lacks


# The AE3's gate (stub/ports/alif/secure_gate.c), on the host: in the bootloader it asks the SE
# for its life cycle through the bootloader's services (faked here) and leaves it in a note; in
# the stub it reads that note. The note's word is a host variable.
_ALIF_CONFIG_H = r"""
#include <stdint.h>
extern uint32_t host_note;
#define STUB_SECURE_BOOT_FUSES      1
#define STUB_SECURE_BOOT_DFU        1
#define STUB_BOOT_NOTE_ADDR         ((uintptr_t) &host_note)
#define STUB_FLASH_ORIGIN           0x80020000
#define STUB_FLASH_LENGTH           0x8000
"""

_ALIF_HARNESS_C = r"""
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "stub.h"
#include "port.h"

uint32_t host_note;
#ifdef STUB_GATE_IN_BOOTLOADER
static int g_lcs, g_rc, g_err, g_up, g_down, g_asked;
void alif_services_init(void) { g_up++; }
void alif_services_deinit(void) { g_down++; }
uint32_t SERVICES_register_channel(uint32_t mhu_id, uint32_t channel) { return mhu_id * 4 + channel; }
uint32_t SERVICES_system_get_device_data(uint32_t handle, void *data, uint32_t *error) {
    g_asked++;
    if (handle != 0 || g_up != g_down + 1) return 99;          // the bootloader's channel, up
    memset(data, 0xAA, 140);
    ((uint8_t *) data)[136] = (uint8_t) g_lcs;
    *error = (uint32_t) g_err;
    return (uint32_t) g_rc;
}
// boot|dfu <lcs> <rc> <error> -> "<secure> <note hex> <times asked> <up> <down>"
int main(int argc, char **argv) {
    if (argc != 5) return 2;
    g_lcs = atoi(argv[2]); g_rc = atoi(argv[3]); g_err = atoi(argv[4]);
    if (!strcmp(argv[1], "dfu")) {          // an upload, with the services the bootloader's
        alif_services_init();
        bool refused = port_secure_boot_dfu() && port_secure_boot_dfu();
        if (refused != port_secure_boot_dfu()) return 3;
        g_up = g_down = 0;                  // ... which it shuts down before it jumps
    }
    port_boot_note();
    port_debug_open();
    bool secure = port_secure_boot();
    printf("%d %08x %d %d %d\n", secure, host_note, g_asked, g_up, g_down);
    return 0;
}
#else
// stub <note> -> "<secure>"
int main(int argc, char **argv) {
    if (argc != 3) return 2;
    host_note = (uint32_t) strtoul(argv[2], NULL, 0);
    printf("%d\n", port_secure_boot());
    return 0;
}
#endif
"""


@pytest.fixture(scope="module")
def alif_gate(tmp_path_factory):
    d = tmp_path_factory.mktemp("alifgate")
    (d / "stub_config.h").write_text(_ALIF_CONFIG_H)
    (d / "stub_keys.h").write_text(stub_mod.stub_keys_header(trust.root_keys(), PRODUCT_ID, 3))
    (d / "harness.c").write_text(_ALIF_HARNESS_C)
    gate = stub_mod.STUB_DIR / "ports" / "alif" / "secure_gate.c"
    exes = {}
    for where, extra in (("boot", ["-DSTUB_GATE_IN_BOOTLOADER"]), ("stub", [])):
        exes[where] = d / where
        subprocess.run(["gcc", "-O1", "-Wall", "-Werror", "-I", str(d), "-I", str(COMMON), *extra,
                        str(d / "harness.c"), str(gate), "-o", str(exes[where])], check=True)

    def run(where, *args):
        exe = exes["stub" if where == "stub" else "boot"]
        return subprocess.run([str(exe), where, *map(str, args)], check=True,
                              capture_output=True, text=True).stdout.split()
    return run


@pytest.mark.parametrize("lcs, rc, err, secure", [
    (1, 0, 0, "0"),         # DM: not provisioned
    (0, 0, 0, "0"),         # CM
    (5, 0, 0, "1"),         # SE: provisioned
    (7, 0, 0, "1"),         # RMA
    (1, 3, 0, "1"),         # the SE did not answer: closed
    (1, 0, 9, "1"),         # ... or answered with an error
])
def test_the_ae3_bootloader_asks_the_se_once_and_leaves_the_stub_a_note(alif_gate, lcs, rc, err, secure):
    s, note, asked, up, down = alif_gate("boot", lcs, rc, err)
    assert s == secure
    want = lcs if rc == 0 and err == 0 else 0xFF
    assert note == "%08x" % (0x4F4D4C00 | want)
    assert (asked, up, down) == ("1", "1", "1")        # one question; the services down again


@pytest.mark.parametrize("lcs, rc, secure", [(1, 0, "0"), (5, 0, "1"), (1, 3, "1")])
def test_the_ae3_bootloader_serving_dfu_asks_with_the_services_it_has(alif_gate, lcs, rc, secure):
    """A DFU upload asks while the bootloader's own services are up: they stay up. The jump that
    follows has the answer, and brings nothing up again."""
    s, note, asked, up, down = alif_gate("dfu", lcs, rc, 0)
    assert s == secure and (asked, up, down) == ("1", "0", "0")


@pytest.mark.parametrize("note, secure", [
    (0x4F4D4C01, "0"),      # DM
    (0x4F4D4C05, "1"),      # SE
    (0x4F4D4CFF, "1"),      # the bootloader could not read it
    (0x00000005, "0"),      # no note (a bootloader without the check): open
    (0x4F4D4D05, "0"),      # not the tag
])
def test_the_ae3_stub_reads_the_note(alif_gate, note, secure):
    assert alif_gate("stub", note) == [secure]


def _gnu_make_4() -> bool:
    """GNU make 4 or later: what reads ``--eval`` (macOS ships 3.81, which does not)."""
    if not shutil.which("make"):
        return False
    first = subprocess.run(["make", "--version"], capture_output=True, text=True).stdout.split("\n")[0]
    words = first.split()
    return first.startswith("GNU Make") and words[-1].split(".")[0].isdigit() \
        and int(words[-1].split(".")[0]) >= 4


@pytest.mark.skipif(not _gnu_make_4(), reason="needs GNU make 4 to read the stub's Makefile")
@pytest.mark.parametrize("board, gate", [
    ("OPENMV4P", "ports/stm32/secure_gate.c"),
    ("OPENMVPT", "ports/stm32/secure_gate.c"),
    ("OPENMV_N6", "ports/stm32/secure_gate.c"),
    ("OPENMV_RT1060", "ports/mimxrt/secure_gate.c"),
    ("OPENMV2", "ports/stm32/secure_gate.c"),   # no stub: the bootloader's DFU gate, the lockdown
    ("ARDUINO_GIGA", ""),                   # Arduino's bootloader: no check, no gate, no lockdown
])
def test_the_stub_makefile_gives_each_board_its_gate(board, gate, tmp_path):
    """What the stub's make decides, asked of the Makefile itself: the bootloader's check, the
    stub and the firmware's lockdown read the board's gate, and the lockdown applies where there
    is one. (A board.mk once set the H7 Plus's flag with a comment after it on the same line:
    make keeps the spaces before the comment, the flag read as unset, and the H7 Plus built
    with no gate at all.)"""
    out = subprocess.run(
        ["make", "-s", "-C", str(stub_mod.STUB_DIR), "BOARD=%s" % board, "OMV_DIR=%s" % tmp_path,
         "KEYS_DIR=%s" % tmp_path, "BUILD=%s" % (tmp_path / "build"),
         "--eval=show-gate: ; @echo '[$(LOCKDOWN_APPLIES)] [$(BOOT_VERIFY_PORT_SRC)] "
         "[$(LOCKDOWN_CHANNELS)]'", "show-gate"],
        check=True, capture_output=True, text=True).stdout.strip().splitlines()[-1]
    # the M4's RAM takes three channel copies; the others, the lockdown's default
    assert out == "[%s] [%s] [%s]" % ("1" if gate else "", gate, "3" if board == "OPENMV2" else "")


@pytest.mark.skipif(not _gnu_make_4(), reason="needs GNU make 4 to read the stub's Makefile")
@pytest.mark.parametrize("board, entry", [
    ("OPENMV4P", "omv_ota_boot_check tud_dfu_upload_cb NMI_Handler"),
    ("OPENMVPT", "omv_ota_boot_check tud_dfu_upload_cb NMI_Handler"),
    ("OPENMV_N6", "omv_ota_boot_check tud_dfu_upload_cb"),
    ("OPENMV_RT1060", "omv_sbl_app_ok omv_sbl_command_allowed"),
])
def test_only_the_h7_bootloaders_check_brings_an_nmi_handler(board, entry, tmp_path):
    """The H743's bootloader reads the lock area at the end of its own flash sector, where a
    word a power cut tore raises an NMI, and the bootloader's own handler is ST's endless loop:
    its check brings one (ports/stm32/secure_gate.c) that returns during the check's read. No
    other board's bootloader gets one."""
    out = subprocess.run(
        ["make", "-s", "-C", str(stub_mod.STUB_DIR), "BOARD=%s" % board, "OMV_DIR=%s" % tmp_path,
         "KEYS_DIR=%s" % tmp_path, "BUILD=%s" % (tmp_path / "build"),
         "--eval=show-entry: ; @echo '[$(BOOT_VERIFY_ENTRY)]'", "show-entry"],
        check=True, capture_output=True, text=True).stdout.strip().splitlines()[-1]
    assert out == "[%s]" % entry
