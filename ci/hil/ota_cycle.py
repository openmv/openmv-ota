#!/usr/bin/env python3
"""HIL OTA-cycle test + coverage trace.

Provision a golden board from the CURRENT tree, publish an update, and verify the
device installs it, trials it, confirms it, and promotes it -- fully autonomously --
while capturing the HILCOV markers off the board's P4/P5 side-channel UART. Emit a
PASS/FAIL plus a JSON trace (versions, timings, and the set of coverage markers this
run actually executed on the live device).

Runs ON the board's self-hosted runner (USB access to the board + its UART bridge).
Board-specific flash + network live in ``BOARDS`` below; bench-wide config comes from
the environment so nothing secret is committed:

    (the update server + its URL/token/store/CA are owned by ci/hil/bench_server -- each run
     spins up its OWN ephemeral server on the node, so no OTA_SERVER/OTA_TOKEN knob exists)
    OTA_CA_BOARD    CA path ON THE BOARD             (default /rom/bench-ca.pem)
    WIFI_SSID/WIFI_PASSWORD   for WiFi boards
    PROJECT_DIR     the pegged project on the node   (default ~/proj)
    OTA_VENV, SDK_HOME, JLINK, DFU_UTIL, MPREMOTE    tool paths (sensible defaults)
    BOARD_ACM       board USB-CDC serial             (default /dev/ttyACM0)
    BOARD_UART      the P4/P5 UART bridge on the node (default /dev/ttyUSB0)

This is a live-hardware gate, not a host unit test -- it is invoked by the
``hil-ota`` workflow on every pull request (and by hand via workflow_dispatch).
"""

import argparse
import glob
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time

import bench_server                          # ephemeral per-run update server (sibling module)
import winc_peer                             # the winc_sockets scenario's node-side socket peer (sibling)

HOME = os.path.expanduser("~")


def env(name, default):
    return os.environ.get(name, default)


CFG = {
    "server": env("OTA_SERVER", "https://192.168.0.100:8443"),
    "token": env("OTA_TOKEN", "bench-admin-token-1"),
    "ca_node": env("OTA_CA_NODE", HOME + "/bench-ca.pem"),
    # THE CA LIVES IN THE ROMFS, not on /flash. A FAT filesystem is corruptible -- a cancelled
    # run has wedged the mimxrt's /flash before -- and anything OTA REQUIRES must survive that.
    # Baked into app/ it ships inside every image the harness builds (golden and update alike),
    # so it is present on any slot the board can actually boot, and an OTA replaces it in step.
    # Measured cost of the old way: after a deliberate watchdog bite the file was simply gone
    # and run() died 161 times on ENOENT, unable to check in at all.
    "ca_board": env("OTA_CA_BOARD", "/rom/bench-ca.pem"),
    "wifi_ssid": env("WIFI_SSID", ""),
    "wifi_pass": env("WIFI_PASSWORD", ""),
    "winc_peer": "",                     # the node's LAN ip once winc_peer.start() runs (winc_sockets)
    "project": env("PROJECT_DIR", HOME + "/proj"),
    "venv": env("OTA_VENV", HOME + "/ota-venv"),
    "sdk": env("SDK_HOME", HOME + "/openmv-sdk-1.6.0"),
    "jlink": env("JLINK", HOME + "/jlink/JLinkExe"),
    "dfu": env("DFU_UTIL", HOME + "/openmv-sdk-1.6.0/bin/dfu-util"),
    "acm": env("BOARD_ACM", "/dev/ttyACM0"),
    "uart": env("BOARD_UART", "/dev/ttyUSB0"),
    # the update server's local artifact store, for tamper scenarios (corrupt/bad_sig) --
    # only reachable when the harness runs ON the server node (co-located store).
    "artifacts": env("OTA_ARTIFACTS", HOME + "/otasrv/artifacts"),
}

# The coprocessor-sync scenarios (coproc/coproc_skip, AE3-only) dirty + rewrite the coprocessor MRAM
# partition. That write used to wedge the AE3 until a POWER CYCLE: an interrupt taken mid-program
# hangs the Alif MRAM controller, and the device now masks interrupts per 256 B slice
# (_write_masked). They are in the default AE3 regression so every PR proves it; HIL_COPROC=0 opts
# out (a bench that must not risk a hands-on recovery). See regression_scenarios().
COPROC_ENABLED = env("HIL_COPROC", "1") != "0"

# Boards whose ARMED-WATCHDOG leg is known-broken, kept out of the default regression so a leg we
# already know fails can't fail every PR. The H7 Plus (OPENMV4P) is the one; its other 8 scenarios
# (delta, full, rollback, corrupt, corrupt_sha, bad_sig, bad_key, bad_version) all PASS.
#
# WHAT IS ACTUALLY MEASURED (several earlier explanations here were wrong; these are the numbers):
#   * The WWDG is real and armable. `machine.WDT("WWDG", 100)` succeeds on the H743, and on the REAL
#     path (frozen module, rebuilt factory image, armed at boot by the app) the device reports
#     `_wdt is not None = True`. It is not a missing peripheral and not the 0x7f window.
#   * With it armed the board RESET-LOOPS. Counting arms per run (each reboot re-arms):
#         relax() hard=True  -> 43 reboots / 1654 feed-loop iterations  (~0.8 s per boot)
#         relax() hard=False -> 20 reboots / 5870 feed-loop iterations  (~5.9 s per boot)
#     So the hard-IRQ feed makes survival ~8x WORSE, and removing it does not fix the loop. ~5.9 s
#     is about one 5 s poll interval, which points at the check-in as the op that outruns the window.
#   * The harness reports this as "CDC missing" / "golden did not mount a valid romfs" because the
#     reset loop keeps the port from settling -- misleading, and NOT a flash failure.
#
# WORKING THEORY: the WINC1500 driver interacts badly with the feed timer / blocking socket calls.
# The H7 Plus is the only WINC board, so the next step is the Portenta and Nicla -- same STM32H7
# family and the same WWDG, but cyw4343 wifi instead. If the watchdog passes there, the WINC is
# confirmed as the differentiator; if it fails there too, the problem is H7-wide.
#
# Still runnable by hand: workflow_dispatch with scenario=watchdog. Drop the board from this set
# once the armed leg passes.
# RETRYING ALL THREE (2026-08-04). The evidence above -- ~5.9 s per boot, about one 5 s poll
# interval -- pointed at the CHECK-IN as the op that outruns the window. That check-in runs
# under _wdt_relax(), and relax() used to feed only AFTER allocating its timer: `import
# machine` + machine.Timer(), with an allocation able to trigger a collect (221-243 ms
# measured on an RT1060), all of it unfed because relax() is called from synchronous code
# where the app's own feed loop is not running. That is the same defect that reset the
# RT1060 mid-erase, and it is now fixed in openmv_wdt. So the premise these three were
# parked on no longer holds -- measure again rather than keep assuming.
#
# Also relevant: WWDG is IN RANGE on this family. The patched driver's own formula gives
# 64 * 4096 * 128 / (120e6/1000) ~= 280 ms max on the H743/H747, well above TIMEOUT_MS=100,
# so "the H7 window is too short" was never about the peripheral.
# ANSWERED 2026-08-05, and the answer was the WINC. Same STM32H7, same WWDG, same relax() fix:
#   Nicla    watchdog PASS          cyw43
#   Portenta watchdog PASS          cyw43
#   H7 Plus  watchdog FAIL (1145 s) ATWINC1500  <- the only difference
# The armed leg bit during the install (reset_cause=3), reset (cause=2), and then the WINC was
# WEDGED -- 39 consecutive OSError(22) (EINVAL) check-ins, one MBEDTLS_ERR_SSL_INVALID_MAC and one
# TypeError -- and never recovered. A WINC driver/socket-state problem, not a watchdog-window one.
#
# RESOLVED 2026-09-26. The three WINC branches the TODO said to try first are all merged to openmv
# master now (reconnect #3271, bounded-waits #3273, fw 19.7.11 #3270), and the install-under-a-
# watchdog fixes since Aug mean the H743 install no longer bites at all: `workflow_dispatch
# board=OPENMV4P scenario=watchdog` on current master reached promoted in 309 s, every reboot
# reset_cause=2 (never a WDT bite), `checkin: server ok` throughout, no EINVAL. So the wedge's
# prerequisite (a mid-install bite) is gone and the WINC is healthy across the resets. The board is
# back in the watchdog leg like every other; the escape hatch stays for the next board that needs it.
WATCHDOG_BROKEN: set[str] = set()

# Per-board: which side-channel UART carries markers, how it reaches the network, and
# how the golden image is flashed. Kept data-driven so a new board is one entry.
BOARDS = {
    "OPENMV_N6": {
        "cov_uart": 3,                       # UART(3) on P4/P5
        "cov_write": "install.xip",          # this board's write path (block-dev boards differ)
        "network": "lan",
        "flash": "dfu_cli",                  # golden flash via `openmv-ota flash factory` (dfu -w)
        "jlink_device": "STM32N657L0",       # debug-only name, used ONLY by _ensure_cdc to SWD-reset
    },
    "OPENMV_AE3": {
        "cov_uart": 1,                       # UART(1) on P4/P5
        "checkin_nonblocking": True,         # its check-in reads its answer non-blocking ({checkin_read})
        "cov_write": "install.xip",
        "network": "wifi",
        "flash": "dfu_cli",                  # golden flash via `openmv-ota flash factory` (dfu -w)
        "jlink_device": "AE302F80F55D5_HP",  # debug-only device name, used ONLY to SWD-reset
                                             # the board out of a stuck DFU state (never to flash)
        "coproc_boot": 0x80320000,           # HE_APP entry (ATOC "deferred": runs only once the main
                                             # core calls openamp.RemoteProc(<this>).start())
    },
    "OPENMV_RT1060": {
        "cov_uart": 1,                       # UART(1) on P4/P5
        "cov_write": "install.blockdev",     # mimxrt: the block-device write model, not XIP
        "network": "lan",
        "flash": "blhost_imx",
        # A J-Link is wired to the RT's SWD (debug-only device name): it SWD-resets the board back to
        # life when it wedges off USB, and -- when the board is DARK (ROM park, no USB at all) -- it
        # loads the CLI's bundled RAM flashloader so the board enumerates as its SBL again
        # (imx_swd_loader). Not for writing flash: every byte is still written by the openmv-ota
        # CLI through that loader.
        "jlink_device": "MIMXRT1062xxx6A",
        # Flash addresses + blhost/DFU device ids all live in the CLI's boards.json now -- the
        # golden flash, the /flash self-heal, and the no_slot brick all go through `openmv-ota
        # flash ...`, so the harness no longer carries a parallel copy of the flash map.
    },
    "OPENMV4P": {                            # OpenMV H7 Plus (STM32H743, QSPI ROMFS dual-slot)
        "cov_uart": 3,                       # USART3 on P4/P5 (P4=PB10 TX, P5=PB11 RX)
        "cov_write": "install.xip",          # stm32 XIP write path (the OTA dual-slot lives in QSPI ROMFS)
        "network": "wifi",                   # the ATWINC1500 shield (openmv_ota.wifi() -> network.WINC);
                                             # pins P0-P3/P6-P8, so the P4/P5 marker UART is conflict-free
        "flash": "dfu_cli",                  # OpenMV DFU (machine.bootloader() -> 37c5:924a) + `dfu-util -w`,
                                             # via the SAME `openmv-ota flash factory` CLI as the N6
        "jlink_device": "STM32H743VI",       # debug-only name, used ONLY by _ensure_cdc to SWD-reset
        "winc": True,                        # the ATWINC1500 shield: runs winc_sockets (its socket contract)
    },
    # --- Arduino MCUboot boards ------------------------------------------------------------------
    # Both are STM32H7 like the H7 Plus, but with ONBOARD CYW4343 wifi instead of a WINC1500 shield.
    # That made them the control for the H7 Plus's armed-watchdog reset loop (see WATCHDOG_BROKEN,
    # now resolved): same family, same WWDG, different network driver. Their passing watchdog legs
    # isolated the failure to the WINC -- since fixed (merged WINC branches + the install no longer
    # bites), so the H7 Plus is back in the watchdog leg too.
    "ARDUINO_NICLA_VISION": {
        # The registry never registers Arduino boards, so the update server tracks one only
        # once it is CLAIMED: registered to the account it checks in under, which `flash
        # factory` does on the bench (see _desk_ready). The leg is scored on the UART markers,
        # not the server record.
        "server_record": False,                # Arduino Nicla Vision (STM32H747, QSPI ROMFS dual-slot)
        "cov_uart": 4,                       # UART4 on the SDA/SCL header (J2-1=PB9 TX, J2-2=PB8 RX),
                                             # NOT the P4/P5 pads (those are SWCLK/NRST on the Nicla).
                                             # VERIFIED on the bench: driving UART(4) from the REPL
                                             # lands "MARK_UART_4" byte-perfect on the node's CP2102
                                             # (UART1 exists too but is not wired; 2/3/6/7/8 do not
                                             # exist on this board). So a silent marker stream here
                                             # is NOT the pin -- look for a stale holder of the port.
        "cov_write": "install.xip",          # stm32 XIP write path (dual-slot lives in the QSPI ROMFS)
        "network": "wifi",                   # onboard CYW4343 -- standard network.WLAN (no shield)
        "flash": "arduino_cli",              # 1200-baud touch -> MCUboot DFU, address-based dfu-util -w
        "jlink_device": "STM32H747XI_M7",    # debug-only name (M7 runs the firmware), _ensure_cdc only
        # SWD IS WIRED AND VERIFIED on the replacement board (the previous unit's pads were not, and
        # carried jlink_swd: False). Measured: `Found SW-DP 0x6BA02477 -> Cortex-M7 r1p1 -> Cortex-M7
        # identified`, and a core reset genuinely reboots it (USB device number changes, ttyACM0 back
        # in ~2 s). JLinkExe logs "Can not attach to CPU. Trying connect under reset." first and then
        # succeeds -- normal for this part, and the place to look if SWD ever seems flaky here.
    },
    "ARDUINO_PORTENTA_H7": {
        # The registry never registers Arduino boards, so the update server tracks one only
        # once it is CLAIMED: registered to the account it checks in under, which `flash
        # factory` does on the bench (see _desk_ready). The leg is scored on the UART markers,
        # not the server record.
        "server_record": False,                 # Arduino Portenta H7 (STM32H747, QSPI ROMFS dual-slot)
        "cov_uart": 1,                       # UART1 (TX=pin_A9 / RX=pin_A10) -- VERIFIED end-to-end on
                                             # the bench: board writes land byte-perfect on the node's
                                             # CP2102. NB UART1 is also MICROPY_HW_UART_REPL, which is
                                             # fine while the REPL is on USB, but watch for contention.
        "cov_write": "install.xip",          # stm32 XIP write path (dual-slot lives in the QSPI ROMFS)
        "network": "wifi",                   # PRIMARY: onboard CYW4343. Ethernet is wired too and
                                             # runs as the secondary leg (delta only) -- validated on
                                             # the bench: network.LAN() up in 5 s, DHCP 192.168.0.38.
        "flash": "arduino_cli",              # same MCUboot DFU path as the Nicla
        "jlink_device": "STM32H747XI_M7",    # debug-only name (M7 runs the firmware), _ensure_cdc only
    },
    "ARDUINO_GIGA": {
        # Arduino Giga R1 WiFi: the Portenta's STM32H747 + CYW4343 + MCUboot + QSPI ROMFS geometry
        # (boards.json), so it takes the Portenta's shape: claimed the same way, scored the same way.
        "server_record": False,
        "cov_uart": 2,                       # UART2 = the header the Giga silkscreens TX1/RX1 (D18/D19,
                                             # TX=PD5, RX=PD6) -> the node's CP2102. Found by writing a
                                             # tag on every UART: only UART2 arrives. (NOT D0/D1 =
                                             # UART1, which is also the REPL UART.)
        "cov_write": "install.xip",
        "network": "wifi",                   # onboard CYW4343 (Murata 1DX) -- standard network.WLAN
        "flash": "arduino_cli",              # 1200-baud touch -> MCUboot DFU (2341:0366)
        "jlink_device": "STM32H747XI_M7",    # debug-only name (M7 runs the firmware), _ensure_cdc only
    },
    # --- Classic boards (single-image mode, file transport) --------------------------------------
    # These builds carry no TLS stack (the F427 literally has no `ssl` module -- SD/file IS the
    # M4's update path by design) and no marker UART is wired on their nodes, so their legs run a
    # DIFFERENT cycle: stage the signed artifacts on the SD card over USB-CDC, run
    # install("/sdcard/<board>-manifest.bin"), and score the CDC probe + the install's own log
    # lines instead of the server record + UART markers. See run_file_scenario. No jlink_device:
    # nothing is wired to their SWD, and the file cycle never needs a reset it can't ask for.
    "OPENMV2": {                             # OpenMV M4 (STM32F427: 39 KB heap, frozen installer)
        "cov_write": "install.xip",
        "network": "file",
        "flash": "dfu_cli",                  # same `openmv-ota flash factory` DFU path as the N6
    },
    "OPENMV3": {                             # OpenMV M7 (STM32F765: 47 KB heap, frozen installer)
        "cov_write": "install.xip",
        "network": "file",
        "flash": "dfu_cli",
    },
    "OPENMV4": {                             # OpenMV H7 (STM32H743: control_stride 32 -- the 32-byte
        "cov_write": "install.xip",          # ECC-word board the stride exists for)
        "network": "file",
        "flash": "dfu_cli",
    },
}


def ota(name):
    return CFG["venv"] + "/bin/" + name


def _human(n):
    if n is None:
        return "-"
    if n < 1024:
        return "%d B" % n
    if n < 1024 * 1024:
        return "%.1f KiB" % (n / 1024)
    return "%.2f MiB" % (n / (1024 * 1024))


def artifact_sizes(board):
    """Stat the just-published OTA artifacts -> the bytes ACTUALLY sent over the wire. Feeds the
    per-run OTA-efficiency report: the delta-vs-full saving is the delta OTA's headline win, so
    posting it on every real-hardware run makes bandwidth efficiency a TRACKED number, not a claim."""
    b = CFG["project"] + "/build"
    out = {}
    # The ".enc" artifacts are the ones that cross the wire (the plaintext .gz stays on the
    # build machine), so those are the sizes this report is about.
    for key, fn in (("manifest", "%s-manifest.bin" % board),       # signed metadata (per install)
                    ("full_img_gz", "%s-ota.img.gz.enc" % board),  # full-image download
                    ("delta_gz", "%s-ota.delta.gz.enc" % board),   # delta download (the efficient path)
                    ("payload", "%s-ota.img" % board)):            # uncompressed image (-> flash)
        p = os.path.join(b, fn)
        if os.path.exists(p):
            out[key] = os.path.getsize(p)
    return out


# How long the CDC (machine.bootloader) flash route gets before we stop waiting and use the
# reset-catch instead. A real flash is ~1-2 minutes on these boards; the old 1500s was not a
# budget but an absence of one, and a reset-looping board spent all of it.
CDC_FLASH_TIMEOUT = 420
# The reset-catch flash route's budget: pulsing nRST to catch the bootloader's DFU window, then
# the ~1-2 minute write. 1500s was the same absence of a budget as above -- a board that presents
# no catchable window (the M7 does not, so its CDC route must succeed) sat in it for 25 minutes
# and failed the whole leg. Bounded so a board that cannot be caught fails fast enough to rerun.
NOCDC_FLASH_TIMEOUT = 480

# The device's install-retry budget (installer.py: `getattr(cfg, "INSTALL_RETRIES", 3)`, and no
# project here overrides it). Each attempt writes a full slot, so it is the multiplier on the
# reinstall scenario's second phase. That phase's image fails its sha256, which stops after the
# first attempt (installer._stops: only the link's failures are retried); the window still
# allows for a retried dropped link.
_RETRIES = 3


def sh(cmd, timeout=180, check=True, quiet=False):
    """Run a command, returning (rc, stdout+stderr). Never raises on non-zero OR timeout unless
    check -- a timeout degrades to (124, partial-output) so a check=False caller (e.g. a liveness
    probe or a J-Link reset against a hung board) can handle it, not crash on TimeoutExpired."""
    if not quiet:
        log("$ " + (cmd if isinstance(cmd, str) else " ".join(cmd)))
    try:
        p = subprocess.run(cmd, shell=isinstance(cmd, str), capture_output=True, text=True,
                           timeout=timeout)
    except subprocess.TimeoutExpired as e:
        out = (e.stdout or "") + (e.stderr or "") if isinstance(e.stdout, str) else ""
        if check:
            raise RuntimeError("command timed out (%ds): %s" % (timeout, cmd)) from e
        return 124, out
    out = (p.stdout or "") + (p.stderr or "")
    if check and p.returncode != 0:
        raise RuntimeError("command failed (%d): %s\n%s" % (p.returncode, cmd, out[-2000:]))
    return p.returncode, out


def _mpremote(args, timeout=60, check=True):
    """`mpremote connect <acm> <args...>`, retrying the transient port race: right after a
    board reset/enumeration, ModemManager (or a lingering handle from the previous step) can
    hold the freshly-appeared CDC for ~a second -> "failed to access /dev/ttyACM0 (it may be
    in use by another program)". That is not a device failure -- a short backoff lets the
    holder release. A non-transient error stops immediately."""
    last = ""
    for _ in range(5):
        rc, out = sh([ota("mpremote"), "connect", CFG["acm"]] + list(args),
                     timeout=timeout, quiet=True, check=False)
        if rc == 0:
            return rc, out
        last = out
        if ("in use" in out) or ("failed to access" in out) or ("could not enter" in out):
            log("  (mpremote: port busy, retrying in 2s)")
            time.sleep(2)
            continue
        break                                    # a real error (not the port race) -> stop
    if check:
        raise RuntimeError("mpremote failed after retries (%s):\n%s"
                           % (" ".join(str(a) for a in args), last[-1500:]))
    return 1, last


def device_exec(code, timeout=60, check=True):
    """Run MicroPython on the board over the USB-CDC (mpremote). Opening the port
    DTR-resets the board, so this is only for setup/verify, never for observing a trial."""
    return _mpremote(["exec", code], timeout=timeout, check=check)


def log(msg):
    print("[hil] " + msg, flush=True)


# The coverage checklist: an OTA code path is "covered" when its (stable) log line shows
# up on the UART. Keyed on a substring so the timestamp/level prefix and args don't matter.
# These are the SAME lines the device logs normally -- the bench just captures them at DEBUG.
# Update this when a path's log wording changes (the one coupling we accept for a single,
# no-special-markers logging channel).
# `flash factory` registers each camera's keys with the server, as a real desk does: the HIL
# project's own desk key signs the record and this run's bench server takes it (see _desk_ready).
# The file legs have no server, so they skip it; the camera still makes and proves its keys.
_DESK = "hil-bench"


def _register_args():
    """`flash factory`'s registration arguments for this run."""
    if not CFG.get("bench_server"):          # the file legs start none
        return ("--no-register",)
    return ("--server", CFG["server"], "--token", CFG["token"])


def _desk_ready():
    """Give the HIL project a usable, certified desk key (made once, renewed when it lapses --
    the node's project outlives 90 days) and record it on this run's bench server, which starts
    empty: pin the project's roots there first, since the server takes a desk key only through
    its chain to them. A project from before issuers gets one (its root PEM is on the node)."""
    from openmv_ota.project import desk_keys
    from openmv_ota.project import issuer as issuer_mod
    from openmv_ota.project import passphrase as passphrase_mod
    from openmv_ota.project.errors import ProjectError

    root = CFG["project"]
    phrase = passphrase_mod.resolve_passphrase(root)[0]
    if issuer_mod.read(root) is None:
        issuer_mod.create(root, phrase)
        log("desk: made the project's issuer key")
    try:
        desk_keys.current(root, _DESK)
    except ProjectError:
        live = [k for k in desk_keys.read(root) if k.label == _DESK and not k.revoked]
        if live:
            desk_keys.renew(root, live[-1].key_id)
            log("desk: renewed the bench desk key")
        else:
            desk_keys.create(root, _DESK, phrase)
            log("desk: made the bench desk key")
    if desk_keys.certify(root, phrase):
        log("desk: certified the bench desk key")
    env = dict(os.environ, SSL_CERT_FILE=CFG["ca_node"])
    subprocess.run([ota("openmv-ota"), "project", "keys", "roots", "push", "--server",
                    CFG["server"], "--token", CFG["token"], root],
                   env=env, check=True, timeout=60)
    subprocess.run([ota("openmv-ota"), "project", "keys", "desk", "push", "--server",
                    CFG["server"], "--token", CFG["token"], root],
                   env=env, check=True, timeout=60)

COVERAGE = {
    # The winc_sockets bench app's own witnesses (built in bench_main_py, said on the UART):
    "winc: done": "winc.done",          # every test in the battery ran (expected)
    "winc: FAIL": "winc.fail",          # one of them failed (forbidden)
    "winc: skip": "winc.skip",          # the firmware's WINC driver predates pollable sockets (skip)
    # v2 HAS NO GOLDEN SLOT, so these no longer name one. boot.py mounts whichever slot is
    # newest and valid (A or B, by install counter), and the interesting distinction is not
    # WHICH slot ran but WHETHER a slot had to be rejected to get there:
    #
    #   boot.mount     -- a slot mounted, full stop. Every healthy boot.
    #   boot.fallback  -- the newest slot was REJECTED and an older one ran instead. This is
    #                     the negative paths' signature, and a happy boot never emits it. It
    #                     replaces both boot.mount.back and boot.front_reject, which were two
    #                     ids keyed on one log line back when "the older slot" meant "golden".
    "boot: mounted": "boot.mount",
    "boot: rejected": "boot.fallback",
    "boot: no bootable slot": "boot.no_slot",
    "status: slot read": "status.slots",          # per-slot A/B report, built every check-in
    "status: slots ready": "status.slots",
    "install: slot surveyed": "install.survey",   # per-slot pre-erase read (counter/floor/version)
    "install: erasing": "install.start",          # "install: erasing <slot> (N bytes)"
    "install: floor carried": "install.floor",    # carried floor programmed FIRST (post blank-verify)
    "install: write path block-device": "install.blockdev",
    "install: write path XIP": "install.xip",
    # Every published artifact is encrypted (the board key is baked into the firmware this
    # rig builds), so this fires on every install leg -- and a fleet that stopped emitting
    # it would be a fleet downloading images in the clear.
    "install: decrypting": "install.decrypt",
    "install: representation delta": "install.delta",
    "install: representation full": "install.full",
    "install: attempt": "install.retry",
    "install: installed + armed": "install.armed",
    "install: FAILED after": "install.fallback",
    "install: delta failed integrity": "install.demote",     # a delta that failed: the full image next
    # NB: a dropped download that RESUMES logs "install: resuming at <offset>" -- deliberately NOT a
    # coverage marker. It only fires when the link actually drops mid-transfer, which no scenario can
    # make happen on demand (it is guaranteed on the H7 Plus, whose WINC aborts every transfer at
    # ~50 s, and never happens on the N6/RT), so it is a field diagnostic, not a witnessed path.
    "install: rejected before erase": "install.reject",
    # NB: a TRANSIENT pre-erase transport failure logs "install: deferred, transport error" instead of
    # the line above, so it does NOT emit install.reject (the happy-path scenarios forbid that). It is
    # deliberately NOT a coverage marker: it fires only when a link flakes (non-deterministic), so it
    # can't be a scenario's expected path -- it's a field diagnostic, not a witnessed path.
    "install: reject bad signature": "install.reject_sig",   # sig verify failed (the trust boundary)
    "install: reject untrusted key": "install.reject_key",   # key_id not in the trusted allowlist
    "install: reject vetting": "install.reject_vet",         # anti-rollback/board/platform rejected
    "install: reject sha": "install.reject_sha",             # post-erase integrity gate: image sha256 mismatch
    "run: install held back": "run.held",                    # a failed image waits out its hold
    # An armed app keeps its network in backup memory (`wifi: kept the network for recovery`) and
    # the next boot writes it. The keeping runs in the harness's provisioning boot, before any
    # scored window opens, so it is no marker: the boot's write, which writes only what was kept,
    # is the witness for both.
    "boot: saved the network for recovery": "boot.net_saved",
    "install: TLS up": "install.tls",                    # a verified TLS socket to the server
    "install: fetched body": "install.fetched",          # a 2xx download body (manifest/image)
    "install: manifest accepted": "install.manifest_ok",  # sig + board/version/platform vetting passed
    "install: vetted": "install.vetted",                 # a late offer vetted in place, before its reboot
    "install: slot cipher ready": "install.slot_cipher",  # the slot's tweaks derived from the manifest (an encrypting board)
    "install: staged installer": "install.staged",       # installer exec'd into RAM, about to run
    # Installer write-path primitives. The block-device (mimxrt) and XIP (stm32/alif) branches
    # each log a variant of the same step; both map to ONE semantic id, so a scenario expects
    # the step (board-agnostic) and whichever branch runs satisfies it.
    "install: fetching manifest": "install.fetch_manifest",  # pre-erase manifest GET starting
    "install: downloading": "install.download",              # image download opened post-erase
    "install: writing": "install.writing",                   # "install: writing <slot>"
    "install: write path ready block-device": "write.ready",  # closures bound (def lines witnessed)
    "install: write path ready XIP": "write.ready",
    "install: erased slot block-device": "write.erased",      # target slot erased before the write
    "install: erased slot XIP": "write.erased",
    "install: erasing block block-device": "write.erased",    # in-loop erase op (loop body witness)
    "install: erasing block XIP": "write.erased",
    "install: blank probe XIP": "write.erased",
    "install: skipping blank XIP": "write.erased",
    "install: blank probe block-device": "write.erased",
    "install: skipping blank block-device": "write.erased",
    "install: back reading block-device": "write.backread",   # in-loop BACK read (delta loop body)
    "install: wrote block block-device": "write.wrote",       # a data block written to FRONT
    "install: wrote block XIP": "write.wrote",
    "install: readback block-device": "write.readback",       # written data read back for verify
    "install: readback XIP": "write.readback",
    "install: back read block-device": "write.backread",      # golden BACK read (delta reconstruct)
    "install: back read XIP": "write.backread",
    "install: complete block-device": "write.complete",       # write committed (flush / no-op)
    "install: complete XIP": "write.complete",
    "install: committed slot": "install.committed",          # commit point passed, arming next
    "install: retry cleanup": "install.retry_cleanup",        # socket closed before a download retry
    "install: rebooting": "install.reboot",                   # _reset() drained the log, about to reset
    "verify: write block-device": "verify.write",             # confirm/rollback write+readback
    "verify: write XIP": "verify.write",
    "write: rom ioctl": "verify.write",                       # the XIP rom_ioctl write primitive ran (stm32/alif)
    # Coprocessor resource sync() -- applies the embedded coproc romfs to the helper-core
    # partition (AE3 index 1) on boot, idempotent. Only fires on a coprocessor board.
    "partition: compare": "partition.compare",                # idempotence stream-compare ran
    "partition: prepared": "partition.prepare",               # WRITE_PREPARE (NOR erase / MRAM no-op)
    "partition: writing": "partition.write",                  # chunked program of the partition
    "partition: slice masked": "partition.write_masked",      # the IRQ-masked MRAM slice write ran
    "partition: file streamed": "partition.file_stream",      # bundled image streamed (compare/apply)
    "partition: padded tail": "partition.pad",                # last partial chunk 0xFF-padded
    "sync: resource written": "sync.resource_written",        # one resource's apply returned cleanly
    "sync: nothing bundled": "sync.none",                     # no resources.json (non-coprocessor board)
    "partition: completed": "partition.complete",             # WRITE_COMPLETE accepted (-EINVAL = none)
    "sync: applying": "sync.applying",                        # a resource differs -> applying it
    "sync: applied resource(s)": "sync.applied",              # sync wrote >=1 resource
    "sync: already applied": "sync.skip",                     # idempotent skip (partition matches)
    "boot: ready, running app": "boot.ready",                 # boot.py finished, handing off to app
    "boot: keys": "boot.keys",                                # a factory image's boot ran its key step
    "boot: se checked": "boot.se_check",                      # recover() saw the secure element answer (or had nothing to do)
    "boot: marked slot block-device": "boot.marked",          # trial slot marked TRIED (pre-run)
    "boot: marked slot XIP": "boot.marked",
    "boot: slot marker verified": "boot.marked_verify",       # marker read back + verified
    "boot: stub ": "boot.stub",                               # a boot-stub board: the stub chose + installed the slot
    # The firmware taking over the stub's watchdog (openmv_wdt._stub_watch), and the two ways
    # the release's trailer and the running watchdog can disagree.
    "boot: watchdog running, armed by the stub": "boot.stub_wdt",
    "boot: watchdog asked for, not running": "boot.stub_wdt_missing",       # a stub that cannot arm it
    "boot: watchdog running, armed before this boot": "boot.stub_wdt_stale",  # a reset did not stop it
    # The AE3: its firmware keys the chip's cipher engine for the slot the stub booted.
    "boot: slot engine on": "boot.engine_on",                 # keyed and switched on, before the slot is read
    "boot: slot engine off": "boot.engine_off",               # the booted slot is stored in the clear
    "boot: flash key made": "boot.flash_key",                 # the first boot: the camera's key made, then a reset
    "boot: no flash key": "boot.engine_failed",
    "boot: slot engine failed": "boot.engine_failed",
    # The boot stub (C, build/device/stub) logs "stub: <line>" on the same UART before the
    # firmware starts. Its literals are whole lines with no runtime words inside them, so a
    # key here is checked verbatim against the C source (hil_coverage.stub_log_lines).
    "stub: version": "stub.version",                          # the stub ran and opened its UART
    "stub: slot ok": "stub.slot_ok",                          # a slot verified: confirmed, bootable
    "stub: slot trial": "stub.slot_trial",                    # a pending slot with attempts left
    "stub: slot rejected": "stub.slot_rejected",              # a slot that did not verify (any reason)
    "stub: attempt burned": "stub.attempt",                   # the trial paid its attempt mark first
    "stub: firmware area verified": "stub.fast_path",         # record + firmware hashes match: no install
    "stub: installing slot": "stub.install",                  # a slot's components being installed
    "stub: record written": "stub.record_written",            # the install record landed last
    "stub: installed area verified": "stub.install_verified",  # ...and the area hashes to it through the memory map
    "stub: flash cipher on": "stub.crypt",                    # the firmware area is ciphertext at rest, and the chip took the key
    "stub: no flash key yet": "stub.no_flash_key",            # the AE3's first boot: nothing is ciphered until the camera has its key
    # The slots, on a board whose stub keeps them ciphertext at rest too: a slot stored in the
    # clear (the factory image) is copied into the other slot through the cipher and erased.
    "stub: slot in the clear: converting": "stub.slot_convert",
    "stub: slot converted": "stub.slot_converted",
    "stub: clear slot erased": "stub.slot_clear_erased",
    # A clear slot beside a ciphered one that verifies: erased, never booted (a conversion a
    # reset cut short, or an installer that wrote plaintext).
    "stub: slot in the clear: erased": "stub.slot_clear_dropped",
    "stub: other slot in the clear: erased": "stub.slot_clear_dropped",
    "stub: boot normal": "stub.boot_normal",                  # jumping: the confirmed slot
    "stub: boot trial": "stub.boot_trial",                    # jumping: a trial, attempt burned
    "stub: boot reverted": "stub.boot_reverted",              # jumping: the other slot failed its trial
    "stub: firmware area does not match the record": "stub.area_bad",   # the record is right, the bytes are not
    "stub: boot reinstalled": "stub.boot_reinstalled",        # jumping: the firmware area was installed again
    "stub: boot repaired": "stub.boot_repaired",              # jumping: a newer slot verified but would not install
    "stub: journal entry": "stub.journal",                    # a boot worth an entry in the boot journal
    # The watchdog a release's trailer asks the stub to arm (openmv_wdt.STUB_TIMEOUT_MS), armed
    # just before the jump; the build refuses any id but 0, which every stub port has.
    "stub: wdt armed": "stub.wdt_armed",
    "stub: wdt id unknown": "stub.failed",
    "stub: journal write failed": "stub.failed",
    # Every way the stub gives up on a slot or a boot. Forbidden in every stub-board scenario
    # but no_slot, where giving up on both slots is the point.
    "stub: component install failed": "stub.failed",
    # Three of them a scenario CAN reach (blob_corrupt, body_corrupt), so they are markers of
    # their own: forbidden everywhere else, expected there.
    "stub: blob hash mismatch": "stub.blob_bad",              # a slot's firmware blob does not hash: never decoded
    "stub: install failed": "stub.install_failed",            # that slot is given up on, the next one tried
    "stub: slot body does not verify": "stub.body_bad",       # a slot's app body, under its cipher: not booted
    "stub: slot body does not hash": "stub.body_bad",         # ...and as stored, on a board without one
    "stub: attempt mark failed": "stub.failed",
    "stub: memory map restore failed": "stub.failed",
    "stub: record write failed": "stub.failed",
    "stub: installed area does not verify": "stub.failed",
    "stub: area scrub failed": "stub.failed",
    "stub: nothing to boot": "stub.failed",
    # No slot verifies and no record vouches for the area, but firmware is there: a camera
    # provisioned over USB whose slots were wiped. Expected in no_slot on a board whose stub
    # encrypts (the USB download is in the clear, so its record cannot vouch for it), forbidden
    # everywhere else.
    "stub: no slot: booting the installed firmware": "stub.no_slot_boot",
    # ...and the same camera when its stub acts as on a chip with a secure boot key: nothing
    # signed vouches for that firmware, so it is not booted. Expected in no_slot_secure only.
    "stub: secure boot: no verified slot, nothing boots": "stub.unsigned_refused",
    "stub: blob read failed": "stub.failed",
    "stub: flash cipher setup failed": "stub.failed",
    "stub: no hardware key": "stub.failed",
    "stub: slot convert failed": "stub.failed",
    "stub: converted slot does not verify": "stub.failed",
    # A fault inside the stub: at the jump (stm32, where it is skipped and logged) or anywhere
    # (alif, mimxrt, whose handlers dump the frame). Either is a stub bug or a failing board.
    # The slots' flash never answered: the stub boots from the install record alone, with no
    # slot to fall back on. The Arduino H7 boards did this on about one reset in twenty until
    # the controller's kernel clock was found dead after the reset (stm32/qspi.c
    # kernel_clock_release); a boot that says so again fails whatever scenario it is in.
    "stub: qspi reset timeout": "stub.failed",
    "stub: qspi pll2 did not start": "stub.failed",
    "stub: stray fault": "stub.failed",
    "stub: fault pc": "stub.failed",
    "boot: slot read": "boot.read",                           # the XIP slot-read closure ran
    "boot: slot mounting": "boot.mount_call",                 # the mount closure ran (vfs.mount)
    "boot: no prior mount": "boot.no_prior_mount",            # mp_init didn't auto-mount /rom (blank romfs)
    "checkin: server ok": "run.checkin_http",            # the check-in POST got a 200
    "checkin: body read": "run.body_read",               # response body read to EOF (capped)
    "checkin: header line": "run.header_line",          # a status/header line read a byte at a time, bounded
    "checkin: reading non-blocking": "run.checkin_nonblocking",  # the answer read non-blocking, fed (the AE3)
    "checkin: body chunk": "run.body_chunk",             # a bounded body chunk accumulated (read loop body)
    "checkin: content length": "run.checkin_clen",       # the server declared Content-Length -> the body
    #                                                      read is EXACT (no slow-EOF stall on the WINC)
    "checkin: parsed": "run.checkin_parsed",             # headers skipped + JSON parsed
    "checkin: closed": "run.checkin_closed",             # the check-in connection was closed (finally)
    "asset: read": "run.asset_read",                     # a shipped asset (installer.py/ca.pem) read
    "asset: closed": "run.asset_closed",                 # the shipped-asset file was closed (finally)
    "ca: from path": "run.ca_path",                      # TLS anchors resolved from a path (run())
    "ca: bytes": "run.ca_bytes",                         # TLS anchors passed as bytes (run() -> install())
    "read: slot alias": "run.read_at",                   # a slot region aliased for reading (XIP)
    "status: read": "run.status",                        # boot-result + trial markers read
    "status: boot result": "run.boot_result",            # boot.py's mirrored result tuple built
    "identity: ready": "run.identity",                   # device_id + system.json read
    "identity: device id": "run.identity_uid",           # omv.board_id() read into identity
    "data: path": "run.data_path",                       # sync() located a bundled data/ resource
    "wdt: armed": "wdt.armed",                            # a watchdog is REALLY running (with its window)
    "wdt: feed": "run.wdt_feed",                          # watchdog fed each poll (no-op when off)
    "app: wdt STOP feeding": "wdt.stop",                  # bite test: the app deliberately stopped feeding
    "app: wdt BIT": "wdt.bit",                            # bite test: WWDG reset (reset_cause==3), then recovered
    "app: woke from a watchdog reset": "app.wdt_reset",   # ANY app boot after a watchdog reset
    "app: sealed data round-trip ok": "app.seal",         # se.seal/unseal worked with this board's keys
    "run: recovering transport": "run.recover",           # run() escalated a failure streak to recover=
    "run: transport recovered": "run.recovered",          # ...and the hook returned (under an armed WDT)
    "run: poll wait": "run.poll_tail",                   # run() loop tail reached (post-checkin)
    "clock: resolved": "run.clock",                      # NTP/RTC resolve each poll
    "clock: syncing": "run.clock",                       # openmv_rtc: no fresh network time -> one NTP sync
    "clock: ntp synced": "run.clock",                    # openmv_rtc: NTP query set the RTC
    "clock: rtc trusted": "run.clock",                   # openmv_rtc: offline fallback, RTC passes the floor
    "clock: fresh": "run.clock",                         # openmv_rtc: server Date / NTP still fresh
    "clock: server date": "run.clock",                   # check-in Date header set/confirmed the clock
    "log: configured": "log.configured",                 # openmv_log: handler/UART attached (bootstrap witness)
    "confirm: floor advanced": "confirm.floor",          # anti-rollback floor raised on confirm
    "checkin: response received": "run.checkin",
    "checkin: update offered": "run.offer",
    "run: fresh-heap reboot": "run.fresh_heap",          # restart so the boot check-in installs
    "confirm: kept the running image": "confirm.promoted",
}


# ---------------------------------------------------------------------------
# The scenario catalog. Each entry drives the conditions that make its code paths run and
# declares what it MUST cover ("expect") and what it must NOT ("forbid"), plus how it ends:
#   end="promoted" -- device installs, trials, confirms, and promotes to the target version
#                     (the happy paths). WHICH slot it lands in is not asserted: under A/B an
#                     update goes to whichever slot was not running, so it alternates.
#   end="golden"   -- device stays on / falls back to the version it was provisioned with (the
#                     negative paths): the update is refused pre-erase, or installs then rolls
#                     back. The name is v1's; what it asserts is "the version did not move",
#                     which is still exactly right. There is no golden SLOT any more.
# "publish" picks how the update is produced (see publish_update); "app" picks the bench app
# variant (see bench_main_py). "{cov_write}" resolves per-board to install.xip / .blockdev.
# A run PASSES iff the end state matches AND every expect marker fired AND no forbid marker
# did -- so a dropped/renamed log line, or a safety path that silently stops running, fails.
# The union of every scenario's expect set is the full COVERAGE matrix (bar boot.no_slot,
# which needs both slots bricked -- too destructive to trigger on real hardware).
SCENARIOS = {
    "delta": {
        "desc": "happy path: delta install -> trial -> confirm -> promote",
        "publish": "delta", "app": "confirm", "end": "promoted",
        "expect": ["boot.mount", "boot.ready", "app.seal", "log.configured", "run.clock", "run.checkin_http",
                   "run.body_read", "run.body_chunk", "run.header_line", "run.checkin_clen", "run.checkin_parsed",
                   "run.checkin_closed", "{checkin_read}",
                   "run.checkin", "run.status", "run.boot_result", "run.identity",
                   "run.identity_uid", "run.offer", "run.asset_read", "run.asset_closed",
                   "run.ca_path", "run.ca_bytes", "run.read_at", "run.data_path",
                   "install.fetch_manifest",
                   "install.tls", "install.fetched", "install.manifest_ok", "install.staged",
                   "status.slots", "install.survey", "install.start", "install.floor",
                   "{cov_write}", "boot.keys", "boot.se_check",
                   "install.download",
                   # the artifact is ciphertext on the wire: this marker is the fleet's
                   # proof that a real board decrypted a real published release
                   "install.decrypt",
                   "install.delta",
                   "install.writing", "write.ready", "write.erased", "write.wrote",
                   "write.readback", "write.backread", "write.complete", "install.committed",
                   "install.armed", "install.reboot", "{trial_mark}",
                   "verify.write", "confirm.floor", "confirm.promoted", "boot.mount_call",
                   "boot.read"],
        "forbid": ["install.full", "install.fallback", "install.reject", "boot.fallback"],
    },
    "full": {
        "desc": "full (non-delta) image install -> trial -> confirm -> promote",
        "publish": "full", "app": "confirm", "end": "promoted",
        "expect": ["boot.mount", "run.offer", "install.start", "install.decrypt",
                   "{cov_write}", "install.full", "install.armed", "confirm.promoted",
                   "{sync_idle}"],
        "forbid": ["install.delta", "install.fallback", "install.reject"],
    },
    # An offer on a check-in after the boot one, which is how a running camera hears of a
    # release. It reboots to install from a fresh heap, but only once the manifest has been
    # vetted where it stands: whoever answers the check-in names the release, and a new release
    # id each poll once rebooted the camera each poll (_InstallGate.plan).
    "late_offer": {
        "desc": "update offered after the boot check-in -> manifest vetted in place -> "
                "fresh-heap reboot -> the boot check-in installs it -> promote",
        "publish": "delta", "app": "confirm", "end": "promoted", "publish_late": True,
        "expect": ["run.checkin", "run.offer", "install.manifest_ok", "install.vetted",
                   "run.fresh_heap", "install.start", "install.armed", "confirm.promoted"],
        "forbid": ["install.fallback", "install.reject"],
    },
    "late_bad_sig": {
        "desc": "a manifest whose signature does not verify, offered after the boot check-in "
                "-> refused in place, and no reboot for it",
        "publish": "bad_sig", "app": "confirm", "end": "golden", "publish_late": True,
        "expect": ["run.checkin", "run.offer", "install.reject", "install.reject_sig",
                   "run.poll_tail"],
        "forbid": ["install.vetted", "run.fresh_heap", "install.start", "install.armed",
                   "confirm.promoted", "boot.fallback"],
    },
    "corrupt": {
        # Junk that fails to inflate is not retried: only the link's failures are, and each
        # attempt is a whole-slot erase. Every representation is tampered (see the publish), so
        # the delta the device picks first fails, is demoted to the full image, and that fails
        # too: two slot writes, then the fallback reset. A demote is not a retry.
        "desc": "tampered image fails integrity -> delta demoted, not retried -> falls back",
        "publish": "corrupt", "app": "confirm", "end": "golden",
        "expect": ["install.start", "install.demote", "install.retry_cleanup",
                   "install.fallback", "install.reboot", "boot.fallback"],
        "forbid": ["install.armed", "confirm.promoted", "install.retry"],
    },
    # THE ONLY SCENARIO THAT STARTS FROM A PROMOTED BOARD, and under v2 it is the one that
    # demonstrates why v2 exists. In v1 the device ran the promoted image with only the FACTORY
    # image behind it, so a failed second install did not cost you the update -- it cost you
    # every update ever taken. Under A/B the slot behind it holds the LAST RELEASE THAT WORKED,
    # so the same failure costs one release. Same scenario, materially different blast radius;
    # it is worth keeping precisely because it measures that.
    "reinstall": {
        "desc": "delta install -> promote, THEN a second update fails its sha256",
        "publish": "delta", "app": "confirm", "end": "promoted",
        "expect": ["boot.mount", "run.offer", "install.start", "install.armed",
                   "confirm.promoted"],
        "forbid": ["install.fallback", "install.reject"],
        "then": {
            "desc": "a SECOND install, from the PROMOTED image, fails sha256 -> keeps 1.1.0",
            "publish": "corrupt_sha", "version": "1.2.0", "end": "golden",
            # install.reject_sha is the point: the integrity gate fires on a board that is NOT
            # on its provisioned image. Marker-scored, so no end-version is asserted -- and under
            # A/B the honest expectation CHANGED: the device keeps the promoted 1.1.0 rather than
            # losing it, because the slot behind it is that release and not the factory build.
            # A sha256 mismatch is not retried (bytes that hashed wrong hash wrong again): the one
            # attempt ends in the fallback reset, and the failure is kept (see watchdog_hold).
            "expect": ["install.start", "install.reject_sha", "install.fallback"],
            "forbid": ["confirm.promoted"],
            # Marker-scored: see the note at the phase-2 call site. The fallback marker comes after
            # one slot write, as phase 1's install does; settling back on a slot is not waited for.
            "by_marker": True,
        },
    },
    "retire": {
        # A certificate's epoch is the one thing that takes a signing key away from a camera in
        # the field. Phase 1 revokes the project's signer, rotates and runs `keys retire`, so
        # 1.1.0 is signed by the next key at epoch 1; the camera installs it, and confirming it
        # raises the camera's epoch floor to 1. Phase 2 offers 1.2.0 signed the way an attacker
        # holding the retired key would sign it: by that key, under its epoch 0 certificate,
        # which a root did sign. The camera must refuse it before it erases anything.
        "desc": "a release signed after `keys retire` installs and promotes, THEN one signed by "
                "the retired key is refused",
        "publish": "retire", "app": "confirm", "end": "promoted",
        "expect": ["boot.mount", "run.offer", "install.start", "install.armed",
                   "confirm.promoted"],
        "forbid": ["install.fallback", "install.reject"],
        "then": {
            "desc": "1.2.0 signed by the retired key (epoch 0 certificate) -> refused pre-erase",
            "publish": "retired_key", "version": "1.2.0", "end": "golden",
            "expect": ["run.offer", "install.reject", "install.reject_key"],
            "forbid": ["install.start", "install.armed", "confirm.promoted", "boot.fallback"],
            # The camera stays on 1.1.0, which is not the "golden" a version check would look
            # for: the markers are the assertion.
            "by_marker": True, "phase": "retired_key",
        },
    },
    "corrupt_sha": {
        # Distinct from `corrupt`: `corrupt` flips a COMPRESSED byte so the download fails mid-
        # decompress (a bare deflate error, before the integrity check). `corrupt_sha` flips a
        # DECOMPRESSED byte + re-gzips, so the image decompresses cleanly and the failure is the
        # sha256 gate itself (install.reject_sha) -- the actual integrity trust boundary, on HW.
        # The sha256 GATE (install.reject_sha) is the point. A mismatch is not retried: bytes that
        # arrived and hashed wrong hash wrong again, so the one attempt (one full slot write) ends
        # in the fallback reset, and the device stays on its provisioned VERSION (it never promotes
        # 1.1.0), which satisfies end="golden". The failure is kept (backup memory, or /flash
        # without it), so the check-ins after the reset are refused before the erase.
        "desc": "image decompresses but sha256 mismatches -> integrity gate rejects the update",
        "publish": "corrupt_sha", "app": "confirm", "end": "golden",
        "expect": ["install.start", "install.reject_sha", "install.fallback"],
        "forbid": ["install.armed", "install.committed", "confirm.promoted", "install.retry"],
    },
    "rollback": {
        # v2 gives a trial MAX_ATTEMPTS boots (default 3), not one, so this scenario now needs
        # the no_confirm app to reset that many times before the rejection lands -- each boot
        # consumes one byte of the attempt region, and only the boot after the last one rejects.
        # The app already resets on every unconfirmed trial boot, so it converges without change;
        # it just takes ~3x as long. A bench build can set [ota].max_attempts = 1 to restore v1's
        # single-shot timing, which is also the cheapest way to prove the config knob works.
        "desc": "trial never confirms -> attempts exhausted -> falls back to the previous slot",
        "publish": "delta", "app": "no_confirm", "end": "golden",
        "expect": ["install.armed", "boot.fallback"],
        "forbid": ["confirm.promoted"],
    },
    "bad_sig": {
        "desc": "manifest signature does not verify -> refused pre-erase, version unchanged",
        "publish": "bad_sig", "app": "confirm", "end": "golden",
        # run.poll_tail + run.wdt_feed live AFTER run()'s install() call: a pre-erase REJECT raises
        # out of install() (no reboot), so run() reaches the loop tail and feeds the watchdog -- the
        # happy paths reboot at install() before the tail, so this is where those two are witnessed.
        "expect": ["run.offer", "install.reject", "install.reject_sig",
                   "run.poll_tail", "run.wdt_feed"],
        "forbid": ["install.start", "install.armed", "confirm.promoted", "boot.fallback"],
    },
    "bad_key": {
        "desc": "manifest signed by a key not in the trusted allowlist -> refused pre-erase",
        # Distinct trust gate from bad_sig: bad_sig is a VALID trusted key with a broken
        # signature (crypto verify fails); bad_key is a key the device never trusted (allowlist
        # miss) -- an attacker signing with their own key. Both must reject pre-erase.
        "publish": "bad_key", "app": "confirm", "end": "golden",
        "expect": ["run.offer", "install.reject", "install.reject_key"],
        "forbid": ["install.start", "install.armed", "confirm.promoted", "boot.fallback"],
    },
    "bad_version": {
        "desc": "version <= anti-rollback floor -> device refuses pre-erase, stays golden",
        # A full image (not a delta): a delta must go golden->newer, but here the release is
        # OLDER than golden -- the device rejects it at the version check, before rep selection.
        "publish": "full", "app": "confirm", "end": "golden", "version": "0.9.0",
        "expect": ["run.offer", "install.reject", "install.reject_vet"],
        "forbid": ["install.start", "install.armed", "confirm.promoted", "boot.fallback"],
        # NEEDS the bench server started with test_offer_downgrades on
        # (OPENMV_OTA_TEST_OFFER_DOWNGRADES=1). A correct server never OFFERS a release <= a
        # device's current version (its own anti-rollback), so the device's anti-rollback --
        # the real safety boundary -- can't otherwise be reached on hardware. The flag relaxes
        # only the server's OFFER; the device still rejects the downgrade (what we're testing).
    },
    "no_slot_secure": {
        "desc": "both slots invalid under a stub built for secure boot -> the firmware over USB "
                "is not booted",
        # no_slot's brick, with the stub built as on a chip that holds a secure boot key
        # ([ota].secure_boot = "always"; no fuse is burnt). No slot verifies, so nothing signed
        # vouches for the firmware the USB download left: the stub must stop there instead of
        # booting it. boot.py never runs. The scenario ends with a golden flash over USB, the
        # way back, and fails if the camera does not come up from it.
        "publish": "none", "app": "confirm", "end": "no_slot", "secure_boot": True,
        "expect": [],
        "forbid": ["boot.no_slot", "run.checkin", "install.start", "confirm.promoted"],
    },
    "no_slot": {
        "desc": "both romfs slots invalid -> boot finds nothing bootable (the brick floor)",
        # No OTA: erase BOTH slots (the whole romfs region) on an otherwise-provisioned board --
        # firmware + /flash/.hilcov_uart stay intact -- reset, and watch boot.py fail to mount
        # anything. RUN AFTER another scenario (the board must be bootable so it still has the
        # bench logger + the coverage-UART file). Flash-only; block-device (RT1062) for now.
        "publish": "none", "app": "confirm", "end": "no_slot",
        # boot.no_prior_mount: the post-brick boot has both slots blank, so mp_init can't
        # auto-mount /rom -> boot.py's umount("/rom") raises -> the no-prior-mount path runs.
        "expect": ["boot.no_slot", "boot.no_prior_mount"],
        # NOT boot.mount: entering the SBL via machine.bootloader() boots the (still-valid)
        # golden ONCE before blhost erases it, so a FRONT mount precedes the brick -- expected.
        # Forbid the things that prove the device is genuinely bricked if ABSENT: it ran no app
        # (no check-in) and did no OTA.
        "forbid": ["run.checkin", "install.start", "confirm.promoted"],
    },
    "coproc": {
        "desc": "apply the bundled coprocessor romfs to the helper-core partition on boot",
        # AE3-only: it's the only board with a coprocessor partition (index 1, MRAM @0x8047E000).
        # No OTA -- the device boots golden and the app's sync() applies data/coprocessor.romfs
        # (embedded in the main image) to the partition when it differs from the bundle. The
        # golden flash never writes partition 1, so a fresh board differs -> _partition_apply
        # runs. Idempotent: a second boot would match (sync.skip) -- forbidden here so this run
        # proves the WRITE path, not just the compare.
        "publish": "none", "app": "confirm", "end": "golden", "he_boot": True,
        "expect": ["boot.mount", "boot.ready", "run.checkin", "partition.file_stream",
                   "partition.compare", "sync.applying", "partition.prepare", "partition.write",
                   "partition.write_masked", "partition.pad", "partition.complete",
                   "sync.resource_written", "sync.applied"],
        "forbid": ["install.start", "install.armed", "sync.skip"],
    },
    "coproc_skip": {
        "desc": "coprocessor romfs already applied -> sync() is an idempotent no-op",
        # RUN AFTER coproc (partition 1 now holds the coproc romfs). sync() stream-compares,
        # finds it matches the bundle, and skips -- proving idempotence: no needless erase/write
        # of the helper-core partition on every boot.
        "publish": "none", "app": "confirm", "end": "golden",
        "expect": ["boot.mount", "run.checkin", "partition.file_stream", "partition.compare",
                   "sync.skip"],
        "forbid": ["sync.applying", "partition.prepare", "partition.write",
                   "partition.write_masked", "partition.pad", "partition.complete",
                   "sync.resource_written", "sync.applied", "sync.none"],
    },
    # --- File-transport scenarios (the classic boards' whole regression) -------------------------
    # Scored by run_file_scenario on the CDC, not by run_cycle on the server record + UART markers,
    # so expect/forbid are empty here -- the evidence is the install's own log lines in the exec
    # output plus the post-boot status probe. Only on network == "file" boards (guarded in main).
    "file_full": {
        "desc": "file transport: full image installed from the SD card -> trial -> confirm",
        "publish": "file", "app": "file", "end": "promoted", "expect": [], "forbid": [],
    },
    "file_bad_sig": {
        "desc": "file transport: tampered manifest signature -> refused pre-erase, version unchanged",
        "publish": "file", "app": "file", "end": "golden", "expect": [], "forbid": [],
    },
}

# The watchdog happy-path: the delta cycle with the deep-sleep-safe watchdog turned ON (prepare()
# flips openmv_wdt ENABLED; the 'wdt' app arms it past network bring-up + tight-feeds it). Delta's
# expect/forbid PLUS a forbidden watchdog reset. Reaching promoted is NOT proof on its own: a bite
# after confirm() still ends promoted, and the N6 did exactly that -- its first check-in after a
# confirm outran the 100 ms WWDG, and this leg passed. So any boot that woke from a watchdog reset
# inside the scored window fails it, and promoted + no bite is the proof that the device services
# the watchdog seamlessly through a real OTA cycle. Runs on the OTA boards with a deep-sleep-safe WDT: N6 (WWDG, 100 ms) and
# RT1060 (WDOG) -- the RT leg additionally proves the BLOCK-DEVICE write path (readback/back_read) is
# zero-alloc enough not to trip a GC pause past the window. openmv_wdt auto-selects the WDT per port.
SCENARIOS["watchdog"] = dict(
    SCENARIOS["delta"],
    desc="watchdog ENABLED: delta install survives a real OTA cycle with the WWDG armed",
    app="wdt",
    # ...AND require proof the watchdog actually ARMED. Reaching `promoted` only implies the
    # watchdog never outran its window IF one was running at all; on a port with no machine.WDT
    # (the Alif AE3) nothing arms and the leg would pass having watched nothing. openmv_wdt logs
    # `wdt: armed <window>` the moment it has a real WDT, so require that marker too.
    # On Wi-Fi the armed app also starts with no recovery file (bench_main_py), so its first
    # check-in saves the network with the watchdog armed: kept in backup memory, and written by
    # the boot after it ({net_kept}). That write, made in the check-in, bit the N6 every boot.
    # The keeping (`wifi: kept`) is the golden's provisioning boot, before the scored window
    # opens; the window's first boot writes it (`boot.net_saved`), and boot writes only what was
    # kept, so that one marker witnesses both. (The golden verify's reset can make that boot come
    # before the window: net_saved_before_window.) Measured: #195's AE3 leg kept at 21:53:57, in
    # setup, and was failed for `wifi.kept` missing from the window.
    expect=SCENARIOS["delta"]["expect"] + ["wdt.armed", "{net_kept}"],
    forbid=SCENARIOS["delta"]["forbid"] + ["app.wdt_reset"],
)

# THE WINC1500's SOCKET CONTRACT, on the one fleet board that has the shield (the H7 Plus). The
# OTA/cloud runtime drives these sockets with poll() and asyncio -- the Oct bench relay wedge WAS
# poll() reporting a full socket writable -- so the fleet proves them: non-blocking connect,
# readiness (RD/WR/EOF), asyncio plain + TLS, listen/accept via poll, send into a non-reading peer
# (EAGAIN, no WR until the module drains, WR back when it does), recv ETIMEDOUT, disconnect/
# reconnect, and recovery from the two-unread-sockets starve. The battery runs AS the bench app
# and reports on the marker UART (an armed-watchdog golden makes a REPL-driven test impossible),
# against winc_peer.py started on the node for the run. No install: publish="none", judged by
# its own markers. Not inherited from delta -- none of its install markers apply.
SCENARIOS["winc_sockets"] = dict(
    desc="WINC1500 stream sockets: the contract the OTA/cloud runtime relies on (non-blocking "
         "connect, poll readiness, asyncio + TLS, accept, send into full buffers, EOF, timeouts, "
         "reconnect, starve recovery)",
    publish="none", app="winc_sockets", end="golden", by_marker=True,
    expect=["winc.done"],               # every test ran...
    forbid=["winc.fail"],               # ...and none failed
    # On a firmware whose WINC driver predates pollable sockets (the socket ioctl answers EIO) the
    # app says so and the scenario reads as SKIPPED, not failed: it lands ahead of that firmware
    # and starts asserting the moment the fleet builds it. The only scenario with a skip set.
    skip=["winc.skip"],
)

# The watchdog NEGATIVE path: prove the WWDG actually BITES when feeding stops -- and recovers as a
# SINGLE bite. The wdt_bite app arms + feeds ~1s (steady feeding demonstrably works), STOPS (->
# wdt.stop); the window expires and the board resets; the next boot sees reset_cause()==3 and logs
# wdt.bit as it recovers into a normal feed loop. No OTA (publish="none"), so the device stays on
# golden the whole time -> end="golden". Settling ALIVE back on golden (checking in, not reset-
# looping) is itself the proof the bite was single -- a stuck-feeding app would loop forever and
# never satisfy end="golden". N6-only (WWDG=stm32); wdt.bit firing witnesses reset_cause==3 (the app
# only logs it under that cause, per section 6.3: machine.reset() clears the WWDG so boot is unwatched).
# THE HOLD UNDER AN ARMED WATCHDOG. The hold record was a FAT file, and no feed reaches through
# the flash erase a FAT write can make, so with a watchdog armed nothing was written: an armed
# camera downloaded, erased and wrote a release that failed it on every boot, about one a minute.
# On a board with backup memory the record is kept there (openmv_backup) -- a memory write -- so
# the boot after the fallback must hold the image back, the watchdog armed throughout. Built on
# corrupt_sha, one full-image attempt that the sha256 gate refuses: it is also the only armed
# scenario that writes a FULL image (watchdog's install is a delta). That path was bitten on the
# OPENMV4P by the garbage of the one-byte reads DeflateIO makes of its source, and on the N6 by
# those reads running 100 ms unfed in one call.
SCENARIOS["watchdog_hold"] = dict(
    SCENARIOS["corrupt_sha"],
    desc="watchdog ENABLED: an image fails its sha256 -> its failure kept in backup memory -> the "
         "next boot holds it back",
    app="wdt",
    # PINNED, so the offer outlives the failure. The camera reports its hold at the next check-in,
    # the server counts it and pauses a rollout whose cameras fail -- with one camera, the bench's
    # rollout. Only that first check-in was still offered, so a manifest fetch the WINC lost there
    # (OPENMV4P, PR #194) left nothing to hold back. A pin overrides the rollout and keeps
    # offering: what the device's own hold is there for.
    pin=True,
    expect=SCENARIOS["corrupt_sha"]["expect"] + ["wdt.armed", "run.held"],
    forbid=SCENARIOS["corrupt_sha"]["forbid"] + ["app.wdt_reset"],
)

SCENARIOS["watchdog_bite"] = dict(
    publish="none", app="wdt_bite", end="golden",
    desc="watchdog ENABLED: the WWDG bites when feeding stops (openmv_wdt.reset_cause()=WDT), then recovers (single bite)",
    expect=["log.configured", "boot.ready", "run.checkin", "wdt.stop", "wdt.bit", "app.wdt_reset"],
    forbid=["install.start", "install.armed", "confirm.promoted"],
)


# The watchdog RECOVERY path: an armed 100 ms watchdog must survive run() rebuilding the network.
# The wdt_recover app arms + feeds like `wdt`, but points run() at a CLOSED port, so every check-in
# fails fast; after recover_after (5) failures run() calls the app's _bring_up -- which CONSTRUCTS the
# NIC, a long blocking C op (the WINC's chip reset alone sleeps 300 ms). Before the fix that ran
# unfed inside the async hook's await: the H7 Plus bit on EVERY recovery and reset-looped for as long
# as its server was unreachable. A bite lands mid-hook, so `run.recovered` can only ever be logged by
# a board that survived -- expecting it IS the assertion. No server record (the device never checks
# in), so it is scored on markers alone.
SCENARIOS["watchdog_recover"] = dict(
    publish="none", app="wdt_recover", end="golden", by_marker=True,
    desc="watchdog ENABLED: run() rebuilds a dead network without the watchdog biting",
    expect=["boot.ready", "wdt.armed", "run.recover", "run.recovered"],
    forbid=["install.start", "install.armed", "confirm.promoted", "app.wdt_reset"],
)


# THE BOOT STUB'S WATCHDOG (openmv_wdt.STUB_TIMEOUT_MS). prepare() sets it in the project, so the
# golden and the release both ask the stub to arm it and every boot of the leg runs under it: from
# the stub's jump through boot.py, the app's setup, the check-ins, the delta install and the trial.
# The stub_wdt app feeds nothing of its own but openmv_wdt.feed() and a relax() around its network
# bring-up -- ENABLED stays False -- so the leg proves the library keeps the stub's watchdog fed.
# Delta's expect/forbid, plus: the stub armed it, the firmware took it over, the trailer and the
# watchdog agreed at every boot, and no boot woke from a watchdog reset.
# DISPATCH ONLY. Whether a reset stops the stm32 IWDG decides whether the leg after this one
# starts under it (and a bootloader DFU flash longer than the timeout would be bitten): the
# `boot.stub_wdt_stale` marker of a following leg answers that per chip, run by hand first.
SCENARIOS["stub_wdt"] = dict(
    SCENARIOS["delta"],
    desc="stub watchdog: the stub arms it at every boot and the firmware feeds it through a delta "
         "OTA cycle",
    app="stub_wdt",
    stub_wdt=True,                                           # + stub.wdt_armed (see _stub_marks)
    expect=SCENARIOS["delta"]["expect"] + ["boot.stub_wdt"],
    forbid=SCENARIOS["delta"]["forbid"] + ["app.wdt_reset", "boot.stub_wdt_missing",
                                           "boot.stub_wdt_stale"],
)

# The stub watchdog's timeout for the stub_wdt leg: under every stub board's limit (the AE3's
# 10737 ms is the lowest) and well over the 5 s floor, so a stretch the firmware leaves unfed
# shows as a bite rather than hiding inside a 30 s window.
STUB_WDT_TIMEOUT_MS = 8000


def _has_stub(board):
    """True when the PACKAGE's boards.json gives this board a boot-stub layout (read from the
    package, like the flash config, so the harness never carries a second copy)."""
    try:
        from openmv_ota.romfs.boards import get_board
        return get_board(board).stub is not None
    except Exception:                        # not installed, or an unknown board
        return False


# THE FIRMWARE AREA DAMAGED UNDER A GOOD RECORD. The stub hashes the installed firmware on every
# boot and installs it again from the slot when it does not match its record -- the one repair
# a camera makes to its own firmware, and a path no update exercises (the line-by-line reading
# of the stub's UART showed it had never run on the fleet). The harness overwrites the first
# block of the installed firmware through the bootloader, leaving the record alone; the boot
# that follows has to say so, install the slot's copy again and come up, and the record then
# reads "reinstalled". No update is offered. Boards the harness can damage this way:
FW_CORRUPT_BOARDS = ("OPENMV_N6",)           # a DFU download to the FIRMWARE alt; widen per backend
# ...AND THE SLOT'S OWN COPY DAMAGED TOO. A slot's trailer is signed and names its firmware blob
# by hash; the blob's bytes are checked only when the stub is about to install them -- the gate
# that keeps anything unverified from the decompressor. Here the booted slot's blob is damaged
# AND the firmware area is, so the repair has to refuse that slot's copy, give the slot up, and
# install the other slot's. That takes two slots that verify, so the scenario first takes an
# update: the promoted release is the booted slot, the release before it is the one behind it.
# The blob is damaged from the camera itself (one block of it erased, see damage_booted_blob):
# on a board whose stub keeps the slots encrypted, anything written through the bootloader is
# a slot in the clear, which the stub erases and never installs from.
SCENARIOS["blob_corrupt"] = dict(
    publish="delta", app="confirm", end="promoted",
    desc="delta install -> promote, THEN the firmware area and the booted slot's firmware blob "
         "are damaged",
    expect=["boot.mount", "run.offer", "install.start", "install.armed", "confirm.promoted"],
    forbid=["install.fallback", "install.reject"],
    then=dict(
        desc="firmware area AND the booted slot's firmware blob damaged: the stub refuses the "
             "blob and installs the other slot's",
        publish="none", version="1.1.0", end="golden", corrupt_firmware=True, corrupt_blob=True,
        phase="repair",
        # Marker-scored: the camera comes up on the release behind the damaged slot, and the
        # update is still published, so it starts taking it again (which also rewrites the
        # damaged slot). What is scored is the repair, and it is over by the first check-in.
        by_marker=True,
        expect=["log.configured", "boot.ready", "run.checkin"],
        forbid=[],
    ),
)
# THE BOOTED SLOT'S APP BODY DAMAGED, its trailer and firmware blob not: what an install a reset
# cut short mid-erase leaves (the installer erases the slot from its start). The slot still
# verifies by its trailer, so a stub that does not hash the body boots its firmware, boot.py
# refuses its body and mounts the OTHER slot's app on that firmware. The stub hashes the body
# before it boots a slot, so it refuses the slot and installs the other one's firmware: a
# repair, and boot.py mounts the app that goes with it. Damaged from the camera (the first
# block of the slot erased, see damage_booted_body), then reset; no bootloader needed, so it
# runs on boards without DFU. The N6 refuses it under its cipher, as before: the control.
SCENARIOS["body_corrupt"] = dict(
    publish="delta", app="confirm", end="promoted",
    desc="delta install -> promote, THEN the first block of the booted slot's app body is erased",
    expect=["boot.mount", "run.offer", "install.start", "install.armed", "confirm.promoted"],
    forbid=["install.fallback", "install.reject"],
    then=dict(
        desc="the booted slot's app body damaged: the stub refuses the slot and installs the "
             "other slot's firmware, whose app boot.py mounts",
        publish="none", version="1.1.0", end="golden", corrupt_body=True, phase="repair",
        # Marker-scored, as blob_corrupt: the update is still published, so the camera starts
        # taking it again (which rewrites the damaged slot); the repair is over by the first
        # check-in.
        by_marker=True,
        expect=["log.configured", "boot.ready", "run.checkin"],
        forbid=[],
    ),
)
BODY_CORRUPT_BOARDS = ("OPENMV_N6", "ARDUINO_GIGA", "ARDUINO_PORTENTA_H7", "ARDUINO_NICLA_VISION")
SCENARIOS["fw_corrupt"] = dict(
    publish="none", app="confirm", end="golden", corrupt_firmware=True,
    desc="firmware area damaged under a good record: the stub installs it again from the slot",
    expect=["log.configured", "boot.ready", "run.checkin"],
    forbid=["install.start", "install.armed", "confirm.promoted"],
)


# THE STUB'S COVERAGE IS READ OFF ITS UART, LINE BY LINE (hil_coverage.stub_line_coverage): the
# stub logs at every decision, so every log call in its C is a point and a trace's raw UART
# says which were reached. These are the lines NO scenario can reach on a healthy board, each
# with what it would take -- a prefix covers a family of lines. Everything not listed here is
# a path a scenario could exercise, and the coverage report names the ones none does.
STUB_FAULT_ONLY = {
    "stub: no hardware key": "the chip's hardware key is not valid",
    "stub: fuse key": "a chip whose SW_GP2 fuses are not locked yet: the stub makes the key "
                      "once in a chip's life, and the fleet's board has had its turn",
    "stub: flash cipher setup failed": "the cipher engine refused its key",
    "stub: component install failed": "an erase, a program or its read-back failed",
    "stub: area scrub failed": "a read or an erase of the encrypted area failed",
    "stub: record write failed": "the install record could not be programmed",
    "stub: journal write failed": "the boot journal's entry could not be programmed",
    "stub: memory map restore failed": "the flash would not go back to memory-mapped mode",
    "stub: attempt mark failed": "the trial's attempt mark could not be programmed",
    "stub: installed area does not verify": "flash that read back right while programming "
                                            "reads wrong through the memory map",
    "stub: blob read failed": "a read of a slot's component failed",
    "stub: slot convert failed": "the copy of a clear slot into the other slot failed",
    "stub: converted slot does not verify": "the ciphered copy does not read back through the engine",
    "stub: nothing to boot": "both slots and the firmware area destroyed: a board only USB recovers",
    "stub: stray fault": "a bus fault at the jump (stm32)",
    "stub: fault ": "the stub itself faulted (alif, mimxrt)",
    "stub: fcb ": "the boot ROM's flash configuration block missing, or of another geometry",
    "stub: ospi id timeout": "the flash did not answer",
    "stub: ospi no part": "the flash did not answer",
    "stub: qspi init failed": "the flash controller could not be set up",
    "stub: qspi addr4 failed": "the flash did not take 4-byte addressing",
    "stub: qspi pll2 did not start": "the PLL that frees the controller's clock mux did not lock",
    # What stm32/qspi.c prints, once, when the part does not come out of its reset idle.
    "stub: qspi reset": "the flash did not answer its reset",
    "stub: qspi hal err": "the flash did not answer its reset",
    "stub: qspi sr": "the flash did not answer its reset",
    "stub: qspi status": "the flash did not answer its reset",
    "stub: qspi sel inherited": "the flash did not answer its reset",
    "stub: qspi inherited ar": "the flash did not answer its reset",
    "stub: qspi inherited dlr": "the flash did not answer its reset",
    "stub: qspi inherited dcr": "the flash did not answer its reset",
    "stub: qspi cr": "the flash did not answer its reset",
    "stub: qspi dcr": "the flash did not answer its reset",
    "stub: qspi ccr": "the flash did not answer its reset",
    "stub: flash optsr": "the flash did not answer its reset",
    "stub: rcc ": "the flash did not answer its reset",
    "stub: dbgmcu cr": "the flash did not answer its reset",
}


# Lines only a stub that keeps its firmware area encrypted prints (boards.json stub.encrypted):
# the per-board gaps in the coverage report do not ask the other boards for them.
STUB_CRYPT_LINES = ("stub: flash cipher", "stub: stale blocks erased",
                    "stub: firmware area in the clear", "stub: area scrub", "stub: no hardware key")
# ...and lines only a stub that keeps its SLOTS encrypted prints (those boards, and the AE3,
# whose firmware area is in the clear: boards.json stub.slots_encrypted).
STUB_SLOT_CRYPT_LINES = ("stub: slot in the clear", "stub: slot converted", "stub: clear slot erased",
                         "stub: other slot in the clear", "stub: slot body does not verify",
                         "stub: slot convert failed", "stub: converted slot does not verify")
# ...and the one line of a stub whose key the camera makes on its first boot (the AE3).
STUB_LATE_KEY_LINES = ("stub: no flash key yet",)


def _stub_encrypts(board):
    """True when this board's stub keeps the firmware area encrypted (boards.json
    ``stub.encrypted``): its UART then says so on every boot that reads or writes the area."""
    try:
        from openmv_ota.romfs.boards import get_board
        stub = get_board(board).stub
        return bool(stub and stub.encrypted)
    except Exception:
        return False


def _stub_slot_crypt(board):
    """True when this board's stub keeps the ROMFS slots encrypted: with the firmware area
    (``stub.encrypted``) or alone (``stub.slots_encrypted``, the AE3)."""
    try:
        from openmv_ota.romfs.boards import get_board
        stub = get_board(board).stub
        return bool(stub and stub.slot_crypt)
    except Exception:
        return False


def _stub_late_key(board):
    """True when the camera makes its own flash key on its first boot (the AE3): the one
    board whose stub can find it has none yet."""
    try:
        from openmv_ota.romfs.boards import get_board
        stub = get_board(board).stub
        return bool(stub and stub.slots_encrypted)
    except Exception:
        return False


def _stub_marks(key, spec):
    """What the boot stub logs inside a scenario's scored window on a board that has one.

    The window opens with the harness's hard reset, so every scenario sees the stub boot the
    confirmed golden slot it installed at the golden flash: the record matches, the firmware
    area hashes clean, no install (stub.fast_path). A scenario whose install ARMS a trial then
    reboots into the pending slot: the stub pays the attempt, installs that slot's components
    (a different slot is never recorded) and jumps with reason trial. rollback exhausts the
    attempts, so the stub rejects the slot (trial-failed) and boots the other one reverted,
    installing it again on the way. Every install is an entry in the boot journal. no_slot bricks both slots: both rejected, nothing more."""
    if spec["end"] == "no_slot":
        return {"stub.version", "stub.slot_rejected"}        # (+ how it ends, see scenario_markers)
    marks = {"stub.version", "stub.slot_ok", "stub.fast_path", "stub.boot_normal"}
    if "install.armed" in spec["expect"]:
        marks |= {"stub.slot_trial", "stub.attempt", "stub.install", "stub.record_written",
                  "stub.install_verified", "stub.boot_trial", "stub.journal"}
    if key == "rollback":
        marks |= {"stub.slot_rejected", "stub.boot_reverted"}
    if spec.get("corrupt_firmware"):
        marks |= {"stub.area_bad", "stub.install", "stub.record_written", "stub.install_verified",
                  "stub.journal"}
        # Repaired from the same slot it reads "reinstalled"; from the other slot, after this
        # one's blob was refused, it reads "repaired".
        marks |= ({"stub.blob_bad", "stub.install_failed", "stub.boot_repaired"}
                  if spec.get("corrupt_blob") else {"stub.boot_reinstalled"})
        if spec.get("corrupt_blob"):
            # The damaged slot is still the newer one that verifies, so every boot until it is
            # written again tries it first, refuses its blob and reads "repaired": the window's
            # own boot is never a "normal" one.
            marks.discard("stub.boot_normal")
    if spec.get("corrupt_body"):
        # The booted slot's app body damaged, its firmware and trailer not: the stub refuses the
        # slot before it boots it and installs the other slot's firmware (a repair), which
        # boot.py then mounts the app of. No fast-path boot is promised after it: the update is
        # still published, so the camera takes it again into the damaged slot on its first
        # check-in and the next boot is that trial's (seen on the N6 and the Nicla).
        marks |= {"stub.body_bad", "stub.install", "stub.record_written",
                  "stub.install_verified", "stub.boot_repaired", "stub.journal"}
        marks -= {"stub.boot_normal", "stub.fast_path"}
    if spec.get("stub_wdt"):
        marks.add("stub.wdt_armed")                          # every boot: golden's and the trial's
    return marks


def _usb_firmware(board):
    """True when the harness can put firmware on this board over USB in the clear, behind
    the stub's back: the DFU boards. (The RT1062's firmware only ever arrives in a slot.)"""
    return BOARDS[board]["flash"] == "dfu_cli"


def _reads_back(board):
    """True when the harness can read this board's flash back through its bootloader
    (_read_back): the DFU boards, and the RT1062 through `flash read`."""
    return BOARDS[board]["flash"] in ("dfu_cli", "blhost_imx")


def _enable_stub_uart(project, board):
    """Point the project's openmv_log at the marker UART on a boot-stub board.

    The firmware finds its bench UART at run time through the baked .hilcov_uart file, but
    the STUB learns its debug UART from the trailer, and the build fills those fields from
    the module CONSTANTS in device/openmv_log.py (romfs.stub_settings). With the shipped
    defaults (ENABLED = False, UART = None) the trailer says "no UART" and the stub boots
    silent: a fleet that proved every stub path by outcome and never saw one stub line.
    Flipping the constants gives the stub the same UART the firmware logs on; the firmware's
    own path is unchanged (the bench file still wins at run time, at DEBUG)."""
    if not _has_stub(board) or "cov_uart" not in BOARDS[board]:
        return False
    uart = BOARDS[board]["cov_uart"]
    path = "%s/device/openmv_log.py" % project
    with open(path) as f:
        text = f.read()
    new = re.sub(r"(?m)^ENABLED = False\b", "ENABLED = True", text)
    new = re.sub(r"(?m)^UART = None\b", "UART = %d" % uart, new)
    if "\nENABLED = True" not in new or "\nUART = %d" % uart not in new:
        raise RuntimeError("%s: could not set ENABLED/UART for the boot stub -- the module's "
                           "defaults are not where this expects" % path)
    if _stub_slot_crypt(board):
        # Bench mode (DEBUG, the lines the coverage keys on) normally comes from the baked
        # .hilcov_uart file, read at import through the stock /rom mount -- the start of the
        # partition, slot A. On a board whose stub keeps the slots encrypted, slot A is
        # ciphertext or blank to that mount whenever the booted slot is B (the factory slot
        # after its conversion), and the file is not found: the level has to come from the
        # module itself.
        new = re.sub(r"(?m)^LEVEL = logging\.INFO\b", "LEVEL = logging.DEBUG", new)
        if "\nLEVEL = logging.DEBUG" not in new:
            raise RuntimeError("%s: could not set LEVEL for the encrypting board's bench build" % path)
    with open(path, "w") as f:
        f.write(new)
    # AND OPEN THAT UART FROM THE STUB'S FIRST INSTRUCTION (the stub Makefile's bench hook,
    # inherited by `openmv-ota build` from the environment). The shipped stub opens a UART only
    # once a slot VERIFIES and names one, so a boot where both slots fail verification is silent
    # by design -- and from the UART that boot is indistinguishable from the stub's lines simply
    # not arriving. Run 41001346542 lost the stub's lines on exactly one hard reset per Arduino
    # board (Portenta rollback, Giga bad_key) while the firmware booted normally from the install
    # record each time; 39 J-Link resets by hand on the Portenta node, raw-captured, lost none.
    # With the UART open first, a rejected slot says so (stub: reject ...), and the trailer's
    # own open still runs the same code on the same UART, harmlessly, when a slot verifies.
    os.environ["STUB_DEBUG_UART"] = str(uart)
    log("prepare: openmv_log ENABLED=True UART=%d (the boot stub's debug UART)" % uart)
    return True


def _trial_mark(board):
    """The markers that prove the trial slot was MARKED before its app ran. On a plain board
    boot.py burns the attempt itself (boot.marked + the read-back). On a boot-stub board the
    STUB burned it before the firmware even started -- boot.py only reads the install record
    and says so (boot.stub) -- so the boot.py marks never appear and must not be expected."""
    if _has_stub(board):
        return {"boot.stub"}
    return {"boot.marked", "boot.marked_verify"}


def scenario_skip(key):
    """The markers that say a scenario does not APPLY on this firmware -- not that it failed. When
    one fires the leg stops waiting and scores the scenario as skipped (trace["skipped"]). Only
    winc_sockets has one: its battery self-skips on a WINC driver that predates pollable sockets."""
    return frozenset(SCENARIOS[key].get("skip", ()))


def scenario_markers(board, key, then=False):
    """(expect, forbid) marker sets for a scenario, with {cov_write}, {sync_idle}, {trial_mark} and
    {checkin_read} resolved per board. ``then``: the sets of the scenario's second phase.

    {sync_idle} is what the app's boot-time sync() does when there is nothing to write: a board
    with a coprocessor finds its partition already matching the bundle (the golden flash wrote it)
    and skips; every other board has nothing bundled at all.

    boot.read (the XIP-alias slot-read closure marker) is observed ONLY on XIP/ioctl ports
    (stm32/alif): it fires reliably on OPENMV_N6 but never on the block-device OPENMV_RT1060
    across repeated runs, so it's dropped from block-device expects. Keeping it there would leave
    the promoted-early-exit's ``have`` gate permanently unsatisfied on a block-device board, so the
    harness over-runs the device into a re-offer + bad re-install + fallback -- a false failure.
    The read() lines boot.read witnesses are still covered on the XIP boards (the audit is a union)."""
    xip = BOARDS[board]["cov_write"] == "install.xip"
    def resolve(names):
        out = set()
        for n in names:
            if n == "{cov_write}":
                out.add(BOARDS[board]["cov_write"])
            elif n == "{trial_mark}":
                out.update(_trial_mark(board))
            elif n == "{sync_idle}":
                out.add("sync.skip" if "coproc_boot" in BOARDS[board] else "sync.none")
            elif n == "{checkin_read}":
                # The AE3's check-in reads its answer non-blocking, fed from the main thread
                # (openmv_ota._checkin_nonblocking); every other board's reads blocking.
                if BOARDS[board].get("checkin_nonblocking"):
                    out.add("run.checkin_nonblocking")
            elif n == "{net_kept}":
                if BOARDS[board]["network"] == "wifi":
                    out.add("boot.net_saved")
            elif n == "boot.read" and not xip:
                continue
            else:
                out.add(n)
        return out
    s = SCENARIOS[key]["then"] if then else SCENARIOS[key]
    expect, forbid = resolve(s["expect"]), resolve(s.get("forbid", ()))
    if _has_stub(board):
        expect |= _stub_marks(key, s)
        if s["end"] != "no_slot":
            forbid.add("stub.failed")
            forbid |= {"stub.blob_bad", "stub.body_bad", "stub.install_failed",
                       "stub.no_slot_boot", "stub.boot_repaired"} - expect
            if _stub_encrypts(board):
                expect.add("stub.crypt")
            if _stub_slot_crypt(board) and "install.armed" in expect:
                expect.add("install.slot_cipher")        # the installer wrote its slot through the cipher
            if _stub_late_key(board):
                # The window opens with a hard reset, which leaves the engine to the firmware:
                # it keys it for the booted slot on every such boot. The key was made, and the
                # factory slot ciphered, before any window opened.
                expect.add("boot.engine_on")
                forbid |= {"boot.engine_failed", "boot.engine_off", "boot.flash_key", "stub.no_flash_key"}
        elif s.get("secure_boot"):
            expect.add("stub.unsigned_refused")
            forbid.add("stub.no_slot_boot")
        elif _stub_encrypts(board) and _usb_firmware(board):
            # ...where the brick downloads the firmware over USB, in the clear. A board bricked
            # by erasing its slots alone keeps the area the stub installed, and its record
            # still vouches for it.
            expect.add("stub.no_slot_boot")
        if not s.get("secure_boot"):
            forbid.add("stub.unsigned_refused")
        if _stub_slot_crypt(board):
            # The factory slot is converted on the first boot after the golden flash, before any
            # window opens; inside a window nothing in the clear may turn up (a conversion or a
            # drop there means a slot was written in the clear).
            forbid |= {"stub.slot_convert", "stub.slot_converted", "stub.slot_clear_erased",
                       "stub.slot_clear_dropped"}
            # boot.py follows the install record alone here (the other slot is ciphertext to it),
            # so a revert reads `boot: mounted` from boot.py and `boot reverted` from the stub;
            # the firmware's fallback line is not where a rollback shows on this board.
            expect.discard("boot.fallback")
    return expect, forbid


def regression_scenarios(board, network):
    """The scenarios a board+network leg runs in the FULL regression (scenario=all). Now that each
    run spins up its own co-located server, the tamper scenarios (corrupt/bad_sig/bad_key/
    bad_version) run on EVERY board, not just the server node. no_slot is block-device-only (a
    blhost slot-erase); coproc/coproc_skip are AE3-only (the sole coprocessor partition). A board's
    SECONDARY interface runs just delta -- proving the network path; the rest is interface-agnostic
    so there's no point re-running it on both legs."""
    if BOARDS[board]["network"] == "file":
        # The classic boards' whole regression: the happy-path file install plus one pre-erase
        # refusal (a tampered signature). The rest of the tamper set is board-agnostic device
        # logic fully covered on the N6/RT legs, and these builds cannot transport it anyway --
        # no TLS stack means no server, so every scenario that needs an offer is out of reach.
        return ["file_full", "file_bad_sig"]
    if network != BOARDS[board]["network"]:
        return ["delta"]
    # The AE3 runs a REDUCED PR suite: only its two board-SPECIFIC paths -- the happy-path delta
    # install and the armed-watchdog install (both HIL-validated). The tamper/rollback/negative paths
    # are board-agnostic device logic, fully covered on the stable N6+RT, so re-running them on the
    # AE3 adds DFU cycles (its USB/DFU is the flakier of the fleet, with a history of wedging off USB
    # on an unattended long leg) without new coverage. This keeps the AE3 off the critical path of
    # every PR while still proving its flash + watchdog on each one. coproc/coproc_skip (AE3-only) run
    # too: the coprocessor-MRAM write is the AE3's third board-specific path, and the one whose
    # failure costs a power cycle -- so it is proven on every PR (HIL_COPROC=0 opts out). coproc
    # dirties the partition first; otherwise sync() stream-compares, matches, and skips.
    # `rollback` rides along for the STUB's sake: the line-by-line reading of the stub's UART
    # (hil_coverage) showed the AE3 was the one stub board that had never rejected a slot or
    # reverted to the other one -- and its revert is the AE3's own, two components back into
    # two MRAM partitions. That is a port path, not board-agnostic device logic.
    if board == "OPENMV_AE3":
        return ["delta", "rollback", "watchdog", "watchdog_recover"] + (
            ["coproc", "coproc_skip"] if COPROC_ENABLED else [])
    # The Portenta runs a REDUCED suite too, for the AE3's reason: only the paths PROVEN on it.
    # Measured on the bench, running its full set for the first time -- delta, full, bad_sig and
    # bad_key pass; rollback, corrupt, corrupt_sha and bad_version do not (they time out with
    # install.* markers missing, i.e. the device never starts the install the scenario expects).
    # Those are NOT regressions: this board had only ever run `delta` before, so that is newly
    # exercised surface that does not work yet, and the negative paths are board-agnostic device
    # logic already covered on the N6 and RT.
    #
    # Landing the board on what it proves beats holding it out entirely, and beats pretending the
    # rest passes. Widen this list as the negative paths are fixed -- they still run by hand:
    #   workflow_dispatch board=ARDUINO_PORTENTA_H7 scenario=rollback
    if BOARDS[board]["flash"] == "arduino_cli":
        # The Nicla is the same STM32H747 + CYW4343 + romfs geometry as the Portenta, so it takes the
        # same list rather than being discovered from scratch. If its negative paths turn out to work
        # where the Portenta's do not, widen it -- but assume the shared silicon behaves the same
        # until the bench says otherwise.
        # `watchdog` included: same STM32H7 WWDG as the H7 Plus, cyw4343 instead of the WINC,
        # so these two are also the control that says whether the WINC was ever special.
        #
        # The negative paths are back too. They were dropped at onboarding because they timed out
        # with `install.*` markers missing -- the device never started the install -- but that was
        # BEFORE the board could reliably install anything at all: these are the boards that hit
        # the ceiling-read bug (a 256 KiB allocation to read a 68 KiB installer, fatal without
        # external SDRAM) and the marker-UART faults that made a healthy board look dead. Every one
        # of those is fixed, so the premise they were dropped on is stale. Measure again.
        # `watchdog_hold` as everywhere `corrupt_sha` and `watchdog` both run: these are STM32H7s
        # with backup SRAM, where the hold is kept.
        # `watchdog_bite` too: their chip loses its reset flags, so the bite is read off
        # openmv_wdt's mark -- the scenario is that mark's test.
        # `body_corrupt` last: the slot the stub booted, its app body damaged (see the scenario).
        return ["delta", "full", "rollback", "corrupt", "corrupt_sha",
                "bad_sig", "bad_key", "bad_version", "watchdog", "watchdog_hold",
                "watchdog_recover", "watchdog_bite"] + (["body_corrupt"] if board in BODY_CORRUPT_BOARDS else [])
    scs = ["delta", "full", "rollback", "corrupt", "corrupt_sha", "bad_sig", "bad_key",
           "bad_version", "late_offer", "late_bad_sig", "retire", "reinstall"]
    # no_slot BEFORE the watchdog group. It has no golden flash of its own: it seeds its marker file
    # over the REPL on whatever app the previous scenario left running, and on an armed-watchdog app
    # taking the REPL stops the feed -- the board bites, reboots, re-arms, and the seed never lands.
    # After `watchdog` that was merely racy; after `watchdog_recover` it failed every time (RT1060).
    # `reinstall` leaves the plain confirm app, which a REPL touch cannot hurt.
    # ...and on a board whose stub encrypts: both slots' trailers erased from the REPL, then the
    # firmware downloaded over USB (see _flash_dfu_cli). That is the one way to the stub's last
    # resort -- no slot, no record that vouches, firmware in the clear -- and to boot.py's
    # no-slot path on this board.
    # First, no_slot's brick under a stub built for secure boot, where the USB download must
    # NOT boot. Before no_slot, not after it: the brick takes the REPL, which the firmware
    # no_slot leaves running (in its recovery loop) does not give up. It ends with its own
    # golden flash -- the proof that a camera stopped there comes back over USB -- so no_slot
    # still inherits a plain app.
    if _stub_encrypts(board) and _usb_firmware(board):
        scs.append("no_slot_secure")
    if BOARDS[board]["flash"] == "blhost_imx" or _stub_encrypts(board):
        scs.append("no_slot")
    # The deep-sleep-safe watchdog runs on every OTA board: the happy path (an armed WDT survives a
    # full OTA cycle -> promoted) on all of them, so every device PR proves the on-watchdog install
    # path. The negative path (the WDT actually BITES when feeding stops, then recovers as a single
    # bite) is WWDG-specific (reset_cause==3), so watchdog_bite runs on the N6 here and on the
    # Arduino boards in their list above -- like no_slot is block-device-only.
    if board not in WATCHDOG_BROKEN:                   # empty since 2026-09-26 (H7 Plus resolved)
        scs += ["watchdog", "watchdog_hold",         # ...holds a failed image back, armed...
                "watchdog_recover"]                  # ...and survives run() rebuilding the network
    if board == "OPENMV_N6":
        scs.append("watchdog_bite")
    if BOARDS[board].get("winc"):                      # the WINC1500 shield (H7 Plus): its socket
        scs.append("winc_sockets")                     # contract, as the OTA/cloud runtime uses it
    if board in FW_CORRUPT_BOARDS:                     # last: their app is the plain confirm one,
        scs += ["fw_corrupt", "blob_corrupt"]          # and they take the REPL to reach DFU
    if board in BODY_CORRUPT_BOARDS:
        scs.append("body_corrupt")
    return scs


# ---------------------------------------------------------------------------
# UART marker capture -- a background reader that records every HILCOV line for the
# whole cycle, independent of the USB-CDC console and surviving every reboot.
# ---------------------------------------------------------------------------
def resolve_uart(port):
    """The marker UART's real device path. Linux assigns ``ttyUSBn`` in PLUG ORDER, so the
    configured name (BOARD_UART, default /dev/ttyUSB0) silently becomes ttyUSB1 the moment the
    bridge is re-plugged -- after which EVERY scenario fails with "could not open port" and
    ``coverage 0/N``, which reads like a dead board rather than a renamed device (it cost a full
    10-scenario RT leg exactly that way). If the configured path is gone, fall back to the node's
    USB-serial bridge -- but only when there is EXACTLY ONE, so this never silently picks the
    wrong adapter on a node that has several; ambiguity keeps the configured path and lets the
    real "no such file" error surface."""
    if os.path.exists(port):
        return port
    from serial.tools import list_ports
    found = sorted(p.device for p in list_ports.comports()
                   if p.vid is not None and "ttyUSB" in p.device)
    if len(found) != 1:
        return port           # none, or ambiguous -> don't guess; fail with the real error
    log("uart: %s is gone -- using this node's only USB-serial bridge %s (re-plug renumbering)"
        % (port, found[0]))
    return found[0]


def _wdt_armed_since_flash():
    """Has the board logged ``wdt: armed`` on the marker UART since golden was flashed? Then its
    app is running with an armed watchdog, and anything that stops the app (an mpremote Ctrl-C)
    stops the feed and resets the board. Same since-the-flash bound as _uart_live_since_flash."""
    return _CAP is not None and any("wdt: armed" in ln for ln in _CAP.raw[_FLASH_MARK:])


def _uart_live_since_flash():
    """Has the board said ANYTHING on the marker UART since golden was flashed?

    "Since the flash" is the whole point. `_CAP.raw` is the capture's entire history, so it still
    holds lines the PREVIOUS firmware wrote before this flash -- and reading those as "the marker
    UART is live" is how a board that went silent at the flash passes for healthy. It cost a full
    N6 leg: the bench-file write was skipped on that stale evidence, `.hilcov_uart` was not on the
    board, so it logged to USB, no reset could be seen to "produce a boot", and the scenario failed
    28 minutes later with every device marker missing -- on a board answering its REPL the whole
    time. Same reasoning as verify_golden_uart's `fresh`."""
    return _CAP is not None and bool(_CAP.raw[_FLASH_MARK:])


_FAULT = "run: cycle failed"                 # the device's own report of a swallowed poll-cycle
#                                              exception (openmv_ota.run) -- see device_faults


def device_faults(cap):
    """Distinct ``run: cycle failed <repr>`` reports the device made, with counts, newest last.

    A board that can never install repeats ONE exception forever, and the marker set says only
    which paths did not run -- never why. Without this, the two look identical from here: no
    install markers, a timeout, and thousands of UART lines nobody reads. Summarising it names
    the fault in one line.

    Earned the hard way: a Nicla logged ``MemoryError('memory allocation failed, allocating
    262145 bytes')`` on every single poll for half an hour, and the run still reported nothing but
    a list of markers it never reached."""
    seen = {}
    for line in (cap.raw if cap is not None else []):
        at = line.find(_FAULT)
        if at >= 0:
            text = line[at + len(_FAULT):].strip()
            seen[text] = seen.get(text, 0) + 1
    return seen


_ATTEMPT = "install: attempt "
# The installer's report of an attempt the link lost: its transport error around the socket's
# errno. Anything else an attempt failed with (a hash, a flash error, text it did not expect) is
# not the link's, nor is a line cut short before it says.
_LINK_ATTEMPT = re.compile(
    _ATTEMPT + r"""\d+/\d+ failed \(_TransportError\(["']download failed: OSError\(-?\d+""")


def link_retries_only(cap):
    """True when the window saw install retries and the link caused every one of them.

    The corrupt scenarios forbid a retry because junk that fails its integrity check must not be
    written twice. A dropped link is retried by design, so it says nothing about that: an RT1060
    lan leg that lost its route for a moment (OSError(113)) and then refused the bad image
    correctly failed `corrupt_sha` on it (#222's fleet run)."""
    tries = [line for line in (cap.raw if cap is not None else []) if _ATTEMPT in line]
    return bool(tries) and all(
        len(_LINK_ATTEMPT.findall(line)) == line.count(_ATTEMPT) for line in tries)


_NET_KEPT = "wifi: kept the network for recovery"
_NET_SAVED = "boot: saved the network for recovery"


def net_saved_before_window(cap):
    """True when a boot before the scored window wrote the network the provisioning boot kept.

    `boot.net_saved` witnesses that a boot writes what an armed app kept, and the window's first
    boot is usually that boot. But the golden verify can reset the camera first: on the Portenta
    H7 its reset read as a watchdog bite, that boot did the write, and the window, with nothing
    left to write, failed the `watchdog` leg (#253's fleet run). A write after the keep is the
    same witness wherever it lands."""
    setup = cap.setup if cap is not None else []
    kept = [i for i, line in enumerate(setup) if _NET_KEPT in line]
    return bool(kept) and any(_NET_SAVED in line for line in setup[kept[-1] + 1:])


def _log_contention(cap):
    """On a FAIL, say if another process was reading the marker UART: then the missing markers
    may have been logged by the board and taken by that reader, so the verdict is the bench's,
    not the device's (see UartCapture._note_contention)."""
    n = getattr(cap, "contended", 0) if cap is not None else 0
    if n:
        log("  the marker UART was being read by ANOTHER process (%d stolen read(s)) -- the missing "
            "markers may have been logged and taken by it; this is not a verdict on the device" % n)


_CAP = None                                  # the live UartCapture (set by start()); see _await_boot
_BOARD = None                                # the board under test (set in main); see run_cycle
# How many device lines a second the capture forwards before it starts calling the rest noise.
# A healthy board logs a handful per second; the flood that prompted this was ~45,000.
_UART_LINES_PER_SEC = 200

_FLASH_MARK = 0                              # index into _CAP.raw at the moment golden was flashed:
#                                              everything after it is THIS golden's account of itself
#                                              (see verify_golden_uart -- "fresh" must mean "since the
#                                              flash", not "since the verify call", because the boot
#                                              being verified happens in between)


def _claim_port(ser, on=True):
    """Set (or lift) the tty's EXCLUSIVE flag (TIOCEXCL) on the marker UART: while it is set, any
    later open() of the port by a non-root process fails with EBUSY. It cannot evict a reader that
    already has the port open -- nothing can, short of killing it -- but such a reader is locked
    out the moment it reopens, which a capture does after the read errors the contention itself
    causes (see UartCapture._note_contention). Best-effort: a port without a real fd, or a
    platform without the ioctl, is left as it is."""
    try:
        import fcntl
        import termios
        fcntl.ioctl(ser.fileno(), termios.TIOCEXCL if on else termios.TIOCNXCL)
    except Exception:
        pass


class UartCapture:
    def __init__(self, port, baud=115200):
        import serial
        dev = resolve_uart(port)
        # FREE A STALE HOLDER FIRST. A cancelled or killed run leaves its capture thread with this
        # port still open, and a second reader does NOT get a copy -- the bytes go to whichever
        # reader wins, so the new run sees a partial stream or none at all. That presents as a board
        # with no markers: the scenario waits out its whole timeout and fails, while the board is
        # sitting there logging perfectly into a port somebody else is draining. Measured on the
        # Nicla node, where a `runner` python from a cancelled run was still holding /dev/ttyUSB0.
        # (The CDC path already does this via _ensure_cdc's fuser -k; the marker UART never did.)
        rc, out = sh("fuser -k %s 2>/dev/null" % dev, check=False, quiet=True)
        if (out or "").strip():
            log("uart: freed a stale holder of %s (%s) -- a cancelled run leaks its capture"
                % (dev, (out or "").strip()))
            time.sleep(1)                    # let the killed reader actually release the fd
        self._port, self._baud = port, baud   # kept so _reopen can re-resolve after a re-enumeration
        self._ser = serial.Serial(dev, baud, timeout=0.5)
        _claim_port(self._ser)
        self._ser.reset_input_buffer()
        self.markers = []                    # ordered (t, point)
        self.raw = []
        self.setup = []                      # the lines before reset(): the provisioning boots
        self.flooded = 0                     # noise lines dropped across the whole capture
        self.contended = 0                   # reads lost to ANOTHER reader of this port (see _run)
        self._window, self._seen_in_window, self._dropped = time.time(), 0, 0
        self._stop = threading.Event()
        self._t = threading.Thread(target=self._run, daemon=True)

    def start(self, t0):
        self._t0 = t0
        # Register as THE capture so the recovery helpers can watch the board's own account of
        # itself instead of poking its USB-CDC. Probing the CDC is not free: mpremote takes the
        # REPL with a Ctrl-C, and KeyboardInterrupt is a BaseException the bench app's
        # `except Exception` never catches -- so a probe SILENTLY KILLS the running app. Measured
        # on the Portenta: probing every 3 s during boot froze it at `data: path` every time, while
        # the same board left alone reached `network up` 5.2 s later and ran the OTA loop.
        global _CAP
        _CAP = self
        self._t.start()

    def _reopen(self):
        """Re-resolve and reopen the marker UART after its port went away. Returns True on success."""
        import serial
        _claim_port(self._ser, False)        # lift OUR exclusive flag first, or the reopen below is
        try:                                 # refused by it while another fd still holds the tty
            self._ser.close()
        except Exception:
            pass
        try:
            dev = resolve_uart(self._port)
            self._ser = serial.Serial(dev, self._baud, timeout=0.5)
        except Exception:
            return False
        _claim_port(self._ser)
        log("uart: reopened %s after the port dropped" % dev)
        return True

    def _run(self):
        buf = b""
        while not self._stop.is_set():
            try:
                buf += self._ser.read(256)
            except Exception as e:
                self._note_contention(e)
                # THE PORT DIED -- do not spin on it. Linux renumbers ttyUSBn on re-plug and a DFU
                # flash re-enumerates USB, so the handle opened at start-up can stop existing
                # mid-leg. `continue` alone span silently for the rest of the run: no lines, no
                # markers, and the harness then concludes the BOARD is dead. Measured on the N6 lan
                # leg -- it errored with "the board never came back ... nothing is arriving on the
                # marker UART", and the very next leg used that same board for 10/10 scenarios.
                if not self._reopen():
                    time.sleep(1)            # nothing there yet; back off instead of a hot loop
                continue
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                s = line.decode("utf-8", "replace").strip()
                if not s:
                    continue
                if self._flooding(s):
                    continue
                self.raw.append(s)
                print("[dev] " + s, flush=True)   # forward the device UART live -> the CI log, so a
                #                                   multi-minute erase/download shows progress, not silence
                # Coverage = the device's own log lines (captured at DEBUG on the UART):
                #   "[  12.345] INFO openmv_ota: install: representation delta"
                # No break: the last line before a machine.reset() can be truncated and
                # concatenated with the next boot's line, so one captured line may carry
                # more than one marker -- record them all.
                for sub, cid in COVERAGE.items():
                    if sub in s:
                        self.markers.append((round(time.time() - self._t0, 1), cid))

    def _note_contention(self, exc):
        """Count a read that failed because SOMEBODY ELSE drained the port, and say so once.

        A tty does not copy its input to every reader: each byte goes to whichever ``read()`` wins.
        pyserial notices only sideways -- select() said readable, the read came back empty -- and
        raises "device reports readiness to read but returned no data (device disconnected or
        multiple access on port?)". To the capture that is just a dropped port, so it reopens and
        carries on, and the run fails at the end with markers missing from a board that logged
        every one of them. Measured on RT1060 wifi `delta`: a leftover bench capture (another
        user's, so the start-up ``fuser -k`` could not even see it) had been reading /dev/ttyUSB0
        for four hours; the device installed, trialled, confirmed and promoted, and the leg failed
        with 14 markers missing -- every one of them sitting in the OTHER reader's log file.

        ``_claim_port`` keeps a newcomer out, and locks the interloper out the next time IT
        reopens; this makes the theft visible, because the lines already lost cannot come back."""
        if "multiple access" not in str(exc):
            return
        self.contended += 1
        if self.contended == 1:
            log("uart: ANOTHER PROCESS IS READING %s -- each byte goes to only one reader, so device "
                "lines (and their markers) are being lost to it. Find it with `sudo fuser -v` on the "
                "port: a leftover bench capture or terminal. The run cannot be scored while it "
                "lives." % self._port)

    def _flooding(self, line):
        """True when this line is noise from a board talking faster than it can mean anything.

        A Portenta left in a REPL soft-reset loop emitted `MPY: soft reboot` / `OK` at line rate
        for five minutes: 9.3 MILLION lines, an 838 MB job log nobody can open, every one of them
        scanned against 96 marker substrings, and `raw` growing without bound in the runner's RAM.
        The board was fine -- the golden reflash in prepare() cleared it -- but the evidence of
        what happened was buried under its own noise.

        So the capture keeps a budget of ordinary lines per second. Past it, anything that is not
        one of the device's own log lines is counted and dropped; the count is reported once a
        second, which is what a flood should look like in a log. Marker lines are NEVER dropped:
        a board that is both flooding and working still gets scored."""
        now = time.time()
        if now - self._window >= 1.0:
            if self._dropped:
                self.flooded += self._dropped
                print("[dev] ... %d line(s) of REPL noise suppressed (%d total) -- the board is "
                      "talking to itself; a golden reflash clears it"
                      % (self._dropped, self.flooded), flush=True)
            self._window, self._seen_in_window, self._dropped = now, 0, 0
        self._seen_in_window += 1
        if self._seen_in_window <= _UART_LINES_PER_SEC or "openmv_ota:" in line:
            return False
        self._dropped += 1
        return True

    def points(self):
        return sorted({p for _, p in self.markers})

    def wdt_reset_after_first_boot(self):
        """True if a boot AFTER the scored window's first one woke from a watchdog reset.

        The window opens with the harness's own hard reset, so its first boot's cause is ours, not
        the device's -- and on the RT1060 it can even read as a watchdog reset. mimxrt's
        reset_cause() decodes WDOG1's WRSR, which only a watchdog-generated reset rewrites
        (IMXRT1060RM 57.8.1.4.2), so an SWD/nRST reset leaves a stale TOUT from any bite earlier in
        the leg: seen as `reset_cause=3` on the first boot of a watchdog_recover window. Every later
        boot comes from machine.reset() -- a WDOG software reset on mimxrt, which does rewrite WRSR
        -- or from a real bite, so from the second boot on the marker means what it says.

        A boot counts once its app runs (`boot: ready`): the app is what reads the cause. A boot
        the harness cuts short before then cannot report one, and counted by its first line it
        made the next boot the "second": on the Arduino H747s, where openmv_wdt's mark reads a
        hard reset while armed as a bite, the golden verify's reset and the cycle's hard reset 3 s
        later failed a Nicla watchdog leg (#216's fleet run) on its own resets."""
        boots = 0
        for _, p in self.markers:
            if p == "boot.ready":
                boots += 1
            elif p == "app.wdt_reset" and boots >= 2:
                return True
        return False

    def reset(self, t0):
        """Drop everything captured so far and restart the clock, WITHOUT closing the port.

        Lets the capture start early (so a board that dies before the CDC is usable still gets its
        boot output recorded) while the SCORED window stays exactly what it was: provisioning-phase
        markers must not count toward a scenario's expect/forbid sets."""
        self._t0 = t0
        self.markers = []
        self.setup.extend(self.raw)          # kept apart: never scored, but it is what ran
        self.raw = []

    def tail(self, n=40):
        """The last ``n`` captured lines -- what to print when a run fails, since the marker UART is
        the only channel that still works once the CDC is gone.

        ``raw`` holds lines ALREADY stripped of their newline (see _run), so join with "\\n": an
        empty join runs the whole capture together into one unreadable line, which is how the first
        version of this shipped and made the dump useless exactly when it was needed."""
        return self.raw[-n:]

    def stop(self):
        self._stop.set()
        self._t.join(timeout=2)
        try:
            self._ser.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Bench app (main.py) -- minimal: bring the network up, run the OTA loop against the
# bench server, and confirm the trial once operational. LAN or WiFi per board.
# ---------------------------------------------------------------------------
# This run's golden, by a token its bench app carries (one scenario a process): see bench_main_py.
_GOLDEN_RUN = os.urandom(4).hex()


def _winc_sockets_policy():
    """The ``winc_sockets`` bench app's body: the WINC1500 socket battery run AS the device app
    (the fleet golden's armed watchdog makes a REPL-driven test impossible) and reported on the
    marker UART -- one ``winc: T<n> <name> PASS`` line per test, ``winc: FAIL ...`` on a failure
    (forbidden), ``winc: done <n>/<n>`` at the end (expected). On a firmware whose WINC driver
    predates pollable sockets (the socket ioctl answers EIO) it says ``winc: skip`` instead, so
    the scenario reads as skipped, not failed, until that firmware lands. The peer is
    winc_peer.py on the node at CFG["winc_peer"]; the asyncio tests await inside the app's own
    loop (no nested asyncio.run). Each test is isolated: one failure never stops the run."""
    code = r'''
    import socket, select, errno, time, ssl
    _PEER = __PEER__
    _SSID, _PASS = __SSID__, __PASS__
    _EINPROGRESS = getattr(errno, 'EINPROGRESS', 115)
    _EAGAIN = getattr(errno, 'EAGAIN', 11)
    _ETIMEDOUT = getattr(errno, 'ETIMEDOUT', 110)
    _POLLIN, _POLLOUT = select.POLLIN, select.POLLOUT
    _POLLHUP = getattr(select, 'POLLHUP', 16)
    _res = []

    def _rep(n, name, ok, detail=''):
        if ok:
            _blog.info('winc: T%d %s PASS %s' % (n, name, detail))
        else:
            _blog.error('winc: FAIL T%d %s %s' % (n, name, detail))
        _res.append(bool(ok))

    def _conn(port, timeout=5):
        s = socket.socket()
        s.settimeout(timeout)
        s.connect((_PEER, port))
        return s

    async def _aecho(port, ctx=None):
        r, w = await asyncio.wait_for(asyncio.open_connection(_PEER, port, ssl=ctx), 10)
        w.write(b'async!')
        await w.drain()
        d = await asyncio.wait_for(r.readexactly(6), 10)
        w.close()
        await w.wait_closed()
        return d

    async def _t1():
        s = _conn(7000); s.send(b'hello'); d = s.recv(5); s.close()
        return d == b'hello', 'd=%r' % d

    async def _t2():
        s = socket.socket(); s.setblocking(False)
        try:
            s.connect((_PEER, 7000)); inprog = False
        except OSError as e:
            inprog = (e.errno == _EINPROGRESS)
            if not inprog:
                s.close(); return False, 'connect errno %s, not EINPROGRESS' % e.errno
        p = select.poll(); p.register(s, _POLLOUT); ev = p.poll(5000)
        wr = bool(ev) and bool(ev[0][1] & _POLLOUT)
        s.setblocking(True); s.settimeout(5); s.send(b'nb'); d = s.recv(2); s.close()
        return wr and d == b'nb', 'inprogress=%s writable=%s d=%r' % (inprog, wr, d)

    async def _t3():
        s = _conn(7000); p = select.poll(); p.register(s, _POLLIN)
        pre = p.poll(0); pre_rd = bool(pre) and bool(pre[0][1] & _POLLIN)
        s.send(b'rd'); ev = p.poll(5000); rd = bool(ev) and bool(ev[0][1] & _POLLIN)
        d = s.recv(2); s.close()
        return rd and d == b'rd' and not pre_rd, 'pre_rd=%s rd=%s d=%r' % (pre_rd, rd, d)

    async def _t4():
        s = _conn(7001); d1 = s.recv(2); d2 = s.recv(2)
        p = select.poll(); p.register(s, _POLLIN); ev = p.poll(1000)
        rd = bool(ev) and bool(ev[0][1] & (_POLLIN | _POLLHUP))
        d3 = s.recv(2); s.close()
        return d1 == b'hi' and d2 == b'' and rd and d3 == b'', 'd1=%r d2=%r rd_on_eof=%s d3=%r' % (d1, d2, rd, d3)

    async def _t5():
        d = await _aecho(7000)
        return d == b'async!', 'd=%r' % d

    async def _t6():
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT); ctx.verify_mode = ssl.CERT_NONE
        d = await _aecho(7443, ctx)
        return d == b'async!', 'd=%r' % d

    async def _t7():
        ls = socket.socket(); ls.bind(('0.0.0.0', 7777)); ls.listen(2)
        c = _conn(7002); c.send(b'dial 7777\n')
        p = select.poll(); p.register(ls, _POLLIN); ev = p.poll(10000)
        rd = bool(ev) and bool(ev[0][1] & _POLLIN)
        ls.settimeout(10)
        try:
            a, _ = ls.accept(); a.settimeout(5); d = a.recv(8); a.send(d); a.close()
        except OSError as e:
            d = 'accept %r' % (e,)
        reply = c.recv(64); c.close(); ls.close()
        return rd and d == b'dialback' and reply.startswith(b'ok'), 'rd_listener=%s d=%r reply=%r' % (rd, d, reply)

    async def _t8():
        s = _conn(7003); s.setblocking(False); buf = b'x' * 1024
        sent, eagain, other = 0, False, None
        t0 = time.ticks_ms()
        while time.ticks_diff(time.ticks_ms(), t0) < 15000 and sent < 400 * 1024:
            try:
                sent += s.send(buf) or 0
            except OSError as e:
                if e.errno == _EAGAIN:
                    eagain = True
                else:
                    other = e.errno
                break
        p = select.poll(); p.register(s, _POLLOUT)
        ev = p.poll(0); wr_full = bool(ev) and bool(ev[0][1] & _POLLOUT)
        ev2 = p.poll(5000); wr_back = bool(ev2) and bool(ev2[0][1] & _POLLOUT)
        s.close()
        return eagain and not wr_full and wr_back, 'sent=%dB eagain=%s other=%s poll_WR_while_full=%s wr_returns=%s' % (sent, eagain, other, wr_full, wr_back)

    async def _t9():
        s = _conn(7000); s.settimeout(1)
        try:
            d = s.recv(10); res, ok = 'returned %r' % d, False
        except OSError as e:
            res, ok = 'OSError(%d)' % e.errno, (e.errno == _ETIMEDOUT)
        s.close()
        return ok, res

    async def _t10():
        nic = network.WINC()
        nic.connect(_SSID, key=_PASS)
        t0 = time.ticks_ms()
        while not nic.isconnected() and time.ticks_diff(time.ticks_ms(), t0) < 20000:
            await asyncio.sleep_ms(200)
        up1 = nic.isconnected()
        nic.disconnect(); await asyncio.sleep(1); dis = not nic.isconnected()
        nic.connect(_SSID, key=_PASS)
        t0 = time.ticks_ms()
        while not nic.isconnected() and time.ticks_diff(time.ticks_ms(), t0) < 20000:
            await asyncio.sleep_ms(200)
        up2 = nic.isconnected()
        try:
            s = _conn(7000); s.send(b're'); d = s.recv(2); s.close()
        except OSError as e:
            d = 'conn %r' % (e,)
        return up1 and dis and up2 and d == b're', 'up=%s disconnected=%s reconnected=%s d=%r' % (up1, dis, up2, d)

    async def _t11():
        held = []
        for _ in range(2):
            try:
                held.append(_conn(7004))
            except OSError:
                pass
        await asyncio.sleep(2)
        try:
            s = _conn(7000, 5); s.send(b'ok'); d = s.recv(2); s.close(); during = 'ok d=%r' % d
        except OSError as e:
            during = 'OSError(%d) (starved)' % e.errno
        for h in held:
            h.close()
        await asyncio.sleep(1)
        try:
            s = _conn(7000, 5); s.send(b'ok'); d = s.recv(2); s.close(); ok, after = (d == b'ok'), 'recovered d=%r' % d
        except OSError as e:
            ok, after = False, 'NOT recovered %r' % (e,)
        return ok, '%d held; during: %s; after close: %s' % (len(held), during, after)

    async def _battery():
        for n, name, fn in ((1, 'echo_blocking', _t1), (2, 'nonblocking_connect', _t2),
                            (3, 'poll_rd', _t3), (4, 'eof_latch', _t4), (5, 'asyncio_echo', _t5),
                            (6, 'asyncio_tls', _t6), (7, 'accept_dialback', _t7),
                            (8, 'send_eagain', _t8), (9, 'recv_etimedout', _t9),
                            (10, 'reconnect', _t10), (11, 'unread_starve', _t11)):
            try:
                ok, d = await fn()
            except Exception as e:
                ok, d = False, 'EXC %r' % (e,)
            _rep(n, name, ok, d)
        _blog.info('winc: done %d/%d' % (sum(_res), len(_res)))

    _skip = None
    if not hasattr(network, 'WINC'):
        _skip = 'no network.WINC on this firmware'
    else:
        # The poll ioctl reaches the driver only once the socket has a NIC: a fresh socket
        # answers poll() itself (writable) on any firmware, so probe a connected one. The
        # fleet's old driver ran the whole battery past the fresh-socket probe (2026-12-12).
        try:
            _s = _conn(7000)
        except OSError:
            _s = None                       # no peer: the battery says so itself, test by test
        if _s is not None:
            try:
                _p = select.poll(); _p.register(_s, _POLLOUT); _p.poll(0)
            except OSError as _e:
                _skip = 'socket poll unsupported (errno %s): firmware predates pollable WINC sockets' % (_e.errno,)
            _s.close()
    if _skip:
        _blog.warning('winc: skip -- %s' % _skip)
    else:
        await _battery()
    while True:
        await asyncio.sleep(5)
'''
    return (code.lstrip("\n")
            .replace("__PEER__", repr(CFG["winc_peer"]))
            .replace("__SSID__", repr(CFG["wifi_ssid"]))
            .replace("__PASS__", repr(CFG["wifi_pass"])))


def bench_main_py(board, net, app="confirm"):
    if net == "wifi":
        # openmv_ota.wifi() picks network.WLAN, or network.WINC on the H7 Plus's ATWINC1500 shield
        # (no active(), a key= connect): the same call the generated main.py makes, so the fleet
        # exercises it on every wifi board. It CONSTRUCTS the NIC on each call, which is what
        # clears a WINC wedge when run() calls this again as its recover hook.
        nic = 'openmv_ota.wifi(%r, %r)' % (CFG["wifi_ssid"], CFG["wifi_pass"])
    else:
        nic = 'network.LAN()'
    # BOUNDED, then join again: one failed association is never retried by the stack itself, and
    # an unbounded wait hung the Nicla's trial boot for good (rollback + bad_version timed out at
    # ~990 s, the app parked after `sync: nothing bundled`). Same shape as the generated main.py.
    bring_up = (
        'while True:\n'
        '        nic = %s\n'
        '        if hasattr(nic, "active"):\n'
        '            nic.active(True)\n'
        '        for _ in range(150):\n'
        '            if nic.isconnected():\n'
        '                print("BENCH up", nic.ifconfig()[0])\n'
        '                return\n'
        '            await asyncio.sleep_ms(200)\n'
        '        _blog.warning("app: network not up after 30 s, joining again")\n' % nic
    )
    # The trial policy is the app's job (run() never auto-confirms), so it's the knob the
    # scenarios turn. "confirm": promote the trial once operational (the normal deploy).
    # "no_confirm": a trial that never becomes healthy -- do NOT confirm, wait, then reset,
    # so the next boot rejects the un-confirmed FRONT and falls back to golden (the anti-brick
    # / rollback path). status().trial is only true on a freshly-installed trial boot, so the
    # golden boot that DOES the install is unaffected either way.
    # Starting run() is normally unconditional, but a TRIAL boot under "no_confirm" must not poll:
    # install() REBOOTS on success, so a concurrent re-install pre-empts the app's reset and lands a
    # FRESH trial. boot.py then treats it as a first try instead of rejecting an already-tried one,
    # and the scenario spins forever re-installing (12 cycles, no rejection, observed on the H7 Plus
    # -- the WINC's slower install cycle loses that race that the faster boards happen to win). The
    # GOLDEN boot still starts run() and performs the install, so install.armed and every run.*
    # marker the scenario expects are witnessed exactly as before; only the trial boot goes quiet,
    # which is what makes the rejection deterministic instead of a coin flip.
    # recover=_bring_up: after 3 consecutive failed cycles run() rebuilds the network rather than
    # retrying a stack that may be WEDGED. This is not theoretical on the bench -- the H7 Plus's
    # ATWINC1500 reaches a state where every check-in fails `OSError(22)` (EINVAL) forever, alive and
    # polling, never recovering, which is what `reinstall` was failing on. _bring_up CONSTRUCTS a new
    # network.WINC(), and that path hard-resets the chip (winc_init -> nm_bsp_reset), so re-using the
    # same bring-up the app booted with is what clears it. Wiring it here means the fleet actually
    # EXERCISES the hook the generated main.py ships with, instead of shipping it untested.
    start_run = "    asyncio.create_task(openmv_ota.run(%r, ca=%r, poll_after_s=5, recover=_bring_up))\n" % (
        CFG["server"], CFG["ca_board"])
    if app == "wdt_recover":
        # run() at a CLOSED port on the bench host: every check-in is refused fast, so the failure
        # streak (and with it recover=_bring_up) arrives within a few polls. See watchdog_recover.
        dead = CFG["server"].rsplit(":", 1)[0] + ":9"
        start_run = "    asyncio.create_task(openmv_ota.run(%r, ca=%r, poll_after_s=5, recover=_bring_up))\n" % (
            dead, CFG["ca_board"])
    if app == "no_confirm":
        start_run = ("    if not openmv_ota.status().get('trial'):\n"
                     "        asyncio.create_task(openmv_ota.run(%r, ca=%r, poll_after_s=5, recover=_bring_up))\n" % (
                         CFG["server"], CFG["ca_board"]))
        trial_policy = (
            "    st = openmv_ota.status()\n"
            "    if st.get('trial'):\n"
            "        _blog.warning('app: trial NOT confirming (rollback scenario); reset in 15s')\n"
            "        await asyncio.sleep(15)\n"
            "        import machine\n"
            "        machine.reset()\n"
            "    while True:\n"
            "        await asyncio.sleep(2)\n"
        )
    elif app in ("wdt", "wdt_recover"):
        # POSITIVE watchdog test: arm the WWDG once PAST the (slow) network bring-up, then feed on a
        # tight cadence (~20 ms << the 100 ms window) while confirming the trial. Proves an ENABLED
        # watchdog SURVIVES a real OTA cycle -- the install's ranged erase feeds per block, run() feeds
        # per poll, and this loop feeds per iteration, so nothing outruns the window and it never
        # spuriously resets. `armed=True` witnesses that ENABLED took effect (start() really armed it).
        trial_policy = (
            "    import openmv_wdt\n"
            "    openmv_wdt.start()\n"
            "    _blog.info('app: wdt armed=%r' % (openmv_wdt._wdt is not None))\n"
            "    confirmed = False\n"
            "    while True:\n"
            "        openmv_wdt.feed()\n"
            "        if not confirmed:\n"
            "            confirmed = True\n"
            "            openmv_ota.confirm()\n"
            "        await asyncio.sleep_ms(20)\n"
        )
    elif app == "stub_wdt":
        # The boot stub's watchdog: nothing to start, openmv_wdt.feed() reloads it. `running=True`
        # witnesses that the firmware took over the watchdog the stub armed.
        trial_policy = (
            "    import openmv_wdt\n"
            "    _blog.info('app: stub wdt running=%r' % openmv_wdt.stub_running())\n"
            "    confirmed = False\n"
            "    while True:\n"
            "        openmv_wdt.feed()\n"
            "        if not confirmed:\n"
            "            confirmed = True\n"
            "            openmv_ota.confirm()\n"
            "        await asyncio.sleep_ms(100)\n"
        )
    elif app == "wdt_bite":
        # NEGATIVE watchdog test: prove the WWDG actually BITES when feeding stops. Arm + feed ~1 s
        # (steady feeding demonstrably works), then STOP -> the window expires and the board resets.
        # On the next boot a watchdog reset cause (openmv_wdt.reset_cause(): on the Arduino boards,
        # whose chip loses its flags, the library's mark) proves it bit; recover by feeding normally
        # so it's a SINGLE bite, not a loop. (machine.reset() cleared the WWDG per §6.3, so boot ran
        # unwatched.) The app's own note, set UNARMED before the test, is what says this boot follows
        # ITS bite: on the Arduino boards the harness's hard reset of an armed app reads as a bite
        # too, and taken alone that skipped the test.
        trial_policy = (
            "    import openmv_backup, openmv_wdt, time\n"
            "    if openmv_wdt.reset_cause() == 3 and openmv_backup.get('hil_bite'):\n"
            "        openmv_backup.delete('hil_bite')\n"
            "        openmv_wdt.start()\n"
            "        _blog.warning('app: wdt BIT (reset_cause=WDT); recovered, feeding')\n"
            "        while True:\n"
            "            openmv_wdt.feed()\n"
            "            await asyncio.sleep_ms(20)\n"
            "    openmv_backup.set('hil_bite', True)\n"
            "    openmv_wdt.start()\n"
            "    _blog.info('app: wdt armed=%r, feeding 1s then stopping' % (openmv_wdt._wdt is not None))\n"
            "    t0 = time.ticks_ms()\n"
            "    while time.ticks_diff(time.ticks_ms(), t0) < 1000:\n"
            "        openmv_wdt.feed()\n"
            "        await asyncio.sleep_ms(20)\n"
            "    _blog.warning('app: wdt STOP feeding -- expect a WWDG bite')\n"
            "    while True:\n"
            "        await asyncio.sleep_ms(500)\n"
        )
    elif app == "winc_sockets":
        # The WINC socket battery AS the app. No run(): its check-ins would share the module with a
        # test that fills the send buffers and starves the module on purpose, disturbing both. The
        # peer's address (winc_peer.start() on this node) is baked in via CFG["winc_peer"].
        start_run = ""
        trial_policy = _winc_sockets_policy()
    else:
        trial_policy = (
            "    confirmed = False\n"
            "    while True:\n"
            "        if not confirmed:\n"
            "            confirmed = True\n"
            "            openmv_ota.confirm()\n"
            "        await asyncio.sleep(2)\n"
        )
    # AN ARMED APP ON WI-FI STARTS WITH NO RECOVERY FILE, so its first check-in has to save the
    # network with the watchdog armed (see SCENARIOS["watchdog"]). The file a previous leg saved
    # matches, and nothing would be written: that is how the write that bit the N6 went unseen.
    forget_net = ""
    if net == "wifi" and app in ("wdt", "wdt_bite", "wdt_recover"):
        forget_net = (
            "            for _p in ('/flash/openmv-recovery.txt', '/flash/openmv-recovery.bak'):\n"
            "                try:\n"
            "                    _os.remove(_p)\n"
            "                except OSError:\n"
            "                    pass\n"
        )
    # A FRESH GOLDEN STARTS WITH NO HOLD. The hold record is the camera's own, on /flash, and a
    # flash of the golden keeps /flash: the corrupt leg's failure held the next leg's install back
    # ("install held back 594s", the Nicla's and the Portenta's watchdog legs). The first boot of
    # this run's golden drops it -- before run(), which may arm a watchdog no FAT write can be fed
    # through -- and the boots after it (the corrupt leg's fallback) keep it.
    fresh = (
        "    try:\n"
        "        import os as _os\n"
        "        try:\n"
        "            _run = open('/flash/.hil-golden').read()\n"
        "        except OSError:\n"
        "            _run = ''\n"
        "        if _run != " + repr(_GOLDEN_RUN) + ":\n"
        "            try:\n"
        "                _os.remove('/flash/openmv-ota-hold.txt')\n"
        "            except OSError:\n"
        "                pass\n"
        # ...and the record in backup memory, which a flash of the golden does not touch either
        # (it outlives every reset)
        "            try:\n"
        "                import openmv_backup as _kb\n"
        "                _kb.set_hold(b'')\n"
        "                try:\n"
        "                    _kb.set_network(None)\n"       # ...and a network a leg kept there
        "                except Exception:\n"
        "                    pass\n"
        "            except ImportError:\n"
        "                pass\n"
        + forget_net +
        "            with open('/flash/.hil-golden', 'w') as _f:\n"
        "                _f.write(" + repr(_GOLDEN_RUN) + ")\n"
        "            _os.sync()\n"
        "            _blog.info('app: a fresh golden, no hold')\n"
        "    except Exception as _e:\n"
        "        _blog.error('app: hold reset FAILED %r' % (_e,))\n"
    )
    # The app logs its OWN progress to the openmv_ota logger (-> the coverage UART at DEBUG),
    # and wraps the whole run so any crash is VISIBLE there. Without this a trial that boots
    # but faults in the app is invisible: an uncaught exception prints to the USB REPL, not
    # the UART, so a corrupt-trial hang looks identical to a silent network stall.
    # The network bring-up blocks for seconds. Under the stub's watchdog (stub_wdt) it runs in a
    # relax() region, as an app is told to: the timer ISR feeds it, bounded by RELAX_MAX_MS.
    if app == "stub_wdt":
        bring_up_call = ("    import openmv_wdt\n"
                         "    with openmv_wdt.relax():\n"
                         "        await _bring_up()\n")
    else:
        bring_up_call = "    await _bring_up()\n"
    return (
        "import asyncio\n"
        "import logging\n"
        "import sys\n"
        "import network\n"
        "import openmv_ota\n"
        "_blog = logging.getLogger('openmv_ota')\n\n\n"
        # The bring-up is a FUNCTION so run() can call it again as its recover hook -- one
        # definition of "get this device online", used at boot and after a wedge.
        "async def _bring_up():\n"
        "    " + bring_up +
        "\n\n"
        "async def main():\n"
        "    _blog.info('app: main() started')\n"
        # NAME THE APP THE BOARD IS ACTUALLY RUNNING. Every scenario's golden is version 1.0.0, so
        # verify_golden's payload check cannot tell one scenario's bench app from another's: when a
        # golden flash silently does not take, the board keeps the PREVIOUS scenario's app and the
        # run measures the wrong thing for 15 minutes. That is the whole of the N6 `watchdog_bite`
        # flakiness -- it always follows `watchdog`, whose app differs only in whether it stops
        # feeding, so the stale app looks entirely healthy while wdt.bit/wdt.stop never arrive.
        "    _blog.info('app: scenario %s')\n" % app +
        # Print the device_id on the UART so the harness never has to take the REPL to learn it.
        # Reading it over mpremote meant a Ctrl-C, and a Ctrl-C kills this app (KeyboardInterrupt is
        # a BaseException) -- the board can simply say who it is instead.
        "    _blog.info('app: device_id %s' % openmv_ota.identity().get('device_id'))\n"
        "    openmv_ota.sync()  # apply bundled coprocessor resources early (no-op if none)\n"
        + bring_up_call +
        # Seal and open a record with this board's keys: the one device-side use of the keys the
        # harness can witness without a server -- a soft key area, an SE050 or the Giga's ATECC608,
        # and the N6's sealed record -- on every wifi/lan board, every cycle.
        # AFTER the network is up, and before run() (which may arm a 100 ms watchdog an SE050's
        # ~180 ms ECDH would trip). Sealing BEFORE the bring-up started the Nicla's radio ~0.4 s
        # later, 4.6 s after reset -- right where the USB host attaches the /flash drive and
        # reads it. The radio's firmware is DMA'd out of that same QSPI chip's memory map, and
        # the host's access takes the chip out of memory-mapped mode under the transfer: the
        # whole MCU hangs (UART silent after `sync: nothing bundled`, USB dead, the core past
        # halting). Fleet: 4 of 50 Nicla scenarios, none in the 140 before the seal went in.
        # Bench, 80 pin-reset boots each: 6 hangs with the seal first, 0 with micropython#19752
        # in the firmware (`build firmware` carries it until openmv's fork has it).
        # The seal stays behind the bring-up all the same: it is where every signed check-in
        # already uses the keys, and the fleet should not lean on one window staying shut.
        "    try:\n"
        "        from openmv_ota import se as _se\n"
        "        _blob = _se.seal(b'bench record', aad=b'hil')\n"
        "        assert _se.unseal(_blob, aad=b'hil') == b'bench record'\n"
        "        _blog.info('app: sealed data round-trip ok')\n"
        "    except Exception as _e:\n"
        "        _blog.error('app: seal FAILED %r' % (_e,))\n"
        + fresh +
        "    _blog.info('app: network up, starting run()')\n"
        + start_run +
        trial_policy + "\n\n"
        "try:\n"
        "    import openmv_wdt as _w\n"
        "    _blog.info('app: booting %s reset_cause=%d' % (openmv_ota.status().get('version'), _w.reset_cause()))\n"
        # A marker of its own for a watchdog reset (3 = machine.WDT_RESET), so a scenario can FORBID
        # one: the `watchdog` leg used to pass straight through a bite that landed after confirm.
        # openmv_wdt.reset_cause(), not machine's: the Arduino boards' chip loses its reset flags,
        # and only the library's mark says a bite there (machine's read 0 on every boot).
        "    if _w.reset_cause() == 3:\n"
        "        _blog.warning('app: woke from a watchdog reset')\n"
        "    asyncio.run(main())\n"
        # BaseException, not Exception: a KeyboardInterrupt is NOT an Exception, and every mpremote
        # the harness runs delivers one (Ctrl-C is how it takes the REPL). Caught only as Exception,
        # that killed the app SILENTLY -- the UART simply stopped mid-boot with no reboot and no
        # traceback, which reads like a hung board or a bad image and cost hours to tell apart from
        # one. Logging it makes the harness's own footprint visible in the board's account.
        "except BaseException as e:\n"
        "    _blog.error('app: CRASHED %r' % (e,))\n"
        "    sys.print_exception(e)\n"
        # THEN STALL. A KeyboardInterrupt tends to re-fire the moment the app restarts, so the app
        # dies -> restarts -> dies again as fast as the board can boot. Measured: ~30 copies of the
        # crash line inside a SINGLE uart line, drowning the marker stream every scenario depends on
        # and turning one stray Ctrl-C into a board that looks permanently broken. The sleep bounds
        # that to one line every few seconds, so the log stays readable and the markers survive.
        # FEED WHILE STALLING. The stall is mine, and a stall with an ARMED watchdog would itself
        # provoke a bite -- turning a stray Ctrl-C into a spurious reset and breaking the very
        # scenarios that test the watchdog. Feed on the same cadence the app does, so the pause
        # bounds the log rate without changing what the watchdog sees. No watchdog module (or none
        # armed) -> a plain sleep.
        "    import time as _t\n"
        "    try:\n"
        "        import openmv_wdt as _w\n"
        "        for _ in range(250):\n"
        "            _w.feed()\n"
        "            _t.sleep_ms(20)\n"
        "    except Exception:\n"
        "        _t.sleep(5)\n"
    )


# ---------------------------------------------------------------------------
# Phases
# ---------------------------------------------------------------------------
def _ver(v):
    return tuple(int(x) for x in v.split("."))


def set_version(v):
    p = CFG["project"] + "/app/settings.json"
    d = json.load(open(p))
    d["app_version"] = v
    # The project's BUILD-time rollback floor can't exceed the version being built, so a
    # bad_version publish (0.9.0) needs it lowered. This is only the build's sanity gate -- the
    # DEVICE's own floor (baked into the flashed golden's BACK slot) is what a bad_version run
    # actually tests, and that stays at 1.0.0, so the device still rejects the 0.9.0 offer.
    floor = d.get("rollback_floor", "1.0.0")
    d["rollback_floor"] = v if _ver(v) < _ver(floor) else floor
    json.dump(d, open(p, "w"), indent=2)


def set_secure_boot(board, forced):
    """Build the board's stub as on a chip with a secure boot key (``[ota].secure_boot =
    "always"``), or put the project back and build the stub the fuses decide for. Only the
    stub differs; the firmware build it rides in is incremental."""
    path = CFG["project"] + "/openmv-ota.toml"
    text = open(path).read()
    line = 'secure_boot = "always"\n'
    text = text.replace(line, "")
    if forced:
        if text.count("[ota]\n") != 1:
            raise RuntimeError("%s: no single [ota] table to set secure_boot in" % path)
        text = text.replace("[ota]\n", "[ota]\n" + line)
    open(path, "w").write(text)
    log("build: firmware, stub %s" % ("forced to its secure boot path" if forced else "as the fuses say"))
    _forget_firmware_key()         # what is built now is not what the next golden would build
    # The stub's bench UART, as prepare() sets it for every other build of this project: with
    # no slot that verifies there is no trailer to take a UART from, and the stub is silent.
    penv = dict(os.environ, PATH=CFG["sdk"] + "/make:" + os.environ["PATH"],
                STUB_DEBUG_UART=str(BOARDS[board]["cov_uart"]))
    subprocess.run([ota("openmv-ota"), "build", "firmware", CFG["project"], "-b", board,
                    "--allow-dev-key"], env=penv, check=True, timeout=900)


def flash_golden_in_bootloader(board):
    """The golden flash for a camera that is stopped in its stub: no USB console to ask for
    the bootloader, so the bootloader's own DFU window is caught on a reset -- what a camera
    in the field gets. Falls back to the usual golden flash, with all its recoveries."""
    global _FLASH_MARK
    _FLASH_MARK = len(_CAP.raw) if _CAP is not None else 0
    argv = [ota("openmv-ota"), "flash", "factory", CFG["project"], "-b", board,
            "--sdk-home", CFG["sdk"], "--dfu-util", CFG["dfu"], "--mpremote", ota("mpremote"),
            *_register_args(), "--in-bootloader"]
    log("flash factory -> %s (stopped in its stub -- via the bootloader's DFU window)" % board)
    rc, out = dfu_reset_catch(board, argv, timeout=NOCDC_FLASH_TIMEOUT)
    if rc != 0:
        _log_cli_tail(rc, out)
        flash_golden(board)


def _vendor_device(dev, project):
    """Refresh the project's device/ modules from the checkout: the ones `project new` gives a
    project (the log and the watchdog), and no others.

    Every other module the firmware freezes is the tool's own, and the build takes it from the
    package (this checkout) at opt=3, with no line numbers. A copy of one in device/ is frozen
    as the project's code instead, line numbers and all: the fleet once copied every module
    there, and its firmware carried ~720 bytes of recovery, the settings parser and the clock
    that no customer's does. The OpenMV Cam H7, with ~700 bytes spare in a customer's
    firmware, overflowed in the fleet's (2026-12-22). Copies earlier runs left are removed."""
    from openmv_ota.project.project import _DEVICE_MODULES
    out = os.path.join(project, "device")
    os.makedirs(out, exist_ok=True)
    for name in sorted(os.listdir(dev)):
        if name.endswith(".py") and name not in _DEVICE_MODULES \
                and os.path.exists(os.path.join(out, name)):
            log("prepare: device/%s is the tool's, not the project's: removed" % name)
            os.remove(os.path.join(out, name))
    for name in _DEVICE_MODULES:
        shutil.copyfile(os.path.join(dev, name), os.path.join(out, name))


def prepare(board, checkout, network, app="confirm"):
    log("prepare: refresh vendored runtime + bench app")
    # The venv already has this checkout editable-installed (ci/hil/provision.sh); no pip here.
    dev = checkout + "/src/openmv_ota/build/device"
    # The project VENDORS its own copies -- the build reads those, not the package: the
    # romfs app lib (openmv_ota/openmv_cloud) AND the frozen device modules it owns
    # (openmv_log/openmv_wdt). Refresh both so the run tests the checkout.
    sh("cp -rf %s/openmv_ota/. %s/app/lib/openmv_ota/" % (dev, CFG["project"]))
    sh("cp -rf %s/openmv_cloud/. %s/app/lib/openmv_cloud/ 2>/dev/null || true" % (dev, CFG["project"]))
    sh("mkdir -p %s/app/lib/openmv_backup && cp -rf %s/openmv_backup/. %s/app/lib/openmv_backup/"
       % (CFG["project"], dev, CFG["project"]))
    _vendor_device(dev, CFG["project"])
    _enable_stub_uart(CFG["project"], board)     # a boot-stub board logs its stub on the marker UART
    if app in ("wdt", "wdt_bite", "wdt_recover"):
        # Turn the opt-in watchdog ON for this run: flip ENABLED in the project's frozen copy so the
        # built firmware arms its deep-sleep-safe WDT (openmv_wdt auto-selects: WWDG on stm32/N6,
        # the mimxrt WDOG on the RT1060 -- both 100 ms); the app then start()s + feeds it. The
        # positive `watchdog` scenario runs on both N6 and RT1060 (the RT leg additionally proves the
        # block-device write path is zero-alloc enough not to trip a GC pause past the window);
        # `watchdog_bite` runs on the N6 and the Arduino boards (it asserts openmv_wdt.reset_cause()
        # ==3 after a deliberate stop).
        wdt_py = "%s/device/openmv_wdt.py" % CFG["project"]
        sh("sed -i 's/^ENABLED = False/ENABLED = True/' " + wdt_py)
        sh("grep -q '^ENABLED = True' " + wdt_py)     # fail LOUD if the sed didn't take (else the
        log("prepare: openmv_wdt ENABLED=True (watchdog scenario)")  # watchdog would silently no-op
    if app == "stub_wdt":
        # The release (and the golden) ask the boot stub to arm its watchdog: the build reads
        # STUB_TIMEOUT_MS from this frozen copy into every trailer it signs.
        wdt_py = "%s/device/openmv_wdt.py" % CFG["project"]
        sh("sed -i 's/^STUB_TIMEOUT_MS = 0$/STUB_TIMEOUT_MS = %d/' %s" % (STUB_WDT_TIMEOUT_MS, wdt_py))
        sh("grep -q '^STUB_TIMEOUT_MS = %d$' %s" % (STUB_WDT_TIMEOUT_MS, wdt_py))   # fail LOUD
        log("prepare: openmv_wdt STUB_TIMEOUT_MS=%d (stub_wdt scenario)" % STUB_WDT_TIMEOUT_MS)
    open(CFG["project"] + "/app/main.py", "w").write(bench_main_py(board, network, app))
    global _COPROC_NONCE
    _COPROC_NONCE = write_coproc_payload(CFG["project"], board)   # None off the coprocessor boards
    # BAKE THE COVERAGE-UART FILE INTO THE ROMFS, so seeing the board never depends on the CDC.
    # THE HARNESS DOES NOT WRITE /flash AT ALL. Written there over the REPL it needs a working
    # CDC -- and a scenario whose app ARMS THE WATCHDOG makes that impossible: every REPL touch
    # kills the app, the feed stops, the watchdog
    # bites, and the board reboots into the same armed app. So the leg that follows `watchdog` or
    # `watchdog_bite` can never receive it, logs to USB instead, and the harness reports a dead
    # board that is in fact perfectly healthy (measured: N6 wifi failed exactly this way right
    # after a watchdog_bite leg, while the leg before it passed). Baked into golden it is simply
    # there on the first boot, with nothing to negotiate. openmv_log searches /rom too.
    open(CFG["project"] + "/app/.hilcov_uart", "w").write(str(BOARDS[board]["cov_uart"]))
    # BAKE THE CA INTO THE ROMFS TOO, for the same reason and a stronger one: run() cannot even
    # check in without it, so a /flash it happens to be missing from is an un-updatable board.
    if os.path.exists(CFG["ca_node"]):
        open(CFG["project"] + "/app/" + CFG["ca_board"].rsplit("/", 1)[1], "wb").write(
            open(CFG["ca_node"], "rb").read())
    # A prior scenario may have left the AE3 stuck in DFU (no CDC); recover BEFORE the first
    # device op below, since these run ahead of flash_golden's own _ensure_cdc.
    _ensure_cdc(board, allow_erase=True)   # pre-flash: a golden follows, so an erase (RT1060) is safe
    # NOTHING IS WRITTEN TO /flash. Both bench files are baked into the romfs above, so there is
    # no CDC write to defer, no REPL to take, and nothing to re-deliver after the golden flash.


# What the project's last `build firmware` was built from, kept beside its outputs. A leg builds
# its golden once per scenario (each scenario is its own process), and in most of them only the
# app changes: rebuilding the same firmware was a third of an N6 leg (19 builds, 65 of 188 min).
# The project outlives the leg, so the key covers everything a later run could change as well.
_FIRMWARE_KEY = ".hil-firmware-key"
# What `build firmware` never reads: the app and the coprocessor app (rewritten per scenario:
# the bench main.py, the version, the coprocessor nonce), the build's own outputs, and the
# project's history and ledger (.openmv-ota/: every factory-romfs build and every flash writes
# them, so with them in the key no golden was ever reused).
_NOT_FIRMWARE_INPUTS = ("app", "app-coprocessor", "build", ".openmv-ota")


def _firmware_key_path():
    return os.path.join(CFG["project"], "build", _FIRMWARE_KEY)


def _forget_firmware_key():
    try:
        os.unlink(_firmware_key_path())
    except FileNotFoundError:
        pass


def _tree_files(root, skip=()):
    """``(relative path, path)`` of every file under ``root``, sorted, leaving out caches, .git
    and the top-level directories named in ``skip``."""
    for dirpath, dirs, names in os.walk(root):
        top = os.path.normpath(dirpath) == os.path.normpath(root)
        dirs[:] = sorted(d for d in dirs
                         if d not in ("__pycache__", ".git") and not (top and d in skip))
        for n in sorted(names):
            path = os.path.join(dirpath, n)
            if os.path.isfile(path):
                yield os.path.relpath(path, root), path


def _firmware_key(board):
    """A digest of everything `build firmware` reads for ``board``: the project but for
    _NOT_FIRMWARE_INPUTS, the openmv_ota package doing the build (its carried fixes and stub
    sources included), the firmware tree (commit, submodule commits, anything on top of them)
    and the SDK. None when the firmware tree cannot be read: the build then runs, and says why."""
    import openmv_ota
    from openmv_ota.project import load_project
    h = hashlib.sha256(("%s\0%s\0" % (board, CFG["sdk"])).encode())
    for tag, root, skip in (("project", CFG["project"], _NOT_FIRMWARE_INPUTS),
                            ("package", os.path.dirname(openmv_ota.__file__), ())):
        for rel, path in _tree_files(root, skip):
            with open(path, "rb") as f:
                h.update(("%s:%s\0" % (tag, rel)).encode() + hashlib.sha256(f.read()).digest())
    try:
        repo = str(load_project(CFG["project"]).firmware_path)
        for argv in (["rev-parse", "HEAD"], ["submodule", "status", "--recursive"],
                     ["status", "--porcelain", "--untracked-files=all"],
                     ["diff", "HEAD", "--binary"]):
            h.update(subprocess.run(["git", "-C", repo] + argv, capture_output=True,
                                    check=True, timeout=300).stdout + b"\0")
    except Exception as e:                    # any doubt means build it
        log("build: no firmware key (%s) -- building the firmware" % e)
        return None
    return h.hexdigest()


def build_golden(board):
    log("build: firmware + factory-romfs (golden 1.0.0)")
    set_version("1.0.0")
    penv = dict(os.environ, PATH=CFG["sdk"] + "/make:" + os.environ["PATH"])

    def build(step):
        extra = ["--allow-dev-key"] + (["--no-account"] if step == "factory-romfs" else [])
        subprocess.run([ota("openmv-ota"), "build", step, CFG["project"], "-b", board] + extra,
                       env=penv, check=True, timeout=900)

    key = _firmware_key(board)
    try:
        with open(_firmware_key_path()) as f:
            last = f.read().strip()
    except OSError:
        last = None
    if key is not None and key == last:
        log("build: firmware unchanged since the last golden (%s) -- reusing it" % key[:12])
        try:
            build("factory-romfs")
            return
        except subprocess.CalledProcessError:
            log("build: factory-romfs refused the firmware it was handed -- building it again")
    _forget_firmware_key()          # a build that fails part way leaves nothing to reuse
    build("firmware")
    if key is not None:
        with open(_firmware_key_path(), "w") as f:
            f.write(key + "\n")
    build("factory-romfs")


# The booted slot is found by its trailer, which is stored in the clear on every board: the
# camera prints both slots' trailer blocks and the harness looks for the published update's.
_READ_TRAILERS = (
    "import vfs, binascii\n"
    "m = vfs.rom_ioctl(2, 0)\n"
    "n = len(m) // 2\n"
    "for s in (0, 1):\n"
    "    print('TRAILER', s, n, binascii.hexlify(bytes(m[(s + 1) * n - 4096:(s + 1) * n])).decode())\n"
)
_ERASE_BLOCK = (
    "import vfs\n"
    "print('ERASED', vfs.rom_ioctl(3, 0, %d, 4096))\n"
    "vfs.rom_ioctl(5, 0)\n"
)


def _booted_update_slot(board):
    """``(slot index, slot size, trailer)`` of the slot that holds the published update -- the
    slot a camera that took it is running from -- read off the camera's own trailers."""
    images = _slot_images(board)
    if not images:
        raise RuntimeError("no published update in build/: nothing says which slot is booted")
    update = images[0]
    rc, out = device_exec(_READ_TRAILERS, timeout=60, check=False)
    for line in (out or "").splitlines():
        parts = line.split()
        if len(parts) != 4 or parts[0] != "TRAILER":
            continue
        index, slot = int(parts[1]), int(parts[2])
        if bytes.fromhex(parts[3]) == update[slot - 4096:slot]:
            return index, slot, update[slot - 4096:slot]
    raise RuntimeError("neither slot holds the published update (rc=%d): %s"
                       % (rc, (out or "")[-300:]))


def _erase_slot_block(at, what):
    rc, out = device_exec(_ERASE_BLOCK % at, timeout=60, check=False)
    if "ERASED" not in (out or ""):
        raise RuntimeError("could not erase a block of the %s (rc=%d): %s"
                           % (what, rc, (out or "")[-300:]))


def damage_booted_blob(board):
    """Erase one block in the middle of the firmware blob of the slot that holds the published
    update -- the slot a camera that took it is running from. Done from the camera, so it works
    on a ciphered slot: the stored bytes change, and what the stub reads through the cipher no
    longer hashes to what the trailer names. The trailer and the image (what the slot is
    verified by before an install is tried) are untouched. Returns (slot index, offset)."""
    from openmv_ota.ota.trailer import parse_trailer
    index, slot, trailer = _booted_update_slot(board)
    blob = parse_trailer(trailer).components[0]
    at = (blob.offset + blob.size // 2) & ~0xFFFF        # a whole erase block inside the blob
    if at < blob.offset or at + 65536 > blob.offset + blob.size:
        raise RuntimeError("the firmware blob (0x%x + %d) is too small to damage safely"
                           % (blob.offset, blob.size))
    _erase_slot_block(index * slot + at, "blob")
    log("corrupt: a block of slot %s's firmware blob (at 0x%x) erased, from the camera"
        % ("AB"[index], at))
    return index, at


def damage_booted_body(board):
    """Erase the first block of the slot that holds the published update -- the start of its
    app body, the ROMFS image boot.py mounts -- from the camera, then reset it. The trailer and
    the firmware blob are untouched (an erase block larger than the body may take the start
    of the blob too, which changes nothing: the slot is refused for its body first). What an
    install a reset cut short mid-erase leaves. Returns the slot index."""
    index, slot, _trailer = _booted_update_slot(board)
    _erase_slot_block(index * slot, "app body")
    log("corrupt: the first block of slot %s's app body erased, from the camera" % "AB"[index])
    device_exec("import machine; machine.reset()", timeout=20, check=False)
    return index


def corrupt_firmware_area(board, blob=False):
    """Damage the installed firmware from outside, leaving its install record alone: garbage
    over the first block of the firmware area, written through the bootloader. A DFU download
    starts at the partition's start, so the stub's own sector is rewritten as it is; the
    bootloader erases only what it writes, and the record lives in the partition's last block.
    The reset that ends the download boots the stub onto a record that names what is installed
    and an area that no longer hashes to it.

    ``blob``: first damage the booted slot's firmware blob from the camera (see
    damage_booted_blob), so the copy the stub would repair from is no good either."""
    from openmv_ota.flash.targets import flash_config
    from openmv_ota.romfs.boards import get_board
    cfg, layout = flash_config(board), get_board(board).stub
    with open(os.path.join(CFG["project"], "build", "%s-stub.bin" % board), "rb") as f:
        stub = f.read()
    start = layout.firmware_dest - layout.origin
    d = tempfile.mkdtemp(prefix="fw-corrupt-")
    steps = []                                       # (alt, file): the last one leaves DFU
    if blob:
        damage_booted_blob(board)
    path = os.path.join(d, "stub-and-garbage.bin")
    with open(path, "wb") as f:
        f.write(stub + b"\xff" * (start - len(stub)) + os.urandom(64 * 1024))
    steps.append((cfg.alt_of("firmware"), path))
    log("corrupt: garbage over the first block of %s's firmware area, through the bootloader" % board)
    try:
        device_exec("import machine; machine.bootloader()", timeout=20, check=False)
        for i, (alt, path) in enumerate(steps):
            argv = [CFG["dfu"], "-w", "-d", "," + cfg.usb, "-a", str(alt)]
            argv += (["--reset"] if i == len(steps) - 1 else []) + ["-D", path]
            rc, out = sh(argv, timeout=CDC_FLASH_TIMEOUT, check=False, quiet=True)
            if rc != 0 and i == 0:
                log("corrupt: the CDC route failed (rc=%d) -- through the bootloader's DFU window" % rc)
                rc, out = dfu_reset_catch(board, argv, timeout=NOCDC_FLASH_TIMEOUT)
            if rc != 0:
                raise RuntimeError("could not damage the board (rc=%d): %s" % (rc, (out or "")[-300:]))
    finally:
        shutil.rmtree(d, ignore_errors=True)


def check_at_rest(board):
    """ENCRYPTION AT REST, CHECKED FROM OUTSIDE THE CHIP: read the board's FIRMWARE partition
    back through its bootloader and require ciphertext. ``(ok, report)``.

    A board whose stub keeps the firmware area encrypted deciphers it as it runs, so nothing
    the running camera says can show what its flash chip holds. The bootloader can: it runs
    before the stub, with the cipher engine off, so a DFU upload of the partition returns the
    stored bytes. They are judged against the build (at_rest.judge): the stub's sector is the
    stub, no firmware block is stored as built, the stored firmware has the entropy of
    ciphertext, and nothing else is left in the area.

    Run after a scenario is scored: entering DFU over the CDC stops the app, and the upload
    leaves DFU with a reset. With the CDC gone it catches the bootloader's DFU window."""
    import at_rest
    from openmv_ota.romfs.boards import firmware_image_name, get_board
    layout = get_board(board).stub
    build = os.path.join(CFG["project"], "build")
    problems, report = [], {}
    if layout.encrypted:
        # (Not the AE3: its firmware is in the chip's own MRAM, in the clear by design.)
        with open(os.path.join(build, "%s-stub.bin" % board), "rb") as f:
            stub = f.read()
        with open(os.path.join(build, firmware_image_name(board)), "rb") as f:
            firmware = f.read()
        log("at rest: reading %s's firmware partition back through the bootloader" % board)
        dump, why = _read_back(board, "firmware")
        if dump is None:
            return False, {"problems": [why]}
        start = layout.firmware_dest - layout.origin
        problems, numbers = at_rest.judge(dump, stub, firmware, start, start + layout.firmware_max)
        report = dict(numbers, problems=problems)
        if numbers:
            log("at rest: stub %s; %d of %d firmware blocks stored as built, %d build samples "
                "found, %.3f bits/byte, %d bytes not blank after it"
                % ("as built" if numbers["stub_ok"] else "NOT this build's", numbers["same"],
                   numbers["blocks"], numbers["found"], numbers["entropy"], numbers["stale"]))
    # The ROMFS slots too, where the build has the plaintext of what they should hold: the
    # update the scenario installed (slot A, the slot the installer wrote) and the factory
    # image the stub converted (slot B). Matched by trailer, so the order is not assumed.
    images = _slot_images(board)
    if images:
        log("at rest: reading %s's romfs partition back through the bootloader" % board)
        slots, why = _read_back(board, "romfs")
        if slots is None:
            problems.append(why)
        else:
            slot_size = len(images[-1]) // 2            # the factory image: both slots
            more, numbers = at_rest.judge_slots(slots, slot_size, [images[0], images[-1][:slot_size]])
            problems += more
            report["slots"] = numbers.get("slots", [])
            for n in report["slots"]:
                if "blocks" in n:
                    log("at rest: slot %s: %d of %d blocks stored as built, %d image samples found, "
                        "%.3f bits/byte, %d bytes not blank before its status sector"
                        % (n["slot"], n["same"], n["blocks"], n["found"], n["entropy"], n["stale"]))
    else:
        log("at rest: no slot images in build/ -- the romfs partition is not checked")
    report["problems"] = problems
    for why in problems:
        log("at rest: NOT ENCRYPTED -- " + why)
    return not problems, report


def _slot_images(board):
    """The plaintext slot images the build has for an encrypting board's at-rest check:
    ``[<board>-ota.img.gz (decompressed), <board>-factory-romfs.img]`` -- the update as the
    device flashed it, and both factory slots -- or [] when either is missing (a run that never
    published)."""
    import gzip
    from openmv_ota.flash.targets import flash_config
    cfg = flash_config(board)
    build = os.path.join(CFG["project"], "build")
    update = os.path.join(build, "%s-ota.img.gz" % board)
    factory = os.path.join(build, "%s-%s" % (board, cfg.filename("romfs", "factory-romfs.img")))
    if not (os.path.exists(update) and os.path.exists(factory)):
        return []
    with gzip.open(update, "rb") as f:
        image = f.read()
    with open(factory, "rb") as f:
        return [image, f.read()]


def _read_back(board, part):
    """One partition (``firmware`` or ``romfs``) as the flash part stores it, read through the
    board's bootloader: ``(bytes, None)``, or ``(None, why)``. A DFU upload, or on the RT1062
    (no DFU) ``openmv-ota flash read`` through its resident bootloader."""
    from openmv_ota.flash.targets import flash_config
    name = "%s-partition.bin" % part
    if BOARDS[board]["flash"] != "blhost_imx":
        return _dfu_upload(board, flash_config(board).alt_of(part), name)
    d = tempfile.mkdtemp(prefix="at-rest-")
    path = os.path.join(d, name)
    try:
        rc, out = sh([ota("openmv-ota"), "flash", "read", CFG["project"], "-b", board,
                      "--part", part, "--sdk-home", CFG["sdk"], "--mpremote", ota("mpremote"),
                      "--to", path], timeout=CDC_FLASH_TIMEOUT, check=False)
        if rc != 0 or not os.path.exists(path):
            return None, "the read-back did not happen (%s, rc=%d): %s" % (part, rc, (out or "")[-200:])
        with open(path, "rb") as f:
            return f.read(), None
    finally:
        shutil.rmtree(d, ignore_errors=True)


def _dfu_upload(board, alt, name):
    """One partition read back through the bootloader: ``(bytes, None)``, or ``(None, why)``.
    Enters DFU over the CDC (the app stops), uploads the alt, and the upload's reset leaves DFU;
    with the CDC gone it catches the bootloader's DFU window instead."""
    from openmv_ota.flash.targets import flash_config
    cfg = flash_config(board)
    d = tempfile.mkdtemp(prefix="at-rest-")
    path = os.path.join(d, name)                             # dfu-util refuses an existing file
    argv = [CFG["dfu"], "-w", "-d", "," + cfg.usb, "-a", str(alt), "--reset", "-U", path]
    try:
        device_exec("import machine; machine.bootloader()", timeout=20, check=False)
        rc, out = sh(argv, timeout=CDC_FLASH_TIMEOUT, check=False, quiet=True)
        if rc != 0 or not os.path.exists(path):
            log("at rest: the CDC route failed (rc=%d) -- through the bootloader's DFU window" % rc)
            if os.path.exists(path):
                os.unlink(path)
            rc, out = dfu_reset_catch(board, argv, timeout=NOCDC_FLASH_TIMEOUT)
        if rc != 0 or not os.path.exists(path):
            return None, "the read-back did not happen (alt %s, rc=%d): %s" % (alt, rc, (out or "")[-200:])
        with open(path, "rb") as f:
            return f.read(), None
    finally:
        shutil.rmtree(d, ignore_errors=True)


def flash_golden(board, bad_romfs=False):
    fn = globals()["_flash_" + BOARDS[board]["flash"]]
    fn(board, bad_romfs) if bad_romfs else fn(board)
    # NO POST-FLASH BENCH-FILE WRITE. Both files ride in the romfs the flash just wrote, so
    # they are on the board the moment it boots -- no CDC wait, no REPL, no reset-to-re-read.


def _partial_download(out):
    """True if a dfu-util failure looks like a download that died PARTWAY, rather than one that
    never started. The distinction matters: a write that never began leaves the old firmware
    intact, while one that stopped halfway has already corrupted it -- and only the second needs
    (or is helped by) a two-stage firmware recovery."""
    text = out or ""
    return "Download" in text and ("LIBUSB_ERROR" in text or "get_status" in text)


def _log_cli_tail(rc, out, lines=25):
    """On a failed flash route, the CLI's own account of it: the error the harness raises keeps
    only its last 400 characters, and the cause is usually further up."""
    if rc == 0:
        return
    tail = [ln for ln in (out or "").replace("\r", "\n").splitlines()
            if ln.strip() and "Download\t[" not in ln and "Erase   \t[" not in ln][-lines:]
    for ln in tail:
        log("  [cli] " + ln[:240])


# Erase the first and the trailer block of both romfs slots, from the device: the partition is
# one buffer (rom_ioctl 2), each half a slot, its trailer the slot's last 4 KiB (ioctl 3 erases
# a range, 5 ends the write). Without its trailer a slot does not verify; without its first
# block the firmware finds no filesystem to mount at start-up either, which is the state the
# scenario's boot.no_prior_mount stands for. Seconds, where blanking the partition over DFU
# is minutes.
_ERASE_TRAILERS = (
    "import vfs\n"
    "n = len(vfs.rom_ioctl(2, 0)) // 2\n"
    "for s in (0, 1):\n"
    "    a = vfs.rom_ioctl(3, 0, s * n, 4096)\n"
    "    b = vfs.rom_ioctl(3, 0, (s + 1) * n - 4096, 4096)\n"
    "    print('ERASED', s, a, b)\n"
    "vfs.rom_ioctl(5, 0)\n"
)


def _brick_slots_dfu(board):
    """The no_slot brick on a DFU board with a boot stub: no slot left that verifies, and the
    firmware written over USB. Both trailers are erased from the REPL; `flash firmware` then
    downloads the stub and the firmware as built. On a board whose stub encrypts, that download
    is in the clear, so the install record cannot vouch for the area and the stub is down to
    its last resort: firmware that at least looks like firmware, booted with the cipher off."""
    if not _has_stub(board):
        raise RuntimeError("no_slot (bad_romfs) flash not implemented for %s yet" % board)
    rc, out = device_exec(_ERASE_TRAILERS, timeout=60, check=False)
    if (out or "").count("ERASED") != 2:
        raise RuntimeError("could not erase the slots' trailers (rc=%d): %s" % (rc, (out or "")[-300:]))
    argv = [ota("openmv-ota"), "flash", "firmware", CFG["project"], "-b", board,
            "--sdk-home", CFG["sdk"], "--dfu-util", CFG["dfu"], "--mpremote", ota("mpremote")]
    log("brick: both slots' trailers erased; flash firmware -> %s (openmv-ota, DFU -w)" % board)
    rc, out = sh(argv, timeout=CDC_FLASH_TIMEOUT, check=False)
    _log_cli_tail(rc, out)
    if rc != 0:
        rc, out = dfu_reset_catch(board, argv + ["--in-bootloader"], timeout=NOCDC_FLASH_TIMEOUT)
    if rc != 0:
        raise RuntimeError("flash firmware failed on both routes rc=%d: %s" % (rc, (out or "")[-400:]))


def _flash_dfu_cli(board, bad_romfs=False):
    """Golden flash for the DFU boards (N6, AE3) via the openmv-ota CLI's `flash factory` -- the SAME
    tooling users ship with (and the recipe the OpenMV IDE uses). It enters DFU with
    machine.bootloader() and writes every partition with `dfu-util -w` (wait-for-device): the N6 is
    firmware (alt 1) + main romfs (alt 3, --reset); the AE3 adds the HE-core firmware (alt 2) and the
    coprocessor romfs (alt 3). `-w` is the bit a hand-rolled dfu-util kept dropping -- without it
    dfu-util races the board's slow re-enumeration after machine.bootloader() and fails as 'No DFU
    capable USB device available' or a write timing out at 0 bytes (which read as a bricked board).

    Writing the AE3 coprocessor partition also makes the runtime sync() find it matching the bundle
    and SKIP -- so only the coproc scenario (which dirties it first) exercises the MRAM write. J-Link
    stays ONLY for _ensure_cdc recovery (an SWD nRST pulse revives a board wedged off USB, which the
    CLI's DFU path -- needing a live CDC to enter the bootloader -- can't reach); it never flashes."""
    # Mark where THIS golden's account of itself begins, so verify can tell a fresh mount
    # from the one it replaced (see verify_golden_uart).
    global _FLASH_MARK
    _FLASH_MARK = len(_CAP.raw) if _CAP is not None else 0
    if bad_romfs:
        return _brick_slots_dfu(board)
    _ensure_cdc(board, allow_erase=True)   # pre-flash: safe to erase; the flash below reprovisions
    argv = [ota("openmv-ota"), "flash", "factory", CFG["project"], "-b", board,
            "--sdk-home", CFG["sdk"], "--dfu-util", CFG["dfu"], "--mpremote", ota("mpremote"),
            *_register_args()]
    if _cdc_responsive():
        # BOUNDED, AND WITH A FALLBACK. `_cdc_responsive()` answers "did the port reply once", which
        # a board RESET-LOOPING at ~1 Hz does -- it is alive for most of every second. So this route
        # gets chosen for a board that cannot hold a REPL long enough to run machine.bootloader(),
        # and at 1500s that is a 25-minute hang that fails the leg and leaves the board no better.
        # Measured on the AE3 four times: the loop is its own cause (an armed watchdog bites, the
        # board reboots into the same armed app), so waiting longer never helps.
        #
        # A real flash on these boards takes ~1-2 minutes, so bound it and fall back to the
        # reset-catch, which does not need a REPL at all: it is the same DFU window, caught by
        # pulsing nRST while dfu-util is already waiting on -w. Entering DFU cannot be done as a
        # SEQUENCE against a looping board -- the two have to overlap.
        log("flash factory -> %s (openmv-ota, DFU -w)" % board)
        rc, out = sh(argv, timeout=CDC_FLASH_TIMEOUT, check=False)
        _log_cli_tail(rc, out)
        if rc != 0 and jlink_reset_pulse(board):
            # A board that has run its app for a while can stop taking input on its CDC (and an
            # armed watchdog resets it the moment Ctrl-C lands), so the CLI's interrupt never gets
            # through. Just after a reset it does: the port takes writes and the app has not armed
            # its watchdog yet. So reset it over SWD and go again AT ONCE -- the CLI follows the
            # camera through its boot and interrupts it there.
            log("flash: %s CDC route failed (rc=%d) -- reset over SWD, retrying as it boots"
                % (board, rc))
            rc, out = sh(argv, timeout=CDC_FLASH_TIMEOUT, check=False)
            _log_cli_tail(rc, out)
        if rc != 0:
            log("flash: %s CDC route failed (rc=%d) -- retrying through the bootloader DFU window"
                % (board, rc))
            rc, out = dfu_reset_catch(board, argv + ["--in-bootloader"], timeout=NOCDC_FLASH_TIMEOUT)
            if rc != 0 and _partial_download(out) and recover_firmware(board):
                rc, out = dfu_reset_catch(board, argv + ["--in-bootloader"], timeout=NOCDC_FLASH_TIMEOUT)
            if rc != 0:
                _log_cli_tail(rc, out)
                raise RuntimeError("flash factory failed on both routes rc=%d: %s" % (rc, out[-400:]))
    else:
        # No CDC, so machine.bootloader() cannot be used to enter DFU -- the state _ensure_cdc
        # leaves behind when it gives up on a board whose app holds or breaks the port. Flash
        # through the reset-catch instead: the bootloader's DFU window on every reset is the one
        # door that does not need the port we don't have.
        log("flash factory -> %s (no CDC -- via bootloader DFU window)" % board)
        if _board_absent() and ykush_power_cycle(board):
            _await_boot(board, budget=90)    # a board off USB has no DFU window to catch
        rc, out = dfu_reset_catch(board, argv + ["--in-bootloader"], timeout=NOCDC_FLASH_TIMEOUT)
        if rc != 0 and _partial_download(out):
            # A download that died PARTWAY has left the firmware invalid, and that is
            # self-perpetuating: an invalid image means the bootloader keeps handing over, crashing
            # and coming back, so the DFU window stays short and the NEXT attempt dies at the same
            # place. Measured on the N6 -- 32%, then 36%, then 32% again across three runs, each
            # attempt leaving the board worse than it found it. Break the cycle the way it is broken
            # by hand: invalidate the firmware with a tiny write so the bootloader parks in DFU,
            # write the real image, THEN retry the flash that failed.
            log("flash: %s download died partway -- firmware is now invalid; two-stage recovery"
                % board)
            if recover_firmware(board):
                rc, out = dfu_reset_catch(board, argv + ["--in-bootloader"], timeout=NOCDC_FLASH_TIMEOUT)
        if rc != 0:
            _log_cli_tail(rc, out)
            raise RuntimeError("flash factory (no-CDC path) failed rc=%d: %s" % (rc, out[-400:]))
    time.sleep(15)                           # Alif/STM32N6 take a beat to boot + re-enumerate
    # A stub board's first boot after a factory flash is its longest: the stub installs the
    # firmware from the slot (and, where it keeps the slots encrypted, first copies the factory
    # slot through the cipher and erases the clear one -- about 45 s on the N6), with the board
    # off USB the whole time. Probing the CDC then reads as a board that vanished, and the probe's
    # power cycle cuts the stub off mid-work. Watch the UART for the firmware's own boot first;
    # a board that never gets there falls through to the probe as before.
    #
    # The flash command can return after that boot: on the OPENMV4P and the AE3 it does on every
    # flash, and a wait that counted from here then spent its whole 180 s (13 times a run on the
    # 4P). So count from the flash's mark, and take the first boot after the stub's first line:
    # the old firmware's soft reboots while the CLI drives it into DFU print no stub line, and
    # every stub boot prints its version, whether it installs the slot, converts a slot written
    # in the clear, or finds its record matching (the AE3's last flash of a leg: no install line,
    # and a wait keyed on one spent its 180 s).
    if _has_stub(board) and _CAP is not None and not _await_boot(
            board, budget=180, since=_FLASH_MARK, after="stub: version"):
        log("flash: %s showed no boot on its UART within 180 s of the factory flash" % board)
    _ensure_cdc(board)                       # POST-flash: allow_erase stays False -- never wipe the golden just written


def _cdc_responsive(timeout=15):
    """True if the board ANSWERS on its USB-CDC. A real liveness probe, not os.path.exists(): the
    port can exist yet be unusable (EIO / 'in use'), and it can be absent entirely.

    Tries a plain `connect` (which auto soft-resets) first, then a `resume` connect that does not.
    A board running a tight app can wedge the soft-reset raw-REPL handshake -- measured on the M7,
    `connect` failed `could not enter raw repl` deterministically while `resume` answered every
    time. Without the fallback a false 'no CDC' sends the flash down the reset-catch path, which
    that board does not present a window for, so it only failed slowly; and each failed `connect`
    reboots the board, so repeated probes storm it into exactly that wedged state. `resume` is
    non-destructive (no reboot) and still proves the REPL answers."""
    argv = [ota("mpremote"), "connect", CFG["acm"], "eval", "True"]
    rc, _ = sh(argv, timeout=timeout, check=False, quiet=True)
    if rc == 0:
        return True
    rc, _ = sh([ota("mpremote"), "resume", "connect", CFG["acm"], "eval", "True"],
               timeout=timeout, check=False, quiet=True)
    return rc == 0


def _await_cdc(board, budget=150):
    """Poll for a usable CDC for up to ``budget`` seconds; True as soon as the board answers.

    A FLAT SLEEP IS THE WRONG SHAPE HERE. Measured on the Portenta: 31.7 s from a reset to
    /dev/ttyACM0 even existing (`JLinkExe r,g` -> device node), and longer to answer mpremote. The
    old flat sleep(15) after a factory flash therefore guaranteed the probe that followed would fail
    on a perfectly HEALTHY board -- and what followed the failure was a reset, which restarted the
    32 s clock. Three retries ~11 s apart never let a single boot finish: a livelock that reads as a
    dead board. (It reads that way to the harness too -- the run failed with "golden did not mount a
    valid romfs" on a board whose golden was fine and running minutes later.)

    Waiting costs nothing when the board is healthy (it returns on the first answer) and costs only
    the budget when it isn't, so the budget is set well above the measured boot rather than near it.
    """
    deadline = time.time() + budget
    while True:
        if _cdc_responsive():
            return True
        if time.time() >= deadline:
            return False
        time.sleep(3)


def _flash_backend(board):
    """The board's flash backend from the package config ("dfu", "imx", "arduino", ...), or None."""
    try:
        from openmv_ota.flash.targets import flash_config
        return flash_config(board).backend
    except Exception:                        # not installed, or an unknown board
        return None


def _reset_pulse_script(board):
    """The J-Link commander script for jlink_reset_pulse.

    ARDUINO (MCUboot) BOARDS GET THE PIN ONLY. The `connect; r; g` that follows the pulse on the
    other boards is a SECOND reset ~200 ms after the first, and the Arduino bootloader reads two
    resets in quick succession as a double-tap: the board lands in DFU (2341:035f) instead of
    booting the app -- measured on the Nicla. Releasing nRST is enough to boot an MCUboot board
    (no halted-core case there), so the pin pulse is held a little longer and nothing follows."""
    if _flash_backend(board) == "arduino":
        return b"si SWD\nspeed 4000\nSetRESET\nSleep 300\nClrRESET\nqc\n"
    return b"si SWD\nspeed 4000\nSetRESET\nSleep 250\nClrRESET\nSleep 200\nconnect\nr\ng\nqc\n"


def jlink_reset_pulse(board, timeout=60):
    """Pulse the board's PHYSICAL nRST line via the J-Link, then connect + reset + GO (pin only
    on an Arduino board -- see _reset_pulse_script).

    The pin pulse (SetRESET/ClrRESET) needs no core connect, so it reaches a HUNG core that a
    SYSRESETREQ cannot; the follow-up `connect; r; g` actually RUNS the firmware, because the pulse
    alone can leave the core halted and never re-enumerating USB (observed on the N6). Belt (pin,
    for hung) and suspenders (connect+go, for halted-but-alive). No-op for a board with no J-Link.
    """
    if "jlink_device" not in BOARDS[board]:
        return False
    _free_jlink()                         # a stale JLinkExe blocks the probe, silently
    fd, sp = tempfile.mkstemp(suffix=".jlink", prefix="recover-")
    os.write(fd, _reset_pulse_script(board))
    os.close(fd)
    try:
        # -AutoConnect 0: do NOT attach the (possibly hung) core on launch -- the pin pulse is
        # physical and must not be gated on a core connect that would hang on a wedged board.
        sh([CFG["jlink"], "-device", BOARDS[board]["jlink_device"], "-if", "SWD",
            "-speed", "4000", "-AutoConnect", "0", "-CommanderScript", sp],
           timeout=timeout, check=False, quiet=True)
    finally:
        os.unlink(sp)
    return True


_MSC_GLOBS = ("/dev/disk/by-id/usb-MicroPy_pyboard_Flash_*-part1",
              "/dev/disk/by-id/usb-*_Flash_*-part1",   # other vendor strings for the same volume
              "/dev/disk/by-id/usb-*OpenMV*-part1")


def _msc_disk(budget=75):
    """The camera's USB mass-storage volume, or None. WAITS for it, up to ``budget`` seconds.

    A camera presents its filesystem over USB-MSC as well as the REPL, so bench files can be dropped
    in as plain files -- no mpremote, no Ctrl-C, nothing that can kill a running app. Resolved
    through /dev/disk/by-id so it is the BOARD's disk and not whatever sdX enumerated first, and it
    refuses to guess when more than one camera is attached (as resolve_uart does for the UART).

    THE WAIT IS THE POINT. This disk only exists once the firmware is up, and these boards take
    ~33 s to enumerate. A single check right after a reset finds nothing, falls back to the REPL --
    and the REPL is what kills the app, which resets the board, which unenumerates the disk. That
    loop was observed: a board rebooting once a second with `app: CRASHED KeyboardInterrupt()` on
    every boot, because the one check happened while it was down.
    """
    deadline = time.time() + budget
    while True:
        for pattern in _MSC_GLOBS:
            disks = sorted(glob.glob(pattern))
            if len(disks) > 1:
                log("bench files: %d camera disks attached -- refusing to guess" % len(disks))
                return None                  # ambiguous: writing to the wrong board is worse
            if disks:
                return disks[0]
        if time.time() >= deadline:
            return None
        time.sleep(3)


def _await_boot(board, marker="boot: ready", budget=150, since=None, after=None):
    """Wait for the board to boot by WATCHING ITS UART, touching nothing. True once seen.

    Prefer this to _await_cdc wherever the app is supposed to keep running. An mpremote probe is not
    a passive question: it takes the REPL with a Ctrl-C, and KeyboardInterrupt is a BaseException
    that the bench app's `except Exception` does not catch, so the probe silently kills the app it
    was checking on. Measured on the Portenta -- probing every 3 s through the boot froze it at
    `data: path` every single time, no reboot and no further output, which reads exactly like a hung
    board or a bad image; left alone, the same board reached `app: network up` 5.2 s later and ran
    the OTA loop indefinitely.

    Only lines from the call on count, not a previous boot's. `since` counts from that index of the
    capture instead, for a boot that can land before the call; `after` then takes only a marker that
    follows the first line holding it, which tells that boot from an older one in the same stretch.

    Falls back to the CDC probe only when there is no capture to watch (a board with no cov_uart).
    """
    if _CAP is None:
        return _await_cdc(board, budget=budget)
    seen = len(_CAP.raw) if since is None else since
    deadline = time.time() + budget
    while time.time() < deadline:
        lines = _CAP.raw[seen:]
        if after is not None:
            start = next((i for i, ln in enumerate(lines) if after in ln), None)
            lines = [] if start is None else lines[start + 1:]
        if any(marker in ln for ln in lines):
            return True
        time.sleep(2)
    return False


def _free_jlink():
    """Reap a stale JLinkExe before driving the probe. A J-Link is a SINGLE-CLIENT device: one
    leftover process (a previous invocation that hung and outlived its timeout) makes every later
    connect fail, and those failures are silent -- `sh(..., check=False)` returns, the helper reports
    success, and the board is simply never reset.

    That is why the N6's SWD reset works when watchdog_bite runs ALONE and fails after nine prior
    scenarios: the leftovers accumulate. Only one J-Link operation is ever in flight per node, so
    anything still running here is by definition stale.

    By EXACT PROCESS NAME (``-x``), never ``-f``: a full-command-line match also hits every process
    whose argv merely MENTIONS JLinkExe -- the documented ``JLINK=/opt/SEGGER/JLink/JLinkExe
    ./recover.py ...`` invocation, the shell that ran pkill itself -- so it killed its own caller."""
    rc, out = sh(["pkill", "-x", "JLinkExe"], check=False, quiet=True)
    del rc, out


def jlink_core_reset(board, timeout=60):
    """Reset a board through the DEBUG CORE (``connect; r; g``) -- no nRST pin, no DFU-window games.

    This is the SAFE half of jlink_reset_pulse. The pin pulse in that function is what leaves an
    Arduino board halted with no USB at all when its follow-up ``connect`` fails; a core reset has
    brought the Portenta back every single time it was tried (full boot, CDC at ~32 s, app checking
    in). Use this for the MCUboot boards; keep the pin pulse for the ones that need it to reach a
    genuinely hung core. No-op for a board with no J-Link.
    """
    if "jlink_device" not in BOARDS[board]:
        return False
    _free_jlink()                         # a stale JLinkExe blocks the probe, silently
    fd, sp = tempfile.mkstemp(suffix=".jlink", prefix="corereset-")
    if BOARDS[board].get("jlink_swd", True):
        os.write(fd, b"si SWD\nspeed 4000\nconnect\nr\ng\nqc\n")
    else:
        # No usable SWD on this board -- drive the probe's RESET PIN and nothing else.
        # SetRESET/ClrRESET toggle a J-Link output; they need no target connection, so they work
        # when SWCLK/SWDIO are not wired at all (the Nicla: `connect` returns "Could not connect to
        # the target device" every time). Without `connect` the debugger never halts the core, so
        # the board simply reboots and runs -- which is the whole point of the reset.
        os.write(fd, b"si SWD\nspeed 4000\nSetRESET\nSleep 250\nClrRESET\nSleep 200\nqc\n")
    os.close(fd)
    try:
        sh([CFG["jlink"], "-device", BOARDS[board]["jlink_device"], "-if", "SWD",
            "-speed", "4000", "-AutoConnect", "0", "-CommanderScript", sp],
           timeout=timeout, check=False, quiet=True)
    finally:
        os.unlink(sp)
    return True


_DOUBLE_TAP_DFU_S = 20                      # DFU enumerates ~2 s after the second tap (measured x3)


def jlink_double_tap(board, timeout=60):
    """DOUBLE-TAP an Arduino board's reset line through the J-Link: two nRST pulses 350 ms apart,
    which is the bootloader's own "stay in DFU" gesture (the reset button pressed twice).

    This is the one lever that reaches an MCUboot board with NO USB AT ALL. That state is what a
    half-written firmware leaves behind: a DFU write fails partway, the CLI leaves DFU to retry from
    a fresh entry, MCUboot jumps into the torn image and the board never enumerates again -- no port
    to 1200-baud touch, no DFU to write to, and a single reset (pin or core) just re-runs the same
    torn image. Measured on the Nicla in HIL run 40444283788: six scenarios green, then one such
    write, then every later scenario failed "cannot be reached without a power cycle". The double
    tap brought it back as 2341:035f two seconds later, from the same state, first try; the Portenta
    and the Giga answered the same way (so a node's J-Link RESET pin is wired on all three).

    Pin pulses only, no ``connect``: SetRESET/ClrRESET drive a J-Link output and need no target
    (the Nicla's SWD is not usable). No-op for a board with no J-Link.
    """
    if "jlink_device" not in BOARDS[board]:
        return False
    _free_jlink()                         # a stale JLinkExe blocks the probe, silently
    fd, sp = tempfile.mkstemp(suffix=".jlink", prefix="doubletap-")
    os.write(fd, b"si SWD\nspeed 4000\nSetRESET\nSleep 100\nClrRESET\nSleep 350\n"
                 b"SetRESET\nSleep 100\nClrRESET\nSleep 200\nqc\n")
    os.close(fd)
    try:
        sh([CFG["jlink"], "-device", BOARDS[board]["jlink_device"], "-if", "SWD",
            "-speed", "4000", "-AutoConnect", "0", "-CommanderScript", sp],
           timeout=timeout, check=False, quiet=True)
    finally:
        os.unlink(sp)
    return True


def arduino_revive(board, budget=_DOUBLE_TAP_DFU_S):
    """Bring an Arduino board that offers neither a port nor DFU back as a DFU device, by
    double-tapping its reset line (see jlink_double_tap). True iff a DFU device appeared within
    ``budget`` seconds -- the caller then writes from DFU directly (every flash and erase path
    here already does when a DFU device is present). False on a board without a J-Link."""
    if not jlink_double_tap(board):
        return False
    deadline = time.time() + budget
    while time.time() < deadline:
        time.sleep(2)
        if _dfu_present():
            log("revive: %s is back in DFU after a reset double-tap" % board)
            return True
    log("revive: %s showed no DFU device within %d s of a reset double-tap" % (board, budget))
    return False


def dfu_reset_catch(board, argv, *, settle=2.0, timeout=900):
    """Run a dfu-util-backed command that WAITS for a DFU device (``-w``), pulsing the board's reset
    line while it waits so the bootloader's BRIEF DFU window gets caught.

    THIS IS THE RECOVERY PRIMITIVE FOR A BOARD WHOSE CDC IS GONE. Normally the CLI enters DFU with
    ``machine.bootloader()`` over the USB-CDC -- useless when the CDC is exactly what's broken. But
    the OpenMV bootloader presents DFU for a short window on EVERY reset, so: start the command (it
    blocks on ``-w``), pulse nRST a moment later, and dfu-util catches the window. Verified on the
    H7 Plus, and it is how a board whose app owns/kills the CDC gets recovered without touching it.

    Pass the CLI's ``--in-bootloader`` in ``argv`` so it does NOT try the CDC route first.
    Returns (rc, output).

    A BOARD ALREADY PARKED IN DFU GETS NO PULSE. The command finds it at once and starts writing,
    and the pulse ``settle`` seconds later resets the board under that write: dfu-util stops at a
    fixed point (503808 bytes on the N6, 20% of its firmware; LIBUSB_ERROR_IO), and the board boots
    a torn image. Seen by hand on the secure N6 and AE3 (2026-12-17/18: a parked board, the flash
    started, then a power cycle), where ten runs on a board not parked all passed; the fleet's N6
    stopped at the same byte on 2026-12-02. See ``_dfu_parked``.

    OPENMV BOOTLOADER ONLY. The Arduino MCUboot boards have no reset-triggered DFU window, so the
    pulse just reboots the app while ``-w`` waits for a bootloader that never appears -- a silent
    hang for the whole timeout. Refused outright below rather than left as a foot-gun; those boards
    go through ``_arduino_dfu_run``.
    """
    if BOARDS[board].get("flash") == "arduino_cli":
        raise RuntimeError(
            "dfu_reset_catch is the wrong primitive for %s: Arduino MCUboot presents no DFU window "
            "on reset, so the -w wait can only hang. Use _arduino_dfu_run." % board)
    parked = _dfu_parked()                   # before the command: once it runs, it may be writing
    if parked:
        log("recover: %s -- already in its DFU bootloader; flashing it as it is, no pulse" % board)
    else:
        log("recover: %s -- dfu(-w) + nRST pulse to catch the bootloader's DFU window" % board)
    proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    if not parked:
        time.sleep(settle)                   # let dfu-util reach its wait loop before we reset
        jlink_reset_pulse(board)
    try:
        out = proc.communicate(timeout=timeout)[0]
    except subprocess.TimeoutExpired:
        proc.kill()
        return 124, "dfu_reset_catch timed out"
    return proc.returncode, out or ""


# The CLI's --in-bootloader announcements on i.MX (openmv_ota.flash.flash.IMX_ARMED / IMX_CLAIMED;
# a host test pins the two copies together).
_IMX_ARMED = "i.MX: catcher armed, waiting for the resident SBL"
_IMX_CLAIMED = "i.MX: resident SBL claimed"
# The REPL keystrokes for imx_kick_catch: stop the app, then ONE friendly-REPL line. Two writes
# (see _imx_kick) so the line cannot be swept by the ring-buffer clear a Ctrl-C triggers.
_IMX_KICK_STOP = b"\r\x03\x03"
_IMX_KICK_LINE = b"import machine; machine.bootloader()\r"
_IMX_KICK_EVERY_S = 2.0


def _imx_kick(port):
    """Send machine.bootloader() to ``port`` as raw REPL keystrokes, no handshake. True if written.

    mpremote cannot do this on a board whose app runs an ARMED short watchdog: its raw-REPL entry
    (Ctrl-C, Ctrl-A, then a Ctrl-D soft reset and a wait for the banner) takes far longer than the
    100 ms the Ctrl-C leaves before the watchdog bites, so the board reboots mid-handshake and the
    CDC reads as "unresponsive" forever. Typed straight into the friendly REPL the call is already
    queued when the app unwinds, and runs in milliseconds. Fire and forget: success is the SBL
    enumerating, which the CLI's armed catcher sees."""
    import serial
    try:
        with serial.Serial(port, 115200, timeout=0.2, write_timeout=0.5) as ser:
            ser.write(_IMX_KICK_STOP)
            ser.flush()
            ser.write(_IMX_KICK_LINE)
            ser.flush()
        return True
    except Exception:                        # absent, re-enumerating, or torn down by the call itself
        return False


def imx_kick_catch(board, argv, *, timeout=NOCDC_FLASH_TIMEOUT, pulse=True):
    """The RT1060's no-CDC route into its resident SBL: run an openmv-ota command with
    ``--in-bootloader`` (pass it in ``argv``), and once the CLI says its catcher is ARMED, bring
    the SBL up from the outside -- an nRST pulse for a fresh boot, then machine.bootloader() typed
    into the REPL (_imx_kick) every couple of seconds until the CLI reports the SBL CLAIMED.
    Returns (rc, output).

    THIS IS NOT dfu_reset_catch. The OpenMV DFU bootloader parks a window on every reset; the
    RT1062's resident SBL does not -- it presents USB only when entered through ROM_RunBootloader,
    i.e. machine.bootloader(), and after nRST it boots the app straight away (measured: an armed
    catcher plus nRST waited 60 s and the SBL never enumerated). So the reset alone catches nothing;
    it only restarts the app so the kick meets a live REPL. The kick is what enters the SBL, and the
    kick is what survives the case this route exists for: an app with an armed 100 ms watchdog that
    reboots the board whenever mpremote's slow raw-REPL handshake stops it.

    Kicking STOPS at the CLAIMED line: from there the CDC is gone because the SBL is flashing, and
    nothing may disturb the board until the CLI exits. No raw flash access here -- every byte is
    written by the openmv-ota CLI; this only gets its bootloader up."""
    log("recover: %s -- openmv-ota --in-bootloader + nRST + REPL machine.bootloader() kick (the "
        "resident SBL has no reset window to catch)" % board)
    proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    lines, armed, claimed = [], threading.Event(), threading.Event()

    def _read():
        for line in proc.stdout:
            lines.append(line)
            if _IMX_ARMED in line:
                armed.set()
            elif _IMX_CLAIMED in line:
                claimed.set()
    reader = threading.Thread(target=_read, daemon=True)
    reader.start()
    end = time.time() + timeout
    try:
        while not armed.wait(0.2):           # spsdk warms before it arms; nothing to do until then
            if proc.poll() is not None or time.time() > end:
                break
        if armed.is_set():
            if pulse and _imx_sbl_present(board):
                # The SBL (or the RAM flashloader imx_swd_loader put up) is ALREADY enumerated: the
                # catcher claims it as is. A pulse here would reset the chip out of it -- and a
                # loader lives in RAM, so the reset lands back in the dark ROM that needed it.
                log("recover: %s -- SBL already on USB; no reset, the catcher claims it" % board)
            elif pulse:
                jlink_reset_pulse(board)     # a fresh boot: the app back on a live REPL
            kicks = 0
            while not claimed.is_set() and proc.poll() is None and time.time() < end:
                if os.path.exists(CFG["acm"]) and _imx_kick(CFG["acm"]):
                    kicks += 1
                claimed.wait(_IMX_KICK_EVERY_S)
            log("recover: %s -- %d kick(s), SBL %s" % (board, kicks,
                                                       "claimed" if claimed.is_set() else "NOT claimed"))
        try:
            proc.wait(timeout=max(1, end - time.time()))
        except subprocess.TimeoutExpired:
            proc.kill()
            reader.join(5)
            return 124, "".join(lines) + "imx_kick_catch timed out"
    finally:
        if proc.poll() is None:
            proc.kill()
    reader.join(5)
    return proc.returncode, "".join(lines)



def _usb_ids(usb):
    """``"0x15A2,0x0073"`` (boards.json's spsdk form) -> ``("15a2", "0073")`` as sysfs spells them."""
    vid, pid = (x.strip() for x in usb.split(","))
    return "%04x" % int(vid, 0), "%04x" % int(pid, 0)


def _imx_sbl_present(board):
    """Is the board's blhost target (its resident SBL, or the RAM flashloader -- same VID:PID)
    enumerated RIGHT NOW? A sysfs point-in-time check, never a wait. False for a non-i.MX board."""
    raw = _flash_raw(board)
    if not raw or raw.get("backend") != "imx":
        return False
    vid, pid = _usb_ids(raw["blhost"]["usb"])
    for d in glob.glob("/sys/bus/usb/devices/*/idVendor"):
        try:
            with open(d) as f:
                v = f.read().strip()
            with open(os.path.join(os.path.dirname(d), "idProduct")) as f:
                p = f.read().strip()
        except OSError:
            continue
        if (v, p) == (vid, pid):
            return True
    return False


_SWD_LOADER_ENUM_S = 20                   # the RAM flashloader is on USB ~3 s after `g`


def imx_swd_loader(board, timeout=90):
    """Revive a DARK i.MX board -- no CDC, no SBL, no SDP device, but SWD still attaches -- by
    loading the CLI's bundled RAM flashloader over the J-Link and running it, so the board
    enumerates as its blhost target again. Returns True iff the loader is up AND its FlexSPI is
    configured, i.e. a following ``openmv-ota flash ... --in-bootloader`` can claim it and write.

    THE STATE THIS IS FOR (measured on the RT1060 node, 2026-10-28): a cancelled run killed
    `flash factory` the second the SBL came up, leaving the firmware slot (0x60040000) erased.
    The ROM then had nothing to boot and parked (PC in ROM, FlexSPI MCR0.MDIS=1) with NO USB
    device at all: the resident SBL only announces itself when a running app calls
    machine.bootloader(), and the ROM's serial downloader never enumerates on this board (the
    boot e-fuse forces internal boot). nRST pulses, core resets and the hub's sysfs port power
    toggle all changed nothing; until now that board needed a hand on it.

    What works: the exact thing `sdphost jump-address` would do, driven over SWD instead of SDP.
    Reset+halt the core, `loadbin` the IVT'd flashloader at boards.json's ``sdphost.loader_addr``
    (its IVT ``self``), set PC to the IVT's ``entry`` and go; the ROM's own stack is kept, as the
    ROM would keep it. ~3 s later ``15a2:0073`` is on USB. The SDP-loaded loader starts with its
    FlexSPI unconfigured (the resident SBL runs post-FCB and does not), so the two config commands
    from imx.plan's ROM path follow -- RAM and controller setup only, nothing written to flash.
    From there the CLI's resident-SBL ops work unchanged: the harness's golden `flash factory
    --in-bootloader` erases and writes firmware + romfs through the loader, exactly as through the
    SBL, and its final reset boots the new firmware.

    No-op (False) for a board without a J-Link or an i.MX flash config. The bytes that reach flash
    are still only ever written by the openmv-ota CLI."""
    raw = _flash_raw(board)
    if "jlink_device" not in BOARDS[board] or not raw or raw.get("backend") != "imx":
        return False
    from openmv_ota.flash.flash import _loader
    from openmv_ota.flash.tools import find_spsdk
    sd, bl = raw["sdphost"], raw["blhost"]
    loader = _loader(sd["loader"], board)
    with open(loader, "rb") as f:
        ivt = f.read(32)
    # IVT: tag 0xD1 in the header's first byte, entry at +4, self at +0x14 (the load address).
    if len(ivt) < 32 or ivt[0] != 0xD1:
        log("recover: %s -- %s has no IVT; not a flashloader image" % (board, loader.name))
        return False
    entry = int.from_bytes(ivt[4:8], "little") & ~1
    load_addr = int(sd["loader_addr"], 0)
    log("recover: %s is dark (no port, no SBL) -- J-Link loads the RAM flashloader %s at 0x%08X, "
        "entry 0x%08X" % (board, loader.name, load_addr, entry))
    _free_jlink()                         # a stale JLinkExe blocks the probe, silently
    fd, sp = tempfile.mkstemp(suffix=".jlink", prefix="swdloader-")
    os.write(fd, ("r\nhalt\nloadbin %s 0x%08X\nSetPC 0x%08X\ng\nSleep 2000\nqc\n"
                  % (loader, load_addr, entry)).encode())
    os.close(fd)
    try:
        sh([CFG["jlink"], "-device", BOARDS[board]["jlink_device"], "-if", "SWD",
            "-speed", "4000", "-AutoConnect", "1", "-CommanderScript", sp],
           timeout=timeout, check=False, quiet=True)
    finally:
        os.unlink(sp)
    end = time.time() + _SWD_LOADER_ENUM_S
    while not _imx_sbl_present(board):
        if time.time() > end:
            log("recover: %s -- the flashloader never enumerated as %s (SWD dead too? the board "
                "needs a power cycle)" % (board, bl["usb"]))
            return False
        time.sleep(1)
    time.sleep(1)                          # let the HID node settle before blhost opens it
    blhost = find_spsdk("blhost", CFG["sdk"])
    for sub in (("fill-memory", bl["cfg_addr"], "4", bl["cfg_spi"], "word"),
                ("configure-memory", bl["cfg_type"], bl["cfg_addr"])):
        rc, out = sh([blhost, "-u", bl["usb"], "-t", "20000", "--", *sub], timeout=60,
                     check=False, quiet=True)
        if rc != 0:
            log("recover: %s -- flashloader %s failed (%d): %s" % (board, sub[0], rc, out[-300:]))
            return False
    log("recover: %s -- flashloader up as %s with FlexSPI configured; the golden flash goes "
        "--in-bootloader through it (no CDC expected until then)" % (board, bl["usb"]))
    return True


def _dfu_present():
    """True iff an MCUboot DFU device is enumerated RIGHT NOW. A point-in-time check, never a wait:
    the whole class of bug this guards against is ``dfu-util -w`` blocking on a device that is not
    coming."""
    rc, out = sh([CFG["dfu"], "-l"], check=False, timeout=20, quiet=True)
    return "Found DFU" in (out or "")


_DFU_WINDOW_S = 1.5      # the OpenMV bootloader's DFU window after a reset (OMV_BOOT_DFU_TIMEOUT)


def _dfu_parked():
    """True iff the board sits in its DFU bootloader and will stay there: listed now, and still
    listed once a reset's window would have closed. A board passing through that window is not
    parked -- it leaves for its app unless a download starts -- so it still wants the pulse."""
    if not _dfu_present():
        return False
    time.sleep(_DFU_WINDOW_S + 0.5)
    return _dfu_present()


def _arduino_dfu_run(board, argv, what, *, timeout):
    """Run a dfu-util-backed CLI command on an Arduino MCUboot board, entering DFU the only way
    these boards actually support. Returns (rc, output).

    MCUboot has NO reset-triggered DFU window (the OpenMV bootloader's trick -- see
    dfu_reset_catch -- has no counterpart here). Entry is exclusively the 1200-baud touch, and that
    touch is answered by the firmware's USB stack, NOT by the running app: it still works while the
    app owns the REPL and every mpremote times out. So an unresponsive CDC is NOT a reason to reach
    for nRST -- an enumerated port is all the touch needs.

      * already in DFU     -> run with --in-bootloader; the device is there NOW, so -w returns at once
      * a runtime port     -> plain run; the CLI does its own touch
      * neither            -> double-tap its reset line into DFU (arduino_revive) and run from
                              there; only if that too shows nothing, fail FAST (rc 125) -- the
                              board needs a power cycle, and waiting will not conjure a bootloader

    Measured cost of getting this wrong: a `flash erase --in-bootloader` was launched behind an nRST
    pulse against a Portenta running its app, and `dfu-util -w -d ,2341:035b` sat waiting for a
    bootloader id while the board sat enumerated as 2341:045b (its runtime CDC). Eleven minutes of
    silent hang, and the job never reached the publish step -- the device just kept checking in
    against a server that had no release, which reads like an OTA bug and is not one.
    """
    if _dfu_present():
        log("%s -> %s (already in DFU -- no wait)" % (what, board))
        return sh(argv + ["--in-bootloader"], timeout=timeout, check=False)
    if os.path.exists(CFG["acm"]):
        log("%s -> %s (CLI 1200-baud touch via %s)" % (what, board, CFG["acm"]))
        return sh(argv, timeout=timeout, check=False)
    if arduino_revive(board):
        log("%s -> %s (in DFU after a reset double-tap -- no wait)" % (what, board))
        return sh(argv + ["--in-bootloader"], timeout=timeout, check=False)
    return 125, ("%s: %s has neither a DFU device nor a port at %s -- it cannot be reached without "
                 "a power cycle" % (what, board, CFG["acm"]))


def _flash_raw(board):
    """The board's flash config from the PACKAGE (boards.json), or None. Read it rather than
    duplicating usb ids and alt numbers in the harness: two copies drift, and a stale alt writes
    firmware into the wrong partition."""
    try:
        from openmv_ota.flash.targets import flash_config
        return flash_config(board).raw
    except Exception as e:                   # not installed, or an unknown board
        log("flash config for %s unavailable: %s" % (board, e))
        return None


def recover_firmware(board, firmware=None, timeout=400):
    """Reflash MAIN FIRMWARE on a board looping bootloader -> crash -> bootloader. Returns True iff
    the board came back on USB.

    THE PROBLEM: corrupt firmware does not leave a board dead, it leaves it CYCLING. The bootloader
    hands over, the firmware crashes, the bootloader comes back -- so the board is re-enumerating
    every couple of seconds. Every USB operation then dies partway through, and the errors point
    everywhere except the cause: `dfu-util` LIBUSB_ERROR_IO a third of the way into a download, an
    i.MX SBL that "did not enumerate / could not be claimed", ttyUSB renumbering, a CDC that appears
    and vanishes between probes. It reads as flaky hardware -- it is not, it is deterministic.

    THE FIX IS TWO STAGES, and the order is the whole trick:

      1. write a SECTOR OF ZEROS to the firmware alt. Tiny, so it fits inside the short window the
         cycling board offers. Now nothing valid boots, so the bootloader stops handing over and
         PARKS in DFU;
      2. write the real firmware, with the board sitting still and no time limit.

    Both stages use `-w` STARTED FIRST and then a reset pulse, so dfu-util is already waiting and
    catches the window at its start rather than landing mid-cycle. Measured on the N6: a direct
    full write died at 32% and then 36%; two-stage completed and the board came back as
    37c5:1206 with a working CDC.

    OpenMV DFU boards only -- an Arduino board's MCUboot has no reset window (see _arduino_dfu_run),
    and the imx boards flash through their SBL, not DFU.
    """
    raw = _flash_raw(board)
    if raw is None or "alt" not in raw or "firmware" not in raw.get("alt", {}):
        log("recover: %s has no DFU firmware alt -- not a DFU board" % board)
        return False
    usb, alt = raw["usb"], raw["alt"]["firmware"]
    if firmware is None:
        # A boot-stub board's firmware is linked to run BEHIND its stub, so the image that boots
        # from the firmware alt is the composed stub || pad || firmware the flash wrote (the CLI
        # leaves it in build/ beside the bare one); the bare image there would never come up.
        name = "%s-firmware-with-stub.bin" % board if _has_stub(board) else "%s-firmware.bin" % board
        firmware = "%s/build/%s" % (CFG["project"], name)
    if not os.path.exists(firmware):
        log("recover: no firmware image at %s -- build one first" % firmware)
        return False

    zero = os.path.join(tempfile.mkdtemp(prefix="fwzero-"), "zero.bin")
    with open(zero, "wb") as fh:
        fh.write(b"\x00" * 4096)
    try:
        log("recover: %s stage 1/2 -- invalidate the firmware so the bootloader stops handing over"
            % board)
        rc, out = dfu_reset_catch(board, [CFG["dfu"], "-w", "-d", ",%s" % usb,
                                          "-a", str(alt), "-D", zero], timeout=120)
        if rc != 0:
            log("recover: stage 1 failed rc=%d -- %s" % (rc, (out or "")[-200:]))
            return False
        time.sleep(5)                        # let it settle into DFU with nothing to boot
        # CHECK that stage 1 actually parked it -- do not assume. When it did, a plain `-w` returns
        # at once and the write has all the time it needs. When it did NOT, that same `-w` waits for
        # a device that is not coming and burns the whole timeout (measured: rc=124 after 400 s),
        # so fall back to the reset-catch, which MAKES a window instead of hoping for one.
        argv = [CFG["dfu"], "-w", "-d", ",%s" % usb, "-a", str(alt), "--reset", "-D", firmware]
        if _dfu_present():
            log("recover: %s stage 2/2 -- full firmware write (parked in DFU)" % board)
            rc, out = sh(argv, timeout=timeout, check=False)
        else:
            log("recover: %s stage 2/2 -- not parked after stage 1; writing via the reset window"
                % board)
            rc, out = dfu_reset_catch(board, argv, timeout=timeout)
        if rc != 0:
            log("recover: stage 2 failed rc=%d -- %s" % (rc, (out or "")[-200:]))
            return False
    finally:
        os.unlink(zero)
    time.sleep(12)                           # let it boot and re-enumerate
    back = os.path.exists(CFG["acm"])
    log("recover: %s firmware reflashed; CDC %s" % (board, "back" if back else "STILL GONE"))
    return back


def recover_erase_romfs(board):
    """LAST-RESORT recovery: erase the board's romfs so it boots with NO app. True iff it did.

    An app that wedges or owns the CDC (e.g. one polling an unreachable server) makes every
    mpremote fail, which blocks the harness's own reflash -- a deadlock, since flashing needs the
    CDC to enter the bootloader. Erasing the romfs breaks it: with no bootable slot the app never
    runs, the CDC comes back, and the normal `flash factory` can reprovision. Needs no built
    artifacts, so it works even before a build.

    ONLY THE RT1060 HAS ONE: `flash erase --romfs` is imx-only. Every other board's `flash erase`
    is the IDE's "erase onboard data flash" -- the /flash DISK (OPENMV4P alt 3, the N6 alt 2, the
    AE3 alt 5, the M4/M7/H7 alt 1, the Arduino boards' 0x90000000) -- which leaves the app in its
    slot, so it never broke the deadlock there. It did harm instead: the board boots, finds no
    filesystem and formats one, and the harness power-cycles or resets it seconds later, mid-format.
    Measured on the H7 Plus (2026-12-14): the format at 09:57:34, VBUS cut at 09:57:38, and the
    root directory's sectors left ERASED (0xFF), which FatFs reads as 512 used entries with every
    attribute set -- every create, append and mkdir on /flash then failed EACCES, the `watchdog`
    legs lost `boot.net_saved` and `run.held`, and each later recovery tore the format the same
    way (11 runs). So those boards skip it: the golden flash catches the bootloader's DFU window
    itself (`dfu_reset_catch`), which is what actually got them reflashed all along.
    """
    if BOARDS[board].get("flash") != "blhost_imx":
        log("recover: %s has no romfs erase -- its `flash erase` is the /flash disk, which keeps the "
            "app and tears a format; the golden flash takes it through the DFU window" % board)
        return False
    # The RT1060: `--romfs` (a bare i.MX `erase` wipes the /flash DISK and leaves the app that
    # breaks the CDC in place), and its SBL is reached by a REPL kick, not a reset window.
    argv = [ota("openmv-ota"), "flash", "erase", CFG["project"], "-b", board,
            "--sdk-home", CFG["sdk"], "--dfu-util", CFG["dfu"], "--mpremote", ota("mpremote"),
            "--romfs", "--in-bootloader"]
    rc, out = imx_kick_catch(board, argv, timeout=300)
    log("recover: romfs erase rc=%d%s" % (rc, "" if rc == 0 else " -- %s" % out[-300:]))
    return rc == 0


_CDC_PROBES = 3                          # mpremote probes per _ensure_cdc attempt, before any pulse
_CDC_PROBE_GAP_S = 2


def _cdc_answers():
    """Does the board answer `mpremote eval True`? Asked up to _CDC_PROBES times in a row BEFORE any
    reset is considered, because the probe itself is what makes the first answer late.

    The probe's Ctrl-C lands in the bench app as a KeyboardInterrupt; the app logs CRASHED, stalls
    5 s (feeding), and its script ends -- the firmware then soft-resets, boot.py runs again (2-3 s),
    and only then is the REPL back: ~8-10 s after the Ctrl-C, right at mpremote's own 10 s read
    limit. A stock N6 made it with a second to spare; the same board booting through the firmware
    stub (one more second of boot.py) lost the race EVERY time -- 3 of 3 probes after every flash,
    each failure answered with a J-Link pulse, ~80 pulses per leg instead of ~10, until one pulse
    left the board off USB and SWD (run 40427373415). The second probe finds the REPL that the
    first one provoked, so the pulses -- and the hazard -- are back to the exceptional case."""
    for i in range(_CDC_PROBES):
        rc, _ = sh([ota("mpremote"), "connect", CFG["acm"], "eval", "True"],
                   timeout=15, check=False, quiet=True)
        if rc == 0:
            return True
        if i + 1 < _CDC_PROBES:
            time.sleep(_CDC_PROBE_GAP_S)
    return False


def _board_absent():
    """Neither a port nor a DFU device: the board is off USB altogether."""
    return not os.path.exists(CFG["acm"]) and not _dfu_present()


_YKUSH_XS_HID = "HID_ID=0003:000004D8:0000F0CD"     # Yepkit YKUSH XS, one switchable downstream port
_YKUSH_XS_DOWN, _YKUSH_XS_UP = 0x01, 0x11            # its HID commands (ykushcmd ykushxs -d / -u)


def _ykush_hidraw():
    """The YKUSH XS's hidraw node on this node, or None (no such hub here)."""
    for d in sorted(glob.glob("/sys/class/hidraw/hidraw*")):
        try:
            with open(os.path.join(d, "device", "uevent")) as f:
                uevent = f.read()
        except OSError:
            continue
        if _YKUSH_XS_HID in uevent:
            return "/dev/" + os.path.basename(d)
    return None


def ykush_power_cycle(board, off_s=3, settle_s=12):
    """Cut and restore the board's VBUS through the node's YKUSH XS switchable hub. True iff this
    node has one (the board hangs off its port) and the cycle was sent.

    THE CASE THIS IS FOR: a board that has vanished from USB AND from SWD. Measured on the N6 node
    (2026-10-27, run 40427373415): after a J-Link reset pulse the board dropped off USB and never
    re-enumerated; JLinkExe then reported "Can not attach to CPU", connect-under-reset failed, and
    "Resetting via Reset pin" changed nothing -- a state no reset of ours can leave. Until now that
    was a physical replug by hand. What DID work, first try: a VBUS cycle on the YKUSH port the
    board hangs off -- the board came back as 37c5:1206 with its CDC and SWD attached again.
    Two things that did NOT work, so nobody tries them again: `echo 1 > .../<port>/disable` in
    sysfs (the hub does not switch VBUS that way; no USB event at all), and cycling the J-Link's
    own hub port the same way.

    Raw HID over hidraw, no ykushcmd needed: a 64-byte report whose first bytes are the command
    (byte 0 of the write is the report id, 0). The device echoes the command and its state."""
    dev = _ykush_hidraw()
    if dev is None:
        return False
    log("recover: %s is off USB (no port, no DFU) -- VBUS power-cycle via the YKUSH at %s"
        % (board, dev))
    for cmd, pause in ((_YKUSH_XS_DOWN, off_s), (_YKUSH_XS_UP, settle_s)):
        fd = os.open(dev, os.O_RDWR)
        try:
            os.write(fd, bytes([0, cmd, cmd]) + bytes(62))
        finally:
            os.close(fd)
        time.sleep(pause)
    return True


def _ensure_cdc(board, allow_erase=False):
    """Recover a board that has wedged off USB (no CDC) via a J-Link SWD reset, so a later scenario
    doesn't fail every mpremote with "failed to access /dev/ttyACM0". Two ways a board loses its CDC:
    the AE3's machine.bootloader() flash path is unreliable at LEAVING DFU (documented Alif USB
    re-enum flakiness) and sits in DFU with no CDC; and a mimxrt/stm32 board can be left halted or
    crashed by a scenario (SWD still alive, USB dead OR flapping/held -- the port can be enumerated
    yet unusable, failing every mpremote "in use"). Recovery is a HARDWARE nRST pulse driven straight
    on the physical reset line (SetRESET/ClrRESET toggle the J-Link's RESET pin) -- NOT a SYSRESETREQ
    through the debug core, which needs a live core connect and so hangs on a deeply wedged board. The
    pin pulse resets ALL processor state regardless of core state (validated on the bench: it recovered
    an RT already dropped off USB, and an AE3 whose core would not even attach), boots the golden
    firmware, and brings a clean CDC back -- so these boards never need a physical power cycle. Probes
    RESPONSIVENESS (not mere existence), no-ops once the board answers, and only for boards with a
    J-Link reset device (a debug-only name used ONLY to reset -- flashing stays each board's normal
    path)."""
    if "jlink_device" not in BOARDS[board]:
        return
    if _wdt_armed_since_flash():
        # The board has said "wdt: armed" on its marker UART since the flash: it is alive, by its
        # own words, and its feed is the only thing keeping it that way. The probe below takes the
        # REPL with a Ctrl-C, which kills the app and so the feed; 100 ms later the watchdog bites
        # and the next boot logs `app: woke from a watchdog reset` -- the very marker the watchdog
        # scenarios FORBID. Measured on the OPENMV4P watchdog leg, two runs in a row (PR #130):
        # `run: poll wait` -> `app: CRASHED KeyboardInterrupt()` -> bite, 15 s after the golden
        # flash, then the same again on every probe of every attempt. There is nothing to recover
        # here; the CDC is spoken for by an app that must not be interrupted.
        log("recover: %s has armed its watchdog since the flash (its own UART line) -- alive; no "
            "REPL probe, it would stop the feed and bite the board" % board)
        return
    for attempt in range(3):
        if attempt and _wdt_armed_since_flash():
            # The previous probe stopped the feed, the board bit, and it has since rebooted into an
            # app that armed its watchdog AGAIN (its own UART line, since the mark): it is alive and
            # its REPL is spoken for, so another probe only repeats the bite. Before a golden flash
            # go straight on (the RT1060's romfs erase below, then the flash, which needs no CDC);
            # after one the board is simply running, so leave it be. Measured on the OPENMV4P: the
            # leftover watchdog app from the previous job's last leg ate three probes, three reset
            # pulses and a minute and a half before the golden flash that was coming anyway.
            log("recover: %s rebooted into an app that armed its watchdog -- no more REPL probes%s"
                % (board, "; on to the golden flash" if allow_erase else ""))
            if allow_erase:
                break
            return
        # A real liveness probe, not just os.path.exists(): the CDC can be enumerated yet held or
        # flapping (fails every mpremote "in use"), which an existence check misses. (Opening the
        # port DTR-resets the board, but prepare reflashes golden right after, so that reset is free.)
        if _cdc_answers():
            return
        # Say which lever is actually about to be pulled: the Arduino branch below WAITS rather than
        # resetting, and a log line claiming a reset that never happened is exactly the kind of
        # misdirection that cost hours today.
        how = ("wait for the boot" if BOARDS[board].get("flash") == "arduino_cli"
               else "J-Link SWD reset")
        log("recover: %s CDC missing/unresponsive at %s -- free holders + %s (try %d)"
            % (board, CFG["acm"], how, attempt + 1))
        sh("fuser -k %s 2>/dev/null || true" % CFG["acm"], check=False, quiet=True)  # any host holder
        if _board_absent() and ykush_power_cycle(board):
            # Gone from USB entirely: no port, no DFU. No reset of ours reaches a board in that
            # state (see ykush_power_cycle) -- cut its VBUS instead, then re-probe.
            _await_boot(board, budget=90)
            continue
        if attempt and allow_erase and _board_absent() and imx_swd_loader(board):
            # Still off USB after a pulse (so not merely re-enumerating), before a golden flash:
            # a dark i.MX -- erased firmware slot or ROM park -- now sits in the RAM flashloader,
            # which the flash claims with --in-bootloader. Nothing more to probe for here: there
            # is no CDC in that state by design, and an erase would need the same dead CDC.
            return
        # On the Arduino MCUboot boards an nRST is the WRONG tool and actively makes things worse:
        # the 1200-baud touch that entered DFU sets a "stay in bootloader" flag in RAM, and RAM
        # SURVIVES the reset pin -- so pulsing nRST lands the board back in DFU (no CDC) instead of
        # recovering it. Measured on the Portenta: after a flash the app had booted (markers on the
        # UART), then three reset pulses took the CDC away for good. Leave DFU properly instead;
        # only fall back to the pin pulse if it is not in DFU at all.
        if BOARDS[board].get("flash") == "arduino_cli":
            # IN DFU BEFORE A GOLDEN FLASH: STAY THERE. The flash writes from DFU directly (see
            # _arduino_dfu_run), so there is nothing to recover -- and leaving is actively harmful
            # when the app is a HALF-WRITTEN image from a stalled DFU write: MCUboot jumps into it and
            # the board comes up with neither DFU nor a port. Measured on the Nicla (PR #92 gate): the
            # pre-flash recovery left DFU three times, the board vanished, and all 10 scenarios failed
            # "cannot be reached without a power cycle". (With NO app, as on the Giga's bring-up,
            # MCUboot just stays in DFU, which is why that path looked safe.)
            if allow_erase and _dfu_present():
                log("recover: %s is in DFU before a golden flash -- staying there; the flash writes "
                    "from DFU" % board)
                return
            if _dfu_leave(board):
                continue                               # left DFU -> re-probe rather than reset it
            # NOT in DFU and not answering. Order matters here, and getting it wrong fails both ways:
            #   * reset FIRST and you restart a 33 s boot every retry, so the board never finishes
            #     one and the port is absent for the window verify needs it;
            #   * never reset at all and a board that is genuinely wedged off USB stays wedged --
            #     the whole run then fails before it flashes, with "neither a DFU device nor a port".
            # So be patient once (it may simply still be booting), then assertive. A CORE reset
            # revives this board reliably -- measured repeatedly, /dev/ttyACM0 back ~33 s later, from
            # a state with no USB device of any kind. Never the nRST PIN: that leaves the core halted
            # with no USB at all.
            if attempt == 0:
                _await_boot(board, budget=45)
            elif _board_absent():
                # Off USB altogether (no port, no DFU): a torn firmware image, which a core reset
                # only re-runs. Double-tap it into DFU instead; the next pass of this loop then
                # stays there before a golden flash, or leaves it properly otherwise.
                arduino_revive(board)
            else:
                jlink_core_reset(board)
                _await_boot(board, budget=60)
            continue
        jlink_reset_pulse(board)                       # see jlink_reset_pulse for why pin THEN core
        time.sleep(8)
    # A reset alone cannot fix a board whose APP is what breaks the CDC -- it just reboots straight
    # back into it. On the RT1060, erasing the romfs removes the app, and is the only lever that does
    # not need the CDC we don't have. It is DELIBERATELY a one-way step: a board with no bootable slot
    # does NOT come back on USB, so do NOT probe for the CDC afterwards and do NOT treat its absence as
    # failure -- the follow-up golden flash is what restores the port. Every other board has no romfs
    # erase (see recover_erase_romfs) and goes to that flash as it is: it catches the DFU window.
    #
    # allow_erase GATES THIS BECAUSE IT IS DESTRUCTIVE. It is only ever right BEFORE a flash. The
    # post-flash call must never erase: it would wipe the golden that was just written, and did --
    # a run flashed golden through the DFU window, found the CDC not yet back, and erased it again.
    if not allow_erase:
        log("recover: %s CDC still gone; not erasing (a post-flash erase would destroy the image "
            "just written) -- caller must handle it" % board)
        return
    if recover_erase_romfs(board):
        log("recover: %s romfs erased -- the golden flash will reprovision it "
            "(no CDC expected until then)" % board)


def _dfu_leave(board):
    """Boot a board out of its MCUboot DFU bootloader WITHOUT the J-Link -- the same "leave" the
    OpenMV IDE issues. Recovers a board stuck in DFU (an interrupted flash, or a manual bootloader
    entry) when its SWD is unavailable, which the Nicla's tiny SWD pads often are. Returns True iff
    a DFU device was present and detached. ``dfu-util -e`` (a bare detach) is a NO-OP on the Arduino
    MCUboot bootloader -- what actually boots it is a manifest-leave (``-s :leave``) plus a USB
    reset (``-R``). Only reached when the CDC is already missing, so it never disturbs a live board."""
    if not _dfu_present():
        return False                             # not in DFU -> nothing to leave; fall through
    log("recover: %s is in DFU -- dfu-util leave + reset (boots firmware, no J-Link)" % board)
    sh([CFG["dfu"], "-a", "0", "-s", ":leave", "-R"], check=False, timeout=30, quiet=True)
    time.sleep(6)                                # let it leave DFU + re-enumerate its CDC
    return True


def _flash_arduino_cli(board, bad_romfs=False):
    """Golden flash for the Arduino MCUboot boards (Nicla Vision, Portenta H7) via the openmv-ota
    CLI's `flash factory`. The arduino backend enters DFU with an automatic 1200-baud touch, then
    writes firmware + the dual-slot factory romfs (``<board>-factory-romfs.img``) + the CYW4343 wifi
    blobs (dropped into build/ by ``build firmware``) with address-based dfu-util.

    DFU entry is `_arduino_dfu_run`'s business: the 1200-baud touch, or a direct write if the board
    is already in DFU. Note what does NOT work here -- the OpenMV path's "wait on -w and pulse nRST
    to catch the bootloader's window" -- because MCUboot has no such window; that fallback used to
    live here and only ever hung."""
    if bad_romfs:
        raise RuntimeError("no_slot (bad_romfs) flash not implemented for %s yet" % board)
    # Mark where THIS golden's account of itself begins: every UART line from here on belongs to the
    # image about to be written, so verify can tell a fresh mount from the one it replaced.
    global _FLASH_MARK
    _FLASH_MARK = len(_CAP.raw) if _CAP is not None else 0
    # Reach the board WITHOUT taking its REPL. _ensure_cdc probes with mpremote, and that Ctrl-C
    # kills the running app -- which then restarts, gets interrupted again, and spins (see the
    # bench app's crash handler). The flash needs no REPL at all: only a DFU device to write to, or
    # an enumerated port to 1200-baud touch. Check for those directly, and reset only if the board
    # offers neither -- that is the genuinely wedged case a core reset revives in ~33 s.
    if not _dfu_present() and not os.path.exists(CFG["acm"]):
        log("flash: %s offers neither DFU nor a port -- reset double-tap into DFU" % board)
        if not arduino_revive(board):
            log("flash: %s still absent -- core reset, then wait for it" % board)
            jlink_core_reset(board)
            _await_boot(board, budget=90)
    argv = [ota("openmv-ota"), "flash", "factory", CFG["project"], "-b", board,
            "--sdk-home", CFG["sdk"], "--dfu-util", CFG["dfu"], "--mpremote", ota("mpremote"),
            *_register_args()]
    # RETRY THE DFU WRITE. dfu-util intermittently fails to read the device's descriptors right
    # after the 1200-baud touch -- "Failed to retrieve string descriptor 7 / Could not read name /
    # Failed to parse memory layout for alternate interface 1", exit 74 -- i.e. it opened the
    # device before the USB configuration was fully enumerated. It is a race in PROVISIONING, not
    # anything the scenario is testing, and it lands on whichever scenario happens to be running:
    # two consecutive Portenta legs failed this way, first on `delta`, then on `full`, with all
    # seven other scenarios passing both times. Left alone it costs a whole 9-scenario leg (~3 h)
    # to a transient. Bounded and loud, so a board that is genuinely unflashable still fails.
    for attempt in range(3):
        rc, out = _arduino_dfu_run(board, argv, "flash factory", timeout=1500)
        if rc == 0:
            break
        log("flash: %s DFU write failed (attempt %d/3)\n%s" % (board, attempt + 1, out[-300:]))
        time.sleep(10)                       # let the device finish enumerating before re-opening
        if "LIBUSB_ERROR_PIPE" in (out or ""):
            # THE DEVICE IS WEDGED, NOT RACING -- retrying alone cannot fix it. A DfuSe device that
            # hits an error enters dfuERROR and STALLS every subsequent control transfer, so each
            # attempt fails identically ("Error during special command ERASE_PAGE download: -9").
            # That is exactly what happened on the Portenta: three identical failures, and then
            # EVERY later scenario in the leg failed the same way, on both legs, because nothing
            # ever cleared the state. Confirmed by hand -- once cleared the device reports
            # "dfuIDLE, No error condition" and erases fine.
            # Reset it out of DFU through the debug core (no nRST: the stay-in-bootloader flag
            # lives in RAM and survives the pin), let the APP boot, and let the next attempt
            # re-enter DFU with the 1200-baud touch from a clean state. The app boot is the
            # cure, not a detour: the firmware's QSPI init resets the external flash chip and
            # MCUboot's does not, so a double-tap straight into a fresh DFU keeps whatever state
            # the chip was left in. Measured on the Giga (run 40456056047): fifteen attempts, each
            # after a double-tap into dfuIDLE, all stalled on the first QSPI ERASE_PAGE; one app
            # boot later the same erase worked, from a touch AND from a double-tap. A board whose
            # app cannot boot (a torn firmware) comes up with neither a port nor DFU, and
            # _arduino_dfu_run double-taps that case into DFU on its own.
            log("flash: %s is in dfuERROR (stalled control transfer) -- core-resetting out of DFU "
                "so the app's QSPI init clears it" % board)
            jlink_core_reset(board)
            _await_boot(board, budget=90)
    if rc != 0:
        raise RuntimeError("arduino flash factory failed rc=%d after 3 attempts: %s"
                           % (rc, out[-400:]))
    # Just WATCH it come back. Measured by hand, running this exact command and touching nothing:
    # USB drops at :leave and the board re-enumerates 31 s later on its own, with the app checking
    # in -- so `:leave` needs no help. (An earlier claim here that it did was an artifact of the
    # probing that used to follow: an mpremote probe Ctrl-C's the app dead, because KeyboardInterrupt
    # is a BaseException the app does not catch, and the retries then reset the board out from under
    # its own 33 s boot.) No probe, no reset: neither is needed, and both did damage.
    if not _await_boot(board):
        _dfu_leave(board)                    # stuck in DFU? leave it without needing the J-Link


def _seeded(board):
    """Is the marker-UART file actually on /flash? Asked instead of trusting the write's
    exception, because on this board the write lands and the TRANSPORT is what dies."""
    try:
        rc, out = device_exec("print('SEEDED', open('/flash/.hilcov_uart').read().strip())",
                              timeout=30, check=False)
    except Exception:
        return False
    return ("SEEDED %d" % BOARDS[board]["cov_uart"]) in out


def seed_brick_marker(board):
    """Put the marker-UART file on /flash before the no_slot brick, and prove it is there.

    Called by the runner BEFORE the capture opens, deliberately. Seeding takes the REPL, and on
    this board that can drop USB and need an nRST to get it back -- a reset whose boot would
    otherwise land inside the capture window as a `run.checkin` the scenario forbids. Nothing the
    seed does is part of what no_slot measures, so none of it belongs in the window."""
    seed = "f=open('/flash/.hilcov_uart','w');f.write('%d');f.close()" % BOARDS[board]["cov_uart"]
    for attempt in (1, 2, 3):
        try:
            device_exec(seed, timeout=30)
        except Exception as e:                   # hil-residual: the transport dying mid-write
            log("brick: seed raised (%r) -- checking whether it landed anyway" % (e,))
        _ensure_cdc(board)                       # whatever happened, get the CDC back first
        if _seeded(board):
            log("brick: seeded /flash/.hilcov_uart=%d -- /rom (which normally carries it) is "
                "about to be erased" % BOARDS[board]["cov_uart"])
            return True
        log("brick: /flash/.hilcov_uart is not there after try %d" % attempt)
    log("brick: could NOT seed /flash/.hilcov_uart -- the bricked boot will log to USB before "
        "the CDC enumerates, so its markers will be invisible")
    return False


def _flash_blhost_imx(board, bad_romfs=False):
    """Provision golden on the mimxrt (RT1062) via the openmv-ota CLI's resident-SBL flash path
    (`flash factory`, firmware + the factory romfs): the CLI enters the resident SBL with machine.bootloader()
    (no jumper) and, running post-FCB, needs no FlexSPI config -- see openmv_ota.flash.imx. This
    replaces the harness's hand-rolled blhost sequence: the everyday golden flash now goes through
    the same tooling users ship with.

    bad_romfs=True is the no_slot brick: blank the whole OTA romfs region (both slots -> no valid
    trailer -> boot.py finds nothing bootable), leaving firmware + /flash intact -- via the CLI's
    `flash erase --romfs` (which enters the resident SBL and flash-erase-regions the romfs)."""
    # Mark where THIS golden's account of itself begins, so verify can tell a fresh mount
    # from the one it replaced (see verify_golden_uart).
    global _FLASH_MARK
    _FLASH_MARK = len(_CAP.raw) if _CAP is not None else 0
    if bad_romfs:
        # KEEP THE BOARD OBSERVABLE ACROSS THE BRICK. `.hilcov_uart` is baked into the ROMFS (see
        # _bench_files: /rom is the one volume that survives an armed watchdog), and the erase below
        # destroys that whole region -- so the very act that creates the condition under test also
        # removes the file telling the device which UART to log to. openmv_log then falls back to
        # its USB branch, and boot.py's markers are printed BEFORE the CDC has enumerated, i.e. into
        # nothing. Measured on the RT1060: a healthy, enumerated, REPL-answering board that produced
        # ZERO bytes on the marker UART *and* the console for 900 s, failing on `boot.no_slot` --
        # a marker it certainly printed. (Reading the console instead does NOT work, for that same
        # enumeration reason; it only steals the port the nudge-reset needs.)
        #
        # /flash survives a romfs erase and openmv_log searches it, so seed it there first.
        #
        # THE WRITE USUALLY LANDS; IT IS THE TRANSPORT THAT DIES. /flash on this board lives on
        # the same chip the firmware XIPs from, so programming it stalls execution and USB can
        # drop mid-exec -- mpremote then raises OSError(5) from in_waiting or from close()'s RTS
        # poke, having already sent the write. Believing that exception cost three CI runs: the
        # harness declared the seed failed, bricked the board anyway, and spent the whole timeout
        # waiting for markers, while the file was sitting on /flash the entire time.
        #
        # So do not trust the exception -- READ THE FILE BACK. Recover the CDC first (the nRST
        # pulse _ensure_cdc does is what brings it back), then check.
        # (seed_brick_marker() has already run, BEFORE the capture opened -- see the caller)
        log("brick: erase the OTA romfs region (both slots) -> openmv-ota flash erase --romfs")
        sh([ota("openmv-ota"), "flash", "erase", CFG["project"], "-b", board, "--romfs",
            "--sdk-home", CFG["sdk"], "--mpremote", ota("mpremote")], timeout=300)
        time.sleep(12)
        return
    # Golden: firmware + the factory (dual-slot) romfs, in ONE resident-SBL session -- the same
    # `flash factory` the Getting started page tells a customer to run.
    #
    # The CLI enters the SBL with machine.bootloader() over the CDC -- the first choice whenever
    # the CDC answers. When it does not (an app with an armed 100 ms watchdog reboots the board
    # under mpremote's handshake; the board fell off USB), the CLI waits `--in-bootloader` while
    # imx_kick_catch brings the SBL up from outside. The RT1062 SBL has no reset window, so the
    # nRST pulse a DFU board's reset-catch relies on cannot do that job alone.
    argv = [ota("openmv-ota"), "flash", "factory", CFG["project"], "-b", board,
            "--sdk-home", CFG["sdk"], "--mpremote", ota("mpremote"), *_register_args()]
    rc, out = 1, "CDC not responsive"
    if _cdc_responsive():
        log("flash factory -> %s (openmv-ota, resident SBL)" % board)
        rc, out = sh(argv, timeout=600, check=False)
    if rc != 0:
        log("flash factory -> %s: CDC route failed (%s) -- via the no-CDC SBL route"
            % (board, out.strip().splitlines()[-1] if out.strip() else rc))
        rc, out = imx_kick_catch(board, argv + ["--in-bootloader"], timeout=600)
        if rc != 0:
            raise RuntimeError("command failed (%d): %s\n%s" % (rc, argv + ["--in-bootloader"],
                                                                out[-2000:]))
    time.sleep(12)                                       # POR + FlexSPI re-enumerate as runtime


# A boot reports its mount in TWO forms, and both mean "a slot is up":
#   log.info("boot: mounted %s (payload %d)")                     -> "boot: mounted A"
#   log.warning("boot: rejected %s -> mounted %s (payload %d)")   -> "-> mounted B"
# Matching only the first missed every boot that got there by FALLBACK -- which is exactly what the
# negative scenarios do -- so corrupt/bad_key/bad_version all failed verify against a board that had
# booted correctly. Both forms end in "(payload N)", which is what _mounted_payload keys on, so the
# slot NAME never has to be parsed -- which is why the A/B rename did not touch this.
def _packed_version(v):
    """A dotted version as the device packs it into a trailer's payload_version -- what the boot line
    reports: `boot: mounted A (payload 16777216)` is 1.0.0, 16842752 is 1.1.0."""
    major, minor, patch = (int(x) for x in v.split("."))
    return (major << 24) | (minor << 16) | (patch << 8)


def _mounted_payload(line):
    """The payload_version out of a mount line, or None if it does not carry one."""
    if "payload " not in line:
        return None  # hil-residual: a mount line without a payload (older format)
    try:
        return int(line.split("payload ", 1)[1].split(")", 1)[0].strip())
    except ValueError:
        return None  # hil-residual: unparseable payload field


_MOUNT_MARKERS = ("boot: mounted", "-> mounted ")


def _mounted(line):
    return any(m in line for m in _MOUNT_MARKERS)


def verify_golden_uart(board, budget=300, golden="1.0.0", want_app=None):
    """verify_golden() without taking the REPL: read the board's own account off the UART.

    Same two claims as the mpremote version -- golden booted and mounted a valid romfs, and here is
    its device_id -- from `boot: mounted ...` and the bench app's `app: device_id ...` line. The
    mount claim must come from a boot AFTER this call (a stale marker would "verify" the image the
    flash replaced); the id may come from anywhere in the log, since a board's device_id does not
    change between boots.

    Why not just exec it: mpremote grabs the REPL with a Ctrl-C, which kills the running app
    (KeyboardInterrupt is a BaseException the app does not catch). On a board that takes ~33 s to
    enumerate, the retry loop around that probe reset the board out from under its own boot and
    reported "golden did not mount a valid romfs" against golden that was fine. Watching cannot do
    that -- it is the same UART the coverage markers already come from.
    """
    log("verify: golden boots + /rom mounts + device_id -- from the UART, REPL untouched")
    if _CAP is None:
        return verify_golden()               # no capture on this node: fall back to the REPL
    # "Fresh" means SINCE THE FLASH, not since this call: the boot being verified happens in
    # between (the flash's own :leave boots it, and _flash_arduino_cli waits for that). Keying off
    # this call instead would demand a SECOND boot that nothing ever triggers -- verify would sit
    # out its whole budget and fail a board whose golden had already come up perfectly.
    seen = _FLASH_MARK
    deadline = time.time() + budget
    while time.time() < deadline:
        fresh = _CAP.raw[seen:]
        mounts = [ln for ln in fresh if _mounted(ln)]
        if mounts:
            # ASSERT IT IS ACTUALLY GOLDEN. A scenario runs after the previous one may have PROMOTED
            # the device to the target, and if the golden reflash silently does not take, the board
            # simply keeps running that image. Everything downstream then measures the wrong thing:
            # observed on the N6, watchdog_bite opened its scored window with the device on
            # 1.1.0/FRONT and failed 28 minutes later on markers that could never have appeared.
            # The boot line carries the version, so this costs nothing and fails in seconds.
            payload = _mounted_payload(mounts[-1])
            want = _packed_version(golden)
            if payload is not None and payload != want:
                raise RuntimeError(
                    "%s booted payload %d, expected golden %s (%d) -- the golden flash did not take, "
                    "so this scenario would run against the wrong image. Last mount: %r"
                    % (board, payload, golden, want, mounts[-1]))
            # ASSERT THE RIGHT BENCH APP IS RUNNING. Every scenario's golden is 1.0.0, so the
            # payload check above cannot tell one scenario's app from another's -- a golden flash
            # that silently does not take leaves the PREVIOUS scenario's app in place and the run
            # measures the wrong thing until it times out. Seen on the N6: `watchdog_bite` ran the
            # `watchdog` app (identical but for the stop-feeding step), looked perfectly healthy on
            # the UART, and failed 15 minutes later on wdt.bit/wdt.stop that could never appear.
            if want_app is not None:
                tags = [ln.split("app: scenario ", 1)[1].strip()
                        for ln in fresh if "app: scenario " in ln]
                if tags and tags[-1] != want_app:
                    raise RuntimeError(
                        "%s is running the %r bench app but this scenario needs %r -- the golden "
                        "flash did not take. Both goldens are 1.0.0, so the version check cannot "
                        "see this." % (board, tags[-1], want_app))
            ids = [ln.split("app: device_id ", 1)[1].strip()
                   for ln in _CAP.raw if "app: device_id " in ln]
            if ids:
                log("verify: golden mounted (payload %s); device_id %s" % (payload, ids[-1]))
                return ids[-1]
        time.sleep(2)
    # Do not fail the run on the WATCHING path alone. If the markers did not arrive -- a boot that
    # landed at the very edge of the budget, a capture that lost lines -- fall back to the REPL
    # verify every other board uses. It costs the running app (mpremote Ctrl-C's it), which is
    # harmless here: run_cycle hard-resets before the scored window anyway.
    log("verify: no mount+device_id on the UART within %ds -- falling back to the REPL verify"
        % budget)
    log("verify: last UART lines were:\n%s" % "\n".join(_CAP.raw[-20:]))
    return verify_golden()


def verify_golden():
    """Confirm golden booted + mounted a valid romfs, and read the device_id in the SAME early exec.
    Returns the device_id.

    Folding the id read in here (rather than a later, separate device_exec) is what makes the wdt
    scenarios work on fast-boot boards. Golden's app arms a 100 ms watchdog once network bring-up
    finishes; after that, any REPL drop stops the feed loop and the watchdog bites -> the port drops
    and mpremote fails. This exec runs at BOOT -- /rom mounts seconds before the network is up -- so
    it lands inside the pre-arm window (and self-heals: a bite just resets the board, and a retry
    catches the next fresh boot). A separate device_id() call ran later, raced the arm, and lost on
    the RT (fast WiFi) -- Errno 5 before the OTA cycle even started."""
    log("verify: golden boots + /rom mounts + main.py present (uncompiled) + device_id")
    last = ""
    for _ in range(8):                       # the board may still be (re)booting after a flash
        time.sleep(5)
        try:
            _rc, last = device_exec(
                'import os, openmv_ota; r=os.listdir("/"); '
                'print("ROMOK", ("rom" in r) and ("main.py" in os.listdir("/rom"))); '
                'print("DEVID", openmv_ota.identity().get("device_id"))',
                timeout=30, check=False)
            if "ROMOK True" in last:
                for line in last.splitlines():
                    if line.startswith("DEVID "):
                        return line.split(" ", 1)[1].strip()
                raise RuntimeError("golden mounted romfs but reported no device_id:\n" + last)
        except Exception as e:
            last = str(e)
    raise RuntimeError("golden did not mount a valid romfs:\n" + last)


def dirty_coproc_partition():
    """Overwrite the start of the coprocessor partition (index 1) so it DIFFERS from the bundled
    coproc romfs, forcing the app's sync() to RE-APPLY it (the partition.prepare/write +
    sync.applying/applied path) rather than skip. MRAM persists the partition across golden flashes
    -- once applied it matches the bundle forever -- so the coproc scenario must actively dirty it to
    stay deterministic (else it degrades to the coproc_skip path). Writes 0xFF over the first block
    via the ranged rom_ioctl the OTA installer uses; sync() then rewrites the real romfs back."""
    # Interrupts OFF around each 256 B slice, exactly as the device's _write_masked does: an
    # interrupt taken mid-program wedges the Alif MRAM controller, and that needs a power cycle.
    device_exec(
        "import vfs, machine\n"
        "vfs.rom_ioctl(3, 1, 0, 4096)\n"            # ranged WRITE_PREPARE the first block (idx 1)
        "ff = b'\\xff' * 256\n"                     # 0xFF -> no longer the coproc romfs magic
        "for o in range(0, 4096, 256):\n"
        "    s = machine.disable_irq()\n"
        "    vfs.rom_ioctl(4, 1, o, ff)\n"
        "    machine.enable_irq(s)",
        timeout=30)


COPROC_BLOB_BYTES = 192 * 1024
_COPROC_NONCE = None


def write_coproc_payload(project, board, nonce=None):
    """Give the coprocessor image enough bytes to STRESS the partition write, plus a per-run nonce.

    The scaffolded app-coprocessor is a ~1 KB romfs -- ONE 4 KB chunk. An interrupt taken mid MRAM
    program wedges the AE3 until a power cycle (see _write_masked in the device runtime); on the
    bench the unmasked write died anywhere from chunk 0 to chunk 43 under the logger's UART load, so
    a one-chunk image passes WITH OR WITHOUT the fix and proves nothing. 192 KB is 48 chunks,
    written by the app's real sync() under its real interrupt load (logger UART, WiFi).

    The nonce is what coproc_he_boot_check() asks the helper core to read back: only an image
    written THIS run carries it. Returns the nonce, or None for a board without a coprocessor."""
    d = os.path.join(project, "app-coprocessor")
    if "coproc_boot" not in BOARDS[board] or not os.path.isdir(d):
        return None
    blob, block = bytearray(), hashlib.sha256(b"openmv-ota hil coproc blob").digest()
    while len(blob) < COPROC_BLOB_BYTES:                # deterministic, non-repeating bytes, so a
        block = hashlib.sha256(block).digest()          # misplaced or stale chunk fails readback
        blob += block
    with open(os.path.join(d, "hil_blob.bin"), "wb") as f:
        f.write(bytes(blob[:COPROC_BLOB_BYTES]))
    nonce = nonce or "%s-%d-%d" % (board, int(time.time()), os.getpid())
    with open(os.path.join(d, "hil_nonce.txt"), "w") as f:
        f.write(nonce)
    return nonce


# Runs on the MAIN core after the coproc scenario scored: boot the helper core and have IT read the
# partition. Its print() comes back over the OpenAMP "vm" endpoint as "❯ HEROM <nonce> <size>".
# The task is marshalled to the other core and must stay under its 500-byte mpy limit.
_HE_PROBE = (
    "import time, openamp\n"
    "@openamp.async_remote\n"
    "async def p(ept):\n"
    "    import os\n"
    "    print('HEROM', open('/rom/hil_nonce.txt').read(), os.stat('/rom/hil_blob.bin')[6])\n"
    "openamp.RemoteProc(%d).start()\n"
    "t = time.ticks_ms()\n"
    "while time.ticks_diff(time.ticks_ms(), t) < 8000:\n"
    "    time.sleep_ms(50)\n")


def coproc_he_boot_check(board, nonce):
    """Prove the helper core BOOTS the image sync() just wrote -- not merely that bytes landed.

    The partition readback inside _partition_apply proves the write; this proves the consumer: the
    helper core starts, mounts partition 1 as its /rom, and reads back this run's nonce and the
    stress blob's size. Returns (ok, why)."""
    for _attempt in range(3):
        rc, out = device_exec(_HE_PROBE % BOARDS[board]["coproc_boot"], timeout=60, check=False)
        m = re.search(r"HEROM (\S+) (\d+)", out or "")
        if m is not None:
            break
        # A port race ("failed to access /dev/ttyACM0 (it may be in use)") right after the scored
        # window is not the helper core failing -- measured on the PR #91 gate. Waiting alone was not
        # enough on the #92 gate: after the golden DFU flash the AE3's USB stayed enumerated as its
        # DFU device (the documented Alif re-enumeration flakiness) while the app ran fine on the
        # UART, so there was no CDC to wait for. _ensure_cdc brings the port back (J-Link reset if
        # it must -- harmless here: sync() already applied, and the partition persists), then ask
        # once more; only a board that stays silent fails the check.
        _ensure_cdc(board)
    if m is None:
        return False, "the helper core never answered (rc=%s): %s" % (rc, (out or "").strip()[-300:])
    if m.group(1) != nonce or int(m.group(2)) != COPROC_BLOB_BYTES:
        return False, "the helper core read nonce=%s size=%s, expected nonce=%s size=%d" % (
            m.group(1), m.group(2), nonce, COPROC_BLOB_BYTES)
    return True, "the helper core booted the new image (nonce %s, %d-byte blob)" % (
        nonce, COPROC_BLOB_BYTES)


def _key_files():
    """The two files a key rotation, revocation or retirement rewrites."""
    return [CFG["project"] + "/keys/trusted_keys.json", CFG["project"] + "/openmv-ota.toml"]


_KEYS_SAVED = ".hil-before-retire"


def retire_signer():
    """Revoke the project's signing key, rotate to the next and retire the revoked one, so the
    next build is signed at the next certificate epoch. The key files are saved beside
    themselves first: restore_keys() puts them back, which is also how the `retire` scenario
    signs with the retired key in its second phase."""
    restore_keys()                                   # a run that died after its retirement
    for f in _key_files():
        shutil.copyfile(f, f + _KEYS_SAVED)
    rc, out = sh("%s project keys status %s" % (ota("openmv-ota"), CFG["project"]))
    signer = re.search(r"signing key:\s+ota (0x[0-9a-f]{4})", out).group(1)
    for cmd in ("revoke %s" % signer, "rotate", "retire"):
        rc, out = sh("%s project keys %s %s" % (ota("openmv-ota"), cmd, CFG["project"]))
        log("keys %s: %s" % (cmd, out.strip().splitlines()[0]))


def restore_keys():
    """Put back the key files retire_signer() saved (nothing to do when it never ran). The
    bench project outlives the run, so a retirement left in place would cost the pool a key
    every run and move every later golden to a new epoch."""
    for f in _key_files():
        if os.path.exists(f + _KEYS_SAVED):
            os.replace(f + _KEYS_SAVED, f)
            log("keys: restored %s" % os.path.basename(f))


def publish_update(board, version, variant="delta"):
    log("publish: %s (variant=%s, rollout 100%%)" % (version, variant))
    set_version(version)
    if variant == "retire":
        retire_signer()                # this release: the next key, at the next epoch
    elif variant == "retired_key":
        restore_keys()                 # this one: the retired key, under its old certificate
    penv = dict(os.environ, PATH=CFG["sdk"] + "/make:" + os.environ["PATH"],
                SSL_CERT_FILE=CFG["ca_node"])
    # --allow-republish: the bench server accumulates versions across runs, so this
    # target may not be strictly newer than a prior run's -- the device is what gates
    # (it re-flashes to golden 1.0.0 each run, and its rollback floor resets with it).
    build = [ota("openmv-ota"), "build", "ota-romfs", CFG["project"], "-b", board,
             "--allow-dev-key", "--allow-republish"]
    if variant in ("full", "corrupt_sha"):
        # Force a full (non-delta) release: point --delta-from at an empty dir so no golden
        # resolves (build_ota_romfs -> "full image only"), and the device installs the full rep.
        # corrupt_sha needs a full image so the tamper can hit the sha256 gate cleanly (a delta's
        # decompressed patch has structure a naive flip would break at the parser, not the sha).
        nodelta = tempfile.mkdtemp(prefix="hil-nodelta-")
        build += ["--delta-from", nodelta]
        # A full-only build does NOT produce a .delta.gz, but a prior delta build left one in
        # the build dir -- and `client release publish` uploads every artifact present, so the server
        # rejects (delta uploaded, manifest declares none). Drop the stale delta first.
        # (Belt and braces: `client release publish` now uploads only what the SIGNED manifest declares,
        # so a stale delta on disk is ignored rather than rejected by the server. Clearing it
        # keeps the build dir honest, and the glob covers the v2 per-base naming.)
        sh("rm -f %s/build/%s-ota.delta*.gz" % (CFG["project"], board), check=False)
    subprocess.run(build, env=penv, check=True, timeout=900)
    _s = artifact_sizes(board)   # log the real download sizes -> ota_metrics.py folds them per run
    log("OTA sizes: manifest=%s  full=%s  delta=%s%s"
        % (_human(_s.get("manifest")), _human(_s.get("full_img_gz")), _human(_s.get("delta_gz")),
           ("  (delta=%.1f%% of full)" % (100.0 * _s["delta_gz"] / _s["full_img_gz"])
            if _s.get("delta_gz") and _s.get("full_img_gz") else "")))
    subprocess.run([ota("openmv-ota"), "client", "release", "publish", CFG["project"], "-b", board,
                    "--server", CFG["server"], "--token", CFG["token"], "--allow-republish",
                    # stage it to the whole default cohort: --percent is the trigger, and
                    # the cohort defaults to __default__ (the devices nobody assigned)
                    "--percent", "100"], env=penv, check=True, timeout=180)
    if variant == "corrupt":
        _tamper(board, "image")        # post-erase integrity failure -> retry -> golden BACK
    elif variant == "corrupt_sha":
        _tamper(board, "image_body")   # decompresses fine, sha256 mismatches -> retry -> golden BACK
    elif variant == "bad_sig":
        _tamper(board, "manifest")     # pre-erase signature failure -> reject, stays golden
    elif variant == "bad_key":
        _tamper(board, "manifest_key")  # pre-erase untrusted-key failure -> reject, stays golden


def tamper_manifest_bytes(data, which):
    """Corrupt ONE field of a manifest.bin (in place), then re-seal the trailing crc32, so the
    device reaches the specific reject gate we mean to test. A naive mid-stream flip lands in the
    header or body (-> "crc mismatch") depending on manifest size, rejecting BEFORE the boundary
    under test is ever reached.
      which="manifest"     -> flip a SIGNATURE byte: parse + certificate pass, verify() fails.
      which="manifest_key" -> flip a byte of the certificate's PUBLIC KEY (not its first byte,
                              which the parse wants at 0x04): the root's signature over the
                              certificate no longer verifies -> "untrusted key".
    Shared by the server-store tamper (_tamper) and the file-transport legs, which tamper the
    local artifact before staging it on the SD card. Returns the flipped offset."""
    import struct
    import binascii
    hdr = "<4sIIIIi"                                 # magic, hver, body_size, sig_size, cert, alg
    hsize = struct.calcsize(hdr)                     # 24; the certificate follows, then the body
    _, _, body_size, sig_size, cert_size, _ = struct.unpack_from(hdr, data, 0)
    body_end = hsize + cert_size + body_size + sig_size   # crc covers data[:body_end]
    pubkey_off = hsize + 24 + 1                      # certificate: magic,ver,kind,root,epoch,alg = 24
    off = pubkey_off if which == "manifest_key" else hsize + cert_size + body_size
    data[off] ^= 0xFF                                # break exactly that field, nothing else
    crc = binascii.crc32(bytes(data[:body_end])) & 0xFFFFFFFF
    struct.pack_into("<I", data, body_end, crc)      # re-seal so parse (+ key, for sig) pass
    return off


def _tamper_image_body(target, manifest_path, board):
    """Make the stored image decrypt and decompress cleanly but hash differently.

    The artifact is encrypted, so a flip in the file is noise (that is the `image` tamper).
    To reach the SHA gate -- the boundary this scenario exists for -- the image has to come
    apart and go back together: unwrap the content key with the project's board key, decrypt,
    flip a byte in the decompressed image, re-gzip, and re-encrypt under the SAME key and iv,
    because the manifest that names them is signed and must stay untouched.

    The ciphertext has to stay the length the signed manifest declares. Recompressing a
    changed image can come out longer, so the level is walked down until it fits and the
    stream is zero-padded back to length -- trailing bytes after a gzip stream are never read.
    """
    import gzip

    from pathlib import Path

    from openmv_ota.ota import payload
    from openmv_ota.ota.manifest import parse_manifest
    from openmv_ota.project import passphrase as passphrase_mod
    from openmv_ota.project import payload_keys as payload_mod
    from openmv_ota.project.project import ProjectPaths

    body = parse_manifest(open(manifest_path, "rb").read()).body
    name = os.path.basename(target)
    rep = next(r for r in body["representations"] if r["url"].rsplit("/", 1)[-1] == name)
    enc = rep["enc"]

    phrase, _ = passphrase_mod.resolve_passphrase(CFG["project"])
    # Path(), not the bare string: ProjectPaths builds its members with `/`, and CFG holds
    # the project as a str -- which raised `unsupported operand type(s) for /` in the middle
    # of a bench run, where the cheapest bug costs four minutes to see.
    keys = payload_mod.read(ProjectPaths(Path(CFG["project"])).private_keys_dir, phrase)[board]
    key_id, wrap = payload.select_wrap(enc["wraps"], keys)
    content_key = payload.unwrap_key(keys[key_id], wrap)
    iv = bytes.fromhex(enc["iv"])

    with open(target, "rb") as f:
        ciphertext = f.read()
    gz = payload.decrypt(ciphertext, content_key, iv, enc["size"])
    # The re-gzipped image has to fit the length the signed manifest declares, so the change
    # has to make the image MORE compressible, not less. A one-byte flip does the opposite:
    # it breaks a run of identical bytes in two, and a slot image is mostly such runs (16 MB
    # of payload gzips to ~35 KB), so every flip and every level came out LONGER than the
    # original -- measured, not guessed. Overwriting a window of varied bytes with a constant
    # run always shrinks it instead, changes the image, and leaves its length alone. Whatever
    # slack is left is zero-padded: bytes after the end of a gzip stream are never read.
    raw = bytearray(gzip.decompress(gz))
    # Re-gzipped for the inflate window the device was told (the rep's `wbits`, e.g. the
    # Nicla's 4 KiB): one made for deflate's 32 KiB fails the device's inflate (OSError 22)
    # before the sha256 gate this scenario is here to reach.
    from openmv_ota.build.romfs import _gz
    wbits = rep.get("wbits")
    window = 1024
    step = max(window, len(raw) // 64)
    fit = None
    for start in range(0, max(1, len(raw) - window), step):
        chunk = raw[start:start + window]
        if len(set(chunk)) == 1:                  # already a constant run: nothing to flatten
            continue
        fill = b"\x00" if chunk[0] else b"\xFF"    # a byte the window does not already start with
        candidate = bytes(raw[:start]) + fill * window + bytes(raw[start + window:])
        regz = _gz(candidate, wbits) if wbits else gzip.compress(candidate, 9, mtime=0)
        if len(regz) <= len(gz):
            fit = (start, regz)
            break
    if fit is None:
        raise RuntimeError("no flattened window re-gzips inside the signed length")
    mid, regz = fit
    regz += b"\x00" * (len(gz) - len(regz))
    _iv, retamped = payload.encrypt(regz, content_key, iv)   # the signed iv, deliberately
    with open(target, "wb") as f:
        f.write(retamped)
    return mid


def _tamper(board, which):
    """Flip a byte in the JUST-published artifact in the LOCAL server store, to exercise a
    device integrity path that a clean release can't:
      which="image"    -> the offered .delta.gz/.img.gz: the download decompress/sha256 fails
                          AFTER the FRONT erase commits -> retries exhaust -> reboot to golden.
      which="manifest" -> the manifest.bin: its signature no longer covers the mutated bytes
                          -> the device refuses it BEFORE erasing -> stays on golden.
    Needs the harness to run ON the server node (the artifact store is local); raises loudly
    otherwise so a tamper scenario can't silently degrade into a clean install."""
    import glob
    root = CFG["artifacts"]
    imgs = sorted(glob.glob("%s/artifacts/rel_*/%s-ota.*.gz*" % (root, board)),
                  key=os.path.getmtime)
    if not imgs:
        raise RuntimeError("no published artifact for %s under %s -- tamper scenarios need the "
                           "harness on the server node (co-located store)" % (board, root))
    newest = imgs[-1]                                    # the release we just published
    rel = os.path.basename(os.path.dirname(newest))      # rel_<id>, shared by image + manifest
    if which in ("manifest", "manifest_key"):
        # Corrupt one FIELD, then re-seal the trailing crc32, so the device reaches the
        # specific reject gate we mean to test. A naive mid-stream flip lands in the header
        # (key_id -> "untrusted key") or body (-> "crc mismatch") depending on manifest size,
        # rejecting BEFORE the target check runs -- the boundary we mean to test is never hit.
        #   which="manifest"     -> flip a SIGNATURE byte: parse + certificate pass, verify() fails.
        #   which="manifest_key" -> flip a certificate PUBKEY byte: the root check misses.
        target = "%s/manifests/%s/manifest.bin" % (root, rel)
        with open(target, "r+b") as f:
            data = bytearray(f.read())
        off = tamper_manifest_bytes(data, which)
        with open(target, "r+b") as f:
            f.write(data)
        log("  tampered %s byte@%d of %s (crc re-sealed)" % (which, off, os.path.basename(target)))
        return
    if which == "image_body":
        # Flip a byte in the DECOMPRESSED image, then re-gzip: it decompresses cleanly (unlike
        # the mid-stream flip below), but its sha256 no longer matches the SIGNED (unchanged)
        # manifest -> the device's integrity gate (the sha256 trust boundary, install.reject_sha)
        # rejects it AFTER the FRONT erase -> retries exhaust -> golden BACK. Needs a full image
        # (see publish_update): a delta's decompressed patch has structure a flip would break at
        # the patch parser, not the sha. Size is unchanged (a 1-byte flip), so only the sha moves.
        # Select the FULL image by its own name. "not *.delta.gz" was the v1 test and it no
        # longer excludes anything -- v2 deltas are named `-ota.delta-<base>.gz`.
        fulls = [p for p in imgs
                 if os.path.dirname(p).endswith(rel) and ".img.gz" in os.path.basename(p)]
        target = fulls[-1] if fulls else newest
        mid = _tamper_image_body(target, "%s/manifests/%s/manifest.bin" % (root, rel), board)
        log("  tampered image_body byte@%d of %s (re-gzipped; sha256 now mismatches)"
            % (mid, os.path.basename(target)))
        return
    # image: mid-stream flip -> the download decompress/sha256 fails AFTER the slot erase.
    # The artifact is ciphertext, so a flipped byte lands in a CBC block and comes out of the
    # decryptor as noise -- which is the same failure this ever tested ("the image this device
    # downloads is corrupt"), reached one layer earlier.
    #
    # EVERY representation gets flipped, not just one. A v2 release ships a full image AND one
    # delta per base version, and the device picks whichever matches the release it is running
    # -- so corrupting a single artifact leaves the scenario at the mercy of that choice. It
    # already bit: this used to target `*.delta.gz`, the v1 name, so under v2 it flipped the
    # full image while the device happily installed the untouched delta and the scenario failed
    # with `install.armed` where it expected a fallback. Tampering the whole set makes the test
    # say what it means -- "the image this device downloads is corrupt" -- whatever it picks.
    reps = [p for p in imgs if os.path.dirname(p).endswith(rel)]
    for target in reps:
        with open(target, "r+b") as f:
            f.seek(0, 2)
            n = f.tell()
            mid = n // 2                                 # flip one byte mid-stream
            f.seek(mid)
            b = f.read(1)
            f.seek(mid)
            f.write(bytes([b[0] ^ 0xFF]))
        log("  tampered %s byte@%d of %s" % (which, mid, os.path.basename(target)))


def _same_device(recorded, uid):
    """Whether a server record belongs to the board whose unit id is ``uid``.

    The server qualifies a device id with the board it came from --
    `OPENMV_RT1060:332829D7...` -- because the unit id is only unique among boards of the
    same type. The UART
    reports the RAW unit id, so a bare `==` matched nothing: every server-scored leg then
    waited out its whole timeout on `None/None` while the board had already installed,
    confirmed and promoted. Match the suffix, so the harness reads whichever form the server
    is keying by today."""
    if not recorded:
        return False
    return recorded == uid or recorded.rsplit(":", 1)[-1] == uid


def device_record():
    """All device records from the server admin API."""
    import urllib.request
    import ssl
    ctx = ssl.create_default_context(cafile=CFG["ca_node"])
    try:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    except Exception:
        pass
    req = urllib.request.Request(CFG["server"] + "/api/v1/admin/devices",
                                 headers={"Authorization": "Bearer " + CFG["token"]})
    data = json.load(urllib.request.urlopen(req, context=ctx, timeout=15))
    items = data if isinstance(data, list) else data.get("devices", data.get("items", []))
    # the newest-installed record for this product is the one whose version moves; return all
    return items


def _admin(method, path, body=None):
    """One call to the bench server's admin API, as device_record() makes it."""
    import ssl
    import urllib.request
    ctx = ssl.create_default_context(cafile=CFG["ca_node"])
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    req = urllib.request.Request(CFG["server"] + "/api/v1/admin" + path, method=method,
                                 data=None if body is None else json.dumps(body).encode(),
                                 headers={"Authorization": "Bearer " + CFG["token"],
                                          "Content-Type": "application/json"})
    return json.load(urllib.request.urlopen(req, context=ctx, timeout=15))


def pin_device(devid, version):
    """Pin the camera to the release just published as ``version`` (the newest of that name)."""
    rels = _admin("GET", "/releases?limit=50").get("releases", [])
    rid = next(r["release_id"] for r in rels if r.get("version") == version)
    _admin("PATCH", "/devices/%s/pin" % devid, {"release_id": rid})
    log("pin: %s -> %s (%s)" % (devid[:12], version, rid))


def unpin_device(devid):
    """Clear the camera's pin: a pin overrides every rollout, so one left by a scenario would
    steer every scenario after it on this leg's server. Best effort: a scenario that pins
    nothing must not fail on it."""
    try:
        _admin("PATCH", "/devices/%s/pin" % devid, {"release_id": None})
    except Exception as e:
        log("pin: could not clear %s (%s)" % (devid[:12], e))


def device_id():
    """This unit's hardware id (matches the server's device record), read off the board."""
    rc, out = device_exec('import openmv_ota; print("DEVID", openmv_ota.identity().get("device_id"))')
    for line in out.splitlines():
        if line.startswith("DEVID "):
            return line.split(" ", 1)[1].strip()
    raise RuntimeError("could not read device_id:\n" + out)


# ---------------------------------------------------------------------------
# File-transport cycle -- the classic boards (OPENMV2/3/4, single-image mode).
#
# These builds have no TLS stack (the F427 has no `ssl` module at all), so their real-world
# update path is install() from a file on the SD card -- and that is exactly what this cycle
# exercises, end to end on hardware: build golden 1.0.0, flash it over DFU, build the signed
# update artifacts, stage them on the SD card over the USB-CDC, run
# install("/sdcard/<board>-manifest.bin"), and probe the outcome after the reboot.
#
# No server, no marker UART: the evidence is the CDC. The install's own log lines land in the
# exec output (openmv_log ENABLED -> the USB REPL), and the post-boot status probe says whether
# the version moved and the trial confirmed. That is the same evidence the manual bring-up used
# to prove all three boards.
# ---------------------------------------------------------------------------
def file_bench_main_py():
    """The classic boards' bench app: confirm a fresh trial, then idle. No network bring-up and
    no run() -- the harness drives install() over the CDC -- and kept deliberately tiny: the M4
    has a 39 KB heap, so every statement this app runs before confirm() is heap the trial boot
    must afford. The prints land on the USB REPL where the harness's probes can see them."""
    return (
        "import time\n"
        "import openmv_ota\n"
        "try:\n"
        "    st = openmv_ota.status()\n"
        "    print('BENCH boot', st.get('payload_version'), st)\n"
        "    if st.get('trial'):\n"
        "        openmv_ota.confirm()\n"
        "        print('BENCH confirmed')\n"
        "except Exception as e:\n"
        "    print('BENCH app error', repr(e))\n"
        "while True:\n"
        "    time.sleep(1)\n"
    )


def file_prepare(board, checkout):
    """prepare()'s file-transport twin: refresh the project's vendored runtime from the checkout
    under test, turn the device log on (to the USB REPL -- no marker UART on these nodes), and
    write the minimal confirm-on-trial app."""
    log("prepare: refresh vendored runtime + file bench app")
    dev = checkout + "/src/openmv_ota/build/device"
    sh("cp -rf %s/openmv_ota/. %s/app/lib/openmv_ota/" % (dev, CFG["project"]))
    sh("cp -rf %s/openmv_cloud/. %s/app/lib/openmv_cloud/ 2>/dev/null || true" % (dev, CFG["project"]))
    sh("mkdir -p %s/app/lib/openmv_backup && cp -rf %s/openmv_backup/. %s/app/lib/openmv_backup/"
       % (CFG["project"], dev, CFG["project"]))
    _vendor_device(dev, CFG["project"])
    # ENABLED=True with UART=None -> the log goes to sys.stdout (the USB REPL), so the install's
    # own account ("install: installed + armed", "install: reject bad signature") arrives inside
    # the mpremote exec output this cycle scores. Fail LOUD if the sed didn't take, exactly like
    # prepare()'s watchdog flip -- a silent miss would score a healthy install as evidence-free.
    logpy = "%s/device/openmv_log.py" % CFG["project"]
    sh("sed -i 's/^ENABLED = False/ENABLED = True/' " + logpy)
    sh("grep -q '^ENABLED = True' " + logpy)
    open(CFG["project"] + "/app/main.py", "w").write(file_bench_main_py())
    _ensure_cdc(board, allow_erase=True)     # no-op today (no J-Link on these nodes); keeps the shape


def _declared_full_name(manifest_path):
    """The filename the signed manifest gives its full image."""
    from openmv_ota.ota.manifest import parse_manifest

    body = parse_manifest(open(manifest_path, "rb").read()).body
    rep = next(r for r in body["representations"] if r["format"] == "full")
    return rep["url"].rsplit("/", 1)[-1]


def file_publish(board, version):
    """Build the signed update artifacts locally (there is no server to publish to):
    <board>-manifest.bin + <board>-ota.img.gz.enc in the project's build/. Always a FULL image --
    single-image mode has no delta base to patch against after the slot is erased."""
    log("build: ota-romfs %s (update %s)" % (board, version))
    set_version(version)
    penv = dict(os.environ, PATH=CFG["sdk"] + "/make:" + os.environ["PATH"])
    subprocess.run([ota("openmv-ota"), "build", "ota-romfs", CFG["project"], "-b", board,
                    "--allow-dev-key", "--allow-republish"],
                   env=penv, check=True, timeout=900)


def file_stage(board, tamper=None):
    """Stage the artifacts on the board's SD card over the USB-CDC (mpremote cp), optionally
    tampering the manifest's signature first -- the SAME byte the server-store tamper flips, so
    the file leg reaches the same reject gate (verify() fails; parse + key lookup pass). Returns
    the on-device manifest path install() is given."""
    bdir = "%s/build" % CFG["project"]
    man = "%s/%s-manifest.bin" % (bdir, board)
    # The artifact the manifest names -- which is the ENCRYPTED one. Staging the plaintext
    # .gz beside it would leave the device resolving a filename that is not there.
    img = "%s/%s" % (bdir, _declared_full_name(man))
    if tamper is not None:
        data = bytearray(open(man, "rb").read())
        off = tamper_manifest_bytes(data, tamper)
        man = "%s/%s-manifest-tampered.bin" % (bdir, board)
        open(man, "wb").write(bytes(data))
        log("stage: tampered %s byte@%d (crc re-sealed)" % (tamper, off))
    dev_man = "/sdcard/%s-manifest.bin" % board
    log("stage: cp image + manifest -> /sdcard (USB-CDC)")
    _mpremote(["cp", img, ":/sdcard/%s" % os.path.basename(img)], timeout=300)
    _mpremote(["cp", man, ":" + dev_man], timeout=120)
    return dev_man


def _wait_cdc(budget=120):
    """Wait for the USB-CDC to answer after a reboot, via _cdc_responsive (connect, then the
    non-destructive `resume`).

    A bare `connect` loop here is the reset storm that WEDGES the M7s: every failed attempt
    soft-resets the board, and after enough of them the soft-reset raw-REPL handshake fails
    deterministically while `resume` still answers. Measured on OPENMV4's file_full (PR #90 gate):
    the install rebooted fine, this loop then hammered the booting trial for 120 s, reported
    "no CDC", and the next scenario's DFU catch timed out on a board that was up the whole time."""
    deadline = time.time() + budget
    while time.time() < deadline:
        if _cdc_responsive():
            return True
        time.sleep(3)
    return False


def _payload_version(vstr):
    """The encoded payload_version int for an app-version string -- what status() reports and
    what the manifest/trailer carry. Imported from the installed tool so the harness can never
    drift from the real encoding."""
    from openmv_ota.ota.version import encode_app_version
    return encode_app_version(vstr)


def file_probe(retries=3):
    """(payload_version, confirmed, trial) off the board's own status(), over the CDC. Retries
    transport errors only -- the parsed answer, whatever it says, is the verdict.

    payload_version, NOT a version string: status() carries the ENCODED int (there is no
    "version" key in it -- the app-version string lives in identity()). Callers compare against
    encode_app_version(target), the same encoding the manifest and trailer carry."""
    code = ("import openmv_ota\n"
            "s = openmv_ota.status()\n"
            "print('PROBE|%s|%s|%s' % (s.get('payload_version'), s.get('confirmed'), "
            "s.get('trial')))\n")
    for attempt in range(retries):
        rc, out = device_exec(code, timeout=90, check=False)
        if "PROBE|" not in out:
            # A wedged soft-reset handshake (see _wait_cdc) fails every `connect` while `resume`
            # still answers -- status() needs no reset, so ask that way before retrying.
            rc, out = sh([ota("mpremote"), "resume", "connect", CFG["acm"], "exec", code],
                         timeout=90, check=False, quiet=True)
        for line in reversed(out.splitlines()):
            if line.startswith("PROBE|"):
                _, v, confirmed, trial = line.strip().split("|")
                return int(v), confirmed == "True", trial == "True"
        log("  (probe attempt %d/%d got no PROBE line, retrying)" % (attempt + 1, retries))
        time.sleep(5)
    raise RuntimeError("status probe never answered over the CDC:\n%s" % out[-1500:])


def _install_touched_flash(out):
    """True when the exec output shows the install reached the ERASE (or beyond) -- the boundary
    a pre-erase refusal must never cross. Keyed on the flash-touching lines ("install: erasing",
    "install: writing", the armed line), NOT on "install: staged": that line stages the INSTALLER
    CODE before the vet ever runs, and the classics' frozen fallback logs "install: staged frozen
    installer (exec would not fit)" on every call -- which scored the M7's textbook pre-erase
    refusal as erased=True on its first fleet leg."""
    return ("install: erasing" in out) or ("install: writing" in out) \
        or ("installed + armed" in out)


def _device_raised(out):
    """True when the exec output shows the DEVICE raising out of install() -- a MicroPython
    traceback, whose frames are `<stdin>`. NOT mpremote's own: a successful install() reboots
    the board mid-exec, the CDC dies under mpremote, and its teardown prints a HOST traceback
    (serialposix RTS/ioctl EIO frames). Measured on the M4's first fleet leg: a flawless install
    scored as "install raised: OSError: EIO" because the two were not distinguished. A host
    traceback never contains a `<stdin>` frame; a device one always does."""
    return "Traceback" in out and "<stdin>" in out


def run_file_scenario(args, spec, trace, phase):
    """Drive one file-transport scenario end to end. Returns a run_cycle-shaped result dict;
    the caller's shared scoring (empty expect/forbid) reduces to result["reached_end"]."""
    board = args.board
    phase("prepare", lambda: file_prepare(board, args.checkout))
    if not args.skip_provision:
        phase("build_golden", lambda: build_golden(board))
        phase("flash_golden", lambda: flash_golden(board))
    if not _wait_cdc():
        raise RuntimeError("no CDC after the golden flash -- board never enumerated")
    golden_v = _payload_version("1.0.0")
    pre_v, _, _ = file_probe()
    log("golden up: payload_version %d" % pre_v)
    if pre_v != golden_v:
        raise RuntimeError("golden probe says payload_version %r, expected %d (1.0.0) -- the "
                           "flash did not take" % (pre_v, golden_v))
    tamper = "manifest" if args.scenario == "file_bad_sig" else None
    if not args.skip_publish:
        phase("publish", lambda: file_publish(board, args.target))
        trace["metrics"] = artifact_sizes(board)
    dev_man = phase("stage", lambda: file_stage(board, tamper=tamper))
    # install() REBOOTS the board on success, so the exec dies with a transport error -- that is
    # the expected shape of a PASS, and why check=False. Its output up to the reboot carries the
    # device's own account (openmv_log -> USB REPL), kept in the trace as the run's device log.
    log("install: exec openmv_ota.install(%r)" % dev_man)
    code = "import openmv_ota\nopenmv_ota.install(%r)\n" % dev_man
    s = time.time()
    # ONE mpremote call, deliberately not device_exec: its retry loop re-runs the exec on
    # transient port errors, and a SUCCESSFUL install() reboots the board mid-exec -- which IS a
    # transient port error. A retry would then re-run install() on the freshly-armed trial.
    _, out = sh([ota("mpremote"), "connect", CFG["acm"], "exec", code],
                timeout=args.timeout, check=False, quiet=True)
    trace["phases"]["install"] = round(time.time() - s, 1)
    trace["log"] = out.splitlines()
    for ln in out.splitlines()[-25:]:
        if ln.strip():
            log("  [cdc] " + ln.rstrip())
    if spec["end"] == "promoted":
        # PASS = after the reboot the board is RUNNING the target, confirmed -- the post-boot
        # probe is the verdict. The install's own "installed + armed" line is CORROBORATING
        # evidence only, never a requirement: the F4's CDC DROPS buffered output at reset
        # (measured on the M4 -- a flawless install can end with an empty exec capture). What a
        # capture CAN prove is the opposite: a DEVICE traceback (see _device_raised -- NOT
        # mpremote's own teardown traceback when the reboot kills the port) with no armed line
        # means install() raised and the board never rebooted, so fail on the device's own
        # words instead of waiting out a probe of the unchanged golden.
        if _device_raised(out) and "installed + armed" not in out:
            why = [ln for ln in out.splitlines() if ln.strip()][-1].strip()
            return {"saw_golden": True, "saw_target": False, "version": pre_v, "slot": None,
                    "reached_end": False, "why": "install raised: " + why}
        time.sleep(10)                       # let the trial boot run the app's confirm() first
        if not _wait_cdc():
            return {"saw_golden": True, "saw_target": False, "version": None, "slot": None,
                    "reached_end": False, "why": "no CDC after the install's reboot"}
        target_v = _payload_version(args.target)
        v, confirmed, trial = file_probe()
        if trial and not confirmed:
            # The probe's Ctrl-C may have beaten the app's confirm() on this boot. One clean
            # reboot gives the app a fresh boot to confirm on (attempts allow it), then re-probe.
            log("  trial not yet confirmed -- one reset so the app gets a clean boot")
            device_exec("import machine; machine.reset()", timeout=20, check=False)
            time.sleep(12)
            _wait_cdc()
            v, confirmed, trial = file_probe()
        ok = (v == target_v) and confirmed
        # slot stays None: single-image mode has ONE slot, and the probe doesn't read a slot
        # name -- inventing "A" here would be data the device never said.
        return {"saw_golden": True, "saw_target": v == target_v, "version": v, "slot": None,
                "reached_end": ok,
                "why": "-" if ok else "post-boot probe: payload_version=%s confirmed=%s"
                                      % (v, confirmed)}
    # end == "golden": the tampered manifest must be REFUSED pre-erase -- install() raises to
    # the caller (the exec completes; no reboot), the device logs the reject, and the version
    # must not move. "signature does not verify" is the raise; "reject bad signature" the log.
    refused = ("signature does not verify" in out) or ("reject bad signature" in out)
    erased = _install_touched_flash(out)
    v, confirmed, _ = file_probe()
    ok = refused and not erased and v == golden_v
    return {"saw_golden": True, "saw_target": False, "version": v, "slot": None,
            "reached_end": ok,
            "why": "-" if ok else ("refused=%s erased=%s payload_version=%s"
                                   % (refused, erased, v))}


def run_cycle_no_slot(cap, expect, timeout_s):
    """The no_slot watcher: both romfs slots are already bricked (the brick flash reset the
    board into boot.py). There is no server traffic -- the device can't mount /rom, so it never
    checks in -- we only watch the UART for boot.py's 'no bootable slot'. Re-reset once via the
    REPL (boot.py failing still leaves the USB console up) in case the first boot's line landed
    before capture was ready. PASS = the marker appears."""
    log("cycle: bricked both slots -> watching UART for 'no bootable slot'")
    reset_tried = False
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        time.sleep(5)
        if expect <= set(cap.points()):
            break
        if not reset_tried and time.time() - (deadline - timeout_s) > 20:
            reset_tried = True                   # nudge a fresh boot if we didn't catch the first
            try:
                device_exec("import machine; machine.reset()", timeout=20, check=False)
            except Exception:
                pass
    return {"saw_golden": False, "saw_target": False, "version": None, "slot": None,
            "reached_end": expect <= set(cap.points())}


def _after_boot_checkin(cap, publish, timeout_s=180):
    """``publish``, held back until the board's first check-in after run_cycle's reset has been
    answered. That check-in finds nothing on offer, so the release arrives on a later one: the
    offer a running camera gets, which it vets before it reboots for it. A stale check-in line
    from the boot the reset ended does not count: only one after the new boot's log comes up."""
    def late():
        n = len(cap.markers)
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            since = [p for _, p in cap.markers[n:]]
            if "log.configured" in since and \
                    "run.checkin" in since[since.index("log.configured"):]:
                break
            time.sleep(1)
        else:
            log("late publish: no check-in from the new boot in %ds; publishing anyway"
                % timeout_s)
        publish()
    return late


def run_cycle(devid, golden, target, end, expect, cap, timeout_s, by_marker=False,
              after_reset=None, skip=frozenset()):
    """Hard-reset the device and watch the server record + UART until the scenario's end
    state is reached (early exit) or the timeout elapses. Returns the observed state; the
    caller decides PASS/FAIL against the scenario's expect/forbid sets.

    end="promoted": the device ends on the TARGET, confirmed on FRONT (the happy paths).
    end="golden":   the device stays on / falls back to the GOLDEN (the negative paths -- an
                    update refused pre-erase, or installed then rolled back / fell back). The
                    device may loop (re-offer -> re-fail -> golden), so we exit once it has
                    SETTLED back on golden with every expected marker seen."""
    log("cycle: hard reset -> autonomous run; end=%s; watching UART + server" % end)
    # RESET THROUGH THE DEBUG CORE wherever there is a J-Link. Two reasons, and the second is the
    # one that bites:
    #
    #  1. it needs no CDC, so it still works when the port has not come back yet -- precisely when
    #     the scored window would otherwise never start;
    #  2. asking for the reset over mpremote means taking the REPL with a Ctrl-C FIRST, and on a
    #     board whose app has ARMED THE WATCHDOG that stops the feed. The watchdog then bites before
    #     machine.reset() ever runs, so the board boots with reset_cause == 3 (watchdog) instead of
    #     a software reset. wdt_bite's app reads that as "I have already bitten, recover and feed",
    #     skips the bite sequence entirely, and the scenario fails with wdt.bit and wdt.stop
    #     missing -- exactly the observed failure. The harness was choosing the reset cause it was
    #     about to measure.
    #
    # A core reset asks the processor directly and never touches the app, so the cause the scenario
    # sees is the one the scenario arranged.
    # CONFIRM the reset, do not trust it. jlink_core_reset returns True whenever the board merely
    # HAS a J-Link -- it runs JLinkExe with check=False, so a connect that fails looks identical to
    # a reset that landed. Measured: it resets the Portenta reliably and does NOT reset the N6, and
    # trusting it there opened a scored window on a board that never rebooted -- 0/5 markers for the
    # full timeout, with the server record still showing the pre-reset state. Watch for the board's
    # own boot marker; if it does not come, fall back to the REPL reset, which is worse for an armed
    # watchdog but is at least a reset.
    if (_BOARD and BOARDS[_BOARD].get("jlink_device") and jlink_core_reset(_BOARD)
            and _await_boot(_BOARD, budget=60)):
        pass                                 # CONFIRMED: it actually rebooted; no REPL was taken
    elif (_BOARD and BOARDS[_BOARD].get("jlink_device")
          and BOARDS[_BOARD].get("flash") != "arduino_cli"
          and jlink_reset_pulse(_BOARD) and _await_boot(_BOARD, budget=60)):
        # The core reset did not take. Try the RESET PIN, which is the lever that has always worked
        # on these boards (it is what _ensure_cdc uses to revive a wedged N6/AE3). NOT for the
        # Arduino boards: there the pin can land the board back in its DFU bootloader, because the
        # 1200-baud touch's stay-in-bootloader flag lives in RAM and survives it.
        log("cycle: %s reset via the nRST pin (the core reset did not take)" % _BOARD)
    elif _BOARD and _board_absent() and ykush_power_cycle(_BOARD) and _await_boot(_BOARD, budget=90):
        log("cycle: %s was off USB and SWD -- back after a VBUS power-cycle" % _BOARD)
    else:
        if _BOARD and BOARDS[_BOARD].get("jlink_device"):
            log("cycle: no SWD reset produced a boot on %s -- falling back to the REPL reset, which "
                "Ctrl-Cs the app and so bites an armed watchdog" % _BOARD)
        try:                                 # machine.reset() drops the USB-CDC -> mpremote
            device_exec("import machine; machine.reset()", timeout=20, check=False)
        except Exception:
            pass                             # ...an I/O error here just means the reset landed
    # Some boards are served OTA but never RECORDED: the registry flags their type as never-registered, so the server skips the
    # device-registry write entirely, so device_record() returns nothing for them no matter how well
    # the install goes. Waiting on that record means never concluding -- the run watches until its
    # timeout while the device, left running, re-installs over and over. Score their UART markers
    # instead; they are the same evidence the scenario's expect/forbid sets are written against.
    # PUBLISH HERE, NOT BEFORE THE RESET, when the caller asks for it. An update that is already
    # offerable when this function is entered can be picked up by the device in the seconds between
    # the publish and the reset above -- the device polls every ~5 s -- and then the reset lands
    # MID-INSTALL. Measured on RT1060 lan `reinstall` phase 2: offered at :38, erasing at :39, the
    # UART severed mid-word, the board back 66 s later with `boot: rejected A:magic -> mounted B`.
    # The scenario then cannot pass: it wants install.reject_sha, but the install never reached the
    # sha check, and the half-erased slot leaves the device unsettled so the server (correctly)
    # refuses to offer again -- the leg deadlocks for its whole window.
    #
    # This is a RACE, not a certainty: the same scenario passes whenever the reset wins. It passed
    # on the bench (reset :31, offer :31) and failed in CI (offer :38, reset :39) on identical code,
    # which is exactly why it must be closed by ORDERING rather than by a delay.
    #
    # Phase 1 has the same shape and is left alone deliberately: there the device is on golden, so
    # an install the reset interrupts is simply retried inside the window -- self-healing. Only a
    # phase starting from a PROMOTED board deadlocks, because there the interrupted install costs
    # the slot it was writing.
    if after_reset is not None:
        after_reset()
    by_marker = by_marker or (bool(_BOARD) and not BOARDS[_BOARD].get("server_record", True))
    if by_marker:
        log("cycle: %s is not recorded server-side -- scoring the UART markers" % _BOARD)
    deadline = time.time() + timeout_s
    last = None
    saw_golden = saw_target = skipped = False
    v = slot = None
    hb = 0
    while time.time() < deadline:
        time.sleep(15)
        try:
            recs = device_record()
        except Exception as e:
            log("  (server query retry: %s)" % e)
            continue
        me = [r for r in recs if _same_device(r.get("device_id"), devid)]
        v = me[0].get("current_version") if me else None
        slot = me[0].get("slot") if me else None
        if v == golden:                      # the freshly re-flashed golden checked in
            saw_golden = True
        if v == target:
            saw_target = True
        marks = set(cap.points())
        have = expect <= marks
        skipped = bool(skip & marks)             # the scenario's own "not applicable here" line
        cur = "%s/%s golden=%s markers=[%s]" % (v, slot, saw_golden, ",".join(sorted(marks)))
        if cur != last:
            log("  device " + devid[:12] + ": " + cur)
            last = cur
            hb = 0
        else:
            hb += 1
            if hb % 4 == 0:                        # ~60s with no new state -> a heartbeat, so a long
                log("  ... still watching (%ds elapsed, %d/%d markers, on %s/%s)"   # erase/download
                    % (int(time.time() - (deadline - timeout_s)), len(marks), len(expect), v, slot))
        if by_marker:
            if have or skipped:
                break                        # no server record to corroborate: the device's own
                #                              markers ARE the evidence, and they are complete
        elif end == "promoted":
            if v == target and slot and have:
                break                        # real pre-update -> target transition, all paths hit
        elif saw_golden and v == golden and have:
            break                            # settled back on golden, all negative paths hit
    # NOT `slot == "FRONT"`. Under v2 an update lands in whichever slot the device was not
    # running, so the promoted image is legitimately in A on one cycle and B on the next --
    # pinning the name here would fail every happy path on a board that happens to be running
    # from B. What the assertion actually needs is that a slot was selected and the VERSION
    # moved, which is what the two clauses below check.
    # DO NOT require `saw_golden` on the promoted path. It is a POLLED observation of a TRANSIENT
    # state: the harness reads the server's device record every 15 s and has to catch the device
    # reporting golden before the install flips it to target. That is a race against install speed,
    # and it is now lost -- the blank-skip erase took the RT1060's slot erase from 54 s to 4 s, so a
    # delta install can start and finish inside a single poll gap. The record then only ever reads
    # target, `saw_golden` never latches, the break above can never fire, and the leg burns its whole
    # window and scores a FAILURE for an install that was flawless. Measured: RT1060 lan `delta` and
    # `watchdog` both went 362 s/PASS -> 606 s/FAIL on exactly the run that made installs faster,
    # with every expected marker present and nothing forbidden.
    #
    # `have` is the stronger witness anyway, and it is not racy. The capture is reset when the window
    # opens (see cap.reset below the publish), so every marker scored here was produced INSIDE this
    # window -- and a promoted scenario's expect set runs install.start -> install.committed ->
    # confirm.promoted. A device that was already on target and did nothing cannot produce those, so
    # dropping the polled check does not weaken the "it really transitioned here" assertion that
    # saw_golden existed to make; it just stops asserting it with a stopwatch.
    #
    # Polling faster would only move the race (a 2 s install would still be missed). end="golden"
    # keeps saw_golden: those legs never install, so nothing shrinks that state.
    reached = (have if by_marker else
               ((end == "promoted" and v == target and bool(slot) and have)
                or (end == "golden" and saw_golden and v == golden)))
    return {"saw_golden": saw_golden, "saw_target": saw_target,
            "version": v, "slot": slot, "reached_end": reached, "skipped": skipped}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--board", required=True, choices=sorted(BOARDS))
    ap.add_argument("--checkout", default=env("GITHUB_WORKSPACE", os.getcwd()))
    ap.add_argument("--target", default="1.1.0", help="the update version to install")
    ap.add_argument("--timeout", type=int, default=int(env("HIL_TIMEOUT", "600")))
    ap.add_argument("--trace", default=env("HIL_TRACE", "hil-trace.json"))
    ap.add_argument("--network", choices=["lan", "wifi", "file"], default=None,
                    help="override the board's default network for the bench app (e.g. N6 wifi); "
                         "'file' is the classic boards' SD-card transport, never an override")
    ap.add_argument("--scenario", choices=sorted(SCENARIOS), default="delta",
                    help="which OTA path to exercise (see SCENARIOS): delta/full happy paths, "
                         "corrupt/rollback/bad_sig/bad_version negative paths")
    ap.add_argument("--skip-provision", action="store_true",
                    help="reuse the already-flashed golden (skip build/flash/verify). Use WITH "
                         "--skip-publish: a fresh publish rebuilds the golden, and a delta's base "
                         "must match the flashed golden or the install fails the sha256 check.")
    ap.add_argument("--skip-publish", action="store_true",
                    help="reuse the already-published update")
    ap.add_argument("--list-regression", action="store_true",
                    help="print (space-separated) the scenarios this board+network runs in the "
                         "full regression, then exit -- the hil-ota workflow loops over these")
    args = ap.parse_args()

    network = args.network or BOARDS[args.board]["network"]
    if args.list_regression:
        print(" ".join(regression_scenarios(args.board, network)))
        return 0
    spec = SCENARIOS[args.scenario]
    # The file scenarios and the file boards go together, both ways: a network board asked for
    # file_full has no SD-staged artifact path, and a file board asked for delta has no server
    # to poll. Refuse the mismatch loudly rather than timing out into a fake board failure.
    if (network == "file") != args.scenario.startswith("file_"):
        ap.error("scenario %r does not run on network %r (file scenarios <-> file boards)"
                 % (args.scenario, network))
    expect, forbid = scenario_markers(args.board, args.scenario)
    pub_version = spec.get("version", args.target)     # bad_version publishes below the floor
    t0 = time.time()
    global _BOARD
    _BOARD = args.board
    trace = {"board": args.board, "network": network, "scenario": args.scenario,
             "target": args.target, "end": spec["end"], "passed": False,
             "expect": sorted(expect), "forbid": sorted(forbid), "markers": [], "phases": {}}
    cap = None
    srv = None

    def phase(name, fn):
        s = time.time()
        r = fn()
        trace["phases"][name] = round(time.time() - s, 1)
        return r

    peer = None                               # winc_sockets: the node-side socket peer, if one ran
    try:
        log("board %s, network %s, scenario %s (%s)"
            % (args.board, network, args.scenario, spec["desc"]))
        # Each rig spins up its OWN update server for this run (self-contained; no shared bench
        # server, tamper scenarios work on every board). Point CFG at it BEFORE prepare(), which
        # bakes the URL into the bench app + copies this run's CA onto the board.
        # Only bad_version wants the relaxed offer gate; see bench_server.start.
        # The file legs skip it entirely: no TLS on those builds means no server to reach, and
        # their artifacts are built locally + staged over the CDC (see run_file_scenario).
        if network != "file":
            srv = bench_server.start(ota("python"), log=log,
                                     offer_downgrades=(args.scenario == "bad_version"))
            CFG["server"], CFG["ca_node"], CFG["artifacts"], CFG["token"] = (
                srv["url"], srv["ca"], srv["store"], srv["token"])
            CFG["bench_server"] = True
            os.environ["SSL_CERT_FILE"] = CFG["ca_node"]    # `flash factory` registers over TLS
            _desk_ready()
            if args.scenario == "winc_sockets":
                # The battery's peer (echo / stall / dial-back / TLS) on this node, BEFORE prepare()
                # bakes its address into the bench app. Same per-run lifecycle as the update server.
                peer = winc_peer.start(ota("python"), log=log)
                CFG["winc_peer"] = peer["ip"]
        if network == "file":
            # No server record and no marker UART: the classic legs score the device's own CDC
            # account. expect/forbid are empty for these scenarios, so the shared scoring below
            # reduces to result["reached_end"].
            result = run_file_scenario(args, spec, trace, phase)
        elif spec["end"] == "no_slot":
            # No OTA: brick BOTH romfs slots, then watch for boot.py's 'no bootable slot'. Start
            # capture BEFORE the brick flash so the reset it triggers (-> boot -> the log line)
            # is caught. Requires the board already provisioned + bootable (firmware carries the
            # bench logger and /flash/.hilcov_uart is set) -- run it after another scenario.
            # Seed the marker file BEFORE the window opens: it takes the REPL, which on this
            # board can drop USB and need an nRST, and that reset's boot would otherwise be read
            # as a forbidden run.checkin. None of it is what this scenario measures.
            if spec.get("secure_boot"):
                # boot.py never runs here, so it has no marker file to find; what the brick
                # downloads is the stub built for secure boot. The brick erases the trailers
                # from the REPL, so the CDC comes back first, outside the window, as the seed
                # does it for no_slot: an N6 off USB after the previous scenario failed here.
                phase("build_secure", lambda: set_secure_boot(args.board, True))
                phase("ensure_cdc", lambda: _ensure_cdc(args.board))
            else:
                phase("seed_marker", lambda: seed_brick_marker(args.board))
            cap = UartCapture(CFG["uart"])
            cap.start(time.time())
            try:
                phase("flash_brick", lambda: flash_golden(args.board, bad_romfs=True))
                result = run_cycle_no_slot(cap, expect, args.timeout)
            finally:
                if spec.get("secure_boot"):     # the next golden flash carries the usual stub
                    phase("build_usual", lambda: set_secure_boot(args.board, False))
        else:
            devid = None
            # Start listening BEFORE provisioning. Everything up to here talks to the board over the
            # USB-CDC, so when the CDC is what breaks, the harness gives up before it ever opens the
            # one channel that still works -- and the board's own account of why it died is lost.
            # (Debugging the H7 Plus watchdog leg cost several runs to exactly this: "golden did not
            # mount a valid romfs" with coverage 0/N, while the board was on the UART the whole time
            # saying something else entirely.) The scored window is unchanged: cap.reset() below
            # drops these provisioning-phase markers before the scenario is judged.
            cap = UartCapture(CFG["uart"])
            cap.start(time.time())
            if not args.skip_provision:
                phase("prepare", lambda: prepare(args.board, args.checkout, network, spec["app"]))
                phase("build_golden", lambda: build_golden(args.board))
                phase("flash_golden", lambda: flash_golden(args.board))
                # VERIFY OFF THE UART ON EVERY BOARD. The mpremote route takes the REPL with a
                # Ctrl-C, and on a board whose app has ARMED THE WATCHDOG that is fatal: the feed
                # stops, the watchdog bites, the board reboots, the app re-arms, the next probe
                # kills it again. Captured on the RT:
                #     wdt armed=True / wdt: feed / app: CRASHED KeyboardInterrupt()
                #     app: booting ... reset_cause=3      <- 3 = watchdog reset
                #     wdt armed=True / wdt: feed / app: CRASHED KeyboardInterrupt()
                # The harness was fighting the very watchdog the scenario exists to test. Watching
                # cannot do that. Falls back to the REPL verify by itself when there is no capture
                # or the markers do not arrive, so a board without a marker UART is unaffected.
                devid = phase("verify_golden",
                              lambda: verify_golden_uart(args.board, want_app=spec["app"]))
            if devid is None:                    # --skip-provision: board already up, read it directly
                devid = device_id()
            trace["device_id"] = devid
            log("device_id: " + devid)
            unpin_device(devid)                  # every scenario, including the ones that publish nothing
            if args.scenario == "coproc":        # dirty partition 1 so sync() APPLIES (not skips)
                phase("dirty_coproc", dirty_coproc_partition)
            # DEFERRED UNTIL AFTER THE WINDOW'S RESET -- see the after_reset note in run_cycle.
            # Publishing here, eagerly, leaves the update offerable while the board is still running,
            # and the device (polling every ~5 s) can start installing in the seconds before the
            # reset lands. The reset then kills that install MID-ERASE. Phase 2 was fixed first and
            # phase 1 was left alone on the argument that it is self-healing -- the device is on
            # golden, so it falls back and retries. That is true of the DEVICE and false of the
            # SCORING: `delta` FORBIDS boot.fallback, so the leg fails on a board that behaved
            # perfectly. Measured on RT1060 lan: erase at :19, the UART severed mid-line, reboot at
            # :22, `boot: rejected B:body-sha -> mounted A`, missing=- forbidden=[boot.fallback].
            publish = None
            if spec["publish"] != "none" and not args.skip_publish:
                def publish():                   # noqa: E306  (runs inside run_cycle, post-reset)
                    phase("publish", lambda: publish_update(args.board, pub_version,
                                                            spec["publish"]))
                    if spec.get("pin"):
                        pin_device(devid, pub_version)
                    trace["metrics"] = artifact_sizes(args.board)  # sizes -> ota_metrics report
                if spec.get("publish_late") and cap is not None:
                    publish = _after_boot_checkin(cap, publish)
            # THE MARKER UART MUST BE ALIVE BEFORE THE SCORED WINDOW OPENS. Every scenario is scored
            # on lines from this stream; if it is dead, the run takes its full timeout and then
            # reports a pile of missing markers -- which reads as a broken device and is not.
            # Observed: a leg whose `.hilcov_uart` never landed (prepare deferred the bench files
            # after a recovery erase, and the deferred write did not happen) produced ZERO device
            # lines for 25 minutes, then failed with boot.ready/log.configured missing. The board was
            # fine; it was logging to USB because nothing told it which UART to use.
            if not _uart_live_since_flash():
                raise RuntimeError(
                    "no device output on the marker UART (%s) since golden was flashed -- the board is "
                    "logging somewhere else. Check that /flash/.hilcov_uart exists and names UART %s "
                    "(prepare writes it; a recovery erase DEFERS that write), and that nothing else "
                    "holds the port." % (CFG["uart"], BOARDS[args.board]["cov_uart"]))
            cap.reset(time.time())               # scored window starts HERE (see the early start above)
            if spec.get("corrupt_firmware"):
                # Inside the window: the boot the damage causes is what this scenario scores.
                # Let it finish before run_cycle's own reset, which would cut the repair short.
                phase("corrupt_firmware", lambda: corrupt_firmware_area(
                    args.board, blob=spec.get("corrupt_blob", False)))
                _await_boot(args.board)
            # "install" phase = the whole autonomous OTA (check-in -> download -> write -> trial ->
            # confirm/promote or fallback). Timing it makes install SPEED a tracked metric too.
            result = phase("install", lambda: run_cycle(
                devid, "1.0.0", args.target, spec["end"], expect, cap, args.timeout,
                by_marker=spec.get("by_marker", False), after_reset=publish,
                skip=scenario_skip(args.scenario)))
        time.sleep(2)                            # let the last UART lines land
        marks = set(cap.points()) if cap is not None else set()   # file legs run capture-less
        if "app.wdt_reset" in marks and not cap.wdt_reset_after_first_boot():
            marks.discard("app.wdt_reset")
            log("note: the window's first boot reported a watchdog reset -- that boot is the "
                "harness's own reset (a stale WRSR on mimxrt), so it is not scored")
        missing = sorted(expect - marks)
        forbidden = sorted(forbid & marks)
        if "boot.net_saved" in missing and net_saved_before_window(cap):
            missing.remove("boot.net_saved")
            log("note: a boot before the window (the golden verify's reset) wrote the network the "
                "provisioning boot kept -- the write boot.net_saved witnesses, so it is scored")
        if "install.retry" in forbidden and link_retries_only(cap):
            forbidden.remove("install.retry")
            log("note: the install was retried because the link dropped, not because of the image "
                "-- not scored")
        trace["result"] = result
        trace["missing_expected"] = missing
        trace["forbidden_hit"] = forbidden
        # PASS = the scenario reached its declared end state, hit EVERY expected path, and hit
        # NONE of the forbidden ones. So a dropped/renamed log line (missing), a safety path
        # that stopped running (missing), or a wrong path firing (forbidden) all fail the run.
        # ...unless the scenario said it does not APPLY here (its skip marker fired): then nothing
        # was asserted and nothing failed -- scored as passed and flagged, never as a failure.
        trace["skipped"] = bool(result.get("skipped"))
        if trace["skipped"]:
            log("note: the scenario SKIPPED itself (its skip marker fired: not applicable on this "
                "firmware) -- scored as passed, nothing asserted")
        trace["passed"] = trace["skipped"] or (result["reached_end"] and not missing and not forbidden)
        # THE CONSUMER, NOT JUST THE WRITE: after a green coproc run, boot the helper core and make
        # it read back this run's nonce from the partition sync() just wrote. Scored window is over,
        # so taking the REPL here costs nothing.
        # A QUICK LOOK AT THE FLASH CHIP ITSELF, on a board that encrypts: after the happy-path
        # update -- by now the stub has stored the factory flash's plaintext download and then
        # installed the update -- read the firmware back through the bootloader and require
        # ciphertext (check_at_rest). The scored window is over, so taking the REPL costs nothing.
        if (trace["passed"] and args.scenario == "delta" and _stub_slot_crypt(args.board)
                and _reads_back(args.board)):
            ok, report = phase("at_rest", lambda: check_at_rest(args.board))
            trace["at_rest"] = report
            if not ok:
                trace["passed"] = False
                log("FAIL: the flash chip holds something that is not ciphertext")
        if spec.get("secure_boot"):
            # The way back, whatever the score: the camera is stopped in its stub with no USB
            # console, and a golden flash over USB (the usual stub with it) is the recovery a
            # camera in the field would get. The window is closed, so its boot is not scored.
            try:
                phase("flash_recover", lambda: flash_golden_in_bootloader(args.board))
                phase("verify_recover", lambda: verify_golden_uart(args.board, want_app=spec["app"]))
            except Exception as e:
                trace["passed"] = False
                log("FAIL: the camera did not come back from a golden flash over USB -- %s" % e)
        if trace["passed"] and spec.get("he_boot"):
            ok, why = phase("he_boot", lambda: coproc_he_boot_check(args.board, _COPROC_NONCE))
            trace["he_boot"] = why
            log("he_boot: " + why)
            if not ok:
                trace["passed"] = False
                log("FAIL: the coprocessor did not boot the applied image -- " + why)
        if not trace["passed"]:
            log("FAIL: end=%s reached=%s missing=%s forbidden=%s%s"
                % (spec["end"], result["reached_end"], missing or "-", forbidden or "-",
                   (" why=" + result["why"]) if result.get("why", "-") != "-" else ""))
            # ...and WHY, if the board said. Missing markers name the paths that did not run; this
            # names the exception that stopped them. A board that can never install repeats one
            # fault forever, which is otherwise indistinguishable from a board with nothing to do.
            if cap is not None:
                for text, hits in device_faults(cap).items():
                    log("  the device reported this %d time(s): %s" % (hits, text))
                _log_contention(cap)
        # A SECOND PHASE, for the paths that only exist AFTER a promote. Every scenario above
        # starts from golden, so the whole "what happens to a board that has already taken an
        # update" surface was unreachable: the run ends the moment the first cycle settles. That
        # left the re-install fallback untested across the entire fleet -- the device is on the
        # promoted image with golden in BACK, a NEW update fails its integrity gate, and where it
        # lands is the question nobody had answered on hardware.
        then = spec.get("then")
        if then and trace["passed"]:
            log("phase 2: %s" % then["desc"])
            # PUBLISHED INSIDE run_cycle, AFTER its reset -- see the after_reset note there. Doing it
            # here instead leaves the bad update offerable while the board is still running, and the
            # device (polling every ~5 s) can start installing it in the gap before the window's
            # reset lands, which then kills the install mid-erase and deadlocks the phase.
            publish2 = None
            if then["publish"] != "none":
                publish2 = lambda: phase("publish2",                                   # noqa: E731
                                         lambda: publish_update(args.board, then["version"],
                                                                then["publish"]))
            cap.reset(time.time())               # score phase 2 on its own window
            expect2, forbid2 = set(then["expect"]), set(then.get("forbid", ()))
            if then.get("corrupt_firmware"):
                # The stub's own lines are what this phase is for, so they are scored here.
                # Inside the window, as in phase 1: the boot the damage causes is what is scored.
                expect2, forbid2 = scenario_markers(args.board, args.scenario, then=True)
                phase("corrupt_firmware", lambda: corrupt_firmware_area(
                    args.board, blob=then.get("corrupt_blob", False)))
                _await_boot(args.board)
            elif then.get("corrupt_body"):
                expect2, forbid2 = scenario_markers(args.board, args.scenario, then=True)
                phase("corrupt_body", lambda: damage_booted_body(args.board))
                _await_boot(args.board)
            # SCORE PHASE 2 ON ITS MARKERS, not on a version transition. The assertion is that
            # the integrity gate fires from a non-golden start and the bad image never promotes --
            # which the marker set states exactly. Waiting for the device to SETTLE back on golden
            # additionally requires the retry-exhaust fallback, and that is slot-sized: each attempt
            # writes the whole image before the sha check fails, so on the N6's 12 MiB slot three
            # attempts run past the watch window. `corrupt_sha` documents the same trap and dodges
            # it only because its device never leaves golden, making end="golden" true for free.
            # Measured: N6 lan phase 2 came back missing=- forbidden=- reached=False -- every marker
            # hit, nothing promoted, just not settled in time. RT1060 (4 MiB slot) passed.
            # PHASE 2 IS SLOT-SIZED WORK, AND PHASE 1 IS NOT. The retry-exhaust path writes the
            # WHOLE image once per attempt, up to _RETRIES of them, where phase 1 installs once --
            # so giving both the same window makes the scenario pass or fail on how big the board's
            # slot is. It did: the N6 (12 MiB slot) lands at ~1040 s against a 600 s per-phase
            # default and has been failing on the ~150 s of headroom it had left, while the RT
            # (4 MiB) passes comfortably. Measured directly: with room, the same leg PASSES in
            # 1040 s -- nothing hangs, it was only ever short of budget. Scale by the retry count
            # rather than picking a bigger constant, so the window tracks the work.
            result2 = phase(then.get("phase", "reinstall"), lambda: run_cycle(
                devid, "1.0.0", then["version"], then["end"], expect2, cap,
                args.timeout * _RETRIES, after_reset=publish2,
                by_marker=then.get("by_marker", False)))
            time.sleep(2)
            marks2 = set(cap.points())
            missing2, forbidden2 = sorted(expect2 - marks2), sorted(forbid2 & marks2)
            trace["phase2"] = {"result": result2, "missing_expected": missing2,
                               "forbidden_hit": forbidden2}
            trace["passed"] = result2["reached_end"] and not missing2 and not forbidden2
            if not trace["passed"]:
                log("FAIL (phase 2): end=%s reached=%s missing=%s forbidden=%s"
                    % (then["end"], result2["reached_end"], missing2 or "-", forbidden2 or "-"))
                for text, hits in device_faults(cap).items():
                    log("  the device reported this %d time(s): %s" % (hits, text))
                _log_contention(cap)
    except Exception as e:
        trace["error"] = str(e)
        log("ERROR: " + str(e))
        # PRINT WHAT THE BOARD SAID. Every phase above drives the board over the USB-CDC, so a
        # failure there tells you only that the harness could not talk to it -- never why. The
        # marker UART is a separate wire and keeps working when the CDC does not, so its tail is
        # usually the actual explanation ("golden did not mount a valid romfs" while the board was
        # cheerfully logging a healthy boot is a real example this would have caught immediately).
        if cap is not None:
            tail = [ln for ln in cap.tail(40) if ln.strip()]
            log("---- device UART tail (%d lines) -- the board's own account ----" % len(tail))
            for ln in tail:
                log("  [uart] " + ln.rstrip())
            if not tail:
                log("  [uart] (nothing captured -- board silent, or the marker UART is misconfigured)")
        # AND WHAT THE SERVER SAID. The per-run server's stdout/stderr go to server.log in a
        # temp dir that stop() deletes a moment from now, so a `POST ... -> 500` in the harness
        # log used to be all there was: two legs failed that way with the traceback already gone.
        if srv is not None:
            try:
                with open(os.path.join(srv["dir"], "server.log"), errors="replace") as fh:
                    slog = [ln for ln in fh.read().splitlines()[-60:] if ln.strip()]
            except OSError:
                slog = []
            log("---- bench server tail (%d lines) ----" % len(slog))
            for ln in slog:
                log("  [srv] " + ln.rstrip())
    finally:
        if cap is not None:
            cap.stop()
            trace["markers"] = cap.points()
            trace["missed"] = sorted(set(COVERAGE.values()) - set(cap.points()))
            trace["marker_trace"] = cap.markers
            trace["log"] = cap.raw                # the full device log for this run
            # ...and the boots before the scored window: the factory flash's first boot is where
            # a stub installs what USB just wrote (and, on a board that encrypts, where it finds
            # the area in the clear). Not scored; read for the stub's line coverage.
            trace["log_setup"] = cap.setup
        restore_keys()                            # `retire` rewrote the project's key files
        bench_server.stop(srv)                    # tear the per-run server + store down
        winc_peer.stop(peer)                      # ...and the winc_sockets peer, if one ran
        trace["elapsed_s"] = round(time.time() - t0, 1)
        # CREATE THE TRACE DIRECTORY. A whole scenario -- provision, flash, install, confirm, the
        # lot -- is thrown away here if the parent directory happens not to exist, and it fails
        # AFTER the work, so the run looks like a scenario failure rather than a missing mkdir.
        # It cost a full Portenta cycle exactly that way: the board did the entire OTA correctly
        # and the run still exited non-zero, with no RESULT line and no trace to explain it.
        d = os.path.dirname(os.path.abspath(args.trace))
        if d:
            os.makedirs(d, exist_ok=True)
        json.dump(trace, open(args.trace, "w"), indent=2)

    log("=" * 60)
    log("RESULT: %s  scenario=%s  (%.0fs)"
        % ("PASS" if trace["passed"] else "FAIL", args.scenario, trace["elapsed_s"]))
    log("coverage %d/%d: %s" % (len(trace["markers"]), len(COVERAGE), ", ".join(trace["markers"])))
    log("trace -> " + args.trace)
    return 0 if trace["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
