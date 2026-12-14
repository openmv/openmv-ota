#!/usr/bin/env python3
"""Recover a bench board whose USB-CDC is gone -- the "dfu -w + nRST pulse" trick.

WHY THIS EXISTS (read before reaching for a power cycle):

Every normal flash path enters the bootloader with ``machine.bootloader()`` over the USB-CDC. That
is useless in the one case you most need it: when the CDC itself is broken. A board gets there by
running an app that wedges or owns the port -- on the H7 Plus, an app polling an unreachable OTA
server destabilised USB entirely, and then NO reflash could reach it. Reset alone does not help:
it reboots straight back into the same app.

The way out is that **the OpenMV bootloader presents a DFU window on EVERY reset**. So:

    1. start a dfu-util-backed command with ``-w`` (it blocks, waiting for a DFU device);
    2. a moment later, pulse the board's PHYSICAL nRST line via the J-Link;
    3. dfu-util catches the window and does its work.

The RT1060 is the exception: its resident SBL has NO reset window (it only comes up through
``machine.bootloader()``), so the nRST just restarts the app and the harness then types
``machine.bootloader()`` into the REPL while the CLI waits -- see ``ota_cycle.imx_kick_catch``.

``--in-bootloader`` tells the CLI not to try the (broken) CDC route first. Erasing the romfs is the
useful payload: with no bootable slot the app never runs, the CDC comes back, and a normal
``flash factory`` can reprovision. It needs no built artifacts, so it works even on a fresh node.
Only the RT1060 has one (``flash erase --romfs``): every other board's ``flash erase`` is the
/flash disk, which keeps the app and tears a format (see ``ota_cycle.recover_erase_romfs``), so
on those this script stops after the reset and the board goes to ``flash factory --in-bootloader``,
which catches the bootloader's DFU window itself.

The harness calls this automatically (``_ensure_cdc`` -> ``recover_erase_romfs``); this script is
the same thing by hand, for when you are debugging a board directly.

    ./recover.py --board OPENMV_RT1060       # reset, then erase the romfs -> frees the CDC
    ./recover.py --board OPENMV4P --probe    # just report whether the CDC answers
    ./recover.py --board OPENMV4P --reset    # only pulse nRST (no DFU, no REPL probe)
    ./recover.py --board OPENMV_N6 --firmware   # CORRUPT FIRMWARE: two-stage reflash
    ./recover.py --board OPENMV_RT1060 --swd-loader   # DARK i.MX: J-Link loads the RAM flashloader

CORRUPT FIRMWARE IS A DIFFERENT ILLNESS, and it does not look like one. The board is not dead, it
is CYCLING: bootloader -> crash -> bootloader, re-enumerating every couple of seconds. Every USB
operation then dies partway and the errors point everywhere but the cause -- dfu-util
LIBUSB_ERROR_IO a third of the way in, an i.MX SBL that "could not be claimed", ttyUSB renumbering,
a CDC that comes and goes between probes. It reads as flaky hardware. It is deterministic.

``--firmware`` fixes it in two stages: write a sector of ZEROS to the firmware alt (small enough to
fit the short window a cycling board offers) so nothing valid boots and the bootloader parks in DFU;
then write the real firmware with the board sitting still. Measured on the N6: a direct full write
died at 32%, then 36%; two-stage completed and the board came back with a working CDC.

A DARK i.MX IS A THIRD ILLNESS. The RT1060 shows NOTHING on USB -- no CDC, no SBL, no ROM
serial downloader (its boot e-fuse forces internal boot) -- while SWD still attaches and shows the
core parked in the boot ROM. That is what an erased firmware slot leaves behind (a `flash factory`
killed between its erase and its write, e.g. by a cancelled run), and what the ROM park after some
resets looks like. Nothing above reaches it: the SBL only comes up when a RUNNING app asks, and
there is no app. ``--swd-loader`` does what ``sdphost jump-address`` would, over the J-Link: loads
the CLI's bundled RAM flashloader, runs it, and configures its FlexSPI -- the board is then on USB
as ``15a2:0073`` and the normal golden flash writes through it:

    ./recover.py --board OPENMV_RT1060 --swd-loader && \
      openmv-ota flash factory <project> -b OPENMV_RT1060 --sdk-home $OPENMV_SDK --in-bootloader

The no-flag escalation tries it last, after the romfs erase could not reach the SBL either.

Env (same as ota_cycle): BOARD_ACM, HIL_PROJECT, OPENMV_SDK, JLINK, DFU_UTIL.
"""

from __future__ import annotations

import argparse
import sys

import ota_cycle as oc


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--board", required=True, choices=sorted(oc.BOARDS),
                    help="which bench board to recover")
    ap.add_argument("--probe", action="store_true",
                    help="only report whether the CDC answers; change nothing")
    ap.add_argument("--reset", action="store_true",
                    help="only pulse nRST via the J-Link (no DFU, no erase, and no REPL probe "
                         "first -- that would kill the running app)")
    ap.add_argument("--firmware", action="store_true",
                    help="reflash MAIN FIRMWARE in two stages -- for a board cycling "
                         "bootloader->crash->bootloader (see the module docstring)")
    ap.add_argument("--swd-loader", action="store_true",
                    help="DARK i.MX board (no USB at all, SWD alive): load and run the RAM "
                         "flashloader over the J-Link so it enumerates as the SBL; then flash "
                         "with --in-bootloader (see the module docstring)")
    ap.add_argument("--firmware-image", default=None,
                    help="firmware .bin to write (default: the project's build output)")
    args = ap.parse_args(argv)

    # --reset and --firmware act WITHOUT the REPL probe below. The probe is an mpremote connect,
    # and its Ctrl-C KILLS THE RUNNING APP (KeyboardInterrupt is a BaseException the app does not
    # catch) -- so a "just reset it" that probed first left the board with no app before the pulse.
    if args.reset:
        return 0 if oc.jlink_reset_pulse(args.board) else 1

    if args.swd_loader:
        # Not gated on a probe: there is no port to probe, and the loader lives in RAM -- running
        # it on a board that was merely slow would only cost the golden flash that follows anyway.
        return 0 if oc.imx_swd_loader(args.board) else 1

    if args.firmware:
        # Not gated on a probe either: a cycling board often answers the CDC intermittently, so
        # "responsive" would mean nothing. If you asked for a firmware reflash, you have already
        # decided the firmware is the problem.
        return 0 if oc.recover_firmware(args.board, args.firmware_image) else 1

    rc, _ = oc.sh([oc.ota("mpremote"), "connect", oc.CFG["acm"], "eval", "True"],
                  timeout=15, check=False, quiet=True)
    oc.log("probe: %s CDC at %s -> %s" % (args.board, oc.CFG["acm"],
                                          "responsive" if rc == 0 else "MISSING/unresponsive"))
    if args.probe:
        return 0 if rc == 0 else 1

    if rc == 0:
        oc.log("recover: CDC already responsive -- nothing to do "
               "(pass --reset to pulse nRST anyway)")
        return 0

    # The escalation the harness uses: reset first (cheap, fixes a merely-halted core), then erase
    # the romfs (the only thing that helps when the APP is what breaks the CDC) where there is one.
    oc.jlink_reset_pulse(args.board)
    rc, _ = oc.sh([oc.ota("mpremote"), "connect", oc.CFG["acm"], "eval", "True"],
                  timeout=15, check=False, quiet=True)
    if rc == 0:
        oc.log("recover: CDC back after nRST alone")
        return 0
    if oc.BOARDS[args.board].get("flash") != "blhost_imx":
        oc.recover_erase_romfs(args.board)        # says why it does not, and does nothing
        oc.log("recover: CDC still gone -- reflash it: openmv-ota flash factory <project> -b %s "
               "--in-bootloader, and while it waits for DFU, ./recover.py --board %s --reset"
               % (args.board, args.board))
        return 1
    if not oc.recover_erase_romfs(args.board):
        if oc._board_absent() and oc.imx_swd_loader(args.board):
            oc.log("recover: dark i.MX revived into its RAM flashloader -- flash it now with "
                   "--in-bootloader (no CDC until then)")
            return 0
        oc.log("recover: romfs erase FAILED -- the board may need a physical power cycle")
        return 1
    rc, _ = oc.sh([oc.ota("mpremote"), "connect", oc.CFG["acm"], "eval", "True"],
                  timeout=15, check=False, quiet=True)
    oc.log("recover: CDC %s after romfs erase" % ("BACK" if rc == 0 else "STILL GONE"))
    return 0 if rc == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
