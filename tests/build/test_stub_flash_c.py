"""The stub's flash drivers on the STM32 boards (``ports/stm32``): the N6 port keeps every access
inside its XSPI part and runs the part no faster than its clock asks, a failed memory map leaves
the part in SPI mode, and the H7's QSPI driver gives up on a dead part once a boot.

The range check and the clock divider are compiled from the stub's own sources and run; the
rest is bound to the HAL and checked in the source. Skipped without gcc.
"""

from __future__ import annotations

import re
import shutil
import subprocess

import pytest

from openmv_ota.build import stub as stub_mod

pytestmark = pytest.mark.skipif(not shutil.which("gcc"), reason="needs gcc")

STM32 = stub_mod.STUB_DIR / "ports" / "stm32"
N6_CONFIG = stub_mod.STUB_DIR / "boards" / "OPENMV_N6" / "stub_config.h"


def _define(name: str) -> int:
    m = re.search(r"(?m)^#define\s+%s\s+\(?(0[xX][0-9A-Fa-f]+|\d+)\)?" % name, N6_CONFIG.read_text())
    assert m, name
    return int(m.group(1), 0)


BASE = _define("STUB_XIP_BASE")
SIZE = _define("OMV_BOOT_XSPI_FLASH_SIZE")
FREQ = _define("OMV_BOOT_XSPI_FREQUENCY")


def _function(src: str, signature: str) -> str:
    """The source of the function that starts with ``signature``, through its closing brace."""
    _, found, rest = src.partition(signature)
    assert found, signature
    return signature + rest.split("\n}\n", 1)[0] + "\n}\n"


def _n6_port() -> str:
    port = (STM32 / "port.c").read_text()
    return port.split("#if defined(STM32N6)\n", 1)[1].split("#elif defined(STM32H7)", 1)[0]


HARNESS = r"""
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#define STUB_XIP_BASE @BASE@U
#define OMV_BOOT_XSPI_FLASH_SIZE @SIZE@U
#define OMV_BOOT_XSPI_FREQUENCY @FREQ@U
@IN_XIP@
@DIVIDER@
int main(void) {
    char op[2];
    unsigned long a, b;
    while (scanf("%1s %lx %lx", op, &a, &b) == 3) {
        if (op[0] == 'x') {
            printf("%d\n", in_xip((uint32_t) a, (uint32_t) b));
        } else {
            printf("%u\n", (unsigned) xspi_divider((uint32_t) a));
        }
    }
    return 0;
}
"""


@pytest.fixture(scope="module")
def run(tmp_path_factory):
    """``run(op, a, b, freq=)``: ``x`` is ``in_xip(a, b)``, ``d`` is ``xspi_divider(a)``, built
    with the N6's clock unless ``freq`` names another."""
    d = tmp_path_factory.mktemp("stub_flash")
    built: dict[int, str] = {}

    def build(freq: int) -> str:
        if freq not in built:
            src = (HARNESS.replace("@BASE@", hex(BASE)).replace("@SIZE@", hex(SIZE))
                   .replace("@FREQ@", str(freq))
                   .replace("@IN_XIP@", _function(_n6_port(), "static bool in_xip("))
                   .replace("@DIVIDER@", _function((STM32 / "xspi.c").read_text(),
                                                   "static uint32_t xspi_divider(")))
            c, exe = d / ("h%d.c" % freq), d / ("h%d" % freq)
            c.write_text(src)
            subprocess.run(["gcc", "-std=c99", "-Wall", "-Werror", "-o", str(exe), str(c)],
                           check=True)
            built[freq] = str(exe)
        return built[freq]

    def call(op: str, a: int, b: int = 0, freq: int = FREQ) -> int:
        out = subprocess.run([build(freq)], input="%s %x %x\n" % (op, a, b),
                             capture_output=True, text=True, check=True).stdout
        return int(out)
    return call


def test_the_n6_port_keeps_every_flash_access_inside_its_part(run):
    """The part ignores the address bits above its size: an offset past its end, or below the
    window, lands at its start, on the bootloader. The port refuses those itself."""
    inside = [(BASE, SIZE), (BASE, 0), (BASE + SIZE, 0), (BASE + SIZE - 16, 16)]
    outside = [(BASE + SIZE - 16, 32), (BASE + SIZE, 1), (BASE - 16, 16), (BASE - 16, 32),
               (BASE + 16, 0xFFFFFFF0), (0xFFFFFFF0, 0x20), (BASE + 2 * SIZE, 16)]
    assert [run("x", a, n) for a, n in inside] == [1] * len(inside)
    assert [run("x", a, n) for a, n in outside] == [0] * len(outside)
    port = _n6_port()
    for signature, check in [
        ("int port_flash_read(", "if (!in_xip(addr, size)) {"),
        ("int port_flash_read_stored(", "!in_xip(addr, size)"),
        ("int port_flash_erase(", "!in_xip(addr, STUB_FLASH_BLOCK)"),
        ("int port_flash_write(", "!in_xip(addr, size)"),
    ]:
        body = _function(port, signature)
        assert check in body.split("\n", 3)[1], signature             # the first thing it does
        assert "STUB_XIP_BASE" not in body.split(check, 1)[0], signature


def test_the_n6_part_never_runs_above_the_clock_asked_for(run):
    """The kernel clock's divider rounds up (it rounded down: a kernel clock that is not a
    multiple of the asked one ran the part above it), and a stopped clock is a failed init."""
    assert run("d", FREQ) == 1
    assert run("d", 2 * FREQ) == 2
    assert run("d", FREQ + 1) == 2
    assert run("d", 3 * FREQ // 2) == 2                               # never 1: 1.5 x the rating
    assert run("d", FREQ // 2) == 1                                   # a slower clock runs as is
    assert run("d", 0xFFFFFFFF) == -(-0xFFFFFFFF // FREQ)
    assert run("d", 257 * 1000000, freq=1000000) == 256               # the 8-bit field's most
    assert run("d", 256 * 1000000, freq=1000000) == 256
    assert run("d", 0) == 0
    init = _function((STM32 / "xspi.c").read_text(), "static int xspi_flash_init_once(void) {")
    assert "xspi.Init.ClockPrescaler = divider - 1;" in init
    assert init.index("if (divider == 0) {") < init.index("HAL_XSPI_Init(")


def test_a_failed_memory_map_leaves_the_n6_part_in_spi_mode():
    """The CR2 write switches the part to octal DTR, which indirect mode's 1-line commands do
    not reach: a map that failed after it put every later read and write of the install out of
    reach. The failure now takes the part back to SPI mode, and leaving programming mode tries
    the map again."""
    body = _function((STM32 / "xspi.c").read_text(), "int spi_flash_memory_map(")
    after = body.split("spi_flash_write_cr2(0x0, 0x02)", 1)[1]
    steps, failed = after.split("\nfailed:\n", 1)
    assert "return -1;" not in steps and steps.count("goto failed;") == 4
    assert "spi_flash_memory_unmap();" in failed
    end = _function(_n6_port(), "int port_flash_prog_end(")
    assert "for (int i = 0; i < 3 && ret != 0; i++) {" in end
    assert end.index("spi_flash_memory_map(true)") < end.index("prog_mode = false;")


def test_a_dead_qspi_part_fails_once_a_boot():
    """The init retries the part's reset with backoff, each try waiting out a second's status
    poll: a dead part cost every later read and write of the boot about four seconds. Every
    caller goes through the latch."""
    qspi = (STM32 / "qspi.c").read_text()
    init = _function(qspi, "int qspi_flash_init(void) {")
    assert "if (failed) {\n        return -1;" in init
    assert "failed = ret != 0;" in init
    assert qspi.count("qspi_flash_init_once(") == 3                   # declared, called, defined
    assert qspi.count("qspi_flash_init() != 0") == 3                  # read, write, erase
