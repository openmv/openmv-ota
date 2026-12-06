"""OTA watchdog helper -- frozen into the firmware as ``openmv_wdt``.

Scaffolded into a project at ``device/openmv_wdt.py``; ``build firmware`` freezes it (as
``openmv_wdt``) so the installer and your app share one watchdog. Like ``openmv_log``
it's **yours to edit** and **off by default**.

**WHY AN OTA DEVICE WANTS THIS ARMED -- it is the ONLY thing that recovers a parked board.**
A blocking network call can park in C and never come back: measured repeatedly on this fleet, an
N6 and an H7 Plus each sat silent 555 s inside the check-in, and a Nicla stopped dead mid-download
after its first 4 KB block. Nothing in Python breaks out of that -- the interpreter is not running,
so no timeout fires and no retry happens.

Nor does a software timer. ``stall_guard()`` below arms a hard-IRQ timer meant to reset a stalled
board, and on an N6 `delta` leg it was armed, the check-in parked, and it STILL sat silent for
555 s: a soft timer dispatches through SysTick/PendSV and the scheduler, and a thread parked in
mbedtls/lwIP does not let that run. So the software backstop is not a substitute for this one.

Only the HARDWARE watchdog counts independently of the CPU. Armed, the park becomes a reset and a
retry; unarmed, the device is simply gone until someone power-cycles it.

Use the DEEP-SLEEP-SAFE watchdog (``WDT_ID`` below): the one that STOPS in deep sleep, so it
can't reset you while you sleep. On stm32 that's the WWDG, whose window is **short** -- 167 ms
max on the N6 -- so this is a **tens-of-ms** discipline, not seconds. Edit the config below,
rebuild firmware, and feed it on a TIGHT cadence from your main loop::

    import openmv_wdt
    ...                          # your slow one-time setup (camera reset, network) runs UNWATCHED
    openmv_wdt.start()           # arm now that setup is done -- NOT at import (see start())
    while True:
        openmv_wdt.feed()        # feed every few ms while awake; deep sleep stops the WWDG, so no
        ...                      # feed is needed asleep. A coarse `sleep(2)` loop will reset you.

Feed by REAL PROGRESS -- feed as you do work, so a feed means work happened and a hung loop
still trips the watchdog. Split long ops into short steps and feed per step; the OTA install path
already services it that way (the ranged flash erase feeds per ~2 ms block, etc.). Boot needs no
feeding: ``machine.reset()`` clears the WWDG, so every boot runs before your app re-arms it.

Only as a LAST RESORT, for a single op you truly can't subdivide, wrap it::

    with openmv_wdt.relax():
        do_unsplittable_thing()

``relax()`` lets the module's ``machine.Timer`` ISR feed the watchdog on a timer -- but that feeds
**regardless of whether your code is making progress**, so for its duration the watchdog is
effectively DISABLED (it can only catch a total CPU/interrupt death, not a stuck loop). Keep its
use rare and its scope minimal; prefer subdividing + progress-based feeding instead.

It is therefore **BOUNDED**: after ``RELAX_MAX_MS`` the ISR stops feeding and the watchdog bites.
Without that bound a blocking C call that never returns is fed forever, so an armed board hangs
until it is power-cycled -- the opposite of what arming a watchdog is for, and something we have
now measured on two boards.

On every OpenMV port ``machine.Timer`` is the virtual/soft timer (id ``-1`` -- the only
id it accepts), and ``hard=True`` runs its callback in the SysTick/PendSV interrupt
handler, so it can fire while the CPU is busy in a long C call -- **but only while
interrupts are enabled**. The module makes that timer ONCE, in ``start()`` before the
watchdog is armed, and never tears it down: entering ``relax()`` then allocates nothing, so
no automatic garbage collection can land in the unfed gap between two regions (which is how
the H7 Plus bit its 100 ms WWDG right after a TLS handshake).

**It CANNOT feed through a flash erase or program.** This file used to claim the opposite,
and that single wrong sentence cost a long hunt. On mimxrt, ``ports/mimxrt/flash.c`` wraps
every erase/program in ``__disable_irq()`` around an *unbounded* poll of the chip's
write-in-progress bit, so for that whole span SysTick cannot tick, PendSV cannot run, and
this timer cannot dispatch. Anything that locks the scheduler has the same effect.

So the rule is: **enter every unfeedable region on a FULL window** -- feed on the line
*before* the flash op, never after it, and feed on both sides of a ``gc.collect()``. A
collect is one unsplittable pause too: measured at 221-243 ms on an RT1060 with an 8 MB
heap full of small objects, roughly half that port's 500 ms window. ``relax()`` itself
feeds before it allocates for exactly this reason -- setting the ISR feed up is unfed.

RAM BUDGET: this module runs inside your application, so its memory is your
memory. Every buffer here has a ceiling. Nothing is sized by a file's length, a
response body, a length field off the wire, or a queue that grows while the
network is down: reads use bounded windows of a few KB, anything larger is
streamed, and large data is aliased with memoryview/bytearray_at rather than
copied.
"""

ENABLED = False        # master switch
# WDT_ID selects the watchdog. Leave None to AUTO-SELECT the DEEP-SLEEP-SAFE one for this port (so it
# can't reset you WHILE asleep) -- or set it explicitly to override. Auto-selection:
#   stm32 (N6): "WWDG" -- the windowed watchdog; STOPS in deep sleep. Needs micropython#19350 (the OTA
#               tool carries it). Its max is SHORT (167 ms on the N6), so TIMEOUT_MS must be <= that
#               and you must feed on a tens-of-ms cadence. ("IWDG"/0 is the independent watchdog: it
#               keeps counting THROUGH deep sleep and will reset a sleeping device -- only use it if
#               your app never deep-sleeps.)
#   mimxrt (RT) / alif (AE3): 0 -- the default machine.WDT (WDOG / alif WDT), off in deep sleep. (auto-
#               selection falls back to 0 whenever the port has no "WWDG" id.)
WDT_ID = None
# The stm32 IWDG is a ONE-WAY DOOR: once armed it cannot be stopped by software, and it survives
# machine.reset(), a romfs erase, AND a firmware reflash -- ONLY A POWER CYCLE clears it. So a device
# that starves it in the field reset-loops forever and no OTA update can rescue it: someone has to
# physically unplug it. (That is not hypothetical -- it cost this project a bench board and a manual
# power cycle to diagnose.) It is therefore refused on stm32 by DEFAULT, whether it would come from
# WDT_ID or from auto-selection. Set this True ONLY if you accept that risk: your app must never deep-
# sleep (the IWDG keeps counting through it) AND must feed reliably enough that a starve is impossible.
# Non-stm32 ports are unaffected -- their WDT(0) is the deep-sleep-safe WDOG / alif WDT, not an IWDG.
ALLOW_STM32_IWDG = False
# THE BOOT STUB'S WATCHDOG (boards with a boot stub: the N6, AE3, RT1060 and the H7 boards). Set
# STUB_TIMEOUT_MS to a non-zero value and the signed release tells the stub to arm this watchdog
# just before it jumps to the firmware, so it times the firmware from its first instruction -- the
# whole boot, your setup and your app, on trial boots and normal ones alike. A trial that hangs
# anywhere is reset into its next attempt, and when its attempts run out the stub boots the slot
# it came from. It is a SECOND watchdog, not the one above: the WWDG cannot span a boot (its
# 167 ms window and reset-on-boot make it a feed-every-few-ms discipline). Ids follow machine.WDT:
# 0 is the IWDG on stm32, WDOG1 on the RT1060, the HP core's WDT on the AE3 (the last two are the
# same watchdog WDT_ID above selects there, so start() just shortens it).
#
# NOTHING TO CALL. The firmware never arms it and only reloads one that runs: this module picks it
# up at import (boot.py imports it first thing: within 1 s of the stub's jump on the bench boards,
# 1.2 s on the AE3), boot.py reloads it between its steps, and from then on every feed() and every relax()
# region reloads it too -- with ENABLED False as well. What is yours: feed() (or a relax() region)
# at least once per STUB_TIMEOUT_MS, starting from boot.py's end -- your setup included, so wrap a
# long network bring-up in relax(). A script stopped from the IDE feeds nothing, so the board
# resets STUB_TIMEOUT_MS later: leave this 0 on a board you develop on.
#
# The build refuses a timeout under 5000 ms or over what the board's watchdog can count (32768 ms
# on the H7 boards, 131072 on the N6, 128000 on the RT1060, 10737 on the AE3). The caveats on the
# IWDG above apply in full on stm32: nothing stops it once armed, so a device that deep-sleeps
# must leave this 0.
STUB_WDT_ID = 0
STUB_TIMEOUT_MS = 0
# ARM THE WATCHDOG FOR AN OTA INSTALL, even when ENABLED is False. During an install WE own the
# device -- the app has stopped, /rom is being erased, and a park anywhere in that window leaves a
# board that cannot boot and cannot be recovered remotely. A park is only escapable by a HARDWARE
# reset (a soft timer does not dispatch through one -- measured, see stall_guard), so the watchdog
# is not defence in depth here, it is the whole defence.
#
# OFF, PENDING THE N6. The idea is sound and the safety argument holds -- it is armed at the point
# of no return, where every exit reboots, so the stm32 WWDG being un-disarmable does not matter.
# What is not solved is TIMING on the N6, whose WWDG ceiling (~167 ms) is close to its own worst
# unavoidable pause (a gc.collect() on its multi-MB heap measures 65-100 ms). With it on, the
# armed install reproducibly dies at the same transition -- the last erase-verify chunk to the
# first written block -- and it survived none of: feeding on arm, feeding at both ends of every
# allocation there, a proactive collect, preallocating the buffers, or widening the window to
# 150 ms. The control (this same tree, arming off) installs to 100% every time, so the tree is
# sound and the arming is the variable.
#
# Ports with a coarser watchdog (mimxrt WDOG, 500 ms floor; alif WDT) have far more headroom and
# would likely be fine, so this is worth revisiting PER PORT with measurement -- not fleet-wide.
ARM_FOR_INSTALL = False
# THE INSTALL ARMS WIDER THAN THE APP'S STEADY STATE. TIMEOUT_MS (100 ms) is a feed-cadence
# discipline for an app loop doing small steps. The install is different: it cannot avoid an
# occasional gc.collect(), and a collect on the N6's multi-MB heap is 65-100 ms measured -- i.e.
# the ENTIRE 100 ms window. Feeding before it does not help when the pause IS the window, so at
# 100 ms an armed install is bitten by a collect it did nothing wrong to incur.
# Sized to clear that worst pause with margin while staying under the stm32 WWDG ceiling (~167 ms
# on the N6). Ports with a coarser watchdog (mimxrt WDOG, 500 ms minimum) are unaffected -- their
# floor is already above this.
INSTALL_TIMEOUT_MS = 150
TIMEOUT_MS = 100       # reset if not fed within this long. MUST be <= the board WDT max (N6 WWDG max
#                        is 167 ms). The deep-sleep-safe watchdog is short by nature -> feed often. If
#                        a port rejects a value this small (a coarse WDOG), raise it to the board min.
#                        One window for every port: HIL-validated at 100 ms on the N6 (WWDG), RT1060
#                        (WDOG) and AE3 (alif WDT) -- the AE3's slow OSPI needs no wider window because
#                        the install feeds it per step (the multi-second first-byte download wait, which
#                        once bit the AE3, is handled in the installer's main-thread-fed reader, not here).
TIMER_ID = -1          # machine.Timer id; on OpenMV ports only the soft timer (-1) exists
FEED_HZ = 50           # relax() ISR feed rate (Hz); keep WELL above 1000 / TIMEOUT_MS so it feeds
#                        many times per window (10 Hz was IWDG-era; a ~100 ms window needs ~50+)
# HOW LONG relax() MAY FEED BEFORE IT GIVES UP. This is what stops relax() from turning a hang into
# an ETERNAL hang. Its ISR feeds on a timer, NOT on progress, so for the life of the region the
# watchdog is effectively disabled -- and a blocking C call that never returns is fed forever: the
# device sits there, armed watchdog and all, until someone power-cycles it. That is measured, not
# theoretical (an N6 sat silent for 555 s inside the check-in's relax with the watchdog ARMED, and
# an H7 Plus did the same). Past this budget the ISR stops feeding, the watchdog bites, and the
# board reboots into a retry -- which is the whole point of arming one.
# DERIVED, not picked. Both directions are dangerous, so the number is sized off the real ops:
#   * too LOW resets a healthy-but-slow board, and a board that resets every time the network is
#     merely slow is worse than the hang -- it never finishes anything.
#   * too HIGH just leaves the device dead for longer before it recovers.
# The governing bound is the check-in's own socket timeout (openmv_ota._CHECKIN_TIMEOUT = 15 s),
# which caps the TLS handshake and each recv; a pathological check-in walks a few of those in one
# region, so ~60 s is roughly 4x the worst REAL case. The other long region, the NTP walk, is
# smaller than it looks: openmv_rtc tries the configured host plus ONE rotating fallback per sync
# at a 4 s timeout each, so ~20 s, not the whole fallback list.
# Keep this comfortably above both. It is a HANG bound, not a performance knob.
RELAX_MAX_MS = 60000

# IMPORT MACHINE ONCE, AT MODULE LOAD. Every lazy `import machine` below used to run INSIDE a
# relax() region -- i.e. inside the armed install -- and an import allocates, which can trigger an
# automatic collect (65-100 ms on the N6, its whole watchdog window). Importing at load costs
# nothing we care about: this is core MicroPython, always present on device, and boot is unwatched.
# The guard is for the HOST, where there is no machine module at all.
try:
    import machine as _machine
except ImportError:
    _machine = None

_wdt = None
_feed = None           # pre-bound _wdt.feed, so the hard-IRQ callback allocates nothing
_ticker = None         # THE one hard-IRQ soft timer: made once (start() / the first stall_guard),
#                        never torn down. Its ISR feeds while a relax() region has budget and polices
#                        a stall_guard() while one is armed; otherwise it ticks and does nothing.
_depth = 0             # relax() nesting depth; the ISR feed stops only when it returns to 0
_budget = 0            # ISR feeds REMAINING (ticks). Counts down in _tick; at 0 the feeding stops
#                        and the watchdog is allowed to bite. See RELAX_MAX_MS.
_stall_budget = 0      # ticks of NO PROGRESS remaining before stall_guard() resets the board
_stall_reload = 0      # what feed() reloads _stall_budget to (0 = no guard armed)
_stall_depth = 0       # stall_guard() nesting depth; the guard is torn down only at 0
_reset = None          # pre-bound machine.reset, so the stall ISR allocates nothing

# THE BOOT STUB'S WATCHDOG, when one runs (see STUB_TIMEOUT_MS). ``stub_wdt`` is the firmware's
# C module for it, built in on a board with a boot stub; elsewhere, and on the host, there is none.
try:
    import stub_wdt as _stub_hw
except ImportError:
    _stub_hw = None
_kick = None           # stub_wdt.kick while the stub's watchdog runs (see _stub_watch), else None


# --- WHY THE BOARD RESET, WHERE THE CHIP CANNOT SAY ----------------------------------------------
# On the Arduino boards (STM32H747) the bootloader clears the chip's reset flags before the
# firmware runs, so ``machine.reset_cause()`` reads the same after a watchdog bite as after any
# other reset. While a hardware watchdog is armed this module keeps a mark in backup memory
# (openmv_backup); every reset the library makes on purpose (``reset()``) clears it first. A boot
# that finds it set came from a reset nobody asked for: the watchdog's -- or a hard reset (the
# reset pin, a debugger) while armed, which this cannot tell apart. A power cut clears it. The
# stall guard's reset (stall_guard) leaves it set: that one is a watchdog's, in software. Every
# other board reads its own flags, and this changes nothing there.

_backup = None         # openmv_backup, loaded before anything is armed (see _boot_marked)
_marked = None         # whether this boot found the mark set (None: not looked yet)


def _flags_lost():
    """True on a board whose chip's reset flags are cleared before the firmware runs."""
    import os
    return "STM32H747" in os.uname().machine


def _boot_marked():
    """Whether the last run ended with the mark set. Read once a boot, and cleared as it is
    read, so it is the last run's: arming sets it again for this one. Loads openmv_backup here,
    before a watchdog runs, so setting the mark under one costs two word writes."""
    global _marked, _backup
    if _marked is None:
        _marked = False
        if _flags_lost():
            try:
                import openmv_backup
                if openmv_backup.wdt_mark():
                    _marked = True
                    openmv_backup.set_wdt_mark(False)
                _backup = openmv_backup
            except Exception:
                pass                                  # no backup memory: no mark, as before
    return _marked


def _mark(on):
    if _backup is not None:
        try:
            _backup.set_wdt_mark(on)
        except Exception:
            pass                                      # a mark must never be what breaks a reset


def reset_cause():
    """``machine.reset_cause()``, except on a board whose chip loses its reset flags before the
    firmware runs (the Arduino boards): there it is ``machine.WDT_RESET`` when the last run ended
    with a hardware watchdog armed and without a reset the library asked for (``reset()``). A
    hard reset while armed reads the same; a power cut does not. Use it, not
    ``machine.reset_cause()``, to tell a bite on those boards."""
    if _boot_marked():
        return _machine.WDT_RESET
    return _machine.reset_cause()


def reset():
    """``machine.reset()``, saying first that it was asked for: on the boards ``reset_cause()``
    infers a bite on, the next boot does not read it as one. Use it in place of
    ``machine.reset()`` while a watchdog is armed. Imports nothing: it runs under one."""
    _mark(False)
    _machine.reset()


def feed():
    """Feed the watchdog (call from your main loop). No-op when the watchdog is off.

    Also reports PROGRESS to an armed ``stall_guard()`` -- every feed already marks a step of
    real work, so the guard needs no new call sites."""
    global _stall_budget
    _stall_budget = _stall_reload
    if _kick is not None:
        _kick()
    if _wdt is not None:
        _wdt.feed()  # pragma: no cover (device)  # hil-residual: watchdog-enabled feed; the bench runs ENABLED=False (opt-in), so _wdt stays None and this is skipped -- now exercised on HW by the watchdog HIL scenario (a passing run proves the armed path ran), but marker-less (no log line), so it stays a residual


def _tick(t):  # pragma: no cover (device)  # hil-residual-fn: watchdog-enabled ISR callback; only wired when a watchdog is started (ENABLED=True, opt-in) -- now exercised on HW by the watchdog HIL scenario (a passing run proves the armed path ran), but marker-less (no log line), so it stays a residual
    # The ISR behind both relax() and stall_guard(). Small-int arithmetic on module globals:
    # no allocation, so this stays legal in a hard-IRQ callback (which runs under gc_lock).
    global _budget, _stall_budget
    # relax(): feed only while the region still has budget.
    if _budget > 0:
        _budget -= 1
        # Pre-bound callables -- no attribute lookup, safe in a hard-IRQ callback. Either may be
        # None: the ticker runs for the stub's watchdog alone when ENABLED is False.
        if _feed is not None:
            _feed()
        if _kick is not None:
            _kick()
    # else: BUDGET SPENT -- stop feeding on purpose and let the watchdog bite. A region that has
    # run this long is not slow, it is stuck; a reset is the only way back (see RELAX_MAX_MS).
    # stall_guard(): count the ticks of no progress, reset at zero. _stall_reload == 0 means no
    # guard is armed, and then the budget is never ticked (belt-and-braces against a guard that
    # exited with its budget at 0 reading as a stall).
    if _stall_reload:
        if _stall_budget > 0:
            _stall_budget -= 1
        else:
            _reset()   # pre-bound machine.reset -- the ONLY exit from a C call that never returns


def _ticker_start():  # pragma: no cover (device)  # hil-residual-fn: allocates the one soft timer; device-only (the host has no machine.Timer)
    """Make the module's one soft timer, if it does not exist yet. ALLOCATES (the Timer object):
    so it is called from start() BEFORE the watchdog is armed, and from the first stall_guard() --
    never from inside a relax() region. relax() used to make a Timer on every entry and tear it down
    on exit, which put an allocation (and the automatic collect it can trigger, 65-100 ms on an H7,
    more on a big SDRAM heap) inside the one unfed gap between two regions. Measured on the H7 Plus
    `watchdog` leg: the WWDG bit right after `install: TLS up` -- the handshake's relax() had just
    torn its timer down, and _collect_fed()'s relax() had to allocate a new one on a heap full of
    handshake garbage. One timer for the module's life costs a 50 Hz no-op ISR and nothing else."""
    global _ticker, _reset
    if _ticker is None:
        _reset = _machine.reset   # pre-bound so the ISR allocates nothing
        _ticker = _machine.Timer(TIMER_ID, freq=FEED_HZ, hard=True, callback=_tick)


class _Relax:
    """Context manager that feeds the watchdog from the module's timer ISR for the duration
    of a long blocking op, then stops -- so the watchdog goes back to needing the main
    loop afterward. A no-op when the watchdog is off. ALLOCATES NOTHING on entry or exit: the
    timer already exists (start() made it before arming), and the budget is a small int."""

    def __init__(self, max_ms=None):
        self._ticks = int((RELAX_MAX_MS if max_ms is None else max_ms) * FEED_HZ / 1000)

    def __enter__(self):
        global _depth, _budget
        _depth += 1
        # Nesting keeps the LONGER budget: an inner region must not shorten the outer one's
        # allowance and reset a board that was still legitimately working.
        if self._ticks > _budget:
            _budget = self._ticks
        if _kick is not None:                # the stub's watchdog: its ticker exists already
            _kick()
        if _wdt is not None:  # pragma: no cover (device)  # hil-residual: watchdog-off guard (ENABLED=False on the bench -> body skipped)
            # Feed on the way in, so the region starts on a full window; the ISR takes it from
            # here. If the ticker is somehow missing (start() always makes it), make it now --
            # after the feed, because that allocation is the one thing here that can collect.
            _wdt.feed()  # hil-residual: watchdog-enabled entry feed (opt-in; marker-less)
            if _ticker is None:  # hil-residual: defensive; start() makes the ticker before arming
                _ticker_start()  # hil-residual: see above
        return self

    def __exit__(self, *args):
        global _depth, _budget
        # COUNT THE NESTING. An INNER relax() exiting must not end the OUTER region's feed and
        # leave it running unfed to its end, silently. Nothing nests today; it costs one integer.
        _depth -= 1
        if _depth < 0:                       # unbalanced use: never leave it wedged below zero
            _depth = 0
        if _depth == 0:
            _budget = 0                      # region over -- the ISR must not feed past it
            if _kick is not None:
                _kick()
            if _wdt is not None:  # pragma: no cover (device)  # hil-residual: watchdog-off guard (ENABLED=False on the bench -> body skipped)
                _wdt.feed()  # hil-residual: the caller gets a full window to resume its own feeding
        return False


_relaxers = {}         # max_ms -> _Relax, so relax() does not allocate a context object per call


def relax(max_ms=None):
    """A context manager that keeps the watchdog fed (via a timer ISR) across a long
    blocking op. No-op when the watchdog is off.

    BOUNDED ON PURPOSE. The ISR feeds on a timer, not on progress, so while the region
    is open the watchdog cannot catch a stuck loop -- and a blocking C call that never
    returns would otherwise be fed FOREVER, leaving an armed board hung until someone
    power-cycles it. After ``max_ms`` (default ``RELAX_MAX_MS``) the ISR stops feeding
    and the watchdog is allowed to do its job. Pass a smaller ``max_ms`` for a region
    you know is short; keep it comfortably above the op's real worst case, because
    overrunning the budget resets the board."""
    r = _relaxers.get(max_ms)
    if r is None:                        # first use of this budget: the one allocation it ever costs
        r = _relaxers[max_ms] = _Relax(max_ms)
    return r


class _StallGuard:
    """See stall_guard()."""

    def __init__(self, timeout_ms):
        self._ticks = int(timeout_ms * FEED_HZ / 1000)

    def __enter__(self):
        global _stall_budget, _stall_reload, _stall_depth
        # COUNT THE NESTING, for the same reason relax() has to: an inner region exiting must not
        # tear down the outer one's guard and leave the rest of it unpoliced. run() guards the
        # check-in and install() guards itself, so these DO nest the moment an install is offered.
        _stall_depth += 1
        if self._ticks > _stall_budget:
            _stall_budget = self._ticks       # nesting keeps the LONGER allowance
            _stall_reload = self._ticks
        if _ticker is None:  # pragma: no cover (device)  # hil-residual: device-only arm (host has no machine.Timer)
            _ticker_start()  # hil-residual: a guard without a watchdog is the one caller that may have to make the timer
        return self

    def __exit__(self, *args):
        global _stall_reload, _stall_budget, _stall_depth
        _stall_depth -= 1
        if _stall_depth < 0:                  # unbalanced use: never wedge below zero
            _stall_depth = 0
        if _stall_depth:                      # an OUTER region is still running -- keep policing it
            return False
        _stall_reload = 0                     # disarmed: the ISR keeps ticking but never resets
        _stall_budget = 0
        return False


def stall_guard(timeout_ms):
    """Reset the board if NO PROGRESS is made for ``timeout_ms`` -- a watchdog that needs no
    watchdog, and that can be TURNED OFF again.

    This exists because a blocking network call can park in C and never return, and nothing in
    Python can break out of that: the interpreter is not running, so no timeout fires and no
    retry happens. On a board with no hardware watchdog armed that state is permanent.

    The idea is that a HARD-IRQ timer keeps firing while the main thread sits in a C call.
    ``feed()`` reloads the budget from the main thread, so every existing feed doubles as a
    progress report; when the budget drains, the ISR calls ``machine.reset()``.

    **MEASURED LIMIT -- this does NOT rescue a park inside the network stack.** On an N6 `delta`
    leg the check-in parked with this guard armed and the board sat silent for 555 s: the ISR
    never dispatched, so the reset never came. A soft timer is delivered through SysTick/PendSV
    and the MicroPython scheduler, and a thread parked inside mbedtls/lwIP evidently does not let
    that dispatch run. A `time.sleep()` bench test DOES trigger it -- sleep yields to the
    scheduler -- so that test proved the mechanism, not the case that matters. Do not read a
    passing bench check as coverage of the real hang.

    What this leaves it good for: stalls where the interpreter is still being scheduled (a Python
    loop that stops making progress, a driver call that does allow ISRs). For a park inside a
    blocking C call the ONLY thing that gets the board back is the HARDWARE watchdog, which
    counts independently of the CPU -- which is why ENABLED matters and why relax() had to stop
    feeding blindly.

    Unlike the stm32 hardware watchdogs this is REVERSIBLE -- a soft timer can be deinit'd, where
    WWDG/IWDG cannot be turned off once armed. That is what makes it safe to wrap around just the
    install and leave the app with no lasting obligation to feed anything. It touches no hardware
    watchdog, so it cannot start the IWDG.

    Size ``timeout_ms`` above the longest legitimate no-progress gap (see RELAX_MAX_MS): a false
    trigger costs one install attempt, which the device then retries -- cheap next to a hang that
    needs a human with a power cable."""
    return _StallGuard(timeout_ms)


def _reject_stm32_iwdg(wdt_id, why):  # pragma: no cover (device)  # hil-residual-fn: the IWDG guard; reaching it needs an stm32 board with WDT_ID=IWDG or a WWDG-less build, neither of which the bench runs (the boards auto-select a working WWDG)
    """Raise rather than arm the stm32 IWDG -- the one watchdog no software can undo (see
    ALLOW_STM32_IWDG). A no-op on every non-stm32 port, where WDT(0) is the deep-sleep-safe WDOG."""
    import os
    if ALLOW_STM32_IWDG or "STM32" not in os.uname().machine:
        return  # hil-residual: bare return (opted in, or not stm32 -> nothing to guard)
    raise ValueError("openmv_wdt: refusing to arm the stm32 IWDG (%s). It cannot be stopped by "
                     "software and survives reset, romfs erase and reflash -- only a POWER CYCLE "
                     "clears it, so a starve bricks the board in the field. Fix the WWDG build/"
                     "config, or set ALLOW_STM32_IWDG=True if you accept that." % why)


def _start(timeout_ms=None):  # pragma: no cover (device)  # hil-residual-fn: starts the hardware watchdog; runs only under ENABLED=True (opt-in manual edit + firmware rebuild) -- now exercised on HW by the watchdog HIL scenario (a passing run proves the armed path ran), but marker-less (no log line), so it stays a residual
    global _wdt, _feed
    if timeout_ms is None:
        timeout_ms = TIMEOUT_MS
    if _wdt is None:
        machine = _machine
        _ticker_start()      # the feed ISR exists BEFORE anything is armed: no relax() ever allocates
        _boot_marked()       # ...and the last run's mark is read, openmv_backup loaded, before too
        if WDT_ID is not None:                        # explicit override
            if WDT_ID in (0, "IWDG"):                 # ...which must not smuggle in the IWDG on stm32
                _reject_stm32_iwdg(WDT_ID, "WDT_ID=%r" % (WDT_ID,))
            _wdt = machine.WDT(WDT_ID, timeout_ms)
        else:
            try:                                      # auto-select: stm32/N6 has the deep-sleep-safe
                _wdt = machine.WDT("WWDG", timeout_ms)  # windowed WDT (micropython#19350)...
            except (ValueError, TypeError):           # ...ports without a "WWDG" id fall back to WDT(0).
                # On mimxrt/alif WDT(0) IS the deep-sleep-safe WDOG / alif WDT -- a fine fallback. On
                # stm32 it is the IWDG, so refuse there instead of silently arming it.
                _reject_stm32_iwdg(0, "WWDG unavailable on stm32")
                _wdt = machine.WDT(0, timeout_ms)       # mimxrt/alif: the default deep-sleep-safe WDT
        _feed = _wdt.feed
        _mark(True)          # armed: a reset from here on that nobody asked for is the watchdog's
        _log_armed(timeout_ms)


def arm_for_install():  # pragma: no cover (device)  # hil-residual-fn: arms real hardware; the host has no machine.WDT, and on the bench a passing install with `install: wdt armed` in the log is the witness
    """Arm the watchdog for an OTA install regardless of ENABLED -- see ARM_FOR_INSTALL.

    Returns True iff a watchdog is now running. NEVER RAISES: a board with no usable watchdog
    (an stm32 whose build has no WWDG, where _start refuses the IWDG rather than arm a
    one-way door) must still be able to install -- unwatched is worse than not at all, but
    refusing to update is worse than both."""
    if not ARM_FOR_INSTALL:
        return False  # hil-residual: opt-out branch; the bench runs with it on
    try:
        _start(INSTALL_TIMEOUT_MS)
        # FEED IMMEDIATELY. machine.WDT() starts the counter the instant it returns, and the
        # caller still has to log, call into the write path and reach its first feed -- several
        # UART writes on a 100 ms window. Measured on the N6: the install died between
        # `install: writing FRONT` and the write loop's first iteration, i.e. before anything
        # had fed even once. Arming without feeding hands out a window that is already spent.
        if _wdt is not None:
            _wdt.feed()
    except Exception as e:
        # The IWDG refusal lands here. Say so once -- silently installing unwatched on a board
        # the operator believes is protected is the kind of gap that only shows up in the field.
        log_unavailable(e)
        return False
    return _wdt is not None


def _log_armed(timeout_ms):  # pragma: no cover (device)  # hil-residual-fn: device-only; witnessed on HW by the `wdt.armed` marker the watchdog scenario now requires
    """Witness that a watchdog is REALLY running, with its window.

    Without this the armed path had no marker at all, and the HIL `watchdog` scenario proved it
    only by inference: an armed watchdog that outran its window would reset mid-cycle, so
    reaching `promoted` was taken as proof it had not. That inference is only sound if the
    watchdog armed in the first place -- and on a port with no ``machine.WDT`` (the Alif AE3
    today) it does not, so the leg would pass having watched nothing. The scenario now requires
    this marker, so "the install survived" can no longer stand in for "the watchdog was on"."""
    try:
        from openmv_log import log as _l
        _l.info("wdt: armed %dms" % timeout_ms)
    except Exception:
        pass  # hil-residual: logging must never be what breaks an arm


def log_unavailable(e, what="install"):  # pragma: no cover (device)  # hil-residual-fn: reachable when _start refuses (stm32 without WWDG) or the port has no machine.WDT at all (alif); the bench's A/B boards all have one
    try:
        from openmv_log import log as _l
        _l.warning("wdt: no usable watchdog (%r) -- running %s UNWATCHED" % (e, what))
    except Exception:
        pass  # hil-residual: logging must never be what breaks an install


def start():
    """Arm the watchdog NOW. Call this ONCE from your app, when it is PAST its slow one-time setup
    (camera reset, network bring-up) and about to enter its steady main loop. Arming earlier -- e.g.
    at import -- would let the short window (~100 ms) expire DURING that setup, before your first
    ``feed()``, and reset the board. Idempotent and a no-op when the watchdog is off (ENABLED=False),
    so it is safe to leave in your app unconditionally. Nothing else arms it: with ENABLED=True but no
    ``start()`` call, the watchdog never runs. After an OTA trial reboot ``machine.reset()`` clears the
    WWDG, so boot runs unwatched and your app re-arms here -- boot itself needs no feeding."""
    if ENABLED:
        # A PORT WITH NO USABLE WATCHDOG MUST NOT TAKE THE APP DOWN WITH IT. `_start` raises on a
        # port without `machine.WDT` at all (the Alif AE3: AttributeError) and on an stm32 whose
        # build has no WWDG (the IWDG refusal) -- and this ran UNGUARDED, so `ENABLED = True` on
        # such a board crashed the app at startup. Measured on the AE3: `app: CRASHED
        # AttributeError("module 'machine' has no attribute 'WDT'")`, after which the device sat
        # doing nothing for the rest of the run. That is strictly worse than running unwatched,
        # and it is the opposite of what arm_for_install() already does one screen down, which
        # catches everything and installs anyway. Same judgement here, same loud line: a
        # watchdog you cannot have is a warning, not a dead device.
        try:
            _start()  # hil-residual: the arm itself; witnessed on HW by the `wdt.armed` marker the watchdog scenario now requires
        except Exception as e:
            log_unavailable(e, "the app")  # hil-residual: emits `wdt: no usable watchdog`, but only on a port that HAS no usable watchdog -- the A/B bench boards all do, so no passing leg can witness it



def stub_running():
    """True while the boot stub's watchdog runs (see STUB_TIMEOUT_MS), so feed() reloads it."""
    return _kick is not None


def _stub_watch():
    """Take over the boot stub's watchdog when one runs: reload it now, and from feed() and the
    relax() ISR from here on. Runs at import -- boot.py imports this module first thing, and a
    soft reset re-imports it -- so nothing has to remember to call it. ALLOCATES the ticker, so
    it runs here and never inside a relax() region. A board without one keeps no ticker.
    Running, it is a hardware watchdog armed like any other: the mark reset_cause() reads is
    set for it too, after the last run's is read."""
    global _kick
    if _stub_hw is None or not _stub_hw.running():
        return
    _kick = _stub_hw.kick
    _kick()
    _boot_marked()
    _mark(True)
    _ticker_start()


_stub_watch()
