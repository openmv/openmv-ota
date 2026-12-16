"""The boot stub's slot verification (stub/common/verify.c), compiled for the host and run on
trailers the host signs: what the stub refuses before it would install a slot's components.

Skipped without gcc.
"""
from __future__ import annotations

import shutil
import subprocess

import pytest

from openmv_ota.build import stub as stub_mod
from openmv_ota.ota import certificate as C
from openmv_ota.ota import status as host_status
from openmv_ota.ota.trailer import Component
from tests import trust

pytestmark = pytest.mark.skipif(not shutil.which("gcc"), reason="needs gcc to compile the stub's verify.c")

COMMON = stub_mod.STUB_DIR / "common"
LIB = stub_mod.STUB_DIR / "lib"
PRODUCT_ID = 0x1234
SLOT = 0x100000
BLOCK = 4096

# A board, as far as verify.c reads one: where the firmware may be installed and in what blocks.
_CONFIG_H = """
#define STUB_FLASH_ORIGIN   0x08000000
#define STUB_FLASH_LENGTH   0x20000
#define STUB_INSTALL_START  0x08040000
#define STUB_INSTALL_END    0x08100000
#define STUB_FLASH_BLOCK    0x20000
#define STUB_RECORD_ADDR    0x080FF000
"""

_HARNESS_C = r"""
#include <stdio.h>
#include <stdlib.h>
#include "stub.h"
#include "port.h"

int port_flash_read(uint32_t addr, uint8_t *buf, uint32_t size) { (void) addr; memset(buf, 0, size); return 0; }
void port_wdt_kick(void) {}
void log_line(const char *s) { (void) s; }
void log_kv(const char *k, uint32_t v) { (void) k; (void) v; }

// <trailer file> <status file> <slot size> [<lock floor key> <lock floor epoch>]: prints "ok" or
// the word the slot is refused by
int main(int argc, char **argv) {
    static slot_t s;
    if (argc != 4 && argc != 6) return 2;
    FILE *f = fopen(argv[1], "rb");
    if (!f || fread(s.trailer, 1, sizeof s.trailer, f) != sizeof s.trailer) return 1;
    fclose(f);
    f = fopen(argv[2], "rb");
    if (!f || fread(s.status, 1, sizeof s.status, f) != sizeof s.status) return 1;
    fclose(f);
    s.size = (uint32_t) strtoul(argv[3], NULL, 0);
    verify_slot(&s, 0, 0);
    if (argc == 6) {
        verify_lock_floor(&s, strtoull(argv[4], NULL, 0), (uint32_t) strtoul(argv[5], NULL, 0));
    }
    printf("%s\n", s.ok ? "ok" : s.reject);
    return 0;
}
"""


@pytest.fixture(scope="module")
def stub(tmp_path_factory):
    d = tmp_path_factory.mktemp("verify")
    (d / "stub_config.h").write_text(_CONFIG_H)
    (d / "stub_keys.h").write_text(stub_mod.stub_keys_header(trust.root_keys(), PRODUCT_ID, 3))
    (d / "harness.c").write_text(_HARNESS_C)
    exe = d / "verify"
    # The stub places its buffers in named sections; a Mach-O host rejects those names, and no
    # host needs them, so the attribute is compiled out of this build. On an arm64 host (macOS
    # CI) p256-m takes its Cortex-M0 Thumb assembly, which no A64 compiler accepts: without the
    # profile macro it takes its portable C instead.
    subprocess.run(["gcc", "-O1", "-Wall", "-Werror", "-Dsection(x)=aligned(32)",
                    "-U__ARM_ARCH_PROFILE",
                    "-I", str(d), "-I", str(COMMON), "-I", str(LIB / "sha256"),
                    "-I", str(LIB / "p256-m"),
                    str(d / "harness.c"), str(COMMON / "verify.c"), str(COMMON / "slot_tweak.c"),
                    str(LIB / "sha256" / "sha256.c"), str(LIB / "p256-m" / "p256-m.c"),
                    "-o", str(exe)], check=True)

    def verify(trailer, lock_floor=None, *, confirmed=True):
        (d / "trailer.bin").write_bytes(trailer.ljust(BLOCK, b"\xff"))
        (d / "status.bin").write_bytes(host_status.build_status_sector(
            BLOCK, pending=True, tried=not confirmed, confirmed=confirmed))
        floor = [] if lock_floor is None else [str(v) for v in lock_floor]
        out = subprocess.run([str(exe), str(d / "trailer.bin"), str(d / "status.bin"), str(SLOT),
                              *floor], check=True, capture_output=True, text=True).stdout
        return out.strip()
    return verify


def _firmware():
    """One component: the firmware, compressed in the slot, installed at the window's start."""
    return Component(0x08040000, 0x2000, 0x1000, 0x3000, b"\x11" * 32, b"\x22" * 32)


def _trailer(kind=C.KIND_OTA, components=None):
    priv = trust.keys.generate_private_key(trust.SPEC)
    return trust.trailer(priv, b"app" * 100, kind=kind, product_id=PRODUCT_ID,
                         components=[_firmware()] if components is None else components)


def test_a_release_and_a_factory_image_verify(stub):
    assert stub(_trailer(C.KIND_OTA)) == "ok"
    assert stub(_trailer(C.KIND_FACTORY)) == "ok"


@pytest.mark.parametrize("kind", [C.KIND_ISSUER, C.KIND_DESK])
def test_a_key_certified_for_something_else_signs_no_slot(stub, kind):
    """An issuer key certifies desk keys and a desk key registers cameras: neither may sign an
    image (certificate.IMAGE_KINDS), and boot.py refuses one. The stub never read the kind, so a
    trailer signed by either, chained to a root, verified there."""
    assert kind not in C.IMAGE_KINDS
    assert stub(_trailer(kind)) == "cert"


def test_a_slot_with_no_components_is_refused(stub):
    """On a board with a stub every slot carries the firmware it installs; one that lists none
    had the install scrub the firmware area and write nothing into it."""
    assert stub(_trailer(components=[])) == "components"


def test_the_image_kinds_are_the_stubs():
    import re
    src = (COMMON / "stub.h").read_text()
    kinds = {name: int(v) for name, v in re.findall(r"#define CERT_KIND_(\w+)\s+\((\d+)\)", src)}
    assert kinds == {"OTA": C.KIND_OTA, "FACTORY": C.KIND_FACTORY}
    assert set(kinds.values()) == set(C.IMAGE_KINDS)


@pytest.mark.parametrize("confirmed", [True, False])
def test_a_slot_below_the_lock_floor_is_refused_confirmed_or_not(stub, confirmed):
    """The lock floor (lockfloor.h) is a locked camera's floor out of DFU's reach: a slot below its
    key or its epoch is refused even when its status says confirmed, which skips the slot's own
    floors -- the marks the holder of the camera can write over DFU."""
    priv = trust.keys.generate_private_key(trust.SPEC)
    t = trust.trailer(priv, b"app" * 100, product_id=PRODUCT_ID, payload_version=5 << 24, epoch=3,
                      components=[_firmware()])
    assert stub(t, confirmed=confirmed) == "ok"                       # no lock floor read
    assert stub(t, (5 << 24, 3), confirmed=confirmed) == "ok"         # at the floor: the fallback
    assert stub(t, ((5 << 24) + 1, 3), confirmed=confirmed) == "lock-floor"
    assert stub(t, (5 << 24, 4), confirmed=confirmed) == "lock-floor"  # a revoked signing key
    assert stub(_trailer(components=[]), (0, 0)) == "components"      # refused already: as it was
