"""The ``dfu-util`` backend: build the argv to read/write one DFU alt-setting.

OpenMV's bootloader exposes each flashable partition as a numbered DFU **alt-setting**
(the index into the board's ``OMV_BOOT_DFU_PARTITIONS`` table). dfu-util addresses a
partition by that alt -- the bootloader maps block offsets to absolute flash addresses
itself, so the host only needs the alt, not the address.

The argv mirrors what the OpenMV IDE issues: ``-w`` (wait for the device to appear, since
DFU re-enumeration is racy), ``-d ,<vid:pid>`` (match the device in DFU mode -- the leading
comma scopes the id to the DFU-mode descriptor), and ``--reset`` on the *final* step of a
flash so the board reboots only after the last write (it stays in the bootloader between the
steps of a multi-partition flash).
"""

from __future__ import annotations

from pathlib import Path


def download_argv(dfu_util: str, usb: str, alt: int, file: Path, *, reset: bool = True) -> list[str]:
    """Argv to flash ``file`` to DFU alt ``alt`` on the ``vid:pid`` device ``usb``. No ``-S`` serial
    pin: an OpenMV board's DFU serial is byte-reversed from its runtime serial, so pinning the
    runtime serial matches nothing; the reset already left only this board in DFU (see _dfu_steps)."""
    argv = [dfu_util, "-w", "-d", ",%s" % usb]
    argv += ["-a", str(alt)]
    if reset:
        argv.append("--reset")
    argv += ["-D", str(file)]
    return argv


def rom_load_argv(dfu_util: str, usb: str, alt: int, file: Path) -> list[str]:
    """Argv to send a boot ROM's DFU (the N6's) an image to run from RAM."""
    return [dfu_util, "-d", usb, "-a", str(alt), "-D", str(file)]


def rom_run_argv(dfu_util: str, usb: str, alt: int) -> list[str]:
    """Argv to have it run what it was sent: the ROM takes a detach for that."""
    return [dfu_util, "-d", usb, "-a", str(alt), "-e"]


def erase_argv(dfu_util: str, usb: str, target: dict, file: Path, *, leave: bool = False,
               serial: str | None = None) -> list[str]:
    """Erase a partition by downloading a sector of zeros to its DFU alt (and optional
    ``addr``), mirroring the IDE's ``eraseCommands``. The board leaves the bootloader on the
    final step -- ``:leave`` appended to an address-based (Arduino) target, ``--reset`` on an
    alt-only (OpenMV) one."""
    argv = [dfu_util, "-w", "-d", ",%s" % usb]
    if serial:
        argv += ["-S", serial]
    argv += ["-a", str(target["alt"])]
    addr = target.get("addr")
    if addr is not None:
        argv += ["-s", addr + (":leave" if leave else "")]
    elif leave:
        argv.append("--reset")
    return argv + ["-D", str(file)]


def upload_argv(dfu_util: str, usb: str, alt: int, file: Path) -> list[str]:
    """Argv to read DFU alt ``alt`` back into ``file`` (for a post-flash verify)."""
    return [dfu_util, "-w", "-d", ",%s" % usb, "-a", str(alt), "-U", str(file)]


def bootloader_argv(dfu_util: str, usb: str, alt: int, addr: str, file: Path, *,
                    serial: str | None = None) -> list[str]:
    """Argv to write the bootloader to absolute address ``addr`` via the **system** DFU
    (``usb`` = e.g. 0483:df11). No ``--reset``/``:leave``: the ST system ROM doesn't ACK the
    final status, so the caller tolerates a non-zero exit (matching the IDE)."""
    argv = [dfu_util, "-w", "-d", ",%s" % usb]
    if serial:
        argv += ["-S", serial]
    return argv + ["-a", str(alt), "-s", addr, "-D", str(file)]
