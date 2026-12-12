"""The bench app that ``ota_cycle.bench_main_py`` generates is Python built by string
concatenation and only ever compiled ON THE BOARD -- a syntax slip ships to hardware and costs a
full flash cycle to find. These tests compile every variant on the host, and pin the one piece of
its control flow a scenario's correctness depends on: the rollback app must not poll on a trial
boot.
"""

import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.abspath(os.path.join(_HERE, "..", "..", "ci", "hil")))
os.environ.setdefault("WIFI_SSID", "ssid")
os.environ.setdefault("WIFI_PASSWORD", "pw")

import pytest  # noqa: E402

import ota_cycle  # noqa: E402  (ci/hil, added to sys.path above)

_APPS = ("confirm", "no_confirm", "wdt", "wdt_bite", "winc_sockets")
# Apps that do NOT start run() BY DESIGN: winc_sockets drives the WINC's sockets to their limits
# (fills the send buffers, starves the module on purpose), which check-ins sharing the module
# would both disturb and be disturbed by. The run()-shaped assertions below leave them out.
_NO_RUN_APPS = {"winc_sockets"}
_NETS = ("wifi", "lan")


def _apps():
    """The app names bench_main_py actually supports (skip any this build doesn't know)."""
    out = []
    for a in _APPS:
        try:
            ota_cycle.bench_main_py("OPENMV4P", "wifi", app=a)
        except Exception:
            continue
        out.append(a)
    return out


@pytest.mark.parametrize("net", _NETS)
def test_every_generated_app_is_valid_python(net):
    for app in _apps():
        src = ota_cycle.bench_main_py("OPENMV4P", net, app=app)
        compile(src, "<bench_main_py:%s/%s>" % (app, net), "exec")


@pytest.mark.parametrize("net", _NETS)
def test_rollback_app_does_not_poll_on_a_trial_boot(net):
    # install() REBOOTS on success, so a run() poll racing the app's reset can re-install and land a
    # FRESH trial -- boot.py then marks it as a first try instead of rejecting an already-tried one,
    # and the scenario spins instead of rolling back (it did, for 12 cycles, on the H7 Plus). Gating
    # the poller on "not trial" is what makes boot.front_reject deterministic rather than a race.
    src = ota_cycle.bench_main_py("OPENMV4P", net, app="no_confirm")
    assert "if not openmv_ota.status().get('trial'):" in src
    # ...and the trial boot must still reset, or nothing would ever reject FRONT
    assert "machine.reset()" in src


@pytest.mark.parametrize("net", _NETS)
def test_other_apps_still_poll_unconditionally(net):
    # only the rollback app is gated: the happy paths need run() on every boot to install/confirm
    for app in _apps():
        if app == "no_confirm" or app in _NO_RUN_APPS:
            continue
        src = ota_cycle.bench_main_py("OPENMV4P", net, app=app)
        assert "if not openmv_ota.status().get('trial'):" not in src
        assert "asyncio.create_task(openmv_ota.run(" in src


# --- the bench app must EXERCISE the wedge-recovery hook -------------------------------
# The H7 Plus's ATWINC1500 reaches a state where every check-in fails OSError(22) (EINVAL)
# forever -- the board alive and polling, never recovering. run() grew a `recover` hook for
# exactly that, and the generated main.py wires it... but the BENCH app did not, so the fleet
# ran the wedge every time and never once exercised the fix. A hook that ships untested is a
# hook we do not know works.

@pytest.mark.parametrize("board,net", [
    ("OPENMV4P", "wifi"),                 # WINC -- the board the wedge was measured on
    ("ARDUINO_NICLA_VISION", "wifi"),     # cyw43
    ("OPENMV_N6", "lan"),                 # LAN
])
def test_bench_app_passes_its_bring_up_as_the_recover_hook(board, net):
    for app in _apps():
        if app in _NO_RUN_APPS:
            continue
        src = ota_cycle.bench_main_py(board, net, app=app)
        assert "async def _bring_up():" in src, "the bring-up must be a callable to be reusable"
        assert "await _bring_up()" in src, "boot must use the same definition"
        assert "recover=_bring_up" in src, (
            "run() must get the hook, or the fleet never exercises wedge recovery (%s/%s/%s)"
            % (board, net, app))


def test_winc_recover_reconstructs_the_nic():
    """On the WINC, re-CREATING the object is what clears the wedge: network.WINC() runs
    winc_init -> nm_bsp_reset, which drives EN/RST low and hard-resets the chip. A hook that
    reused an existing handle would just re-try a wedged chip forever. openmv_ota.wifi() builds
    a fresh one on every call (pinned in tests/build/test_run_recover.py), and the bench app's
    bring-up must go through it, on every wifi board."""
    for board in ("OPENMV4P", "ARDUINO_NICLA_VISION"):
        src = ota_cycle.bench_main_py(board, "wifi", app="confirm")
        bring_up = src.split("async def _bring_up():")[1].split("async def main")[0]
        assert "openmv_ota.wifi(" in bring_up, board
        assert "if not wl.isconnected():" not in bring_up, "recover must not reuse a handle"


# --- the CA must live in the ROMFS, not on /flash ---------------------------------------
# A FAT filesystem is corruptible (a cancelled run has wedged the mimxrt's /flash before),
# and run() cannot even check in without the CA -- so putting it there made a corruptible
# filesystem a hard dependency for being updatable. Measured: after a deliberate watchdog
# bite the file was gone and run() died 161 times on ENOENT, never reaching a check-in.

def test_ca_is_read_from_the_romfs():
    """Baked into app/, so it ships inside every image the harness builds -- golden and
    update alike -- and is therefore present on any slot the board can actually boot."""
    assert ota_cycle.CFG["ca_board"].startswith("/rom/"), (
        "the CA must not depend on a filesystem a corruption or a bite can empty")


def test_the_generated_app_reads_the_ca_from_the_romfs():
    for net in _NETS:
        for app in _apps():
            if app in _NO_RUN_APPS:                    # no run(), so no CA to point at /rom
                continue
            src = ota_cycle.bench_main_py("OPENMV4P", net, app=app)
            assert "/rom/" in src and "/flash/bench-ca" not in src, (net, app)


def test_both_bench_files_ride_in_the_romfs():
    """The coverage hint used to be written to /flash, with its path DERIVED from the CA's
    directory. Both now ship in the romfs: the CA because run() cannot check in without it, and
    the hint because /flash writes needed a REPL, and taking the REPL kills a running app."""
    import inspect

    src = inspect.getsource(ota_cycle.prepare)
    assert '/app/.hilcov_uart' in src, "the coverage hint must be baked into the image"
    assert 'ca_board' in src, "so must the CA"


@pytest.mark.parametrize("net", ["wifi", "lan"])
def test_a_fresh_golden_drops_the_hold_before_run(net):
    """A golden flash keeps /flash, and with it the hold the corrupt leg left: the watchdog leg
    after it was held back 594 s. The first boot of this run's golden removes the record, before
    run() can arm a watchdog no FAT write is fed through; a boot of the same golden keeps it."""
    src = ota_cycle.bench_main_py("OPENMV4P", net)
    token = repr(ota_cycle._GOLDEN_RUN)
    assert "if _run != %s:" % token in src and "_f.write(%s)" % token in src
    assert src.index("_os.remove('/flash/openmv-ota-hold.txt')") < src.index("network up, starting run()")


@pytest.mark.parametrize("app", ["confirm", "wdt", "wdt_bite"])
def test_every_app_reads_its_reset_cause_through_openmv_wdt(app):
    """machine.reset_cause() reads 0 on every boot of an Arduino board (the bootloader clears the
    chip's flags), which made the fleet's `app.wdt_reset` forbid blind there."""
    src = ota_cycle.bench_main_py("ARDUINO_GIGA", "wifi", app=app)
    assert "_w.reset_cause()" in src and "_m.reset_cause()" not in src


def test_the_bite_app_counts_a_bite_only_after_its_own_note():
    """On an Arduino board the harness's hard reset of an armed app reads as a bite as well (the
    mark cannot tell them apart), and on a watchdog cause alone the app skipped its test. Its own
    note, set before it arms, is what says this boot follows its own bite."""
    src = ota_cycle.bench_main_py("ARDUINO_GIGA", "wifi", app="wdt_bite")
    body = src.split("openmv_backup, openmv_wdt, time")[1]
    assert "openmv_wdt.reset_cause() == 3 and openmv_backup.get('hil_bite')" in body
    assert body.index("openmv_backup.delete('hil_bite')") < body.index("wdt BIT")
    test = body.split("await asyncio.sleep_ms(20)\n", 1)[1]                   # past the recovery loop
    assert test.index("openmv_backup.set('hil_bite', True)") < test.index("openmv_wdt.start()")
    assert test.index("openmv_wdt.start()") < test.index("wdt STOP feeding")


def test_the_arduino_boards_run_the_bite():
    for board in ("ARDUINO_GIGA", "ARDUINO_PORTENTA_H7", "ARDUINO_NICLA_VISION"):
        scs = ota_cycle.regression_scenarios(board, ota_cycle.BOARDS[board]["network"])
        assert scs.index("watchdog_recover") < scs.index("watchdog_bite"), board
