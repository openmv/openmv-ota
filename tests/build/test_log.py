"""Host tests for the device OTA logging config (device/openmv_log.py, frozen as openmv_log).

Loaded as a file module (under the openmv_ota name) so coverage measures it. The pure
timestamp/line formatting is checked here; the logging-record formatter, the UART/handler
setup, and the enable block are device-only (``pragma: no cover``).
"""

import importlib.util
from pathlib import Path

_SRC = Path(__file__).resolve().parents[2] / "src/openmv_ota/build/device/openmv_log.py"
_spec = importlib.util.spec_from_file_location("openmv_ota._log_under_test", str(_SRC))
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)


def test_stamp_wallclock_when_rtc_set():
    # The RTC is set (year >= 2023) by the time the installer runs (TLS needs it).
    assert _mod._stamp((2026, 6, 25, 12, 34, 56, 0, 0), 999) == "2026-06-25 12:34:56"
    assert _mod._stamp((2023, 1, 2, 3, 4, 5, 0, 0), 0) == "2023-01-02 03:04:05"


def test_stamp_uptime_when_rtc_unset():
    # Before NTP (e.g. in boot.py) the RTC reads the MicroPython epoch -> uptime instead.
    assert _mod._stamp((2000, 1, 1, 0, 0, 0, 0, 0), 12345) == "   12.345"
    assert _mod._stamp((2022, 12, 31, 0, 0, 0, 0, 0), 1) == "    0.001"


def test_format():
    assert _mod._format("12.345", "INFO", "openmv_ota", "hi") == "[12.345] INFO openmv_ota: hi"
    assert (_mod._format("2026-06-25 12:34:56", "WARNING", "openmv_ota", "x")
            == "[2026-06-25 12:34:56] WARNING openmv_ota: x")


def test_logger_is_off_by_default():
    # No handler + level above CRITICAL == silent until the user enables it.
    import logging
    assert _mod.log.level > logging.CRITICAL


def test_bench_uart_absent_is_none():
    # Production board (no bench file) -> the log stays off, no UART opened.
    assert _mod._bench_uart("/no/such/hilcov_uart") is None


def test_bench_uart_reads_the_bus(tmp_path):
    # The HIL bench opt-in: the file names the P4/P5 UART bus to stream the log to.
    f = tmp_path / ".hilcov_uart"
    f.write_text("3\n")
    assert _mod._bench_uart(str(f)) == 3


def test_bench_uart_searches_every_volume(tmp_path, monkeypatch):
    """What USB-MSC exposes VARIES BY BOARD: with an SD card inserted it is the card (/sdcard),
    without one it is internal flash (/flash). The harness drops .hilcov_uart onto whatever MSC
    shows, so a single hardcoded path would silently find nothing on an SD-equipped board -- no
    coverage UART, every marker gone, and a run that looks like a dead board instead of a misplaced
    file."""
    sd = tmp_path / "sdcard"
    sd.mkdir()
    (sd / ".hilcov_uart").write_text("4")
    assert _mod._bench_uart([str(tmp_path / "flash" / ".hilcov_uart"),
                             str(sd / ".hilcov_uart")]) == 4


def test_bench_uart_default_prefers_the_sd_volume():
    """SD first: when a card is present it is what MSC shows, so it is where the file will be."""
    assert _mod._BENCH_VOLUMES[0] == "/sdcard"
    assert "/flash" in _mod._BENCH_VOLUMES


def test_bench_uart_still_accepts_a_single_path(tmp_path):
    """A str must not be iterated character by character (that would open("/") and friends)."""
    f = tmp_path / ".hilcov_uart"
    f.write_text("2")
    assert _mod._bench_uart(str(f)) == 2


def test_the_romfs_is_searched_for_the_bench_uart_file():
    """The bench must be able to BAKE .hilcov_uart into the golden image.

    Delivered to /flash it needs a working CDC, and a scenario whose app has armed a watchdog makes
    that impossible: every REPL touch kills the app, the feed stops, the watchdog bites, and the
    board reboots into the same armed app. The leg that follows `watchdog`/`watchdog_bite` then
    never receives the file, logs to USB, and reads as a dead board while being perfectly healthy.
    /rom needs no CDC, no REPL and no writable filesystem."""
    _BENCH_VOLUMES = _mod._BENCH_VOLUMES
    assert "/rom" in _BENCH_VOLUMES
    # ...and LAST: a writable copy must still win, so a board can be re-pointed without a reflash.
    assert _BENCH_VOLUMES.index("/rom") == len(_BENCH_VOLUMES) - 1


def test_a_romfs_bench_file_is_actually_read(tmp_path):
    """End to end through the real lookup, not just the constant."""
    rom = tmp_path / "rom"
    rom.mkdir()
    (rom / ".hilcov_uart").write_text("7\n")
    assert _mod._bench_uart([str(rom / ".hilcov_uart")]) == 7


# --- taking the bus off the REPL ------------------------------------------------
# The Portenta's UART1 is MICROPY_HW_UART_REPL, so the log's stream and the REPL want
# the same bus. Two owners is a feedback loop: the REPL reads RX, a 0x04 there is a soft
# reboot, and the banner goes back out the same TX to be read again -- 8.3 million lines
# in four minutes on the bench. These pin the part that decides whether to detach, which
# is the part that can silently do nothing and leave the loop in place.

class _FakePyb:
    def __init__(self, current):
        self._current = current
        self.detached = False

    def repl_uart(self, *a):
        if a:                                   # setting
            assert a[0] is None
            self._current = None
            self.detached = True
            return None
        return self._current


def _with_pyb(monkeypatch, fake):
    import sys
    monkeypatch.setitem(sys.modules, "pyb", fake)


def test_the_repl_is_released_only_from_the_logs_own_bus(monkeypatch):
    # a pyb UART reprs as "UART(1, baudrate=115200, bits=8, ...)"
    fake = _FakePyb("UART(1, baudrate=115200, bits=8, parity=None, stop=1, flow=0)")
    _with_pyb(monkeypatch, fake)
    _mod._release_repl(1)
    assert fake.detached, "the REPL on the log's own bus must be detached"

    other = _FakePyb("UART(3, baudrate=115200, bits=8, parity=None, stop=1, flow=0)")
    _with_pyb(monkeypatch, other)
    _mod._release_repl(1)
    assert not other.detached, "a REPL on someone else's UART is their console -- leave it"


def test_releasing_the_repl_is_a_no_op_where_there_is_nothing_to_release(monkeypatch):
    none = _FakePyb(None)                      # REPL is on USB, the ordinary case
    _with_pyb(monkeypatch, none)
    _mod._release_repl(1)
    assert not none.detached

    class _NoReplUart:                          # a pyb without the call at all
        pass
    _with_pyb(monkeypatch, _NoReplUart())
    _mod._release_repl(1)                       # must not raise

    import sys
    monkeypatch.delitem(sys.modules, "pyb", raising=False)
    monkeypatch.setattr(sys, "path", [p for p in sys.path])
    _mod._release_repl(1)                       # no pyb at all (mimxrt/alif): must not raise


def _volumes_searched(monkeypatch, closed):
    """The paths the default lookup opens, in order (none of them exists on the host)."""
    seen = []

    def fake_open(path, *a, **k):
        seen.append(path)
        raise OSError(2, path)
    monkeypatch.setattr(_mod, "open", fake_open, raising=False)
    assert _mod._bench_uart(closed=closed) is None
    return seen


def test_an_open_camera_searches_every_volume_for_the_bench_file(monkeypatch):
    assert _volumes_searched(monkeypatch, False) == [v + "/.hilcov_uart" for v in _mod._BENCH_VOLUMES]


def test_a_locked_camera_takes_the_bench_file_only_from_its_signed_image(monkeypatch):
    """Whoever holds a locked camera can write its card or its USB drive; a file there must not
    turn the DEBUG log on out a UART. The signed image is the one place the bench can still put it."""
    assert _volumes_searched(monkeypatch, True) == ["/rom/.hilcov_uart"]


def test_the_lookup_asks_the_firmwares_lockdown_module_whether_the_camera_is_locked(monkeypatch):
    """Unasked, the lookup takes the answer from the firmware's ``lockdown`` module; a firmware
    without one has no lockdown, so every volume is searched."""
    import sys
    import types
    monkeypatch.delitem(sys.modules, "lockdown", raising=False)
    assert _volumes_searched(monkeypatch, None) == [v + "/.hilcov_uart" for v in _mod._BENCH_VOLUMES]
    for locked, want in ((True, ["/rom/.hilcov_uart"]),
                         (False, [v + "/.hilcov_uart" for v in _mod._BENCH_VOLUMES])):
        monkeypatch.setitem(sys.modules, "lockdown", types.SimpleNamespace(closed=lambda locked=locked: locked))
        assert _volumes_searched(monkeypatch, None) == want
