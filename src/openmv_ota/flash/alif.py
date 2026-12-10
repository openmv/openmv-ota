"""Flash the AE3 (Alif) bootloader via the openmv-vendored Alif Security Toolkit.

The AE3 talks the Alif SE-UART/ISP protocol over a USB-serial bridge while held in its
maintenance mode. The toolkit ships as Python source in the openmv firmware tree
(``tools/alif/toolkit``); we drive two of its scripts:

* ``updateSystemPackage.py`` -- (re)installs the matching SE firmware. Run first and always:
  it's coupled to the bootloader, and a virgin board *must* be power-cycled afterwards before
  the freshly written SES takes effect -- so the orchestrator tells the operator to
  unplug/replug between the two steps and re-finds the port.
* ``app-write-mram.py`` -- writes the SBL ``bootloader.bin`` to the MRAM base and the padded
  ``firmware_pad.toc`` to the TOC region (``--images "<file> <addr> ..."``). No ``--erase`` --
  the APP mass-erase bricks the board (it's why the IDE keeps that step commented out). With
  ``-a`` when the build signed the images (a project with Alif keys): a provisioned SE writes
  nothing else, and one that is not provisioned checks what it is sent.

Afterwards the board re-enumerates as the OpenMV DFU bootloader (37c5:96e3); ``flash firmware``
writes the application over DFU.

The two board revisions differ only by their bridge and Part#: SBL (FTDI ``0403:6015`` /
``AE302F80F55D5AE``) and SBL2 (CH340 ``1a86:55d3`` / ``AE302F80F55D5LE``); both are rev B4.
The scripts resolve their config DBs relative to their own location, so they run from any cwd;
they need only pyserial.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .errors import FlashError


@dataclass(frozen=True)
class AlifStep:
    label: str
    argv: list[str]


@dataclass(frozen=True)
class SeUart:
    port: str
    cfg_part: str
    name: str


# The AE3's key area (boards.json ``secure_element``), written as zeros -- MRAM's blank -- with
# the bootloader. On the STM32 boards erasing the bootloader's sector takes the keys with it; on
# the AE3 the Alif tools write only the bytes they're given, so the blanking is explicit.
KEY_AREA = "key_area.bin"
KEY_AREA_SIZE = 4096

# The signature of an image, beside it: what a provisioned SE wants before it writes it.
SIGNATURE = ".sign"
MRAM_LINE = 16                   # the MRAM is written in whole lines
# What the toolkit prints. Of the SE's refusal of a signed write, before it carries on to that
# image's "Done"; and of the SE-UART going away.
REFUSED = "VERIFICATION_FAILED"
WRITTEN = "Done"
PORT_GONE = "reporting disconnected"
# ...and of an SE it cannot understand, before it has written anything.
NO_ANSWER = ("Malformed packet", "did not respond")

# The SE-UART's speed: the toolkit's own for the part (55000), then one that SE firmware 1.112
# answers at. It does not at 55000 (56000 to 59000 all work), and the toolkit that carries 1.112
# still opens the port there: a camera it has updated is one it can no longer reach.
BAUDS = (None, 57600)


def padded(data: bytes) -> bytes:
    """``data`` as it is written, in whole lines: what its signature is over."""
    return data + bytes(-len(data) % MRAM_LINE)


def signature_path(image: Path) -> Path:
    """Where the toolkit looks for an image's signature."""
    return image.with_name(image.name + SIGNATURE)


def unanswered(rc: int, output: str) -> bool:
    """Whether the toolkit gave up on an SE it could not understand: worth another speed."""
    return rc != 0 and any(said in output for said in NO_ANSWER)


def check_written(rc: int, output: str, images: int, tool: str = "app-write-mram.py") -> None:
    """``FlashError`` unless the toolkit wrote all the ``images``, from its exit code and output.

    Neither is enough alone. It exits 0 when the SE refuses a signed image, and 1 when all went
    well on a camera that had no TOC it could boot: the reset that ends the write boots the one
    just written, the bootloader takes the USB port from the SE-UART, and the toolkit loses it."""
    if REFUSED in output:
        raise FlashError("the camera's Secure Enclave refused what was written: it is not signed "
                         "with the key the chip takes. A provisioned camera runs only its own "
                         "project's builds", exit_code=1)
    started = PORT_GONE in output and output.count(WRITTEN) >= images
    if rc and not started:
        raise FlashError("flashing failed (%s): exit %d" % (tool, rc), exit_code=1)


def _ids(spec: str) -> tuple[int, int]:
    vid, pid = spec.split(":")
    return int(vid, 16), int(pid, 16)


def find_se_uart(variants: list[dict], comports) -> SeUart:
    """The one AE3 SE-UART bridge among the serial ports, resolved to its ``cfg_part``. Raises
    a clear ``FlashError`` if none (board not in maintenance mode) or several are attached."""
    by_ids = {_ids(v["bridge"]): v for v in variants}
    found = [SeUart(p.device, by_ids[(p.vid, p.pid)]["cfg_part"], by_ids[(p.vid, p.pid)]["name"])
             for p in comports if (p.vid, p.pid) in by_ids]
    if not found:
        raise FlashError(
            "no AE3 in SE-UART maintenance mode found -- enter maintenance mode and replug, "
            "then retry (looked for %s)" % ", ".join(v["bridge"] for v in variants))
    if len(found) > 1:
        raise FlashError("multiple AE3 SE-UART devices attached (%s) -- connect just one"
                         % ", ".join(repr(s.port) for s in found))
    return found[0]


def images_arg(images: list[dict], files: dict) -> str:
    """The ``app-write-mram --images`` string: ``<file> <addr> <file> <addr>``."""
    return " ".join("%s %s" % (files[i["file"]], i["addr"]) for i in images)


SYSTEM_IMAGES = 2                # what updateSystemPackage.py writes: the SE firmware and its offset


def _script(python3: str, toolkit: str, name: str, se: SeUart, rev: str, *extra: str,
            baud: int | None = None) -> list[str]:
    return [python3, str(Path(toolkit) / name), "--port", se.port,
            "--cfg-part", se.cfg_part, "--cfg-rev", rev,
            *(["-b", str(baud)] if baud else []), *extra]


def update_system_package_argv(python3: str, toolkit: str, se: SeUart, rev: str,
                               baud: int | None = None) -> list[str]:
    return _script(python3, toolkit, "updateSystemPackage.py", se, rev, baud=baud)


def write_bootloader_argv(python3: str, toolkit: str, se: SeUart, rev: str,
                          images: str, signed: bool = False, baud: int | None = None) -> list[str]:
    """``signed``: every image has its signature beside it, and the SE is to check them."""
    return _script(python3, toolkit, "app-write-mram.py", se, rev, *(["-a"] if signed else []),
                   "--pad", "--images", images, baud=baud)
