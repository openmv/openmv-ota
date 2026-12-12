"""Camera discovery + reset-into-bootloader (mpremote / 1200-baud touch), hardware-free."""

from __future__ import annotations

import pytest

from openmv_ota.flash import device
from openmv_ota.flash.errors import FlashError
from openmv_ota.flash.targets import flash_config


class _Port:
    def __init__(self, vid, pid, dev, serial=None):
        self.vid, self.pid, self.device, self.serial_number = vid, pid, dev, serial


def _dfu_raw():
    return flash_config("OPENMV4").raw          # runtime 37c5:1204


def _arduino_raw():
    return flash_config("ARDUINO_PORTENTA_H7").raw


def test_runtime_ids_openmv_single():
    assert device.runtime_ids(_dfu_raw()) == {(0x37C5, 0x1204)}


def test_runtime_ids_arduino_multiple():
    ids = device.runtime_ids(_arduino_raw())
    assert (0x2341, 0x005B) in ids and (0x2341, 0x025B) in ids   # base usb + a touch pid
    assert all(vid == 0x2341 for vid, _ in ids)


def test_runtime_ids_none_when_unconfigured():
    assert device.runtime_ids({}) == set()


def test_discover_matches_runtime_vid_pid(monkeypatch):
    monkeypatch.setattr(device, "_comports", lambda: [
        _Port(0x1234, 0x0001, "/dev/other"),
        _Port(0x37C5, 0x1204, "/dev/ttyACM0", "SN1")])
    cams = device.discover(_dfu_raw())
    assert len(cams) == 1 and cams[0].port == "/dev/ttyACM0" and cams[0].serial == "SN1"


def test_select_one(monkeypatch):
    monkeypatch.setattr(device, "_comports", lambda: [_Port(0x37C5, 0x1204, "/dev/a", "SN1")])
    assert device.select(_dfu_raw(), None).serial == "SN1"


def test_select_none_when_no_camera(monkeypatch):
    monkeypatch.setattr(device, "_comports", lambda: [])     # already in bootloader / unplugged
    assert device.select(_dfu_raw(), None) is None


def test_select_filters_by_serial(monkeypatch):
    monkeypatch.setattr(device, "_comports", lambda: [
        _Port(0x37C5, 0x1204, "/dev/a", "SN1"), _Port(0x37C5, 0x1204, "/dev/b", "SN2")])
    assert device.select(_dfu_raw(), "SN2").port == "/dev/b"


def test_select_multiple_without_serial_errors(monkeypatch):
    monkeypatch.setattr(device, "_comports", lambda: [
        _Port(0x37C5, 0x1204, "/dev/a", "SN1"), _Port(0x37C5, 0x1204, "/dev/b", "SN2")])
    with pytest.raises(FlashError, match="multiple cameras"):
        device.select(_dfu_raw(), None)


def test_reset_openmv_runs_mpremote(monkeypatch, capsys):
    from openmv_ota.flash import runner
    ran = []
    monkeypatch.setattr(runner, "run_quiet", lambda argv: ran.append(argv) or (0, ""))
    note = device.reset(_dfu_raw(), device.Camera("/dev/ttyACM0", "SN1"), mpremote=["mpremote"])
    # exec machine.bootloader() (works on the alif; the `bootloader` subcommand no-ops there)
    assert ran == [["mpremote", "connect", "/dev/ttyACM0", "exec",
                    "import machine; machine.bootloader()"]]
    assert note is None
    assert capsys.readouterr().err == "camera rebooting into its bootloader...\n"


def test_reset_openmv_holds_back_the_usb_drop_traceback(monkeypatch, capsys):
    # the USB-CDC drops mid-call, so mpremote exits 1 with a page of OSError EIO traceback. That is
    # the EXPECTED outcome: none of it is printed, it is returned for the caller to show only if
    # the bootloader then never appears.
    from openmv_ota.flash import runner
    tb = "Traceback (most recent call last):\n  ...\nOSError: [Errno 5] Input/output error\n"
    monkeypatch.setattr(runner, "run_quiet", lambda argv: (1, tb))
    note = device.reset(_dfu_raw(), device.Camera("/dev/ttyACM0", "SN1"), mpremote=["mpremote"])
    assert note == tb.strip()
    err = capsys.readouterr().err
    assert "Traceback" not in err and "warning" not in err
    assert err == "camera rebooting into its bootloader...\n"


def test_reset_openmv_silent_failure_still_says_something(monkeypatch):
    from openmv_ota.flash import runner
    monkeypatch.setattr(runner, "run_quiet", lambda argv: (3, "  \n"))
    assert device.reset(_dfu_raw(), device.Camera("/dev/ttyACM0", "SN1"),
                        mpremote=["mpremote"]) == "mpremote exited 3"


def test_reset_arduino_touches_1200(monkeypatch):
    from openmv_ota.flash import runner
    opened = []
    monkeypatch.setattr(device, "_open_1200", lambda port: opened.append(port))
    monkeypatch.setattr(runner, "run_quiet",
                        lambda argv: (_ for _ in ()).throw(AssertionError("no mpremote")))
    assert device.reset(_arduino_raw(), device.Camera("/dev/ttyACM0", None),
                        mpremote=["mpremote"]) is None
    assert opened == ["/dev/ttyACM0"]


def test_comports_wraps_pyserial(monkeypatch):
    monkeypatch.setattr("serial.tools.list_ports.comports", lambda: ["p0"])
    assert device._comports() == ["p0"]


def test_open_1200_opens_at_1200_and_closes(monkeypatch):
    import serial
    made = {}

    class _FakeSerial:
        def __init__(self, port, baud):
            made["port"], made["baud"], made["closed"] = port, baud, False

        def close(self):
            made["closed"] = True

    monkeypatch.setattr(serial, "Serial", _FakeSerial)
    device._open_1200("/dev/ttyACM0")
    assert made == {"port": "/dev/ttyACM0", "baud": 1200, "closed": True}


class _Serial:
    """A camera's port: takes ``ok`` writes in all, then is gone (it reset into its
    bootloader)."""
    opened = []

    def __init__(self, port, baud, **kw):
        if port == "/dev/missing":
            raise OSError("no such port")
        self.port, self.baud, self.writes, self.closed = port, baud, [], False
        _Serial.opened.append(self)

    def write(self, data):
        if sum(len(s.writes) for s in _Serial.opened) >= self.ok:
            raise OSError("write failed: device disconnected")
        self.writes.append(data)

    def close(self):
        self.closed = True
        if self.port == "/dev/bad-close":
            raise OSError("already gone")


@pytest.fixture
def real_interrupt(monkeypatch):
    import serial
    monkeypatch.setattr(device, "_interrupt", _INTERRUPT_REAL)
    monkeypatch.setattr(serial, "Serial", _Serial)
    monkeypatch.setattr(device.time, "sleep", lambda s: None)
    _Serial.opened = []
    return _Serial


_INTERRUPT_REAL = device._interrupt


_SYNC_PACKET = bytes.fromhex("aad5000000000000b0ac")      # PROTO_SYNC, as the firmware frames it
_BOOT_PACKET = bytes.fromhex("aad5000000110000cf2f")      # SYS_BOOT


def test_the_protocol_packets_are_framed_as_the_firmware_checks_them():
    """Header-only packets: the sync word little-endian, sequence 0, channel 0, no flags, the
    opcode, no payload, then the CRC16 (polynomial 0xF94F, init 0xFFFF) of the eight bytes
    before it (checked against the table in openmv's common/omv_crc.c)."""
    assert device._crc16(_SYNC_PACKET[:8]) == 0xACB0
    assert device._crc16(_BOOT_PACKET[:8]) == 0x2FCF
    assert device._protocol_packet(device._PROTOCOL_OP_SYNC) == _SYNC_PACKET
    assert device._protocol_packet(device._PROTOCOL_OP_SYS_BOOT) == _BOOT_PACKET
    assert device._PROTOCOL_BAUD == 921600


@pytest.mark.parametrize("ok, port", [(99, "/dev/ttyACM0"), (4, "/dev/ttyACM0"),
                                      (1, "/dev/ttyACM0"), (0, "/dev/bad-close")])
def test_the_interrupt_asks_over_the_protocol_then_the_repl_and_never_raises(real_interrupt,
                                                                             ok, port):
    """First the IDE protocol's SYS_BOOT at its magic baud rate (what a locked camera, which has
    no REPL, takes), then the one REPL write repeated a few times."""
    real_interrupt.ok = ok
    device._interrupt(port)
    proto, repl = real_interrupt.opened
    assert (proto.baud, repl.baud) == (921600, 115200) and proto.closed and repl.closed
    assert proto.writes == [_SYNC_PACKET, _BOOT_PACKET][:ok]
    assert repl.writes == [device._INTERRUPT] * max(0, min(ok - 2, device._INTERRUPT_TRIES))
    assert device._INTERRUPT.startswith(b"\r\x03\x03") and b"machine.bootloader()" in \
        device._INTERRUPT
    device._interrupt("/dev/missing")                     # no port to open: nothing to do


def test_a_camera_that_takes_the_interrupt_skips_mpremote(monkeypatch, capsys):
    """Interrupted, it reboots (its watchdog bit) and comes back on another port; interrupted
    again, it stays off USB: in its bootloader. mpremote never runs."""
    monkeypatch.setattr(device, "_INTERRUPT_FOR_S", 60)
    cam = [_Port(0x37C5, 0x1204, "/dev/ttyACM0", "SN1")]
    back = [_Port(0x37C5, 0x1204, "/dev/ttyACM1", "SN1")]
    looks = iter([cam, [], back] + [[]] * 1000)
    hit = []
    monkeypatch.setattr(device, "_interrupt", lambda port: hit.append(port))
    monkeypatch.setattr(device, "_comports", lambda: next(looks))
    clock = (i / 10 for i in range(100_000))
    monkeypatch.setattr(device.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(device.time, "sleep", lambda s: None)
    monkeypatch.setattr("openmv_ota.flash.runner.run_quiet",
                        lambda argv: pytest.fail("mpremote ran after the camera had gone"))
    assert device.reset(_dfu_raw(), device.Camera("/dev/ttyACM0", "SN1"),
                        mpremote=["mpremote"]) is None
    assert hit == ["/dev/ttyACM0", "/dev/ttyACM1"]
    assert "rebooting into its bootloader" in capsys.readouterr().err


def test_a_camera_that_ignores_the_interrupt_falls_back_to_mpremote(monkeypatch):
    monkeypatch.setattr(device, "_INTERRUPT_FOR_S", 2)
    monkeypatch.setattr(device, "_interrupt", lambda port: None)
    monkeypatch.setattr(device, "_comports",
                        lambda: [_Port(0x37C5, 0x1204, "/dev/ttyACM0", "SN1")])
    clock = (i / 10 for i in range(100_000))
    monkeypatch.setattr(device.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(device.time, "sleep", lambda s: None)
    ran = []
    monkeypatch.setattr("openmv_ota.flash.runner.run_quiet",
                        lambda argv: (ran.append(argv), (1, "EIO"))[1])
    assert device.reset(_dfu_raw(), device.Camera("/dev/ttyACM0", "SN1"),
                        mpremote=["mpremote"]) == "EIO"
    assert ran and ran[0][-1] == "import machine; machine.bootloader()"
