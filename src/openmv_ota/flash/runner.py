"""Run a flashing tool, turning a missing binary or a non-zero exit into a ``FlashError``.

This is the one side-effecting seam in the subsystem; tests monkeypatch it to assert the
argv the backends build without touching hardware.
"""

from __future__ import annotations

import os
import subprocess
import sys

from .errors import FlashError


def output(argv: list[str]) -> str:
    """Run ``argv`` and return its captured stdout -- for read-only *queries* (``dfu-util -l``,
    the spsdk USB scan) rather than flashing. ``FlashError`` on a missing binary or non-zero
    exit; the one other side-effecting seam tests monkeypatch."""
    try:
        return subprocess.run(argv, check=True, capture_output=True, text=True).stdout
    except FileNotFoundError:
        raise FlashError("%s not found -- is it installed?" % argv[0], exit_code=1) from None
    except subprocess.CalledProcessError as e:
        raise FlashError("%s failed: exit %d" % (argv[0], e.returncode), exit_code=1) from None


QUIET_TIMEOUT_S = 30     # mpremote against an app that never gives up its REPL waits forever


def run_quiet(argv: list[str]) -> tuple[int, str]:
    """Run ``argv`` with its stdout+stderr CAPTURED, returning ``(exit code, output)`` and never
    raising on a non-zero exit -- for a step whose failure is the expected outcome (mpremote's
    ``machine.bootloader()``, which drops the USB link mid-call and prints a page of traceback
    about it). The caller judges success by what happens next, and shows the output only if
    that fails. ``FlashError`` on a missing binary, like :func:`run`. Bounded by
    ``QUIET_TIMEOUT_S``: a step that hangs (mpremote waiting on an app that never yields its REPL)
    returns 124, like ``timeout(1)``, with what it printed."""
    try:
        p = subprocess.run(argv, check=False, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           text=True, errors="replace", timeout=QUIET_TIMEOUT_S)
    except FileNotFoundError:
        raise FlashError("%s not found -- is it installed?" % argv[0], exit_code=1) from None
    except subprocess.TimeoutExpired as e:
        out = e.output.decode("utf-8", "replace") if isinstance(e.output, bytes) else (e.output or "")
        return 124, out + "\n(timed out after %d s)" % QUIET_TIMEOUT_S
    return p.returncode, p.stdout or ""


def run_shown(argv: list[str]) -> tuple[int, str]:
    """Run ``argv``, streaming its output as it comes, and return ``(exit code, output)``: for a
    tool whose exit code does not say how it went. ``FlashError`` on a missing binary."""
    try:
        p = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             env={**os.environ, "PYTHONUNBUFFERED": "1"})   # a Python tool's progress
    except FileNotFoundError:
        raise FlashError("%s not found -- is it installed?" % argv[0], exit_code=1) from None
    out = b""
    with p:
        while chunk := p.stdout.read1(4096):
            sys.stdout.write(chunk.decode("utf-8", "replace"))
            sys.stdout.flush()
            out += chunk
    return p.returncode, out.decode("utf-8", "replace")


# A dfu-util write that LANDED, then a USB reset after it that did not answer. dfu-util (0.11,
# main.c) resets only after a download that returned OK -- its "Download done." and, once the
# manifest phase is through, "Done!" both printed -- and lets the reset find the camera already gone
# (LIBUSB_ERROR_NOT_FOUND), but exits 74 on any other answer. An OPENMV2 on the HIL bench answered
# LIBUSB_ERROR_OTHER (2026-12-14): the image written, the camera up on it a second later, and the
# flash called failed.
_DFU_WRITTEN = ("Download done.", "Done!")
_DFU_RESET_FAILED = "error resetting after download"


def run(argv: list[str], *, tolerate_fail: bool = False, dfu: bool = False) -> None:
    """Run ``argv`` (streaming its output), raising ``FlashError`` on failure. With
    ``tolerate_fail`` a non-zero exit is warned about and ignored -- for the system-DFU
    bootloader write, whose ST ROM doesn't ACK the final status (so dfu-util exits non-zero
    even when the write succeeded). With ``dfu`` (``argv`` is one dfu-util download) its output
    is read as it streams, and a failure of ONLY the USB reset after a finished write is warned
    about, not raised: the image is written, and the camera runs it once it is back."""
    if dfu:
        rc, out = run_shown(argv)
        if rc == 0:
            return
        if all(w in out for w in _DFU_WRITTEN) and _DFU_RESET_FAILED in out:
            print("warning: %s wrote the image, then the USB reset after it failed (exit %d) -- "
                  "if the camera is not back in a few seconds, power-cycle it" % (argv[0], rc),
                  file=sys.stderr)
            return
        raise FlashError("flashing failed (%s): exit %d" % (argv[0], rc), exit_code=1)
    try:
        subprocess.run(argv, check=True)
    except FileNotFoundError:
        raise FlashError("%s not found -- is it installed?" % argv[0], exit_code=1) from None
    except subprocess.CalledProcessError as e:
        if tolerate_fail:
            print("warning: %s exited %d -- continuing (expected for this step)"
                  % (argv[0], e.returncode), file=sys.stderr)
            return
        raise FlashError("flashing failed (%s): exit %d" % (argv[0], e.returncode),
                         exit_code=1) from None
