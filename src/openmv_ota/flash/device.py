"""Find a connected camera and get it into its bootloader before flashing.

A flash backend talks to a board that's *already* in its bootloader. A camera you just
plugged in, though, is running its firmware -- enumerated as a USB serial (VCP) device at its
**runtime** VID:PID. This module scans for that, resets it into the bootloader, and reports
the USB serial number so the flash command can target that exact board (``dfu-util -S``) when
several are attached.

Two reset paths to the same place:
- **OpenMV-protocol boards** are asked over the IDE protocol (SYS_BOOT, as the IDE asks), then
  over the REPL (``machine.bootloader()``, in a raw write and then via ``mpremote``) -- the
  firmware writes the OpenMV boot magic and resets into its own DFU (37c5:9xxx), not the ST one.
  A locked camera has no REPL, and takes the protocol's request.
- **Arduino boards** take a 1200-baud serial touch (the MCUboot reset signal).

A board already in its bootloader isn't a serial port, so it isn't discovered here. Nothing here
waits for the bootloader to appear either: the flash backend polls for the DFU device itself
(``flash._await_dfu``), which is both faster than a fixed settle and bounded.
"""

from __future__ import annotations

import sys
import time

from dataclasses import dataclass

from .errors import FlashError


@dataclass(frozen=True)
class Camera:
    port: str
    serial: str | None


def _comports():
    from serial.tools import list_ports
    return list_ports.comports()


def _open_1200(port: str) -> None:
    import serial
    s = serial.Serial(port, 1200)            # the 1200-baud open is the Arduino reset signal
    try:
        s.dtr = True
    finally:
        s.close()


def _ids(spec: str) -> tuple[int, int]:
    vid, pid = spec.split(":")
    return int(vid, 16), int(pid, 16)


def runtime_ids(raw: dict) -> set[tuple[int, int]]:
    """The app-mode ``(vid, pid)`` pairs that identify this board's *running* firmware."""
    app = raw.get("app")                     # arduino: a base usb + extra app/touch pids
    if app:
        vid = _ids(app["usb"])[0]
        pids = {_ids(app["usb"])[1]} | {int(p, 16) for p in app.get("pids", [])}
        return {(vid, p) for p in pids}
    rt = raw.get("runtime")                   # openmv/imx: a single runtime vid:pid
    return {_ids(rt)} if rt else set()


def discover(raw: dict) -> list[Camera]:
    """Running cameras of this board found on the serial ports (port + USB serial number)."""
    ids = runtime_ids(raw)
    return [Camera(p.device, p.serial_number)
            for p in _comports() if (p.vid, p.pid) in ids]


_INTERRUPT = b"\r\x03\x03\r\nimport machine;machine.bootloader()\r\n"
_INTERRUPT_TRIES = 5
_INTERRUPT_FOR_S = 12    # keep at it across a reboot or two (see _interrupt_until_gone)
_GONE_WAIT_S = 3         # off USB this long = in its bootloader, not just rebooting

# The IDE protocol (openmv's protocol/omv_protocol.h), which the firmware speaks on the same
# USB serial port once the host opens it at the magic baud rate: a 10-byte header, SYNC[2]
# SEQ[1] CHAN[1] FLAGS[1] OPCODE[1] LEN[2] CRC16[2], the CRC (polynomial 0xF94F, init 0xFFFF,
# not reflected) over the eight bytes before it. PROTO_SYNC puts the camera's parser at
# sequence 0; SYS_BOOT is what the IDE's own "reset into the bootloader" sends. Both are
# header-only, so the two packets are constants.
_PROTOCOL_BAUD = 921600
_PROTOCOL_SYNC_WORD = 0xD5AA
_PROTOCOL_OP_SYNC = 0x00
_PROTOCOL_OP_SYS_BOOT = 0x11


def _crc16(data: bytes) -> int:
    crc = 0xFFFF
    for b in data:
        crc ^= b << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0xF94F) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
    return crc


def _protocol_packet(opcode: int) -> bytes:
    import struct
    head = struct.pack("<HBBBBH", _PROTOCOL_SYNC_WORD, 0, 0, 0, opcode, 0)
    return head + struct.pack("<H", _crc16(head))


def _boot_over_protocol(port: str) -> None:
    """Ask for the bootloader the way the IDE does: over the protocol, not the REPL. A LOCKED
    camera (device lockdown: secure boot closed, or [ota].lockdown) has no REPL to interrupt
    into -- Ctrl-C only restarts its app -- but takes SYS_BOOT, which lands in the bootloader
    that on a closed chip writes only signed images. An unlocked camera takes it too, so this
    goes first; the REPL path below is for firmware without the protocol. Best effort, as
    _interrupt: the port vanishing is the call working."""
    import serial
    try:
        s = serial.Serial(port, _PROTOCOL_BAUD, timeout=0.05, write_timeout=1)
    except (OSError, ValueError):
        return
    try:
        s.write(_protocol_packet(_PROTOCOL_OP_SYNC))
        time.sleep(0.03)
        s.write(_protocol_packet(_PROTOCOL_OP_SYS_BOOT))
        time.sleep(0.03)
    except OSError:                            # the port went: it's on its way to the bootloader
        pass
    finally:
        try:
            s.close()
        except OSError:
            pass


def _interrupt(port: str) -> None:
    """Ask the camera for its bootloader: over the IDE protocol first (_boot_over_protocol),
    then by breaking into its REPL and asking in ONE write, repeated a few times: Ctrl-C stops
    the app and the line lands at the REPL it falls into. Faster than mpremote's raw-REPL
    handshake, so it beats an app whose armed watchdog resets the board ~100 ms after Ctrl-C,
    and it needs no REPL handshake at all. Best effort: the port vanishing mid-write is the
    call working."""
    import serial
    _boot_over_protocol(port)
    try:
        s = serial.Serial(port, 115200, timeout=0.05, write_timeout=1)
    except (OSError, ValueError):
        return
    try:
        for _ in range(_INTERRUPT_TRIES):
            s.write(_INTERRUPT)
            time.sleep(0.03)
    except OSError:                            # the port went: it's on its way to the bootloader
        pass
    finally:
        try:
            s.close()
        except OSError:
            pass


def _interrupt_until_gone(raw: dict, cam: Camera) -> bool:
    """Interrupt the camera into its bootloader, following it through reboots, until it has been
    off USB for ``_GONE_WAIT_S`` (it is in its bootloader) or ``_INTERRUPT_FOR_S`` runs out.

    WHY KEEP AT IT: an app that arms a watchdog resets the board ~100 ms after Ctrl-C, before the
    bootloader call can run. The board then reboots, and an app arms its watchdog only once it is
    up and running -- seconds after boot. Interrupting again as soon as the port is back lands in
    that window, and the call goes through."""
    deadline = time.monotonic() + _INTERRUPT_FOR_S
    absent = None
    while time.monotonic() < deadline:
        here = [c for c in discover(raw) if c.serial == cam.serial or c.port == cam.port]
        if here:
            absent = None
            _interrupt(here[0].port)
        elif absent is None:
            absent = time.monotonic()
        elif time.monotonic() - absent >= _GONE_WAIT_S:
            return True
        time.sleep(0.1)
    return False


def reset(raw: dict, cam: Camera, *, mpremote: list[str]) -> str | None:
    """Reset a running camera into its bootloader (the caller waits for it to enumerate).

    Returns mpremote's captured output when it exited non-zero, else ``None`` -- NOT an error by
    itself (see below): the caller shows it only if the bootloader then never appears."""
    from . import runner
    if raw.get("app"):                        # arduino: 1200-baud touch
        _open_1200(cam.port)
        return None
    # openmv protocol: exec machine.bootloader() rather than mpremote's `bootloader` subcommand: the
    # subcommand's entry method works on stm32 (N6) but silently no-ops on the alif (AE3), which
    # drops into DFU only via a direct machine.bootloader() call. That call tears down the USB-CDC
    # mid-exec, so mpremote exits non-zero with ~40 lines of traceback (OSError EIO on the now-gone
    # port) even though the reset landed. A first-time user reads that as a failure, so its output
    # is captured and one plain line printed instead; whether the reset WORKED is decided by the
    # caller's bounded wait for the bootloader, which shows this output if it never appears.
    print("camera rebooting into its bootloader...", file=sys.stderr)
    if _interrupt_until_gone(raw, cam):
        return None
    rc, out = runner.run_quiet([*mpremote, "connect", cam.port, "exec",
                                "import machine; machine.bootloader()"])
    if rc == 0:
        return None
    return out.strip() or "mpremote exited %d" % rc


def select(raw: dict, serial: str | None) -> Camera | None:
    """The one running camera of this board to flash, or ``None`` if none is running (it's
    already in the bootloader, or not attached yet). Raises if several match and no
    ``--serial`` disambiguates."""
    cams = discover(raw)
    if serial is not None:
        cams = [c for c in cams if c.serial == serial]
    if not cams:
        return None                           # already in the bootloader / not attached yet
    if len(cams) > 1:
        raise FlashError("multiple cameras attached (%s) -- pick one with --serial <sn>"
                         % ", ".join(repr(c.serial) for c in cams))
    return cams[0]
