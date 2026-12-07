"""Arduino MCUboot boards enter DFU by 1200-baud touch ONLY -- never by catching a reset window.

The OpenMV bootloader presents a brief DFU window on every reset, so `dfu_reset_catch` starts a
`dfu-util -w` and pulses nRST to catch it. MCUboot has no such window: the pulse just reboots the
app while `-w` waits for a bootloader id that never enumerates. That is not a slow failure, it is
an unbounded one -- and it is silent, because the board stays alive and keeps logging.

Measured on the bench: `flash erase --in-bootloader` behind an nRST pulse left
`dfu-util -w -d ,2341:035b` waiting 11 minutes while the Portenta sat enumerated as 2341:045b (its
runtime CDC). The job never reached its publish step, so the device check-ins that WERE happening
found no release -- a hang that reads on the log like an OTA/offer bug.

These tests pin the entry rules, because every symptom of breaking them points somewhere else.
"""

import inspect
import os
import sys

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
_CIHIL = os.path.abspath(os.path.join(_HERE, "..", "..", "ci", "hil"))
sys.path.insert(0, _CIHIL)
os.environ.setdefault("WIFI_SSID", "")
os.environ.setdefault("WIFI_PASSWORD", "")

import ota_cycle  # noqa: E402  (ci/hil, added to sys.path above)

_SRC = open(os.path.join(_CIHIL, "ota_cycle.py")).read()
_ARDUINO = [b for b, c in ota_cycle.BOARDS.items() if c.get("flash") == "arduino_cli"]


def _body(name):
    """A function's source, docstring stripped -- these helpers document the very hazards they
    avoid ("an mpremote probe kills the app"), so scanning the raw text matches the prose and not
    the behaviour. Assert against what the function DOES."""
    src = _SRC.split("def %s(" % name)[1].split("\ndef ")[0]
    while '"""' in src:                      # drop each docstring//comment block in turn
        head, _, rest = src.partition('"""')
        _, _, tail = rest.partition('"""')
        src = head + tail
    return "\n".join(ln.split("#", 1)[0] for ln in src.splitlines())


def test_there_are_arduino_boards_to_protect():
    assert _ARDUINO, "expected at least one arduino_cli board (Nicla/Portenta)"


@pytest.mark.parametrize("board", _ARDUINO)
def test_dfu_reset_catch_refuses_arduino_boards(board, monkeypatch):
    """The wrong primitive must be impossible to use by accident, not merely discouraged."""
    called = []
    monkeypatch.setattr(ota_cycle, "jlink_reset_pulse", lambda b: called.append(b))
    with pytest.raises(RuntimeError, match="no DFU window|wrong primitive"):
        ota_cycle.dfu_reset_catch(board, ["dfu-util"])
    assert not called, "must refuse BEFORE pulsing the reset line"


@pytest.mark.parametrize("board", _ARDUINO)
def test_erase_recovery_never_pulses_reset_on_arduino(board, monkeypatch):
    """recover_erase_romfs is the call that hung. On an Arduino it must take the touch path."""
    monkeypatch.setattr(ota_cycle, "_dfu_present", lambda: False)
    monkeypatch.setattr(os.path, "exists", lambda p: True)          # a runtime port is enumerated
    pulses, ran = [], []
    monkeypatch.setattr(ota_cycle, "jlink_reset_pulse", lambda b: pulses.append(b))
    monkeypatch.setattr(ota_cycle, "sh",
                        lambda cmd, **kw: (ran.append(cmd), (0, ""))[1])
    assert ota_cycle.recover_erase_romfs(board) is True
    assert not pulses, "no nRST on an Arduino -- it cannot produce a DFU window"
    assert ran, "expected the erase command to actually run"
    assert "--in-bootloader" not in ran[-1], (
        "not in DFU yet -- the CLI must do its own 1200-baud touch, not be told to skip it")


@pytest.mark.parametrize("board", _ARDUINO)
def test_already_in_dfu_skips_the_touch(board, monkeypatch):
    """A board sitting in DFU has no CDC to touch; write to it directly instead of waiting."""
    monkeypatch.setattr(ota_cycle, "_dfu_present", lambda: True)
    ran = []
    monkeypatch.setattr(ota_cycle, "sh", lambda cmd, **kw: (ran.append(cmd), (0, ""))[1])
    rc, _ = ota_cycle._arduino_dfu_run(board, ["openmv-ota", "flash"], "t", timeout=5)
    assert rc == 0 and "--in-bootloader" in ran[-1]


@pytest.mark.parametrize("board", _ARDUINO)
def test_no_dfu_and_no_port_fails_fast(board, monkeypatch):
    """Neither route available -> return an error NOW. Waiting cannot conjure a bootloader, and a
    wait here is exactly what burned the 11 minutes."""
    monkeypatch.setattr(ota_cycle, "_dfu_present", lambda: False)
    monkeypatch.setattr(os.path, "exists", lambda p: False)
    monkeypatch.setattr(ota_cycle, "arduino_revive", lambda b: False)   # the double-tap showed nothing
    monkeypatch.setattr(ota_cycle, "sh",
                        lambda *a, **k: pytest.fail("must not run a dfu-util command"))
    rc, out = ota_cycle._arduino_dfu_run(board, ["openmv-ota"], "t", timeout=5)
    assert rc != 0 and "power cycle" in out


@pytest.mark.parametrize("board", _ARDUINO)
def test_no_dfu_and_no_port_double_taps_into_dfu_first(board, monkeypatch):
    """A board off USB altogether is a torn firmware image, not a lost cause: double-tap its reset
    line into DFU and write from there (--in-bootloader), the way an already-in-DFU board is."""
    monkeypatch.setattr(ota_cycle, "_dfu_present", lambda: False)
    monkeypatch.setattr(os.path, "exists", lambda p: False)
    revived, ran = [], []
    monkeypatch.setattr(ota_cycle, "arduino_revive", lambda b: revived.append(b) or True)
    monkeypatch.setattr(ota_cycle, "sh", lambda cmd, **k: ran.append(cmd) or (0, ""))
    monkeypatch.setattr(ota_cycle, "log", lambda m: None)
    rc, _ = ota_cycle._arduino_dfu_run(board, ["openmv-ota"], "t", timeout=5)
    assert rc == 0 and revived == [board]
    assert ran == [["openmv-ota", "--in-bootloader"]]


def test_dfu_present_never_waits():
    """`-l` lists what is enumerated now; a `-w` here would reintroduce the unbounded wait."""
    body = _body("_dfu_present")
    assert '"-l"' in body and '"-w"' not in body


def test_arduino_flash_does_not_use_the_reset_window():
    body = _body("_flash_arduino_cli")
    assert "dfu_reset_catch" not in body, "MCUboot has no reset DFU window to catch"
    assert "_arduino_dfu_run" in body


# ---------------------------------------------------------------------------
# Boot-time budget. Measured on the bench (J-Link reset -> /dev/ttyACM0):
_PORTENTA_BOOT_S = 31.7
# The old code slept a flat 15 s after a factory flash and then retried every ~11 s WITH A RESET in
# the loop, so a healthy board never finished booting once. The run failed with "golden did not
# mount a valid romfs" against a board that was running that exact golden minutes later.


def test_await_cdc_budget_clears_the_measured_boot():
    """The budget must exceed the measured boot with real margin, not sit near it."""
    budget = inspect.signature(ota_cycle._await_cdc).parameters["budget"].default
    assert budget > 3 * _PORTENTA_BOOT_S, (
        "budget %ss leaves no margin over a %ss boot" % (budget, _PORTENTA_BOOT_S))


def test_await_cdc_returns_as_soon_as_the_board_answers(monkeypatch):
    """Costs nothing on a healthy board: no waiting once it responds."""
    monkeypatch.setattr(ota_cycle, "_cdc_responsive", lambda *a, **k: True)
    monkeypatch.setattr(ota_cycle.time, "sleep",
                        lambda s: pytest.fail("must not sleep once the board answers"))
    assert ota_cycle._await_cdc("ARDUINO_PORTENTA_H7") is True


def test_await_cdc_gives_up_and_reports(monkeypatch):
    monkeypatch.setattr(ota_cycle, "_cdc_responsive", lambda *a, **k: False)
    monkeypatch.setattr(ota_cycle.time, "sleep", lambda s: None)
    assert ota_cycle._await_cdc("ARDUINO_PORTENTA_H7", budget=0) is False


def test_arduino_flash_never_sleeps_a_flat_guess():
    """A fixed sleep cannot cover a 33s boot; the wait must be driven by the board's own output."""
    assert "time.sleep(15)" not in _body("_flash_arduino_cli")


@pytest.mark.parametrize("board", _ARDUINO)
def test_ensure_cdc_waits_before_it_resets(board, monkeypatch):
    """Patient first, assertive after. Resetting on the FIRST attempt restarts a 33 s boot on every
    retry so none ever finishes; never resetting at all leaves a genuinely wedged board wedged, and
    the run dies before it flashes with "neither a DFU device nor a port". A core reset revives this
    board from no-USB-at-all in ~33 s, so it belongs on the later attempts."""
    monkeypatch.setattr(ota_cycle, "_cdc_responsive", lambda *a, **k: False)
    monkeypatch.setattr(ota_cycle, "_dfu_leave", lambda b: False)
    monkeypatch.setattr(ota_cycle, "_board_absent", lambda: False)     # a port, just not answering
    monkeypatch.setattr(ota_cycle, "sh", lambda *a, **k: (1, ""))
    order = []
    monkeypatch.setattr(ota_cycle, "_await_boot", lambda b, **k: order.append("wait") or False)
    monkeypatch.setattr(ota_cycle, "jlink_core_reset", lambda b, **k: order.append("reset"))
    monkeypatch.setattr(ota_cycle, "jlink_reset_pulse",
                        lambda *a, **k: pytest.fail("never the nRST pin on an Arduino"))
    ota_cycle._ensure_cdc(board)
    assert order[0] == "wait", "the first attempt must not reset a board that may just be booting"
    assert "reset" in order, "a wedged board must eventually get the reset that revives it"


@pytest.mark.parametrize("board", _ARDUINO)
def test_ensure_cdc_double_taps_a_board_that_is_off_usb(board, monkeypatch):
    """No port AND no DFU is a torn firmware image (run 40444283788): a core reset just re-runs it.
    After the patient first attempt, the board gets a reset double-tap into DFU instead."""
    monkeypatch.setattr(ota_cycle, "_cdc_responsive", lambda *a, **k: False)
    monkeypatch.setattr(ota_cycle, "_dfu_leave", lambda b: False)
    monkeypatch.setattr(ota_cycle, "_board_absent", lambda: True)
    monkeypatch.setattr(ota_cycle, "ykush_power_cycle", lambda b: False)   # no hub on this node
    monkeypatch.setattr(ota_cycle, "sh", lambda *a, **k: (1, ""))
    order = []
    monkeypatch.setattr(ota_cycle, "_await_boot", lambda b, **k: order.append("wait") or False)
    monkeypatch.setattr(ota_cycle, "arduino_revive", lambda b: order.append("revive") or True)
    monkeypatch.setattr(ota_cycle, "jlink_core_reset",
                        lambda *a, **k: pytest.fail("a core reset only re-runs the torn image"))
    monkeypatch.setattr(ota_cycle, "jlink_reset_pulse",
                        lambda *a, **k: pytest.fail("never the single nRST pulse on an Arduino"))
    ota_cycle._ensure_cdc(board)
    assert order == ["wait", "revive", "revive"]


@pytest.mark.parametrize("board", _ARDUINO)
def test_ensure_cdc_never_pulses_the_pin(board, monkeypatch):
    """The nRST PIN specifically: it leaves the core halted with no USB at all. (The debug-CORE
    reset is fine and necessary -- see test_ensure_cdc_waits_before_it_resets.)"""
    monkeypatch.setattr(ota_cycle, "_cdc_responsive", lambda *a, **k: False)
    monkeypatch.setattr(ota_cycle, "_dfu_leave", lambda b: False)   # not in DFU -> the wait path
    monkeypatch.setattr(ota_cycle, "sh", lambda *a, **k: (1, ""))
    waits = []
    monkeypatch.setattr(ota_cycle, "_await_boot", lambda b, **k: waits.append(b) or False)
    monkeypatch.setattr(ota_cycle, "jlink_core_reset", lambda *a, **k: None)
    monkeypatch.setattr(ota_cycle, "jlink_reset_pulse",
                        lambda *a, **k: pytest.fail("must not pulse the nRST pin on an Arduino"))
    ota_cycle._ensure_cdc(board)          # allow_erase defaults False -> returns after the retries
    assert waits, "expected the board to be given time to boot"


def test_swd_boards_reset_through_the_core_not_the_pin():
    """On a board WITH working SWD the pin must stay untouched -- a pulse whose follow-up connect
    fails leaves the core halted with no USB (measured on the Portenta, dark for minutes). The pin
    is only for boards that have no SWD to use, where nothing can halt the core anyway."""
    body = _body("jlink_core_reset")
    swd_branch = body.split('if BOARDS[board].get("jlink_swd", True):')[1].split("else:")[0]
    assert "connect" in swd_branch
    assert "SetRESET" not in swd_branch and "ClrRESET" not in swd_branch


def test_arduino_flash_watches_the_uart_and_does_not_probe():
    """The post-flash wait must be passive. An mpremote probe Ctrl-C's the app dead (KeyboardInterrupt
    is a BaseException the app's `except Exception` misses), which is what froze every boot at
    `data: path`."""
    body = _body("_flash_arduino_cli")
    assert "_await_boot" in body
    assert "_await_cdc" not in body, "the passive wait must replace the probe, not sit beside it"


def test_arduino_flash_only_watches_after_leave():
    """`:leave` needs NO help. Measured by running the harness's own flash command by hand and
    touching nothing: USB drops at :leave and the board re-enumerates 31 s later on its own, app
    checking in. An earlier version of this test asserted the opposite -- that belief came from runs
    where the probing that followed the flash was killing the app, and it cost a wasted cycle."""
    body = _body("_flash_arduino_cli")
    assert "_await_boot" in body
    # A pre-flash reset is fine (it is how a wedged board is reached at all), and so is one inside
    # the RETRY path -- a device stalled in dfuERROR has to be reset out of DFU or every attempt
    # repeats the same stall. What must NOT happen is resetting after a SUCCESSFUL write: :leave
    # self-recovers, so a reset there is churn that restarts a 33 s boot. The attempt loop ends at
    # the raise, so everything after that is the success path.
    after_flash = body.split("after 3 attempts")[-1]
    assert "jlink_core_reset" not in after_flash, ":leave self-recovers; no reset after the write"
    assert "_ensure_cdc" not in after_flash, (
        "nothing may probe the CDC after the flash -- that is what killed the app")


def test_await_boot_is_passive(monkeypatch):
    """It must never open the CDC: that is the whole point."""
    body = _body("_await_boot")
    assert "_cdc_responsive" not in body, "_await_boot must never probe the CDC itself"
    # only the no-capture fallback may delegate to the probing waiter, and it must be guarded
    assert body.index("_CAP is None") < body.index("_await_cdc")


def test_await_boot_ignores_a_previous_boots_lines(monkeypatch):
    """A marker already in the buffer is a STALE boot -- counting it would return instantly and skip
    the wait entirely."""
    class Cap:
        raw = ["boot: ready, running app"]        # left over from before the flash
    monkeypatch.setattr(ota_cycle, "_CAP", Cap())
    monkeypatch.setattr(ota_cycle.time, "sleep", lambda s: None)
    assert ota_cycle._await_boot("ARDUINO_PORTENTA_H7", budget=0) is False


def test_await_boot_sees_a_fresh_marker(monkeypatch):
    class Cap:
        raw = []
    cap = Cap()
    monkeypatch.setattr(ota_cycle, "_CAP", cap)
    monkeypatch.setattr(ota_cycle.time, "sleep",
                        lambda s: cap.raw.append("INFO openmv_ota: boot: ready, running app"))
    assert ota_cycle._await_boot("ARDUINO_PORTENTA_H7", budget=30) is True


def _clocked(monkeypatch, raw):
    class Cap:
        pass
    cap = Cap()
    cap.raw = raw
    clock = [0.0]
    monkeypatch.setattr(ota_cycle, "_CAP", cap)
    monkeypatch.setattr(ota_cycle.time, "time", lambda: clock[0])
    monkeypatch.setattr(ota_cycle.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s))


# Before the mark, the old firmware's last boot; after it, its soft reboot as the CLI drives it into
# DFU, then the stub installing the new firmware and that firmware's boot -- all before the wait.
_FLASHED = ["INFO openmv_ota: boot: ready, running app",
            "INFO openmv_ota: boot: ready, running app",
            "stub: version 0x00000001",
            "stub: installing slot 0x00000001",
            "stub: boot normal",
            "INFO openmv_ota: boot: ready, running app"]


def test_await_boot_takes_a_boot_that_came_before_the_call(monkeypatch):
    """The OPENMV4P and the AE3 boot the new firmware before the flash command returns, so the
    wait counts from the flash's mark, not from its own call."""
    _clocked(monkeypatch, list(_FLASHED))
    assert ota_cycle._await_boot("OPENMV4P", budget=180, since=1,
                                 after="stub: version") is True
    assert ota_cycle.time.time() == 0.0, "a boot already there must not cost a single poll"


def test_await_boot_skips_the_old_firmwares_reboots_before_the_install(monkeypatch):
    """A soft reboot of the old firmware after the mark is not the new firmware's boot."""
    _clocked(monkeypatch, _FLASHED[:2])
    assert ota_cycle._await_boot("OPENMV4P", budget=10, since=1,
                                 after="stub: version") is False


def test_await_boot_takes_a_boot_with_no_install(monkeypatch):
    """The AE3's last factory flash of a leg: the stub converts the slot written in the clear and
    finds its record matching, so it installs nothing -- and prints no install line."""
    _clocked(monkeypatch, ["INFO openmv_ota: boot: ready, running app",
                           "INFO openmv_ota: boot: ready, running app",
                           "stub: ospi jedec 0x00c28039",
                           "stub: version 0x00000001",
                           "stub: slot in the clear: converting",
                           "stub: record matches 0x00000001",
                           "stub: firmware area verified",
                           "stub: boot normal",
                           "INFO openmv_ota: boot: ready, running app"])
    assert ota_cycle._await_boot("OPENMV_AE3", budget=180, since=1, after="stub: version") is True
    assert ota_cycle.time.time() == 0.0


def test_await_boot_waits_for_the_boot_after_an_install(monkeypatch):
    raw = _FLASHED[:4]
    _clocked(monkeypatch, raw)
    tick = ota_cycle.time.sleep
    monkeypatch.setattr(ota_cycle.time, "sleep", lambda s: tick(s) or raw.append(_FLASHED[5]))
    assert ota_cycle._await_boot("OPENMV4P", budget=10, since=1,
                                 after="stub: version") is True


def test_the_factory_flash_waits_from_its_mark_for_the_boot_after_the_install():
    body = _body("_flash_dfu_cli")
    end = body.index("showed no boot")
    call = body[body.rindex("_await_boot(", 0, end):end]
    assert "since=_FLASH_MARK" in call
    assert 'after="stub: version"' in call


def test_bench_app_reports_a_keyboardinterrupt_death():
    """The app must not die silently when the harness Ctrl-C's it -- that silence is what made a
    perfectly healthy board look hung."""
    src = ota_cycle.bench_main_py("ARDUINO_PORTENTA_H7", "wifi")
    assert "except BaseException" in src
    assert "app: CRASHED" in src


# ---------------------------------------------------------------------------
# Driving the board without the REPL: DFU to flash, UART to observe, J-Link to reset, USB-MSC for
# the bench files. The CDC probe is what killed the app, so the goal is to need the CDC nowhere.




def test_msc_disk_refuses_to_guess_between_cameras(monkeypatch):
    """Two cameras on one node -> picking either is a coin flip that writes to the wrong board."""
    monkeypatch.setattr(ota_cycle.glob, "glob", lambda p: ["/dev/a-part1", "/dev/b-part1"])
    assert ota_cycle._msc_disk() is None


def test_bench_app_prints_its_device_id():
    """So the harness never takes the REPL to learn it."""
    assert "app: device_id" in ota_cycle.bench_main_py("ARDUINO_PORTENTA_H7", "wifi")


def test_verify_from_uart_rejects_a_pre_flash_mount(monkeypatch):
    """A `boot: mounted` from BEFORE the flash would verify the image the flash just replaced."""
    class Cap:
        raw = ["INFO openmv_ota: boot: mounted A (payload 16777216)",
               "INFO openmv_ota: app: device_id ABC123"]      # both STALE, pre-flash
    monkeypatch.setattr(ota_cycle, "_CAP", Cap())
    monkeypatch.setattr(ota_cycle, "_FLASH_MARK", 2)          # the flash came AFTER those lines
    monkeypatch.setattr(ota_cycle.time, "sleep", lambda s: None)
    monkeypatch.setattr(ota_cycle, "verify_golden", lambda: "FELL-BACK")
    assert ota_cycle.verify_golden_uart("ARDUINO_PORTENTA_H7", budget=0) == "FELL-BACK"


def test_verify_from_uart_accepts_the_boot_the_flash_caused(monkeypatch):
    """The boot being verified happens between the flash and this call -- keying "fresh" off the
    CALL would demand a second boot nothing triggers, failing a board whose golden came up fine."""
    class Cap:
        raw = ["INFO openmv_ota: boot: mounted A (payload 16777216)",
               "INFO openmv_ota: app: device_id ABC123"]
    monkeypatch.setattr(ota_cycle, "_CAP", Cap())
    monkeypatch.setattr(ota_cycle, "_FLASH_MARK", 0)          # flash preceded both lines
    monkeypatch.setattr(ota_cycle.time, "sleep", lambda s: None)
    assert ota_cycle.verify_golden_uart("ARDUINO_PORTENTA_H7", budget=30) == "ABC123"


def test_verify_from_uart_returns_the_id(monkeypatch):
    cap = type("C", (), {"raw": []})()
    monkeypatch.setattr(ota_cycle, "_CAP", cap)
    monkeypatch.setattr(ota_cycle, "_FLASH_MARK", 0)

    def boot(_s):
        cap.raw.append("INFO openmv_ota: boot: mounted A (payload 16777216)")
        cap.raw.append("INFO openmv_ota: app: device_id DEADBEEF")
    monkeypatch.setattr(ota_cycle.time, "sleep", boot)
    assert ota_cycle.verify_golden_uart("ARDUINO_PORTENTA_H7", budget=30) == "DEADBEEF"


def test_verify_from_uart_never_execs():
    body = _body("verify_golden_uart")
    assert "device_exec" not in body, "the whole point is not to take the REPL"


def test_msc_disk_waits_for_the_board_to_enumerate(monkeypatch):
    """The disk only exists once the firmware is up (~33 s). Checking once and giving up falls back
    to the REPL -- and the REPL kills the app, which resets the board, which unenumerates the disk.
    Observed as a board rebooting once a second with app: CRASHED KeyboardInterrupt() every time."""
    calls = []

    def later(pattern):
        calls.append(pattern)
        return ["/dev/disk/by-id/usb-MicroPy_pyboard_Flash_X-part1"] if len(calls) > 3 else []
    monkeypatch.setattr(ota_cycle.glob, "glob", later)
    monkeypatch.setattr(ota_cycle.time, "sleep", lambda s: None)
    assert ota_cycle._msc_disk(budget=60).endswith("-part1")


def test_msc_disk_gives_up_eventually(monkeypatch):
    monkeypatch.setattr(ota_cycle.glob, "glob", lambda p: [])
    monkeypatch.setattr(ota_cycle.time, "sleep", lambda s: None)
    assert ota_cycle._msc_disk(budget=0) is None


def test_bench_app_stalls_after_a_crash():
    """A KeyboardInterrupt re-fires on restart, so die -> restart -> die spins as fast as the board
    boots: ~30 copies of the crash line inside ONE uart line, drowning the marker stream every
    scenario reads. The stall bounds it to one line every few seconds."""
    src = ota_cycle.bench_main_py("ARDUINO_PORTENTA_H7", "wifi")
    tail = src.split("app: CRASHED")[1]
    assert "sleep(5)" in tail, "the crash path must stall before letting the app restart"


@pytest.mark.parametrize("board", _ARDUINO)
def test_arduino_flash_takes_no_repl_to_reach_the_board(board, monkeypatch):
    """The flash needs a DFU device or an enumerated port -- never the REPL. Probing with mpremote
    Ctrl-C's the app dead, and that is what starts the crash spin."""
    body = _body("_flash_arduino_cli")
    assert "_ensure_cdc" not in body, "an mpremote probe here kills the app it is checking on"
    assert "_dfu_present" in body and "CFG[\"acm\"]" in body


# ---------------------------------------------------------------------------
# Completion for boards the update server never records.


@pytest.mark.parametrize("board", _ARDUINO)
def test_arduino_boards_are_marked_unrecorded(board):
    """The registry flags these board types as never-registered, so the server skips the device-registry write and a run that
    waits on device_record() can never conclude -- it watches until timeout while the device, still
    running, re-installs over and over (observed: repeated `image sha256 does not match the
    manifest` -> fallback -> re-offer, which looked like an OTA bug and was a harness deadlock)."""
    assert ota_cycle.BOARDS[board].get("server_record") is False


def test_recorded_boards_keep_the_server_check():
    """The four green boards ARE recorded; they must not be moved onto marker-only scoring."""
    for board, cfg in ota_cycle.BOARDS.items():
        if cfg.get("flash") != "arduino_cli":
            assert cfg.get("server_record", True) is True, board


def test_marker_scoring_requires_the_full_expect_set():
    """Marker scoring must not be a weaker gate -- `have` is `expect <= marks`, so a scenario still
    has to hit every path it declares."""
    body = _body("run_cycle")
    assert "by_marker" in body
    assert "reached = (have if by_marker else" in body


# ---------------------------------------------------------------------------
# The bench server's anti-rollback OFFER gate.


def test_offer_downgrades_is_off_by_default():
    """Relaxing the offer gate makes the server re-offer a release the device already installed.
    A device left running past its promotion is then told to install the same version forever:
    install -> confirm -> re-offer -> re-install -> `image sha256 does not match the manifest` ->
    fall back to golden -> re-offer. That looks like an OTA fault and is a bench misconfiguration."""
    import inspect

    import bench_server
    assert inspect.signature(bench_server.start).parameters["offer_downgrades"].default is False


def test_only_bad_version_relaxes_the_offer_gate():
    """bad_version exists to feed the device an offer a correct server would never make, so it is
    the one scenario that needs the gate down."""
    body = _SRC.split("srv = bench_server.start(")[1].split("\n\n")[0]
    assert 'offer_downgrades=(args.scenario == "bad_version")' in body


def test_env_omits_the_flag_when_not_requested(monkeypatch):
    """Off must mean ABSENT from the env, not present-and-false: the setting is read as a truthy
    string, so "0" would still arm it in some readings."""
    src = open(os.path.join(_CIHIL, "bench_server.py")).read()
    assert '**({"OPENMV_OTA_TEST_OFFER_DOWNGRADES": "1"} if offer_downgrades else {})' in src


# ---------------------------------------------------------------------------
# Reset on a board whose SWD pads are not wired.


def test_both_arduino_boards_use_swd_now():
    """The replacement Nicla has its SWD wired and verified (Found SW-DP 0x6BA02477 -> Cortex-M7
    identified; a core reset genuinely reboots it). The old unit carried jlink_swd: False because
    ITS pads were not connected -- bench state, not a board property, and now stale."""
    for b in ("ARDUINO_NICLA_VISION", "ARDUINO_PORTENTA_H7"):
        assert ota_cycle.BOARDS[b].get("jlink_swd", True) is True, b


def test_reset_script_matches_the_board(monkeypatch, tmp_path):
    """A board WITH usable SWD gets connect+run; one without gets the RESET PIN alone. Sending
    `connect` to a board that cannot answer wastes the whole timeout and reports a failure that is
    not one -- and pulsing the pin on a board that CAN connect risks leaving the core halted.

    Both real Arduino boards have SWD now, so the pin-only branch is exercised with a synthetic
    entry: the branch still has to work for the next board that turns up unwired."""
    written = {}

    def fake_mkstemp(**kw):
        path = tmp_path / "s.jlink"
        return os.open(str(path), os.O_CREAT | os.O_WRONLY), str(path)

    def fake_sh(cmd, **kw):
        if isinstance(cmd, list) and "-CommanderScript" in cmd:
            written["script"] = open(cmd[-1]).read()
        return (0, "")

    monkeypatch.setattr(ota_cycle.tempfile, "mkstemp", fake_mkstemp)
    monkeypatch.setattr(ota_cycle, "sh", fake_sh)
    monkeypatch.setattr(os, "unlink", lambda p: None)

    ota_cycle.jlink_core_reset("ARDUINO_PORTENTA_H7")           # SWD wired
    assert "connect" in written["script"] and "SetRESET" not in written["script"]

    written.clear()
    monkeypatch.setitem(ota_cycle.BOARDS, "SYNTHETIC_NO_SWD",
                        {"jlink_device": "STM32H747XI_M7", "jlink_swd": False})
    ota_cycle.jlink_core_reset("SYNTHETIC_NO_SWD")              # pads not wired
    assert "SetRESET" in written["script"] and "connect" not in written["script"]

def test_verify_accepts_a_FALLBACK_mount(monkeypatch):
    """Golden reached by fallback logs a DIFFERENT line:

        boot: FRONT rejected (trial-failed) -> mounted BACK (payload ...)

    Matching only "boot: mounted" missed every one of those -- which is precisely what the negative
    scenarios produce -- and failed corrupt/bad_key/bad_version against boards that had booted fine."""
    class Cap:
        raw = ["WARNING openmv_ota: boot: FRONT rejected (trial-failed) -> mounted BACK (payload 16777216)",
               "INFO openmv_ota: app: device_id CAFE"]
    monkeypatch.setattr(ota_cycle, "_CAP", Cap())
    monkeypatch.setattr(ota_cycle, "_FLASH_MARK", 0)
    monkeypatch.setattr(ota_cycle.time, "sleep", lambda s: None)
    assert ota_cycle.verify_golden_uart("ARDUINO_PORTENTA_H7", budget=30) == "CAFE"


def test_mount_matcher_does_not_match_the_mounting_step():
    """`boot: slot mounting` is the step BEFORE the mount lands -- treating it as a mount would
    verify a board that has not finished booting."""
    assert ota_cycle._mounted("DEBUG openmv_ota: boot: slot mounting") is False


def test_verify_budget_clears_a_slow_boot():
    """bad_key's mount arrived at the very edge of a 180s budget, leaving no room for the device_id
    line that follows it. The budget must have headroom over a slow boot, not sit on top of it."""
    import inspect
    assert inspect.signature(ota_cycle.verify_golden_uart).parameters["budget"].default >= 300


def test_crash_stall_feeds_an_armed_watchdog():
    """The stall is a harness addition; with a watchdog ARMED it would itself provoke a bite, so a
    stray Ctrl-C would become a spurious reset and break the scenarios that test the watchdog.
    Feed on the app's own cadence: bound the log rate without changing what the watchdog sees."""
    src = ota_cycle.bench_main_py("OPENMV_N6", "lan")
    tail = src.split("app: CRASHED")[1]
    assert "openmv_wdt" in tail and "feed()" in tail
    assert "sleep(5)" in tail, "must still bound the rate when there is no watchdog to feed"


def test_both_arduino_boards_share_the_reduced_suite():
    """Same STM32H747, same CYW4343, same romfs geometry -- so the Nicla takes the Portenta's list
    rather than rediscovering it. Widen only if the bench shows its negative paths behave better."""
    assert (ota_cycle.regression_scenarios("ARDUINO_NICLA_VISION", "wifi")
            == ota_cycle.regression_scenarios("ARDUINO_PORTENTA_H7", "wifi"))


def test_the_arduino_boards_run_the_negative_paths_again():
    """They were dropped at onboarding on a premise that is now stale.

    The four negative paths (rollback, corrupt, corrupt_sha, bad_version) timed out back then with
    `install.*` markers missing -- the device never started the install. But that was BEFORE these
    boards could reliably install anything: they are the ones that hit the ceiling-read bug (a
    256 KiB allocation to read a 68 KiB installer, fatal without external SDRAM) and the
    marker-UART faults that made a healthy board look dead. All fixed, so measure again rather than
    inherit the exclusion.

    `watchdog` is in on measurement (Nicla 291 s, Portenta 1117 s); only the H7 Plus is held out.
    """
    got = ota_cycle.regression_scenarios("ARDUINO_PORTENTA_H7", "wifi")
    for restored in ("rollback", "corrupt", "corrupt_sha", "bad_version", "watchdog",
                     "watchdog_hold"):
        assert restored in got, restored
    assert ota_cycle.regression_scenarios("ARDUINO_NICLA_VISION", "wifi") == got
    # the secondary interface stays delta-only, as for every board
    assert ota_cycle.regression_scenarios("ARDUINO_PORTENTA_H7", "lan") == ["delta"]


def test_the_stable_boards_keep_the_full_suite():
    """Reducing a board's suite must not leak into the boards that carry the negative-path coverage."""
    n6 = ota_cycle.regression_scenarios("OPENMV_N6", "lan")
    for required in ("rollback", "corrupt", "corrupt_sha", "bad_version"):
        assert required in n6


# ---------------------------------------------------------------------------
# Verify must assert the board is on GOLDEN, not merely that something mounted.


def test_verify_rejects_a_board_still_on_the_target(monkeypatch):
    """A scenario runs after the previous one may have PROMOTED the device. If the golden reflash
    silently does not take, the board keeps running that image and everything downstream measures
    the wrong thing -- observed on the N6: watchdog_bite opened its scored window on 1.1.0/FRONT and
    failed 28 minutes later on markers that could never have appeared."""
    class Cap:
        raw = ["INFO openmv_ota: boot: mounted A (payload 16842752)",   # 1.1.0, NOT golden
               "INFO openmv_ota: app: device_id ABC"]
    monkeypatch.setattr(ota_cycle, "_CAP", Cap())
    monkeypatch.setattr(ota_cycle, "_FLASH_MARK", 0)
    monkeypatch.setattr(ota_cycle.time, "sleep", lambda s: None)
    with pytest.raises(RuntimeError, match="did not take"):
        ota_cycle.verify_golden_uart("OPENMV_N6", budget=30)


def test_verify_accepts_golden(monkeypatch):
    class Cap:
        raw = ["INFO openmv_ota: boot: mounted A (payload 16777216)",   # 1.0.0
               "INFO openmv_ota: app: device_id ABC"]
    monkeypatch.setattr(ota_cycle, "_CAP", Cap())
    monkeypatch.setattr(ota_cycle, "_FLASH_MARK", 0)
    monkeypatch.setattr(ota_cycle.time, "sleep", lambda s: None)
    assert ota_cycle.verify_golden_uart("OPENMV_N6", budget=30) == "ABC"


def test_version_packing_matches_the_device():
    """Measured against real boot lines: 1.0.0 -> 16777216, 1.1.0 -> 16842752."""
    assert ota_cycle._packed_version("1.0.0") == 16777216
    assert ota_cycle._packed_version("1.1.0") == 16842752


def test_every_network_board_runs_the_watchdog_leg():
    """The H7 Plus was the last board held out of the watchdog suite: its armed leg bit mid-install,
    reset, and the WINC wedged (39 EINVAL check-ins). RESOLVED 2026-09-26 -- the merged WINC branches
    (reconnect/bounded-waits/19.7.11) plus the install-under-a-watchdog fixes mean the H743 install
    no longer bites, so `workflow_dispatch board=OPENMV4P scenario=watchdog` reached promoted with
    the WINC healthy throughout. WATCHDOG_BROKEN is empty now; every network board runs the leg."""
    assert ota_cycle.WATCHDOG_BROKEN == set()
    for board in ("OPENMV4P", "ARDUINO_PORTENTA_H7", "ARDUINO_NICLA_VISION",
                  "OPENMV_N6", "OPENMV_RT1060", "OPENMV_AE3"):
        net = ota_cycle.BOARDS[board]["network"]        # the board's own primary interface
        assert "watchdog" in ota_cycle.regression_scenarios(board, net)


def test_the_arduino_dfu_write_is_retried():
    """A USB enumeration race in PROVISIONING must not cost a 9-scenario leg.

    dfu-util intermittently fails right after the 1200-baud touch -- "Failed to retrieve string
    descriptor 7 / Failed to parse memory layout for alternate interface 1", exit 74 -- because it
    opened the device before its USB configuration finished enumerating. Two consecutive Portenta
    legs died this way, first on `delta` and then on `full`, with the other seven scenarios passing
    both times. Bounded at 3 so a genuinely unflashable board still fails loudly.
    """
    import inspect
    src = inspect.getsource(ota_cycle._flash_arduino_cli)
    body = "\n".join(line.split("#")[0] for line in src.splitlines())
    assert "for attempt in range(3)" in body, "the DFU write must be retried"
    assert body.index("for attempt in range(3)") < body.index('_arduino_dfu_run(board, argv, "flash factory"')
    assert "after 3 attempts" in src, "and must still fail loudly once the retries are spent"


def test_a_stalled_dfu_device_is_reset_out_of_dfu_not_just_retried():
    """LIBUSB_ERROR_PIPE means dfuERROR, and retrying a wedged device changes nothing.

    A DfuSe device that hits an error STALLS every subsequent control transfer, so each attempt
    fails identically ("Error during special command ERASE_PAGE download: -9"). On the Portenta
    that took out three retries, then EVERY remaining scenario in the leg, then the other leg --
    because nothing ever cleared the state. Confirmed by hand: once cleared it reports "dfuIDLE,
    No error condition" and erases normally.

    So the retry has to RECOVER, not repeat: core-reset out of DFU (never the nRST pin -- the
    stay-in-bootloader flag lives in RAM and survives it), let the APP boot, and let the next
    attempt re-enter with the 1200-baud touch. The app boot is the cure: its QSPI init resets the
    external flash chip, which MCUboot's does not -- a double-tap straight into a fresh DFU kept
    the Giga's stalled erase stalled fifteen times running (run 40456056047). A board whose app
    cannot boot comes up with neither port nor DFU, and _arduino_dfu_run double-taps THAT case.
    """
    import inspect
    src = inspect.getsource(ota_cycle._flash_arduino_cli)
    body = "\n".join(line.split("#")[0] for line in src.splitlines())
    assert "LIBUSB_ERROR_PIPE" in body, "the wedged case must be detected"
    at = body.index("LIBUSB_ERROR_PIPE")
    assert "jlink_core_reset(board)" in body[at:], "and recovered by resetting out of DFU"
    assert "arduino_revive(board)" not in body[at:], (
        "no double-tap here: it skips the app boot that clears the flash chip")
    assert "jlink_reset_pulse" not in body, "never the single nRST pulse on an Arduino board"


@pytest.mark.parametrize("board", _ARDUINO)
def test_pre_flash_recovery_leaves_an_arduino_in_dfu(board, monkeypatch):
    """PR #92 gate: a Nicla left in MCUboot DFU by a stalled write carries a HALF-WRITTEN app. The
    pre-flash recovery used to `leave` DFU -- MCUboot jumped into that app and the board vanished
    (no DFU, no port), failing all 10 scenarios. Before a golden flash, DFU is exactly where the
    flash wants the board: stay there, and touch nothing."""
    monkeypatch.setattr(ota_cycle, "sh", lambda *a, **k: (1, ""))           # CDC probe fails
    monkeypatch.setattr(ota_cycle, "_dfu_present", lambda: True)
    monkeypatch.setattr(ota_cycle, "_dfu_leave", lambda b: pytest.fail("must not leave DFU"))
    monkeypatch.setattr(ota_cycle, "recover_erase_romfs", lambda b: pytest.fail("no erase needed"))
    monkeypatch.setattr(ota_cycle, "jlink_core_reset", lambda *a, **k: pytest.fail("no reset"))
    monkeypatch.setattr(ota_cycle, "_await_boot", lambda *a, **k: pytest.fail("nothing to wait for"))
    ota_cycle._ensure_cdc(board, allow_erase=True)


@pytest.mark.parametrize("board", _ARDUINO)
def test_post_flash_recovery_still_leaves_dfu(board, monkeypatch):
    """After a flash (allow_erase=False) there is no flash coming to use DFU, so a board stuck there
    is still booted out of it, as before."""
    monkeypatch.setattr(ota_cycle, "sh", lambda *a, **k: (1, ""))
    monkeypatch.setattr(ota_cycle, "_dfu_present", lambda: True)
    left = []
    monkeypatch.setattr(ota_cycle, "_dfu_leave", lambda b: left.append(b) or True)
    ota_cycle._ensure_cdc(board)
    assert left, "a post-flash board stuck in DFU must still be booted out of it"


def test_reset_pulse_on_an_arduino_board_is_the_pin_only():
    # connect;r;g after the pulse is a SECOND reset ~200 ms later: MCUboot reads the pair as a
    # double-tap and the board lands in DFU (2341:035f) instead of booting
    script = ota_cycle._reset_pulse_script("ARDUINO_NICLA_VISION").decode()
    assert "SetRESET" in script and "ClrRESET" in script
    assert "connect" not in script and "\nr\n" not in script and "\ng\n" not in script


def test_reset_pulse_on_other_boards_keeps_connect_reset_go():
    # the N6 can be left halted by the pin alone; connect+r+g runs it
    script = ota_cycle._reset_pulse_script("OPENMV_N6").decode()
    assert "SetRESET" in script and "connect\nr\ng\n" in script


def test_flash_backend_of_an_unknown_board_is_none():
    assert ota_cycle._flash_backend("NOT_A_BOARD") is None
    assert ota_cycle._flash_backend("ARDUINO_NICLA_VISION") == "arduino"


def test_jlink_reset_pulse_writes_the_backend_script(monkeypatch, tmp_path):
    written = {}

    def fake_mkstemp(**kw):
        path = tmp_path / "p.jlink"
        return os.open(str(path), os.O_CREAT | os.O_WRONLY), str(path)

    def fake_sh(cmd, **kw):
        written["script"] = open(cmd[-1]).read()
        return (0, "")
    monkeypatch.setattr(ota_cycle.tempfile, "mkstemp", fake_mkstemp)
    monkeypatch.setattr(ota_cycle, "sh", fake_sh)
    monkeypatch.setattr(ota_cycle, "_free_jlink", lambda: None)
    monkeypatch.setattr(os, "unlink", lambda p: None)
    assert ota_cycle.jlink_reset_pulse("ARDUINO_NICLA_VISION")
    assert "connect" not in written["script"]
