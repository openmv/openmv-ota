"""Host tests for the device OTA watchdog helper (device/openmv_wdt.py, frozen as
openmv_wdt).

Loaded as a file module (under the openmv_ota name) so coverage measures it. Only the
disabled paths are reachable off-device -- the machine.WDT/Timer wiring is device-only
(``pragma: no cover``); on real hardware it's exercised by the app + the installer.
"""

import importlib.util
import inspect
import sys
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[2] / "src/openmv_ota/build/device/openmv_wdt.py"
_spec = importlib.util.spec_from_file_location("openmv_ota._wdt_under_test", str(_SRC))
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)


def test_disabled_by_default():
    assert _mod.ENABLED is False
    assert _mod._wdt is None and _mod._ticker is None and _mod._feed is None


def test_timer_id_is_the_soft_timer():
    # machine.Timer on every OpenMV port is the soft timer; only -1 is accepted, and the
    # feed must run at interrupt time (hard=True) to fire during a blocking erase.
    assert _mod.TIMER_ID == -1


def test_feed_is_a_noop_when_disabled():
    # _wdt is None -> feed() does nothing and never touches machine
    assert _mod.feed() is None


def test_start_is_a_noop_when_disabled():
    # ENABLED is False -> start() must NOT arm the watchdog (nothing to reset an app that
    # never turned it on); _wdt stays None so feed()/relax() stay no-ops too.
    _mod.start()
    assert _mod._wdt is None


def test_start_does_not_take_the_app_down_when_the_port_has_no_watchdog(monkeypatch):
    """ENABLED=True on a port with no ``machine.WDT`` must WARN, not crash the app.

    This is not hypothetical: the Alif AE3 has no ``machine.WDT``, and `start()` used to call
    `_start()` unguarded, so the armed-watchdog app died at boot with
    ``AttributeError("module 'machine' has no attribute 'WDT'")`` and the device then sat doing
    nothing. A watchdog you cannot have is a warning; a dead app is strictly worse than an
    unwatched one -- which is the judgement ``arm_for_install`` already makes."""
    seen = []
    monkeypatch.setattr(_mod, "ENABLED", True)
    monkeypatch.setattr(_mod, "_wdt", None, raising=False)
    monkeypatch.setattr(_mod, "_machine", object())          # a machine module with no WDT
    monkeypatch.setattr(_mod, "log_unavailable", lambda e, what: seen.append((e, what)))

    _mod.start()                                             # must not raise

    assert _mod._wdt is None, "nothing may look armed when the port has no watchdog"
    assert len(seen) == 1 and isinstance(seen[0][0], AttributeError)
    assert seen[0][1] == "the app"


def test_relax_is_a_noop_context_when_disabled():
    # no watchdog -> relax() enters/exits without starting a timer
    with _mod.relax():
        pass
    assert _mod._ticker is None


# --- the stm32 IWDG guard ---------------------------------------------------
# The IWDG cannot be stopped by software and survives reset, romfs erase AND reflash -- only a
# power cycle clears it, so arming it on a device that might starve it means someone has to go
# physically unplug the board. These pin the guard that keeps that from happening by accident.

class _FakeUname:
    def __init__(self, machine):
        self.machine = machine


def _as_board(monkeypatch, machine_str):
    import os
    monkeypatch.setattr(os, "uname", lambda: _FakeUname(machine_str), raising=False)


def test_stm32_iwdg_is_refused_by_default():
    assert _mod.ALLOW_STM32_IWDG is False        # the safe default is what protects a field device


@pytest.mark.parametrize("wdt_id", [0, "IWDG"])
def test_reject_stm32_iwdg_raises_on_stm32(monkeypatch, wdt_id):
    _as_board(monkeypatch, "OpenMV H7 Plus with STM32H743")
    with pytest.raises(ValueError, match="POWER CYCLE"):   # the message must say how to recover
        _mod._reject_stm32_iwdg(wdt_id, "test")


def test_reject_stm32_iwdg_allows_non_stm32(monkeypatch):
    # mimxrt/alif WDT(0) is the deep-sleep-safe WDOG / alif WDT, NOT an IWDG -- never blocked
    _as_board(monkeypatch, "OpenMV RT1060 with MIMXRT1062")
    assert _mod._reject_stm32_iwdg(0, "test") is None
    _as_board(monkeypatch, "OpenMV AE3 with ALIF")
    assert _mod._reject_stm32_iwdg(0, "test") is None


def test_reject_stm32_iwdg_honours_the_opt_in(monkeypatch):
    # the escape hatch stays available for an app that never deep-sleeps and can guarantee feeding
    _as_board(monkeypatch, "OpenMV H7 Plus with STM32H743")
    monkeypatch.setattr(_mod, "ALLOW_STM32_IWDG", True)
    assert _mod._reject_stm32_iwdg(0, "test") is None


def test_relax_does_not_import_inside_the_armed_region():
    """`import machine` used to live in here, and relax() runs INSIDE the armed install (the erase,
    the TLS handshake). An import allocates, and an allocation can trigger an automatic collect --
    65-100 ms on the N6, its entire watchdog window -- so the setup for the thing protecting us was
    itself a chance to be bitten. It is imported at module load now: core MicroPython, always
    present, and boot is unwatched.

    Nor does entering allocate the feed timer any more: start() makes the module's one timer
    before the watchdog is armed, so a relax() entry is a feed and two small-int stores. The
    defensive make-it-now branch still feeds first, because that allocation can collect."""
    import inspect

    src = inspect.getsource(_mod._Relax.__enter__)
    body = "\n".join(line.split("#")[0] for line in src.splitlines())
    assert "import " not in body, "no import may run inside a relax region"
    assert "_machine.Timer(" not in body, "a relax() entry must not allocate the timer"
    assert body.index("_wdt.feed()") < body.index("_ticker_start()"), "feed before the fallback"

def test_relax_nesting_keeps_the_feed_running(monkeypatch):
    """An INNER relax() exiting must not stop the OUTER region's feed.

    __enter__ starts the timer only when there isn't one, but __exit__ used to stop it
    unconditionally -- so a nested use would leave the outer region running unfed to its end,
    silently. Nothing nests today; this pins it before something does.
    """
    events = []

    class _FakeTimer:
        def __init__(self, *a, **k):
            events.append("start")

        def deinit(self):
            events.append("stop")

    class _FakeWdt:
        def feed(self):
            events.append("feed")

    monkeypatch.setattr(_mod, "_wdt", _FakeWdt(), raising=False)
    monkeypatch.setattr(_mod, "_ticker", _FakeTimer(), raising=False)   # as start() left it
    monkeypatch.setattr(_mod, "_depth", 0, raising=False)
    monkeypatch.setattr(_mod, "_budget", 0, raising=False)
    events.clear()
    fake = type(sys)("machine")
    fake.Timer = _FakeTimer
    monkeypatch.setattr(_mod, "_machine", fake, raising=False)

    with _mod.relax():
        with _mod.relax():
            events.append("inner-body")
        assert _mod._budget > 0, "the feed must still be running for the rest of the OUTER region"
        events.append("outer-body-after-inner")

    assert "start" not in events and "stop" not in events, "the timer is neither made nor torn down"
    assert events.count("feed") == 3, "one feed per entry, one at the outermost exit"
    assert _mod._budget == 0 and _mod._depth == 0, "budget and depth return to zero"


def test_unbalanced_relax_exit_does_not_wedge_the_depth():
    """Defensive: a stray __exit__ must not drive depth negative and disable the feed forever."""
    _mod._depth = 0
    _mod._Relax().__exit__()
    assert _mod._depth == 0


# --- relax() is BOUNDED --------------------------------------------------------------
# A relax() region feeds from a timer ISR, not from progress, so while it is open the
# watchdog cannot catch a stuck call. Unbounded, that turns a blocking C call which never
# returns into a PERMANENT hang on a board whose watchdog is armed -- measured on an N6
# (silent 555 s inside the check-in's relax, watchdog armed, no reset) and an H7 Plus.

def test_relax_stops_feeding_once_its_budget_is_spent(monkeypatch):
    """The core fix: the ISR must give up so the watchdog can bite.

    Simulated by ticking the ISR directly -- the real one is driven by a hardware timer.
    """
    fed = []
    _mod._budget = 0
    monkeypatch.setattr(_mod, "_feed", lambda: fed.append(1), raising=False)
    try:
        _mod._Relax(max_ms=100).__enter__()          # 100 ms at FEED_HZ=50 -> 5 ticks
        assert _mod._budget == 5
        for _ in range(20):                          # tick well past the budget
            _mod._tick(None)
        assert len(fed) == 5, "must feed exactly its budget, then stop"
    finally:
        _mod._budget = 0
        _mod._depth = 0


def test_a_spent_budget_lets_the_watchdog_bite_rather_than_feeding_forever(monkeypatch):
    """Stated as the behaviour that matters: after the budget, further ticks feed NOTHING,
    so the hardware watchdog reaches its timeout and resets the board into a retry."""
    fed = []
    _mod._budget = 0
    monkeypatch.setattr(_mod, "_feed", lambda: fed.append(1), raising=False)
    try:
        _mod._Relax(max_ms=20).__enter__()           # 1 tick
        _mod._tick(None)
        before = len(fed)
        for _ in range(50):
            _mod._tick(None)
        assert len(fed) == before, "a spent region must never feed again"
    finally:
        _mod._budget = 0
        _mod._depth = 0


def test_default_budget_comes_from_relax_max_ms():
    _mod._budget = 0
    try:
        _mod._Relax().__enter__()
        assert _mod._budget == int(_mod.RELAX_MAX_MS * _mod.FEED_HZ / 1000)
    finally:
        _mod._budget = 0
        _mod._depth = 0


def test_nesting_keeps_the_longer_budget():
    """An inner, shorter region must not shorten the outer allowance -- that would reset a
    board that was still legitimately working."""
    _mod._budget = 0
    try:
        _mod._Relax(max_ms=10000).__enter__()
        outer = _mod._budget
        _mod._Relax(max_ms=100).__enter__()
        assert _mod._budget == outer, "the inner region must not shrink the outer budget"
    finally:
        _mod._budget = 0
        _mod._depth = 0


def test_leaving_the_region_clears_the_budget():
    """The ISR must not outlive its region: a leftover budget would feed the watchdog
    through whatever the app does next."""
    _mod._budget = 0
    _mod._depth = 0
    r = _mod._Relax(max_ms=10000)
    r.__enter__()
    assert _mod._budget > 0
    r.__exit__()
    assert _mod._budget == 0


def test_budget_is_the_default_ceiling_for_every_existing_call_site():
    """relax() takes no argument at most call sites, so the ceiling must apply there too --
    otherwise the bug is only fixed where someone remembered to pass a number."""
    import inspect

    src = inspect.getsource(_mod.relax)
    assert "max_ms=None" in src
    assert "RELAX_MAX_MS" in inspect.getsource(_mod._Relax.__init__)


def test_relax_max_ms_stays_within_its_derived_range():
    """Two-sided on purpose, because BOTH directions are real failures.

    Too low resets a healthy-but-slow board -- a device that reboots whenever the network is
    merely slow never finishes anything, which is worse than the hang it was meant to catch.
    The floor is set off the check-in's own socket timeout (openmv_ota._CHECKIN_TIMEOUT = 15 s,
    a few of which can fall inside one region).

    Too high just leaves a wedged device dead for longer. The ceiling keeps anyone from quietly
    inflating this back toward "effectively unbounded", which is the bug this whole change
    exists to fix.
    """
    from openmv_ota.build.device.openmv_ota import _CHECKIN_TIMEOUT

    assert _mod.RELAX_MAX_MS >= 3 * _CHECKIN_TIMEOUT * 1000
    assert _mod.RELAX_MAX_MS <= 90000


# --- stall_guard(): a watchdog that needs no watchdog ---------------------------------
# The half of the hang that a hardware watchdog cannot cover, because on most boards none is
# armed. A hard-IRQ timer still fires while the main thread is parked in a C call, so progress
# (feed()) can be policed from the ISR and a stall turned into a reset.

def test_feed_reports_progress_to_an_armed_guard(monkeypatch):
    """feed() already marks a step of real work, so the guard needs no new call sites."""
    monkeypatch.setattr(_mod, "_stall_reload", 10, raising=False)
    monkeypatch.setattr(_mod, "_stall_budget", 3, raising=False)
    _mod.feed()
    assert _mod._stall_budget == 10, "a feed must refill the no-progress allowance"


def test_guard_resets_the_board_when_progress_stops(monkeypatch):
    """The whole point: no feed() for the timeout -> machine.reset()."""
    resets = []
    monkeypatch.setattr(_mod, "_reset", lambda: resets.append(1), raising=False)
    monkeypatch.setattr(_mod, "_stall_reload", 3, raising=False)
    monkeypatch.setattr(_mod, "_stall_budget", 3, raising=False)
    for _ in range(3):
        _mod._tick(None)
    assert resets == [], "must not reset while the allowance remains"
    _mod._tick(None)
    assert resets == [1], "a drained allowance must reset the board"


def test_progress_keeps_the_guard_from_firing(monkeypatch):
    """A slow-but-working install must never be killed."""
    resets = []
    monkeypatch.setattr(_mod, "_reset", lambda: resets.append(1), raising=False)
    monkeypatch.setattr(_mod, "_stall_reload", 2, raising=False)
    monkeypatch.setattr(_mod, "_stall_budget", 2, raising=False)
    for _ in range(20):
        _mod._tick(None)
        _mod.feed()                     # the installer feeds as it works
    assert resets == [], "progress must hold the guard off indefinitely"


def test_guard_is_disarmed_on_the_way_out(monkeypatch):
    """Reversible is the property that makes this safe to wrap around just the install --
    unlike WWDG/IWDG, which cannot be turned off once armed. A guard that outlived its region
    would reset the app later, for doing nothing wrong."""
    monkeypatch.setattr(_mod, "_ticker", None, raising=False)
    g = _mod.stall_guard(1000)
    g.__exit__()
    assert _mod._stall_reload == 0, "a torn-down guard must not police anything"
    assert _mod._stall_budget == 0


def test_a_disarmed_guard_never_resets(monkeypatch):
    """With reload at 0, feed() leaves the budget at 0 -- so the ISR must not treat an
    unarmed guard as a stall and reset a perfectly healthy board."""
    resets = []
    monkeypatch.setattr(_mod, "_reset", lambda: resets.append(1), raising=False)
    monkeypatch.setattr(_mod, "_stall_reload", 0, raising=False)
    monkeypatch.setattr(_mod, "_stall_budget", 0, raising=False)
    monkeypatch.setattr(_mod, "_ticker", None, raising=False)
    monkeypatch.setattr(_mod, "_budget", 0, raising=False)
    _mod.feed()
    assert _mod._stall_budget == 0
    # The ISR runs for the module's whole life now, so an unarmed budget must simply be ignored.
    for _ in range(50):
        _mod._tick(None)
    assert resets == [], "an unarmed guard must never reset the board"


def test_guard_arms_the_hard_irq_timer_once_and_keeps_it(monkeypatch):
    """HARD IRQ is the whole mechanism: a soft-scheduled callback would not run while the main
    thread is parked in a C call, which is exactly the state this exists to escape. The timer is
    the module's one ticker: made here only when start() has not made it, and never torn down --
    disarming is a reload of 0, which the ISR reads as "do nothing"."""
    made = {}

    class _FakeTimer:
        def __init__(self, tid, freq=None, hard=None, callback=None):
            made["tid"], made["freq"], made["hard"], made["cb"] = tid, freq, hard, callback

        def deinit(self):
            made["deinit"] = True

    fake = type(sys)("machine")
    fake.Timer = _FakeTimer
    fake.reset = lambda: made.setdefault("reset", True)
    monkeypatch.setattr(_mod, "_machine", fake, raising=False)
    monkeypatch.setattr(_mod, "_ticker", None, raising=False)
    monkeypatch.setattr(_mod, "_stall_reload", 0, raising=False)
    monkeypatch.setattr(_mod, "_stall_budget", 0, raising=False)

    with _mod.stall_guard(1000):
        assert made["hard"] is True, "must be a hard-IRQ timer"
        assert made["tid"] == _mod.TIMER_ID
        assert _mod._stall_reload == int(1000 * _mod.FEED_HZ / 1000)
        assert _mod._stall_budget == _mod._stall_reload, "must start with a full allowance"
        assert _mod._reset is fake.reset, "machine.reset must be PRE-BOUND (no ISR allocation)"

    assert made.get("deinit") is None, "the ticker is never torn down"
    assert _mod._ticker is not None
    assert _mod._stall_reload == 0, "disarmed: reload 0 means the ISR never resets"
    with _mod.stall_guard(1000):
        pass
    assert made.get("n", 1) == 1 and "deinit" not in made, "a second guard reuses the ticker"


def test_nested_guards_keep_policing_the_outer_region(monkeypatch):
    """Nothing nests TODAY -- run()'s check-in guard closes before install() is called, so the
    three guard sites are sequential. This pins the behaviour before something does nest, because
    the failure mode is silent: an inner region exiting would tear the guard down and leave the
    rest of the outer one unpoliced. That is the exact bug relax() shipped with, and it is worth
    one integer not to ship it twice."""
    made = {}

    class _FakeTimer:
        def __init__(self, *a, **k):
            made["n"] = made.get("n", 0) + 1

        def deinit(self):
            made["deinit"] = made.get("deinit", 0) + 1

    fake = type(sys)("machine")
    fake.Timer = _FakeTimer
    fake.reset = lambda: None
    monkeypatch.setattr(_mod, "_machine", fake, raising=False)
    monkeypatch.setattr(_mod, "_ticker", None, raising=False)
    monkeypatch.setattr(_mod, "_stall_depth", 0, raising=False)
    monkeypatch.setattr(_mod, "_stall_budget", 0, raising=False)
    monkeypatch.setattr(_mod, "_stall_reload", 0, raising=False)

    with _mod.stall_guard(90000):
        outer = _mod._stall_reload
        with _mod.stall_guard(1000):
            pass
        assert _mod._stall_reload == outer, "the inner exit must NOT disarm the outer guard"
    assert _mod._stall_reload == 0, "disarmed at the outermost exit"
    assert made.get("deinit") is None, "the ticker is never torn down"
    assert _mod._stall_depth == 0


def test_unbalanced_guard_exit_does_not_wedge_the_depth(monkeypatch):
    monkeypatch.setattr(_mod, "_stall_depth", 0, raising=False)
    monkeypatch.setattr(_mod, "_ticker", None, raising=False)
    _mod._StallGuard(1000).__exit__()
    assert _mod._stall_depth == 0


def test_an_orphaned_timer_must_not_reset_a_healthy_board(monkeypatch):
    """The ticker outlives every region by design, so the ISR sees budget 0 all the time a guard
    is NOT armed; it must read reload 0 as "nothing to police", never as a stall."""
    resets = []
    monkeypatch.setattr(_mod, "_reset", lambda: resets.append(1), raising=False)
    monkeypatch.setattr(_mod, "_stall_reload", 0, raising=False)   # nothing armed
    monkeypatch.setattr(_mod, "_stall_budget", 0, raising=False)
    for _ in range(50):
        _mod._tick(None)
    assert resets == [], "an unarmed guard must never reset the board"


def test_stall_guard_is_not_wired_into_the_OTA_network_paths():
    """DELIBERATELY UNWIRED. It was measured NOT to rescue a park inside the network stack (an N6
    sat silent 555 s with it armed -- the soft timer's SysTick/PendSV dispatch never ran), and
    wiring it meant a 50 Hz hard IRQ inside the very driver calls that park. Unproven mechanism in
    the hot path of the bug it failed to fix is a bad trade, so run()/install() use plain relax()
    and the hardware watchdog is the backstop.

    The API stays available and tested for apps with a stall the interpreter CAN still be
    scheduled through. This pins the decision so it is not quietly re-wired without new evidence.
    """
    from openmv_ota.build.device import openmv_ota as rt

    src = inspect.getsource(rt)
    assert "stall_guard" not in src, "re-wiring needs evidence it helps; see openmv_wdt docstring"
    assert callable(_mod.stall_guard), "the tool itself stays available to app authors"


# --- the OTA install arms the watchdog itself ------------------------------------------
# User's rule: during an install WE own the device, so we arm it. The app may legitimately
# leave it off (a crash in their own loop is their problem); the install window is ours.

def test_arm_for_install_is_off_pending_the_n6():
    """Off on MEASUREMENT. The armed install dies reproducibly on the N6 at one transition -- the
    last erase-verify chunk to the first written block -- and survived none of: feeding on arm,
    feeding around every allocation there, a proactive collect, preallocating the buffers, or a
    150 ms window. The control (same tree, arming off) installs to 100% every time.

    The N6's WWDG ceiling (~167 ms) sits close to its own worst unavoidable pause (a collect on its
    multi-MB heap is 65-100 ms), which is the suspected squeeze. Ports with a coarser watchdog have
    far more headroom, so revisit per port with measurement rather than fleet-wide."""
    assert _mod.ARM_FOR_INSTALL is False


def test_arm_for_install_never_raises_when_there_is_no_usable_watchdog(monkeypatch):
    """A board whose _start refuses (stm32 with no WWDG -- the IWDG is a one-way door we will
    not arm) must still be able to INSTALL. Unwatched is worse than watched; refusing to update
    is worse than both."""
    def _boom(*a):
        raise ValueError("refusing to arm the stm32 IWDG")

    monkeypatch.setattr(_mod, "ARM_FOR_INSTALL", True)      # the per-port opt-in
    monkeypatch.setattr(_mod, "_start", _boom)
    monkeypatch.setattr(_mod, "_wdt", None, raising=False)
    assert _mod.arm_for_install() is False        # must not raise


def test_arm_for_install_can_be_turned_off(monkeypatch):
    """Kept switchable: a board whose armed install misbehaves must be recoverable without a
    code change (the H7 Plus's armed leg is still the least proven on the fleet)."""
    monkeypatch.setattr(_mod, "ARM_FOR_INSTALL", False)
    assert _mod.arm_for_install() is False


def test_arm_for_install_reports_success_only_when_a_watchdog_is_live(monkeypatch):
    monkeypatch.setattr(_mod, "ARM_FOR_INSTALL", True)      # the per-port opt-in
    monkeypatch.setattr(_mod, "_start", lambda *a: None)   # _start takes the window now
    class _Fake:                                          # arm_for_install feeds right after
        def feed(self):                                   # arming, so the fake needs the method
            pass

    monkeypatch.setattr(_mod, "_wdt", _Fake(), raising=False)
    assert _mod.arm_for_install() is True


def test_the_installer_arms_only_after_every_allocating_step():
    """Placement is the whole safety argument, and it has TWO halves.

    Late enough: the socket, TLS session, deflate window and delta reader are all built before we
    arm, and the write buffer is preallocated before the retry loop. An automatic gc.collect() is
    one unsplittable pause -- 65-100 ms on the N6's multi-MB heap, its entire window -- so an
    allocation inside the armed region is a chance to be bitten for doing nothing wrong. Feeding
    either side of an allocation only narrows that; not allocating closes it.

    Still at the point of no return: on stm32 the WWDG cannot be disarmed by software, so arming
    is only safe where every exit reboots -- which is true from the write onward.
    """
    from pathlib import Path

    import openmv_ota

    src = (Path(openmv_ota.__file__).parent / "build" / "device" / "openmv_ota" / "data"
           / "installer.py").read_text()
    prealloc = src.index("work = bytearray(_CHUNK)")
    loop = src.index("for attempt in range(attempts):")
    open_call = src.index("sock, raw_body = _open(")
    arm = src.index("arm_for_install()", loop)
    write = src.index("_install_stream(source, write,", loop)
    assert prealloc < loop, "the write buffer must be allocated before the retry loop"
    assert open_call < arm, "arm AFTER the socket/TLS allocations"
    assert arm < write, "...and before the write, which is the point of no return"


# --- the boot stub's watchdog ------------------------------------------------
# The stub arms it before it jumps (openmv_wdt.STUB_TIMEOUT_MS); the firmware only reloads it,
# through the stub_wdt C module. On the host there is no such module, so it is faked here.

class _FakeStubWdt:
    def __init__(self, running):
        self.is_running, self.kicks = running, 0

    def running(self):
        return self.is_running

    def kick(self):
        self.kicks += 1


def test_without_the_stub_module_nothing_is_taken_over():
    assert _mod._stub_hw is None and _mod._kick is None
    assert _mod.stub_running() is False


def test_a_running_stub_watchdog_is_taken_over_at_import(monkeypatch):
    hw, tickers = _FakeStubWdt(True), []
    monkeypatch.setattr(_mod, "_stub_hw", hw)
    monkeypatch.setattr(_mod, "_kick", None)
    monkeypatch.setattr(_mod, "_ticker_start", lambda: tickers.append(1))
    marks = []
    monkeypatch.setattr(_mod, "_boot_marked", lambda: marks.append("read"))
    monkeypatch.setattr(_mod, "_mark", lambda on: marks.append(on))
    _mod._stub_watch()
    assert _mod.stub_running() is True
    assert hw.kicks == 1                     # reloaded the moment it is found
    assert marks == ["read", True]           # a bite on a board that loses its reset flags reads as one
    assert tickers == [1]                    # relax() needs the ISR: made here, never inside one


def test_a_stub_watchdog_that_is_off_is_left_alone(monkeypatch):
    hw, tickers = _FakeStubWdt(False), []
    monkeypatch.setattr(_mod, "_stub_hw", hw)
    monkeypatch.setattr(_mod, "_kick", None)
    monkeypatch.setattr(_mod, "_ticker_start", lambda: tickers.append(1))
    _mod._stub_watch()
    assert _mod.stub_running() is False and hw.kicks == 0 and tickers == []


def test_feed_reloads_the_stub_watchdog_with_the_app_watchdog_off(monkeypatch):
    hw = _FakeStubWdt(True)
    monkeypatch.setattr(_mod, "_kick", hw.kick)
    monkeypatch.setattr(_mod, "_wdt", None)
    _mod.feed()
    _mod.feed()
    assert hw.kicks == 2


def test_relax_reloads_the_stub_watchdog_on_entry_and_exit(monkeypatch):
    hw = _FakeStubWdt(True)
    monkeypatch.setattr(_mod, "_kick", hw.kick)
    monkeypatch.setattr(_mod, "_wdt", None)
    monkeypatch.setattr(_mod, "_depth", 0)
    monkeypatch.setattr(_mod, "_budget", 0)
    with _mod.relax(1000):
        assert hw.kicks == 1                 # a full window to start the region on
        assert _mod._budget > 0              # the ISR has budget to feed it
    assert hw.kicks == 2 and _mod._budget == 0


def test_the_isr_feeds_whichever_watchdogs_run(monkeypatch):
    """The ticker runs for the stub's watchdog alone when ENABLED is False (no app watchdog,
    ``_feed`` None), and for both when the app armed one too."""
    hw, app = _FakeStubWdt(True), []
    monkeypatch.setattr(_mod, "_stall_reload", 0)
    for feed, kick in ((None, hw.kick), (lambda: app.append(1), hw.kick), (lambda: app.append(1), None)):
        monkeypatch.setattr(_mod, "_feed", feed)
        monkeypatch.setattr(_mod, "_kick", kick)
        monkeypatch.setattr(_mod, "_budget", 2)
        _mod._tick(None)
        assert _mod._budget == 1
    assert hw.kicks == 2 and app == [1, 1]
    monkeypatch.setattr(_mod, "_budget", 0)  # spent: neither is fed, the watchdogs may bite
    _mod._tick(None)
    assert hw.kicks == 2 and app == [1, 1]
class _Backup:
    """openmv_backup's watchdog mark, as a fake."""
    def __init__(self, marked):
        self.mark = marked
        self.writes = []

    def wdt_mark(self):
        return self.mark

    def set_wdt_mark(self, on):
        self.writes.append(on)
        self.mark = on
        return True


class _Machine:
    WDT_RESET = 3

    def __init__(self, cause=0):
        self.cause, self.resets = cause, 0

    def reset_cause(self):
        return self.cause

    def reset(self):
        self.resets += 1


def _marked_board(monkeypatch, machine_str, marked, backup=True):
    _as_board(monkeypatch, machine_str)
    fake = _Backup(marked)
    monkeypatch.setitem(sys.modules, "openmv_backup", fake if backup else None)  # None: import fails
    monkeypatch.setattr(_mod, "_marked", None)
    monkeypatch.setattr(_mod, "_backup", None)
    m = _Machine()
    monkeypatch.setattr(_mod, "_machine", m)
    return fake, m


def test_on_an_h747_a_boot_that_finds_the_mark_reads_as_a_watchdog_reset(monkeypatch):
    """The Arduino boards' bootloader clears the chip's reset flags, so machine.reset_cause() reads
    0 after a bite. The mark the library left armed and never cleared says it was one."""
    fake, m = _marked_board(monkeypatch, "Arduino GIGA H7 with STM32H747", True)
    assert _mod.reset_cause() == 3
    assert fake.writes == [False]                             # read once, and cleared as it is read
    assert _mod.reset_cause() == 3 and fake.writes == [False]   # the boot's answer, not re-read
    fake, m = _marked_board(monkeypatch, "Arduino Portenta H7 with STM32H747", False)
    assert _mod.reset_cause() == 0 and fake.writes == []


def test_elsewhere_the_chips_own_cause_stands_and_no_mark_is_kept(monkeypatch):
    fake, m = _marked_board(monkeypatch, "OpenMV N6 with STM32N657X0", True)
    m.cause = 1
    assert _mod.reset_cause() == 1 and fake.writes == []      # the mark is not even read
    _mod._mark(True)
    assert fake.writes == []                                  # nor written


def test_without_backup_memory_the_cause_is_the_chips(monkeypatch):
    fake, m = _marked_board(monkeypatch, "Arduino GIGA H7 with STM32H747", True, backup=False)
    assert _mod.reset_cause() == 0 and _mod._backup is None


def test_arming_sets_the_mark_and_a_reset_asked_for_clears_it_first(monkeypatch):
    fake, m = _marked_board(monkeypatch, "Arduino Nicla Vision with STM32H747", False)
    assert _mod._boot_marked() is False                       # what _start() reads before arming
    _mod._mark(True)                                          # ...and sets once armed
    assert fake.mark is True
    _mod.reset()
    assert fake.writes == [True, False] and m.resets == 1     # cleared, THEN reset


def test_a_mark_that_cannot_be_written_never_stops_a_reset(monkeypatch):
    fake, m = _marked_board(monkeypatch, "Arduino GIGA H7 with STM32H747", False)
    _mod._boot_marked()

    def broken(on):
        raise OSError("backup memory gone")
    fake.set_wdt_mark = broken
    _mod.reset()
    assert m.resets == 1


def test_start_reads_the_mark_before_it_arms_and_sets_it_after():
    """The window starts the instant machine.WDT() returns: importing openmv_backup inside it
    could spend it, so the read (and the import) come first and the arm's only cost is the write."""
    body = inspect.getsource(_mod._start)
    code = "\n".join(ln.split("#", 1)[0] for ln in body.splitlines())
    assert code.index("_boot_marked()") < code.index("machine.WDT(")
    assert code.index("_feed = _wdt.feed") < code.index("_mark(True)")
