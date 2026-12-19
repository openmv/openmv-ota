"""Orchestrate flashing a board's built artifacts to their partitions.

``flash firmware`` writes the firmware image; ``flash romfs`` the app image; ``flash
factory`` the manufacturing program. The backend is chosen by the board's ``flash`` block:

* **dfu** -- resolve every artifact + alt *before* writing anything (fail fast), and reset
  the board only after the final write so a multi-step flash stays in the bootloader between
  steps. A step is ``(logical-artifact, default-filename-suffix)``; the file is
  ``<board>-<suffix>`` unless the board's ``flash.file`` map overrides it (the AE3's per-core
  ``firmware-M55_HP.bin``).
* **imx** (RT1060) -- blhost against the camera's resident secure bootloader, entered and held
  by the catcher; ``factory --provision`` is the blank-board path, the sdphost ROM sequence first
  (see ``flash.imx``).

EVERY PRECHECK BEFORE THE RESET. Each verb resolves its tool and every artifact first, and only
then resets the running camera into its bootloader: a missing dfu-util or an unbuilt image used to
be discovered with the board already sitting in DFU (a Portenta then stays there until it is
power-cycled).

THE FIRST DFU WRITE WAITS FOR A *LISTED* DEVICE, NOT ``dfu-util -w``. ``-w`` opens the device the
instant libusb sees it, before the bootloader has finished enumerating -- measured on the N6 as
"Failed to retrieve language identifiers" then "Cannot set alternate interface:
LIBUSB_ERROR_OTHER" (exit 74), 3 of 3 tries, on two dfu-util 0.11 builds, and the N6 boots back to
its app ~1.8 s after an idle DFU entry. So: poll ``dfu-util -l`` for the vid:pid, settle 300 ms,
then download without ``-w``. Later steps keep ``-w``: once a download has started the board stays
in DFU.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import struct
import sys
import tempfile
import time
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from openmv_ota.project import history
from openmv_ota.project.outdir import output_dir
from openmv_ota.romfs import boards as _boards

from . import alif, arduino, device, dfu, imx, inventory, runner, tools
from .errors import FlashError
from .targets import FlashConfig, flash_config


def _mpremote(override: str | None) -> list[str]:
    """The argv prefix to run mpremote (a console script, also `python -m mpremote`)."""
    # (-P: the working directory is not on the child's import path -- see compile/mpy.py)
    return [override] if override else [sys.executable, "-P", "-m", "mpremote"]


# What the bootloader-entry reset printed when it exited non-zero -- normally just the expected
# USB-drop traceback, so it is held back and shown only if the bootloader then never appears
# (_ensure_dfu). Set by _prepare, consumed (and cleared) by _ensure_dfu.
_reset_output: str | None = None
_RESET_TAIL = 5           # lines of that output worth showing: the exception, not the whole stack


def _prepare(raw: dict, *, serial: str | None, enter_bootloader: bool, mpremote: str | None,
             dry_run: bool) -> str | None:
    """Get the running camera into its bootloader and return its USB serial (to pin dfu-util
    with ``-S`` when several boards are attached). A no-op for ``--dry-run`` or
    ``--in-bootloader``, or when no running camera is found (it's already in the bootloader)."""
    if dry_run or not enter_bootloader:
        return serial
    cam = device.select(raw, serial)             # raises if several match without --serial
    if cam is None:
        return serial                            # already in the bootloader / not attached
    if raw.get("backend") == "imx":              # imx: the resident-SBL catcher (flash.imx) must arm
        return cam.serial                        # BEFORE the reset, so _imx_flash owns the reset
    global _reset_output
    _reset_output = device.reset(raw, cam, mpremote=_mpremote(mpremote))
    return cam.serial


@dataclass(frozen=True)
class FlashStep:                 # a dfu step (an imx step is flash.imx.ImxStep)
    artifact: str
    file: Path
    alt: int
    argv: list[str]


def _output_dir(project: str, output: str | None) -> Path:
    return output_dir(project, output, FlashError)


class _Built:
    """The firmware binaries one flash writes, each refused unless this machine's `build
    firmware` wrote it, for this project, from the commits its lock pins, in the same build as
    the others (see openmv_ota.build.provenance). A project handed over with one planted in its
    build/ had it written to the camera. Only the files `build firmware` makes are checked: the
    romfs images carry their own signatures. The lock is read at the first check, so `flash
    romfs` needs none.

    What is checked is what is written: each binary is copied as its bytes were checked into a
    private directory (0700, outside the project, removed by :meth:`close`), and the flashing
    tool reads it there. Handing it the path in build/, which the tool opens again, wrote
    whatever was there by then. A dry run copies nothing and names the files in build/."""

    def __init__(self, project: str, private: bool):
        self._project = project
        self._lock = None
        self._builds: list = []
        self.dir = Path(tempfile.mkdtemp(prefix="openmv-ota-flash-")) if private else None

    def __call__(self, path: Path, data: bytes) -> None:
        """Refuse ``data``, read from ``path``, unless it is as this machine built it."""
        from openmv_ota.build import provenance
        from openmv_ota.project import lock as lock_mod
        from openmv_ota.project.errors import ProjectError
        from openmv_ota.project.project import ProjectPaths

        if self._lock is None:
            try:
                self._lock = lock_mod.read(ProjectPaths(Path(self._project)).lock)
            except ProjectError as e:
                raise FlashError(str(e)) from None
        entry = provenance.check(path, data, self._lock, self._project, FlashError)
        if not Path(path).name.endswith("-stub.bin"):    # a stub may be built alone
            self._builds.append(entry)
            provenance.one_build(self._builds, FlashError)

    def take(self, path: Path) -> Path:
        """``path`` checked, and the file the flashing tool is to read it from."""
        data = path.read_bytes()
        self(path, data)
        if self.dir is None:
            return path
        dest = self.dir / path.name
        fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        return dest

    def close(self) -> None:
        if self.dir is not None:
            shutil.rmtree(self.dir, ignore_errors=True)


_DFU_WAIT_S = 60          # a DFU device to appear (covers a bootloader entered by hand, or an nRST catch)
_DFU_POLL_S = 0.1         # between `dfu-util -l` scans
_DFU_SETTLE_S = 0.3       # once listed, let the bootloader finish enumerating before the first write
_DFU_DENIED_S = 5         # LIBUSB_ERROR_ACCESS unbroken this long: no udev rule, not udev's delay

_dfu_denied_since: float | None = None   # when the scans began saying LIBUSB_ERROR_ACCESS, unbroken


def _dfu_wait_begins() -> None:
    """A new wait for a DFU device: an access error seen by an earlier one says nothing now."""
    global _dfu_denied_since
    _dfu_denied_since = None


def _dfu_listed(tool: str, usb: str) -> bool:
    """Whether ``dfu-util -l`` lists a DFU device with id ``usb`` right now.

    A device this user may not open is NOT listed: dfu-util sees it, cannot open it, and says
    so only on stderr. Waited out, that was a minute and then "is it attached?" -- on a fresh
    Linux box, whose camera is attached and in its bootloader but has no udev rule. So an access
    error that LASTS ends the wait with the fix. One that does not is udev, still applying the
    rules to a device that has just enumerated: the HIL N6, caught in its bootloader by an nRST
    pulse, gets LIBUSB_ERROR_ACCESS on the first scans, and failing on the first one failed a
    recovery that waiting a moment gets through. So the error must hold for _DFU_DENIED_S, with
    no scan in between that did not say it, before it ends the wait."""
    global _dfu_denied_since
    try:
        code, out = runner.run_quiet([tool, "-l"])
    except FlashError:
        _dfu_denied_since = None
        return False                             # no dfu-util: a scan that lists nothing
    low = out.lower()
    if "cannot open dfu device %s" % usb.lower() in low and "libusb_error_access" in low:
        now = time.monotonic()
        if _dfu_denied_since is None:
            _dfu_denied_since = now
        if now - _dfu_denied_since < _DFU_DENIED_S:
            return False                         # udev may not have got to it yet: keep looking
        raise FlashError(
            "the camera is in its bootloader (%s), but this user is not allowed to open it over "
            "USB (LIBUSB_ERROR_ACCESS). On Linux that takes udev rules: install OpenMV IDE with "
            "its .run installer and leave its udev box ticked (or copy its 99-openmv*.rules into "
            "/etc/udev/rules.d/ and run `sudo udevadm control --reload-rules && sudo udevadm "
            "trigger`), then unplug the camera and plug it back in" % usb, exit_code=1)
    _dfu_denied_since = None
    return code == 0 and ("[%s]" % usb.lower()) in low


def _await_dfu(tool: str, usb: str, timeout: float = _DFU_WAIT_S) -> bool:
    """Poll until the DFU device ``usb`` is listed, then settle; False on timeout. The bounded
    replacement for the first step's ``dfu-util -w`` -- see the module docstring."""
    deadline = time.monotonic() + timeout
    _dfu_wait_begins()
    while True:
        if _dfu_listed(tool, usb):
            time.sleep(_DFU_SETTLE_S)
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(_DFU_POLL_S)


def _no_wait(argv: list[str]) -> list[str]:
    """``argv`` without dfu-util's ``-w``: the first step runs after _await_dfu has seen the device."""
    return [a for a in argv if a != "-w"]


def _ensure_dfu(tool: str, usb: str, board: str) -> None:
    global _reset_output
    said, _reset_output = _reset_output, None
    if not _await_dfu(tool, usb):
        why = ""
        if said:                                 # the reset step's held-back output: now it matters
            why = "\nthe reboot-into-bootloader step said:\n  " + "\n  ".join(
                said.splitlines()[-_RESET_TAIL:])
        raise FlashError("%s: no DFU device (%s) appeared within %d s -- is it attached? Put it in "
                         "its bootloader by hand and rerun with --in-bootloader%s"
                         % (board, usb, _DFU_WAIT_S, why))


# --- dfu backend ----------------------------------------------------------------------------

def _resolve_dfu_util(dfu_util: str | None, sdk_home: Path | None, dry_run: bool) -> str:
    try:
        return tools.find_dfu_util(dfu_util, sdk_home)
    except FlashError:
        if not dry_run:                              # dry-run can show the command even
            raise                                    # when dfu-util isn't installed
        return dfu_util or "dfu-util"


def _dfu_steps(cfg: FlashConfig, board: str, spec: list[tuple[str, str]], tool: str,
               out_dir: Path, reset: bool, built: _Built) -> list[FlashStep]:
    """Resolve every artifact + alt (raising before anything runs) and build each step's argv."""
    resolved = []
    for artifact, suffix in spec:
        alt = cfg.alt_of(artifact)                   # the clearest error (unsupported) first
        f = out_dir / ("%s-%s" % (board, cfg.filename(artifact, suffix)))
        composed = artifact == "firmware" and _firmware_image(board, out_dir, built)
        f = composed or f
        if not f.exists():
            raise FlashError("missing artifact %s -- build it first" % f)
        if artifact in ("firmware", "text2", "coprocessor") and not composed:
            f = built.take(f)                        # (a composed image's parts were checked)
        if artifact == "text2" and f.stat().st_size == 0:
            continue                                 # the packer moved nothing: nothing to write
        resolved.append((artifact, f, alt))
    steps: list[FlashStep] = []
    last = len(resolved) - 1
    for i, (artifact, f, alt) in enumerate(resolved):
        # Do NOT pin dfu-util with -S here: an OpenMV board advertises a DIFFERENT usb serial in DFU
        # than at runtime (the UID is byte-reversed between the two), so -S <runtime-serial> matches
        # nothing and dfu-util -w waits forever. device.reset already put ONLY the selected board into
        # DFU, so the vid:pid filter alone targets it -- the same thing the IDE does. (--serial still
        # picks WHICH board to reset, up in _prepare/device.select; it just can't pin the DFU device.)
        argv = dfu.download_argv(tool, cfg.usb, alt, f, reset=reset and i == last)
        steps.append(FlashStep(artifact, f, alt, _no_wait(argv) if i == 0 else argv))
    return steps


def _dfu_flash(project: str, board: str, cfg: FlashConfig, spec: list[tuple[str, str]],
               action: str, *, output: str | None, dfu_util: str | None, sdk_home: Path | None,
               reset: bool, serial: str | None, enter_bootloader: bool, mpremote: str | None,
               dry_run: bool) -> list[FlashStep]:
    tool = _resolve_dfu_util(dfu_util, sdk_home, dry_run)
    built = _Built(project, private=not dry_run)
    try:
        steps = _dfu_steps(cfg, board, spec, tool, _output_dir(project, output), reset, built)
        if dry_run:
            return steps
        _prepare(cfg.raw, serial=serial, enter_bootloader=enter_bootloader, mpremote=mpremote,
                 dry_run=dry_run)                # only now: every precheck has passed
        _ensure_dfu(tool, cfg.usb, board)
        for s in steps:
            runner.run(s.argv, dfu=True)
    finally:
        built.close()
    history.record(project, action, board=board,
                   files=[{"file": s.file.name, "alt": s.alt} for s in steps])
    return steps


# --- imx backend ----------------------------------------------------------------------------

def _resolve_spsdk(name: str, sdk_home: Path | None, dry_run: bool) -> str:
    try:
        return tools.find_spsdk(name, sdk_home)
    except FlashError:
        if not dry_run:
            raise
        return name


def _loader(name: str, board: str) -> Path:
    """An i.MX flashloader binary, from the copies bundled in the package
    (``data/flashloaders/<board>/``). These are an internal crutch the user never handles --
    when the RT1062 moves to the same DFU bootloader as the other cameras this backend (and
    these files) goes away."""
    from importlib.resources import files
    return Path(str(files("openmv_ota").joinpath("data/flashloaders", board, name)))


def _imx_files(board: str, op: str, raw: dict, out_dir: Path, built: _Built) -> dict[str, Path]:
    sd, bl = raw["sdphost"], raw["blhost"]
    files: dict[str, Path] = {}
    composed = None
    if op in imx.ROM_OPS:                            # recovery over SDP: the RAM flashloader + the
        sdp = out_dir / ("%s-sdp-loader.bin" % board)            # secure bootloader (SBL): the
        files["sdphost_loader"] = (built.take(sdp) if sdp.exists()   # project's, HAB-signed for
                                   else _loader(sd["loader"], board))  # the ROM, when built (what a
        sbl = out_dir / ("%s-bootloader.bin" % board)            # closed chip runs); else the
        files["blhost_loader"] = (built.take(sbl) if sbl.exists()  # bundled ones.
                                  else _loader(bl["sbl_loader"], board))
    if op == imx.RESIDENT_SBL_OP:                    # only the project's: the bundled one is there
        files["blhost_loader"] = out_dir / ("%s-bootloader.bin" % board)   # already
    if op in ("firmware", "factory", "provision"):
        # a stub board's composed image goes where the bare firmware went, see _firmware_image
        composed = _firmware_image(board, out_dir, built)
        files["firmware"] = composed or out_dir / ("%s-firmware.bin" % board)
    if op in ("factory", "provision"):
        files["romfs"] = out_dir / ("%s-factory-romfs.img" % board)
    elif op == "romfs":
        files["romfs"] = out_dir / ("%s-romfs.img" % board)
    for f in files.values():
        if not f.exists():
            raise FlashError("missing %s -- build the firmware/romfs first" % f)
    if "firmware" in files and not composed:
        files["firmware"] = built.take(files["firmware"])
    if op == imx.RESIDENT_SBL_OP:
        files["blhost_loader"] = built.take(files["blhost_loader"])
    return files


def _sdk_python(blhost: str) -> str:
    """The python interpreter beside the spsdk tools (blhost is a wrapper that execs it) --
    used to run the in-process flashloader scan-wait. The helpers it runs take ``-P``, which
    Python has from 3.11: one whose real name says it is older is refused here, where it
    otherwise failed every helper on the flag and the first said only that the catcher never
    armed. One whose name says nothing (a shim) is run as it is."""
    python3 = Path(blhost).parent / "python3"
    old = re.fullmatch(r"python3\.([0-9]|10)", python3.resolve().name)
    if old:
        raise FlashError("%s is Python 3.%s, and the spsdk helpers need 3.11 or newer: install "
                         "spsdk under a newer Python, or pass --sdk-home" % (python3, old[1]))
    return str(python3)


def _await_line(proc, marker: str, timeout: float) -> bool:
    """Read ``proc``'s stdout until a line contains ``marker`` (True), the process exits (True iff
    it exited 0 -- the marker line is read before EOF), or ``timeout`` elapses (False). Uses select
    so a silent-but-alive process can't block past the timeout (the catcher warms spsdk silently
    before READY, then goes quiet between READY and CLAIMED)."""
    import select
    import time
    deadline = time.time() + timeout
    while time.time() < deadline:
        r, _, _ = select.select([proc.stdout], [], [], 0.3)
        if not r:                                # nothing yet (spsdk still importing / SBL not up)
            continue
        line = proc.stdout.readline()
        if line == "":                           # a closed pipe -> the process has exited
            return proc.wait() == 0
        if marker in line:
            return True
    return False


# How long ``--in-bootloader`` waits for the resident SBL. It is for "the SBL is up, or about to
# be": a caller that triggers the entry itself (the HIL harness kicking machine.bootloader() over a
# barely-alive CDC) starts the CLI first, waits for the ARMED line below, then triggers. A minute
# covers that; it is bounded so a board that never gets there fails instead of hanging.
IMX_IN_BOOTLOADER_WAIT_S = 60
_IMX_RESET_WAIT_S = 30           # the CLI's own machine.bootloader() -> SBL enumerates (~1-2 s)
# Printed (stderr, flushed) once the catcher is armed and scanning -- the moment an outside trigger
# may fire. A stable string: the HIL harness waits for it.
IMX_ARMED = "i.MX: catcher armed, waiting for the resident SBL"
IMX_CLAIMED = "i.MX: resident SBL claimed"


def _imx_catch_and_reset(raw: dict, python3: str, mpremote: str | None, serial: str | None,
                         enter_bootloader: bool = True) -> None:
    """Enter + hold the resident SBL the IDE's imxArmCatcher way: ARM the catcher (wait for READY --
    spsdk warmed + scanning), THEN reset the running camera into the SBL (machine.bootloader drops
    the USB-CDC, so fire it and don't block), and let the armed catcher CLAIM the SBL the instant it
    enumerates -- holding it against the ~1 s idle timeout so the region blhost ops that follow land.
    A passive post-reset scan misses that window; this is why the automatable imx path resets HERE
    rather than in _prepare. Raises FlashError on arm/claim timeout.

    ``enter_bootloader=False`` (``--in-bootloader``): touch NO serial port -- the SBL is already up
    or something else is about to bring it up. Arm, announce IMX_ARMED, and claim within a bounded
    IMX_IN_BOOTLOADER_WAIT_S. Note what this can NOT do: catch the SBL off a reset. The RT1062's
    resident SBL presents USB only when entered through ROM_RunBootloader (what machine.bootloader()
    calls); after a power-on or nRST it boots the app straight away, so there is no window to catch
    (measured: an armed catcher plus nRST waited 60 s and the SBL never enumerated)."""
    import subprocess
    usb = raw["blhost"]["usb"]
    wait = _IMX_RESET_WAIT_S if enter_bootloader else IMX_IN_BOOTLOADER_WAIT_S
    catcher = subprocess.Popen(imx.catcher_argv(python3, usb, "claim", timeout_s=wait),
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        if not _await_line(catcher, "READY", 45):
            raise FlashError("i.MX: the resident-SBL catcher never armed (spsdk import failed?)")
        print("%s (%s) for up to %d s" % (IMX_ARMED, usb, wait), file=sys.stderr, flush=True)
        cam = device.select(raw, serial) if enter_bootloader else None
        if cam is not None:
            # `exec machine.bootloader()`, NOT mpremote's `bootloader` subcommand -- the same
            # distinction device.reset() documents for the DFU boards. The subcommand does more
            # REPL work to get there, and this call is made in exactly the state where that extra
            # work is least likely to succeed: the harness reaches for the SBL to REPAIR a corrupt
            # /flash, having just failed to write it (OSError 5). A direct exec asks the firmware
            # for the one thing needed. Fire and forget either way -- the call tears down the
            # USB-CDC mid-exec, so there is no exit status worth waiting for; the CATCHER decides
            # whether it worked. The IDE protocol's request goes first, as in device.reset(): a
            # locked camera has no REPL for the exec to reach, and takes that.
            device._boot_over_protocol(cam.port)
            subprocess.Popen([*_mpremote(mpremote), "connect", cam.port,
                              "exec", "import machine; machine.bootloader()"],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if not _await_line(catcher, "CLAIMED", wait + 15):
            if cam is not None:
                why = ("machine.bootloader() was sent to %s but the SBL never enumerated (an app "
                       "that dies on Ctrl-C under an armed watchdog resets before the call lands)"
                       % cam.port)
            elif enter_bootloader:
                why = ("no running camera was found on USB to send machine.bootloader() to -- "
                       "\"no camera\" is not \"in the SBL\"; a blank board has no SBL yet: provision "
                       "it with `flash factory --provision`")
            else:
                why = "--in-bootloader: nothing brought the SBL up within %d s" % wait
            raise FlashError("i.MX: the resident SBL (%s) did not enumerate / could not be claimed: "
                             "%s" % (usb, why))
        print(IMX_CLAIMED, file=sys.stderr, flush=True)
    finally:
        if catcher.poll() is None:
            catcher.terminate()
            try:
                catcher.wait(timeout=5)
            except Exception:                    # pragma: no cover  (terminate() practically always reaps)
                catcher.kill()


def _imx_flash(project: str, op: str, board: str, cfg: FlashConfig, action: str, *,
               output: str | None, sdk_home: Path | None, dry_run: bool,
               mpremote: str | None = None, serial: str | None = None,
               enter_bootloader: bool = True) -> list[imx.ImxStep]:
    out_dir = _output_dir(project, output)
    recovery = op in imx.ROM_OPS
    sdphost = _resolve_spsdk("sdphost", sdk_home, dry_run) if recovery else ""
    blhost = _resolve_spsdk("blhost", sdk_home, dry_run)
    python3 = _sdk_python(blhost)
    built = _Built(project, private=not dry_run)
    try:
        files = _imx_files(board, op, cfg.raw, out_dir, built)
        steps = imx.plan(op, cfg.raw, sdphost, blhost, python3, files)
        if dry_run:
            return steps
        if not recovery:                         # automatable: enter + CLAIM the resident SBL first
            serial = _prepare(cfg.raw, serial=serial, enter_bootloader=enter_bootloader,
                              mpremote=mpremote, dry_run=dry_run)
            _imx_catch_and_reset(cfg.raw, python3, mpremote, serial, enter_bootloader)
        for s in steps:
            runner.run(s.argv)
    finally:
        built.close()
    history.record(project, action, board=board, steps=[s.label for s in steps])
    return steps


def flash_read(project: str = ".", *, board: str, part: str, file: str,
               sdk_home: Path | None = None, dry_run: bool = False, mpremote: str | None = None,
               serial: str | None = None, enter_bootloader: bool = True) -> list[imx.ImxStep]:
    """Read a partition (``firmware`` or ``romfs``) back from the flash part into ``file``,
    through the board's resident bootloader: the bytes as stored. On a camera that keeps its
    flash encrypted that is the ciphertext -- the bootloader runs with the cipher engine off --
    so this is how to look at what someone reading the flash part would get. Nothing is
    written. imx only: a DFU board's bootloader gives the same with ``dfu-util -U``."""
    cfg = flash_config(board)                        # refuses the retired Nanos
    if cfg.backend != "imx":
        raise FlashError("flash read is only supported on the imx backend (board %r is %s); "
                         "on a DFU board, `dfu-util -U` uploads a partition"
                         % (board, cfg.backend))
    blhost = _resolve_spsdk("blhost", sdk_home, dry_run)
    steps = imx.read_plan(cfg.raw, blhost, part, Path(file))
    if not dry_run:
        serial = _prepare(cfg.raw, serial=serial, enter_bootloader=enter_bootloader,
                          mpremote=mpremote, dry_run=dry_run)
        _imx_catch_and_reset(cfg.raw, _sdk_python(blhost), mpremote, serial, enter_bootloader)
        for s in steps:
            runner.run(s.argv)
    return steps


# --- arduino backend ------------------------------------------------------------------------

def _arduino_files(board: str, op: str, raw: dict, out_dir: Path, built: _Built) -> dict:
    files: dict = {}
    composed = None
    if op in ("firmware", "factory"):
        # on a stub board the composed `stub || pad || firmware` image, as on the DFU boards
        composed = _firmware_image(board, out_dir, built)
        files["firmware"] = composed or out_dir / ("%s-firmware.bin" % board)
        if "text2" in raw:                           # the firmware's second text region
            t2 = out_dir / ("%s-firmware-text2.bin" % board)
            if t2.exists() and t2.stat().st_size > 0:
                files["text2"] = t2
            elif not t2.exists():
                raise FlashError("missing %s -- build it first" % t2)
    if op == "factory":                              # the dual-slot image `build factory-romfs` writes
        files["romfs"] = out_dir / ("%s-factory-romfs.img" % board)
    elif op == "romfs":
        files["romfs"] = out_dir / ("%s-romfs.img" % board)
    if op == "factory":                              # wifi blobs ship in the output dir,
        files["wifi"] = [out_dir / w["file"] for w in raw["wifi"]]   # version-matched by build
    to_check = [files.get("firmware"), files.get("romfs"), *files.get("wifi", [])]
    for f in to_check:
        if f is not None and not f.exists():
            raise FlashError("missing %s -- build it first" % f)
    # what `build firmware` wrote (a composed image's parts were checked as it was made)
    if "text2" in files:
        files["text2"] = built.take(files["text2"])
    if "wifi" in files:
        files["wifi"] = [built.take(f) for f in files["wifi"]]
    if "firmware" in files and not composed:
        files["firmware"] = built.take(files["firmware"])
    return files


_TOUCH_FOR_S = 90         # the whole touch dance: touch, watch the app reboot, touch again
_TOUCH_TAKES_S = 3        # a touch that registered drops the port within this long (the jump is 250 ms out)
_REBOOT_WAIT_S = 60       # an app rebooted out of DFU is back on its port within this (the Nicla in ~33 s)
_PORT_POLL_S = 0.5

_DOUBLE_TAP = ("double-tap the board's reset button to enter its bootloader (the LED pulses), "
               "then rerun with --in-bootloader")


def _await_camera(raw: dict, serial: str | None, timeout: float) -> device.Camera | None:
    """The running camera, polled for up to ``timeout`` s (0 = look once)."""
    deadline = time.monotonic() + timeout
    while True:
        cam = device.select(raw, serial)
        if cam is not None or time.monotonic() >= deadline:
            return cam
        time.sleep(_PORT_POLL_S)


def _touch(raw: dict, cam: device.Camera) -> None:
    """One 1200-baud touch; a port that vanished between the scan and the open is fine (the board
    is rebooting, and the loop in _touch_into_dfu sees it come back)."""
    try:
        device.reset(raw, cam, mpremote=[])
    except OSError:                              # pyserial's SerialException is an OSError
        pass


def _touch_into_dfu(board: str, raw: dict, tool: str, serial: str | None,
                    cam: device.Camera) -> None:
    """Touch the running app into MCUboot's DFU, re-touching THE MOMENT the app is back.

    The 1200-baud touch is answered by the firmware's USB stack, which schedules the jump 250 ms
    later -- and an app with an armed short watchdog (100 ms) is reset by it first, so the board
    reboots into the app instead (measured on the Nicla, the Giga and the Portenta). Nothing on
    the host can feed that watchdog. What the host CAN do is touch again as soon as the port
    re-enumerates: the app arms its watchdog only once it is up (seconds after boot), and a touch
    inside that window lands. So this watches the port, not a clock: port gone -> the touch
    registered (DFU appears within a few seconds, or the app is rebooting); port back -> touch at
    once. A touch that never drops the port did not register and is repeated after a few seconds.

    Measured cost of the old "touch, wait 20 s for DFU, wait for the app, touch again" sequence:
    on every HIL board left running a watchdog scenario it failed 2 of 2 touches EVERY time -- the
    DFU wait outlasted the window, so the second touch always met an armed watchdog again -- and
    the boards stayed stuck across runs; only a touch that happened to land on a freshly rebooted
    board (the harness's own recovery erase) ever got through."""
    usb = raw["usb"]
    deadline = time.monotonic() + _TOUCH_FOR_S
    touches, touched_at, gone = 1, time.monotonic(), False
    _dfu_wait_begins()
    _touch(raw, cam)
    while time.monotonic() < deadline:
        if _dfu_listed(tool, usb):
            time.sleep(_DFU_SETTLE_S)
            return
        cam = device.select(raw, serial)
        if cam is None:
            gone = True                          # the touch registered: DFU, or a reboot, is coming
        elif gone or time.monotonic() - touched_at >= _TOUCH_TAKES_S:
            if gone:
                print("warning: %s rebooted into its app after the 1200-baud touch (an armed "
                      "watchdog?) -- touching again while it is fresh (touch %d)"
                      % (board, touches + 1), file=sys.stderr)
            _touch(raw, cam)
            touches, touched_at, gone = touches + 1, time.monotonic(), False
        time.sleep(_PORT_POLL_S)
    raise FlashError("%s did not enter its DFU bootloader after %d 1200-baud touches in %d s (an "
                     "app with an armed watchdog reboots before the touch lands): %s"
                     % (board, touches, _TOUCH_FOR_S, _DOUBLE_TAP))


def _arduino_enter(board: str, raw: dict, tool: str, serial: str | None,
                   enter_bootloader: bool, first_wait: float = 0) -> None:
    """Get an Arduino board into its MCUboot DFU bootloader, or raise saying how to by hand.
    A running app is touched (see _touch_into_dfu); no app means the board is already in DFU, or
    detached -- wait for the bootloader, bounded."""
    usb = raw["usb"]
    if enter_bootloader:
        cam = _await_camera(raw, serial, first_wait)
        if cam is not None:
            _touch_into_dfu(board, raw, tool, serial, cam)
            return
    if not _await_dfu(tool, usb):
        raise FlashError("%s: no DFU device (%s) appeared within %d s -- %s"
                         % (board, usb, _DFU_WAIT_S, _DOUBLE_TAP))


def _arduino_run(steps: list[arduino.ArduinoStep]) -> None:
    for s in steps:
        runner.run(s.argv)


def _arduino_flash(project: str, op: str, board: str, cfg: FlashConfig, action: str, *,
                   output: str | None, dfu_util: str | None, sdk_home: Path | None,
                   serial: str | None, enter_bootloader: bool, dry_run: bool
                   ) -> list[arduino.ArduinoStep]:
    out_dir = _output_dir(project, output)
    tool = _resolve_dfu_util(dfu_util, sdk_home, dry_run)
    built = _Built(project, private=not dry_run)
    try:
        files = _arduino_files(board, op, cfg.raw, out_dir, built)
        steps = arduino.plan(op, cfg.raw, tool, files, serial=serial)
        if dry_run:
            return steps
        _arduino_enter(board, cfg.raw, tool, serial, enter_bootloader)   # every precheck passed
        _arduino_write(board, cfg, tool, serial, steps)
    finally:
        built.close()
    history.record(project, action, board=board, steps=[s.label for s in steps])
    return steps


def _arduino_write(board: str, cfg: FlashConfig, tool: str, serial: str | None,
                   steps: list) -> None:
    try:
        _arduino_run(steps)
    except FlashError as e:
        # A WEDGED DFU DEVICE, retried once from a clean entry. MCUboot's DfuSe stalls every
        # control transfer once it is in dfuERROR (dfuDNBUSY / LIBUSB_ERROR_PIPE), so the same
        # write can only fail again -- seen on the Giga's first write after a manual DFU entry.
        # Leave DFU (the app boots), re-enter with a touch, write everything again.
        print("warning: %s: %s -- leaving DFU and retrying once from a fresh entry" % (board, e),
              file=sys.stderr)
        runner.run(arduino.leave_argv(tool, cfg.raw["usb"]), tolerate_fail=True)
        _arduino_enter(board, cfg.raw, tool, serial, True, first_wait=_REBOOT_WAIT_S)
        _arduino_run(steps)


# --- public verbs ---------------------------------------------------------------------------

def _text2_spec(cfg: FlashConfig) -> list[tuple[str, str]]:
    """The firmware's second text region, on a board whose stub layout has one (its DFU
    partition is the board's ``text2`` alt): written before the main image so the final
    step, the one that leaves DFU, stays what it was."""
    return [("text2", "firmware-text2.bin")] if cfg.has("text2") else []


def _firmware_image(board: str, out_dir: Path, built: _Built) -> Path | None:
    """On a board with a boot stub, what goes into the FIRMWARE partition instead of the bare
    firmware: the composed ``stub || pad || firmware`` image (the firmware is linked to run
    behind the stub, so neither is flashable alone), made from the build's two artifacts, each
    checked by ``built`` as read, and written where the flashing tool reads it (``built.dir``,
    or build/ for a dry run). None on any other board."""
    from openmv_ota.build import stub as stub_mod
    from openmv_ota.build.errors import BuildError
    try:
        return stub_mod.combined_image(board, out_dir, built, built.dir)
    except BuildError as e:
        raise FlashError(str(e)) from None

def flash_firmware(project: str = ".", *, board: str, output: str | None = None,
                   dfu_util: str | None = None, sdk_home: Path | None = None,
                   reset: bool = True, enter_bootloader: bool = True, serial: str | None = None,
                   mpremote: str | None = None, dry_run: bool = False):
    cfg = flash_config(board)
    if cfg.backend == "imx":
        return _imx_flash(project, "firmware", board, cfg, "flash-firmware", output=output,
                          sdk_home=sdk_home, dry_run=dry_run, mpremote=mpremote, serial=serial,
                          enter_bootloader=enter_bootloader)
    if cfg.backend == "arduino":
        return _arduino_flash(project, "firmware", board, cfg, "flash-firmware", output=output,
                              dfu_util=dfu_util, sdk_home=sdk_home, serial=serial,
                              enter_bootloader=enter_bootloader, dry_run=dry_run)
    spec = _text2_spec(cfg) + [("firmware", "firmware.bin")]   # a stub board's composed image, see _dfu_steps
    if cfg.has("coprocessor"):                   # AE3: the HE core ships with the firmware
        spec.append(("coprocessor", "firmware-M55_HE.bin"))
    return _dfu_flash(project, board, cfg, spec, "flash-firmware", output=output,
                      dfu_util=dfu_util, sdk_home=sdk_home, reset=reset, serial=serial,
                      enter_bootloader=enter_bootloader, mpremote=mpremote, dry_run=dry_run)


def flash_romfs(project: str = ".", *, board: str, output: str | None = None,
                dfu_util: str | None = None, sdk_home: Path | None = None,
                reset: bool = True, enter_bootloader: bool = True, serial: str | None = None,
                mpremote: str | None = None, dry_run: bool = False):
    cfg = flash_config(board)
    if cfg.backend == "imx":
        return _imx_flash(project, "romfs", board, cfg, "flash-romfs", output=output,
                          sdk_home=sdk_home, dry_run=dry_run, mpremote=mpremote, serial=serial,
                          enter_bootloader=enter_bootloader)
    if cfg.backend == "arduino":
        return _arduino_flash(project, "romfs", board, cfg, "flash-romfs", output=output,
                              dfu_util=dfu_util, sdk_home=sdk_home, serial=serial,
                              enter_bootloader=enter_bootloader, dry_run=dry_run)
    spec = [("romfs", "romfs.img")]
    return _dfu_flash(project, board, cfg, spec, "flash-romfs", output=output,
                      dfu_util=dfu_util, sdk_home=sdk_home, reset=reset, serial=serial,
                      enter_bootloader=enter_bootloader, mpremote=mpremote, dry_run=dry_run)


def flash_factory(project: str = ".", *, board: str, output: str | None = None,
                  dfu_util: str | None = None, sdk_home: Path | None = None,
                  reset: bool = True, enter_bootloader: bool = True, serial: str | None = None,
                  mpremote: str | None = None, provision: bool = False, dry_run: bool = False):
    """Flash the manufacturing program: firmware + the dual-slot factory romfs (+ the AE3's HE
    core and coprocessor romfs, + the Arduino boards' wifi blobs).

    On the i.MX RT1062 this goes through the camera's RESIDENT secure bootloader, the same no-
    jumper path ``flash firmware``/``romfs`` take: a camera that ships from the factory already
    has it, so a board running OpenMV firmware (or sitting in the SBL) is all it needs.
    ``provision=True`` is the other thing a factory does to a BLANK board -- load a flashloader
    over the i.MX ROM's serial download (SBL boot jumper), write the flash-config block and the
    secure bootloader, the firmware and romfs, and burn the boot e-fuse. It exists only on i.MX."""
    cfg = flash_config(board)
    if provision and cfg.backend != "imx":
        raise FlashError("--provision is the i.MX ROM provisioning path (FCB, secure bootloader, "
                         "boot e-fuse); board %r has none -- run `flash factory` without it" % board)
    if cfg.backend == "imx":
        if provision:
            print(cfg.raw["bootloader"]["instructions"], file=sys.stderr)   # the SBL jumper
            return _imx_flash(project, "provision", board, cfg, "flash-factory", output=output,
                              sdk_home=sdk_home, dry_run=dry_run)
        return _imx_flash(project, "factory", board, cfg, "flash-factory", output=output,
                          sdk_home=sdk_home, dry_run=dry_run, mpremote=mpremote, serial=serial,
                          enter_bootloader=enter_bootloader)
    if cfg.backend == "arduino":
        return _arduino_flash(project, "factory", board, cfg, "flash-factory", output=output,
                              dfu_util=dfu_util, sdk_home=sdk_home, serial=serial,
                              enter_bootloader=enter_bootloader, dry_run=dry_run)
    spec = _text2_spec(cfg) + [("firmware", "firmware.bin")]   # a stub board's composed image, see _dfu_steps
    if cfg.has("coprocessor"):                   # AE3: HE core + its romfs, with the main image
        spec.append(("coprocessor", "firmware-M55_HE.bin"))
        spec.append(("coprocessor_romfs", "coprocessor-romfs.img"))
    spec.append(("romfs", "factory-romfs.img"))
    return _dfu_flash(project, board, cfg, spec, "flash-factory", output=output,
                      dfu_util=dfu_util, sdk_home=sdk_home, reset=reset, serial=serial,
                      enter_bootloader=enter_bootloader, mpremote=mpremote, dry_run=dry_run)


@dataclass(frozen=True)
class IdentityStep:
    label: str
    argv: list[str]


_IDENTITY_WAIT_S = 60     # the camera back on USB, running the firmware just flashed
_CRYPT_BOOT_WAIT_S = 300  # ...where the stub keeps flash encrypted: that first boot ciphers the factory
#                           slot into the other one, erases the clear one and installs the firmware
#                           before USB comes up (about 150 s on the RT1062, 30 s on the N6)
_IDENTITY_POLL_S = 0.1    # fast: the camera listens for the request only briefly at boot
_CONSOLE_OPEN_S = 5       # a port just back on USB, until udev lets this user open it
_IDENTITY_ANSWER_S = 15   # from the port appearing to the camera's answer
_IDENTITY_SEND_S = 0.1    # how often the request is repeated until it is answered
# No answer this long after opening the console: the camera's boot closed its window before the
# port was open (it waits only briefly for a host). Soft-reset it with the console held open --
# Ctrl-C out of the app, Ctrl-D at the REPL reruns boot.py -- and that boot waits for us. SOFT, not
# machine.reset(): on the classic STM32 boards USB comes up only after boot.py, so a cold boot's
# key window has no port to hear the desk on. (An app's armed watchdog may bite during the soft
# reboot instead -- a hard reset after all, on a board whose USB is up in boot.py, like the N6;
# the reopen below catches that boot.)
_IDENTITY_RESET_S = 3
_SOFT_RESET = (b"\r\x03", b"\r\x03", b"\r\x03", b"\x04")
# Requests sent BEFORE that reset are capped: an app that never reads its console leaves them
# queued, and on a TinyUSB port (the AE3) a full receive buffer stops the port taking input at
# all -- the reset's Ctrl-C then never arrives, and the camera can't be reached until it reboots.
# Five requests fit the smallest buffer; after the reset they go out at the usual pace.
_IDENTITY_PRE_RESET_SENDS = 5
# After a soft reset the camera is left at its REPL: with the console held open (DTR) the firmware
# skips main.py after the reboot, so the app never comes back -- the camera then sits idle, never
# checking in. So once it has answered, a camera this tool soft-reset is restarted for real.
_RESTART = (b"\r\x03", b"\r\x03", b"import machine; machine.reset()\r\n")
_IDENTITY_RECONNECTS = 3  # the camera dropping off USB mid-exchange, survived this many times
_IDENTITY_QUIET_S = 1.0  # nothing new this long: a line short of its newline is all there is
# A whole SE-ID line short of only its newline: an older boot.py print()ed it and the N6 started
# its app before sending the newline (see boot.py). Taken once nothing more is coming.
# The fields of an `SE-ID` line, as boot.py writes them: the identity key, the exchange key and
# the challenge's signature in hex, whether the keys were made just now, and the camera's id
# (`-` for none; a romfs from before the id was reported leaves it out). Anything else in their
# place is no key report.
_SE_ID = re.compile(r" *((?:[0-9a-f]{2})+) ((?:[0-9a-f]{2})+) ((?:[0-9a-f]{2})+) ([01])"
                    r"(?: ([0-9A-Za-z_.-]{1,64}))? *")
_UNTERMINATED = re.compile(r"SE-(ID)( [0-9a-f]+ [0-9a-f]+ [0-9a-f]+ [01] [^\s]+)\s*$")



_KEYS_CONTEXT = b"omv-keys-v1\n"


def _keys_report_digest(challenge: bytes, identity: bytes, exchange: bytes, device_id: str) -> bytes:
    """What a camera's key report is signed over: the context, then the challenge, both public
    keys and the id it names, each after its length (the camera's ``boot.keys_report_digest``,
    which a test holds this to)."""
    h = hashlib.sha256(_KEYS_CONTEXT)
    for part in (challenge, identity, exchange, device_id.encode()):
        h.update(struct.pack("<H", len(part)) + part)
    return h.digest()


def _open_console(port: str):
    import serial
    # write_timeout: a camera still booting can leave its port not taking input yet, and an
    # unbounded write then blocks forever -- the flash hung there, the camera long since ready
    return serial.Serial(port, 115200, timeout=_IDENTITY_SEND_S, write_timeout=1)


def _open_ready(port: str):
    """The camera's console as soon as it opens. A camera just back on USB enumerates before udev
    gives its port the group that may open it, so the first opens can fail (EACCES) for a moment;
    one that still won't open after ``_CONSOLE_OPEN_S`` fails the flash, saying why."""
    until = time.monotonic() + _CONSOLE_OPEN_S
    while True:
        try:
            return _open_console(port)
        except OSError as e:                      # pyserial's SerialException is an OSError
            if time.monotonic() >= until:
                hint = " (is this user in the dialout group?)" if "ermission" in str(e) else ""
                raise FlashError("can't open the camera's console %s: %s%s" % (port, e, hint)) \
                    from None
            time.sleep(_IDENTITY_POLL_S)


def _write(con, data: bytes, serial_mod) -> None:
    """Write to the camera's console, or skip it: a port not taking input -- still booting, or its
    input full because the app doesn't read it, the camera having already answered -- is no
    reason to stop LISTENING. A port that is gone still raises."""
    try:
        con.write(data)
    except serial_mod.SerialTimeoutException:
        pass


def _restart(con, serial_mod) -> None:
    """Hard-reset a camera this tool soft-reset, so it boots into its app again (see _RESTART).
    Never raises: the camera has answered, and a port that goes away mid-write is the reset."""
    try:
        for key in _RESTART:
            _write(con, key, serial_mod)
            time.sleep(0.2)
    except OSError:
        pass


def _reconnect(con, raw, serial, until: float):
    """The console again after the camera dropped off USB (a reset re-enumerates it), or None if
    it isn't back by ``until``."""
    try:
        con.close()
    except OSError:
        pass
    while time.monotonic() < until:
        cam = device.select(raw, serial)
        if cam is not None:
            try:
                return _open_console(cam.port)
            except OSError:                       # enumerated, not ready to open yet
                pass
        time.sleep(_IDENTITY_POLL_S)
    return None


def provision_keys(*, board: str, serial: str | None = None, dry_run: bool = False,
                   registrar=None, running: bool = False):
    """The last step of ``flash factory`` on a board with keys. Booting the factory image just
    written, the camera makes its keys if it has none -- in boot.py, before the app runs -- and,
    for a short window, answers an ``OMVKEYS <challenge>`` line on its console with both public
    keys and its id, signed with the challenge (:func:`_keys_report_digest`). This sends that request from the moment the camera
    is back on USB until it answers, verifies the signature against the identity key, and
    reports the keys. Only if the camera's boot closed its window before the console was open
    does this break into the app, to soft-reset it (see ``_IDENTITY_RESET_S``). A camera whose
    keys are damaged fails the flash. Boards with no keys: nothing.

    ``registrar(board, device_id, identity_hex, exchange_hex)``, given, then registers the keys
    with the server (a desk-signed record; see ``flash.cli``) and returns its answer; a camera
    that can't say which camera it is can't be registered, and fails the flash.

    ``running``: the camera is already running its app (``flash register``), not booting the image
    just written -- so it is soft-reset at once, before any request can queue up unread behind an
    app that never reads its console."""

    import serial as serial_mod
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import Prehashed

    from openmv_ota.romfs.boards import get_board

    se = get_board(board).secure_element
    if not se:
        return []
    digest = hashlib.sha256(os.urandom(32)).digest()
    request = "OMVKEYS %s" % digest.hex()
    if dry_run:
        steps = [IdentityStep("keys", ["send", "'%s'" % request, "to the camera's console at boot"])]
        if registrar is not None:
            steps.append(IdentityStep("register", ["register its keys, signed by the desk key"]))
        return steps
    raw = flash_config(board).raw
    stub = get_board(board).stub
    boot_wait = _CRYPT_BOOT_WAIT_S if stub and stub.slot_crypt else _IDENTITY_WAIT_S
    deadline = time.monotonic() + boot_wait
    while (cam := device.select(raw, serial)) is None:
        if time.monotonic() > deadline:
            # A closed chip's stub boots no release older than one the camera has run (its lock
            # floor): it refuses both slots and never brings USB up, which looks just like this.
            from .lockdown import BOARDS as closable
            why = ("; if its chip is closed (secure boot), a release older than one it has "
                   "already run boots nothing there: flash a newer one" if board in closable
                   else "")
            raise FlashError("the camera did not come back on USB after flashing; its keys were "
                             "not checked" + why)
        time.sleep(_IDENTITY_POLL_S)
    answer, heard = None, ""
    con = _open_ready(cam.port)
    drops = 0
    try:
        opened = last_rx = time.monotonic()
        deadline = opened + _IDENTITY_ANSWER_S
        reset = False
        sends = 0
        reset_now = running                      # an app is running: interrupt it before asking
        while answer is None and time.monotonic() < deadline:
            try:
                if not reset and (reset_now or time.monotonic() - opened >= _IDENTITY_RESET_S):
                    reset = True
                    for key in _SOFT_RESET:
                        _write(con, key, serial_mod)
                        time.sleep(0.2)
                if reset or sends < _IDENTITY_PRE_RESET_SENDS:
                    _write(con, (request + "\r\n").encode(), serial_mod)
                    sends += 1
                got = con.read(4096).decode("utf-8", "replace")
                heard += got
                if got:
                    last_rx = time.monotonic()
            except OSError as e:
                # The port went away under us (pyserial's SerialException is an OSError): the
                # camera re-enumerated (a reset, ours or its watchdog's). What it said before it
                # went is all it will say: an answer short of only its newline is taken. Else
                # reopen and start over: its next boot waits for us, and if the window has
                # closed again, reset it again.
                answer = _UNTERMINATED.search(heard)
                if answer is not None:
                    break
                drops += 1
                print("the camera dropped off USB while its keys were asked for (%s); "
                      "reopening" % e, file=sys.stderr)
                con = _reconnect(con, raw, serial, time.monotonic() + boot_wait) \
                    if drops <= _IDENTITY_RECONNECTS else None
                if con is None:
                    break
                opened = time.monotonic()
                deadline, reset, heard = opened + _IDENTITY_ANSWER_S, False, ""
                sends, reset_now = 0, False      # back on USB: a boot is under way, ask it
                continue
            # \r*: a port's stdout turns "\n" into "\r\n", and a line already ending "\r\n" into
            # "\r\r\n" -- an answer is a line however many carriage returns end it
            answer = re.search(r"SE-(ID|NONE|ERROR)([^\r\n]*)\r*\n", heard)
            if answer is None and time.monotonic() - last_rx >= _IDENTITY_QUIET_S:
                answer = _UNTERMINATED.search(heard)
    finally:
        if con is not None:
            if answer is not None and reset:
                _restart(con, serial_mod)
            con.close()
    if answer is None:
        from openmv_ota.build.device import boot
        raise FlashError("the camera did not answer for its keys while booting its factory image "
                         "(it listens for %d s); flash it again" % (boot._KEYS_WINDOW_MS // 1000))
    kind, rest = answer.group(1), answer.group(2).split()
    if kind == "NONE":
        # Only a board that keeps keys is asked, so this one should have them: its firmware
        # carries no wiring for them (openmv_se could not load its board module), and a camera
        # flashed so has no identity to register or sign a check-in with.
        raise FlashError("the camera says it has no keys, but a %s keeps them (%s): its firmware "
                         "is not this project's OTA build -- build firmware and flash it again"
                         % (board, se["chip"]))
    if kind == "ERROR":
        raise FlashError("the camera's keys: %s" % " ".join(rest))
    fields = _SE_ID.fullmatch(answer.group(2))
    if fields is None:
        raise FlashError("the camera's key report is not one this tool reads (%r); flash it again, "
                         "and if it says the same, its factory romfs is not this project's"
                         % answer.group(2)[:200])
    pub, kx, sig = (bytes.fromhex(x) for x in fields.group(1, 2, 3))
    made = fields.group(4) == "1"
    device_id = fields.group(5) or "-"
    try:
        key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), pub)
        key.verify(sig, _keys_report_digest(digest, pub, kx, device_id),
                   ec.ECDSA(Prehashed(hashes.SHA256())))
    except (ValueError, InvalidSignature):
        raise FlashError("the camera's keys failed the check: its signature does not cover this "
                         "challenge, these keys and this id under its identity key (a factory "
                         "romfs built before openmv-ota signed the whole report: build it "
                         "again)") from None
    if made and se["chip"] == "atecc608":
        print("configured this board's ATECC608 the Arduino-compatible way (one-time) and made "
              "its keys", file=sys.stderr)
    steps = [IdentityStep("keys %s: identity %s, exchange %s"
                          % ("made" if made else "present", pub.hex(), kx.hex()), [cam.port])]
    if registrar is not None:
        if device_id == "-":
            raise FlashError("the camera didn't say which camera it is, so its keys can't be "
                             "registered; its factory romfs needs the openmv_ota runtime")
        got = registrar(board, device_id, pub.hex(), kx.hex())
        steps.append(IdentityStep("registered %s (key %s)%s"
                                  % (got["device_id"], got["fingerprint"][:16],
                                     ", replacing its old keys" if got["rekeyed"] else ""),
                                  [got["account_id"]]))
    return steps


@dataclass(frozen=True)
class EraseStep:
    label: str
    argv: list[str]


_ERASE_SECTOR = 4096            # FLASH_SECTOR_ERASE: a sector of zeros invalidates the filesystem


def flash_erase(project: str = ".", *, board: str, dfu_util: str | None = None,
                sdk_home: Path | None = None, reset: bool = True, enter_bootloader: bool = True,
                serial: str | None = None, mpremote: str | None = None, romfs: bool = False,
                dry_run: bool = False):
    """Erase a board's onboard filesystem (the user disk) so the firmware reformats a clean one
    on the next boot, mirroring the IDE's "Erase Onboard Data Flash". On dfu/arduino boards that
    means downloading a sector of zeros to the filesystem alt/address (the IDE's eraseCommands);
    on the RT1060 (imx) it's a blhost ``flash-erase-region`` of the disk's MBR sector.

    ``romfs=True`` instead erases the whole OTA romfs region (both slots), blanking any installed
    image so boot.py finds no valid trailer and the firmware-resident recovery runs -- imx-only (the
    block-device boards); other backends have no single romfs region to erase. The retired Nanos
    are refused."""
    cfg = flash_config(board)                        # refuses the retired Nanos
    if cfg.backend == "imx":                          # RT1060: erase disk MBR (or the romfs region) via blhost
        return _imx_flash(project, "erase_romfs" if romfs else "erase", board, cfg, "flash-erase",
                          output=None, sdk_home=sdk_home, dry_run=dry_run, mpremote=mpremote,
                          serial=serial, enter_bootloader=enter_bootloader)
    if romfs:
        raise FlashError("--romfs erase is only supported on the imx backend (board %r is %s)"
                         % (board, cfg.backend))
    targets = cfg.raw.get("erase")
    if not targets:
        raise FlashError("board %r has no erase target configured" % board)
    tool = _resolve_dfu_util(dfu_util, sdk_home, dry_run)
    last = len(targets) - 1

    def step(t: dict, i: int, f: Path) -> EraseStep:
        argv = dfu.erase_argv(tool, cfg.usb, t, f, leave=reset and i == last, serial=serial)
        return EraseStep("erase alt %s" % t["alt"], _no_wait(argv) if i == 0 else argv)

    if dry_run:
        return [step(t, i, Path("<zeros>")) for i, t in enumerate(targets)]
    if cfg.backend == "arduino":                      # every precheck has passed: now enter DFU
        _arduino_enter(board, cfg.raw, tool, serial, enter_bootloader)
    else:
        serial = _prepare(cfg.raw, serial=serial, enter_bootloader=enter_bootloader,
                          mpremote=mpremote, dry_run=dry_run)
        _ensure_dfu(tool, cfg.usb, board)
    import tempfile
    steps: list[EraseStep] = []
    with tempfile.TemporaryDirectory() as td:
        f = Path(td) / "erase.bin"
        f.write_bytes(b"\x00" * _ERASE_SECTOR)
        for i, t in enumerate(targets):
            s = step(t, i, f)
            runner.run(s.argv, dfu=True)
            steps.append(s)
    history.record(project, "flash-erase", board=board,
                   files=[{"alt": t["alt"]} for t in targets])
    return steps


def _bootloader_bin(project: str, output: str | None, board: str) -> Path:
    f = _output_dir(project, output) / ("%s-bootloader.bin" % board)
    if not f.exists():
        raise FlashError("missing %s -- run `build firmware` first" % f)
    return f


def _bootloader_dfu(project, board, bl, f, *, dfu_util, sdk_home, serial, dry_run):
    tool = _resolve_dfu_util(dfu_util, sdk_home, dry_run)
    argv = dfu.bootloader_argv(tool, bl["usb"], int(bl["alt"]), bl["addr"], f, serial=serial)
    if not dry_run:
        runner.run(argv, tolerate_fail=True)         # the ST ROM doesn't ACK the final status
        history.record(project, "flash-bootloader", board=board,
                       files=[{"file": f.name, "addr": bl["addr"]}])
    return [FlashStep("bootloader", f, int(bl["alt"]), argv)]


def _bootloader_signed(project, board, cfg, bl, *, output, dfu_util, sdk_home, serial, resident,
                       mpremote, enter_bootloader, dry_run) -> list[FlashStep] | None:
    """An N6's bootloader signed for its boot ROM, written by itself: the one this build makes
    writes its own partition over DFU (``firmware._bootloader_rewritable``). None when the
    project's is not signed, which ST's own loader then writes (:func:`_bootloader_cubeprog`).

    By hand into the ROM's DFU (the jumper), the ROM is sent this bootloader to run from RAM: a
    closed chip runs nothing else, ST's loader included. With ``resident`` the one in the
    camera's flash does the writing, as long as it is one of these.

    A new bootloader starts the camera over, as on every board: its keys go. Here they are in a
    flash block of their own, which the bootloader erases when a download reaches it (and the
    partition ends before them, so it cannot write them): the file is made that long.

    Not ST's loader signed with the project's key, though a closed chip would run it: that one
    reads the flash and the fuses to whoever has the file, on every camera the key signs for."""
    from openmv_ota.project import secure_boot
    built = _Built(project, private=not dry_run)
    try:
        f = _bootloader_bin(project, output, board)
        if not secure_boot.is_signed(f.read_bytes()):
            if resident:
                raise FlashError("--resident writes a bootloader signed for the %s's boot ROM: "
                                 "`project keys rom create -b %s`, then `build firmware`"
                                 % (board, board))
            return None
        f = built.take(f)
        tool = _resolve_dfu_util(dfu_util, sdk_home, dry_run)
        whole = f                                        # a dry run names the build's own file
        if built.dir is not None:
            whole = built.dir / ("%s-bootloader-partition.bin" % board)
            whole.write_bytes(f.read_bytes().ljust(int(bl["write"], 16), b"\xff"))
        write = FlashStep("bootloader", f, int(bl["alt"]), _no_wait(
            dfu.download_argv(tool, cfg.usb, int(bl["alt"]), whole)))
        usb, alt = bl["rom"]["usb"], int(bl["rom"]["alt"])
        rom = [] if resident else [
            FlashStep("bootloader, to run from RAM", f, alt, dfu.rom_load_argv(tool, usb, alt, f)),
            FlashStep("run it", f, alt, dfu.rom_run_argv(tool, usb, alt))]
        if dry_run:
            return [*rom, write]
        if resident:
            _prepare(cfg.raw, serial=serial, enter_bootloader=enter_bootloader, mpremote=mpremote,
                     dry_run=dry_run)
        else:
            print(bl["instructions"], file=sys.stderr)
            _ensure_dfu(tool, usb, board)
            runner.run(rom[0].argv)
            runner.run(rom[1].argv, tolerate_fail=True)      # it leaves as it is told to
        _ensure_dfu(tool, cfg.usb, board)
        try:
            runner.run(write.argv, dfu=True)
        except FlashError as e:
            if not resident:
                raise
            raise FlashError("%s -- a bootloader from before this openmv-ota does not rewrite "
                             "itself: run it without --resident, with the jumper" % e,
                             exit_code=1) from None
    finally:
        built.close()
    history.record(project, "flash-bootloader", board=board, files=[{"file": f.name}])
    return [*rom, write]


def _resolve_cubeprog(sdk_home: Path | None, dry_run: bool) -> str:
    try:
        return tools.find_cubeprog(sdk_home)
    except FlashError:
        if not dry_run:
            raise
        return "STM32_Programmer_CLI"


def _bootloader_cubeprog(project, board, bl, f, *, sdk_home, dry_run):
    """N6: STM32CubeProgrammer flashes a FlashLayout.tsv that pairs the freshly-built
    ``bootloader.bin`` with the static FSBL/loader binaries (bundled). Stage them together (the
    tsv references each by name) and run CubeProgrammer over USB."""
    cube = _resolve_cubeprog(sdk_home, dry_run)
    argv = [cube, "-c", "port=USB1", "-d", bl["tsv"]]    # display/return; the real -d is staged
    if not dry_run:
        import shutil
        import tempfile
        from importlib.resources import files
        with tempfile.TemporaryDirectory() as td:
            stage = Path(td)
            for name in [bl["tsv"], *bl["loaders"]]:     # bundled static layout + FSBL/loader
                shutil.copy(str(files("openmv_ota").joinpath("data/n6_bootloader", name)),
                            stage / name)
            shutil.copy(str(f), stage / "bootloader.bin")   # the name the tsv references
            runner.run([cube, "-c", "port=USB1", "-d", str(stage / bl["tsv"])])
        history.record(project, "flash-bootloader", board=board, files=[{"file": f.name}])
    return [FlashStep("bootloader", f, 0, argv)]


# --- alif backend (AE3 bootloader) ----------------------------------------------------------

def _alif_toolkit(project: str, bl: dict, dry_run: bool) -> str:
    """Alif's toolkit, in the firmware checkout: ``project`` when that is what it names, else the
    one the project builds from (its ``openmv-ota.local.toml``)."""
    from openmv_ota.project import config as config_mod
    from openmv_ota.project.errors import ProjectError
    from openmv_ota.project.project import ProjectPaths
    try:
        local = config_mod.load_local(ProjectPaths(Path(project)).local)
    except ProjectError as e:
        raise FlashError(str(e)) from None
    tree = Path(project) if local is None else local.firmware_path.expanduser()
    for where in (project, tree):
        try:
            return tools.find_alif_toolkit(where, bl["toolkit"])
        except FlashError:
            if where is tree and not dry_run:
                raise
    return str(tree / bl["toolkit"])


def _alif_files(board: str, bl: dict, out_dir: Path, dry_run: bool = False,
                built=None) -> dict[str, Path]:
    """The images the Alif tools write, by name. The key area's blank is made here, but not on a
    dry run, which only shows the commands; the rest are ``build firmware``'s, each taken through
    ``built`` (see :class:`_Built`). An image the build signed has its signature beside it: both
    are taken, the image in whole lines, as it was signed."""
    files = {i["file"]: out_dir / ("%s-%s" % (board, i["file"])) for i in bl["images"]}
    for name, f in files.items():
        if name == alif.KEY_AREA:
            if dry_run:
                continue
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_bytes(bytes(alif.KEY_AREA_SIZE))
        elif not f.exists():
            raise FlashError("missing %s -- run `build firmware` first" % f)
        elif built is not None:
            files[name] = taken = built.take(f)
            sig = alif.signature_path(f)
            if sig.exists():
                built.take(sig)
                if taken != f:                   # a dry run's is the build's own file
                    taken.write_bytes(alif.padded(taken.read_bytes()))
    return files


def _alif_signed(files: dict[str, Path]) -> bool:
    """Whether the build signed the images. All of them or none: the toolkit's ``-a`` is for the
    whole command, and a build that leaves one out is not whole."""
    missing = [f for f in files.values() if not alif.signature_path(f).exists()]
    if missing and len(missing) < len(files):
        raise FlashError("missing %s -- run `build firmware` again"
                         % alif.signature_path(missing[0]).name)
    return not missing


def _alif_se_uart(bl: dict, dry_run: bool) -> alif.SeUart:
    if dry_run:                                  # don't require hardware to show the commands
        v = bl["variants"][0]
        return alif.SeUart("<se-uart-port>", v["cfg_part"], v["name"])
    return alif.find_se_uart(bl["variants"], device._comports())


def _alif_replug(board: str) -> None:
    print("\nUnplug and replug the %s now -- the system-package update needs a power cycle -- "
          "re-enter SE-UART maintenance mode, then press Enter to continue..." % board,
          file=sys.stderr)
    input()


def _alif_run(argv_at, images: int, tool: str) -> None:
    """Run one of the toolkit's writes, at each serial speed until the SE answers: ``argv_at``
    gives the command for a speed. ``FlashError`` unless all the ``images`` were written."""
    for baud in alif.BAUDS:
        if baud:
            print("the camera's Secure Enclave did not answer: trying %d baud" % baud)
        rc, out = runner.run_shown(argv_at(baud))
        if not alif.unanswered(rc, out):
            break
    alif.check_written(rc, out, images, tool)


def _alif_flash(project: str, board: str, bl: dict, *, output: str | None,
                dry_run: bool) -> list[alif.AlifStep]:
    """Always update the system package first (it's coupled to the bootloader), have the
    operator power-cycle the board (mandatory on a virgin part), re-find the SE-UART port, then
    write the SBL bootloader + padded TOC to MRAM."""
    out_dir = _output_dir(project, output)
    toolkit = _alif_toolkit(project, bl, dry_run)
    rev = bl["cfg_rev"]
    built = _Built(project, private=not dry_run)
    try:
        files = _alif_files(board, bl, out_dir, dry_run, built)     # fail fast
        signed = _alif_signed(files)
        images = alif.images_arg(bl["images"], files)
        se = _alif_se_uart(bl, dry_run)
        usp = partial(alif.update_system_package_argv, sys.executable, toolkit, se, rev)
        if not dry_run:
            _alif_run(usp, alif.SYSTEM_IMAGES, "updateSystemPackage.py")
            _alif_replug(board)
            se = _alif_se_uart(bl, dry_run)      # the port may re-enumerate after the replug
        write = partial(alif.write_bootloader_argv, sys.executable, toolkit, se, rev, images, signed)
        steps = [alif.AlifStep("update system package", usp()),
                 alif.AlifStep("write bootloader", write())]
        if not dry_run:
            _alif_run(write, len(files), "app-write-mram.py")
    finally:
        built.close()
    if not dry_run:
        history.record(project, "flash-bootloader", board=board,
                       steps=[s.label for s in steps])
    return steps


def scan_devices(*, dfu_util: str | None = None,
                 sdk_home: Path | None = None) -> list[inventory.Device]:
    """Enumerate every connected, identifiable board and the state it's in. Each scanner
    degrades on its own: serial always runs; the DFU scan is skipped (with a note) if dfu-util
    is absent; the i.MX scan is skipped quietly if the SDK's spsdk isn't reachable."""
    devices = inventory.serial_devices()
    try:
        devices += inventory.dfu_devices(tools.find_dfu_util(dfu_util, sdk_home))
    except FlashError:
        print("warning: dfu-util not found -- skipping the DFU/recovery scan", file=sys.stderr)
    try:
        devices += inventory.imx_devices(_sdk_python(tools.find_spsdk("blhost", sdk_home)))
    except FlashError:
        pass                                         # the i.MX scan needs the SDK's spsdk
    return sorted(devices, key=lambda d: (d.board, d.state, d.where))


def flash_bootloader(project: str = ".", *, board: str, output: str | None = None,
                     dfu_util: str | None = None, sdk_home: Path | None = None,
                     serial: str | None = None, dry_run: bool = False, resident: bool = False,
                     mpremote: str | None = None, enter_bootloader: bool = True):
    """Flash the board's bootloader. Unlike firmware/romfs, this can't go through the OpenMV
    bootloader (it protects itself) -- the board must be in its **system** ROM DFU, entered by
    hand (BOOT0/jumper) on a programmed camera (a virgin one is there already). So there's no
    auto-reset; we print the board's instructions and wait for the system-DFU device.

    ``resident`` (RT, and an N6 whose project has a boot ROM key table): write the project's
    bootloader (`build firmware`'s ``<board>-bootloader.bin``) through the running one instead,
    as firmware is written -- it runs from RAM, so its sector can be rewritten -- with no jumper."""
    cfg = flash_config(board)
    bl = cfg.raw.get("bootloader")
    if not bl:
        raise FlashError("board %r has no bootloader to flash with this tool" % board)
    if resident and bl["backend"] not in ("imx", "cubeprog"):
        raise FlashError("--resident is for the i.MX RT boards and the N6: %s's bootloader is "
                         "written from its ROM's DFU" % board)
    known = _boards.load_boards().get(board)
    se = known.secure_element if known else None
    if se and se["chip"] == "soft":                  # the keys share the bootloader's sector
        print("warning: flashing the bootloader erases this camera's keys -- they live at the "
              "end of the bootloader's partition. Afterwards it has a new identity: it is "
              "provisioned again by the next `flash`, and must be registered again.",
              file=sys.stderr)
    if bl["backend"] == "cubeprog":                  # the N6: one signed for its ROM goes over DFU
        steps = _bootloader_signed(project, board, cfg, bl, output=output, dfu_util=dfu_util,
                                   sdk_home=sdk_home, serial=serial, resident=resident,
                                   mpremote=mpremote, enter_bootloader=enter_bootloader,
                                   dry_run=dry_run)
        if steps is not None:
            return steps
    if resident:
        return _imx_flash(project, imx.RESIDENT_SBL_OP, board, cfg, "flash-bootloader",
                          output=output, sdk_home=sdk_home, dry_run=dry_run, mpremote=mpremote,
                          serial=serial, enter_bootloader=enter_bootloader)
    backend = bl["backend"]
    if backend not in ("dfu", "cubeprog", "imx", "alif"):
        raise FlashError("bootloader flashing for %r isn't available here: %s"
                         % (board, bl.get("note", "unsupported")))
    print(bl["instructions"], file=sys.stderr)       # the manual recovery entry (BOOT0/SBL jumper)
    if backend == "imx":                             # RT: the SDP/blhost FCB + secure-bootloader
        return _imx_flash(project, "bootloader", board, cfg, "flash-bootloader",   # flow, no build bin
                          output=output, sdk_home=sdk_home, dry_run=dry_run)
    if backend == "alif":                            # AE3: Alif SE tools (system package + MRAM)
        return _alif_flash(project, board, bl, output=output, dry_run=dry_run)
    # As `build firmware` wrote it, like every binary this flashes (see _Built): `build/` is
    # the project's, and anything put there since was written to the camera's boot sector.
    built = _Built(project, private=not dry_run)
    try:
        f = built.take(_bootloader_bin(project, output, board))
        if backend == "dfu":
            return _bootloader_dfu(project, board, bl, f, dfu_util=dfu_util, sdk_home=sdk_home,
                                   serial=serial, dry_run=dry_run)
        return _bootloader_cubeprog(project, board, bl, f, sdk_home=sdk_home, dry_run=dry_run)
    finally:
        built.close()
