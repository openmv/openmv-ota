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


def run_unless(argv: list[str], said: str, why: str) -> None:
    """:func:`run`, for a tool that exits 0 on a failure it only prints: ``FlashError(why)`` if
    ``said`` is in its output, which is streamed as it comes."""
    try:
        p = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             env={**os.environ, "PYTHONUNBUFFERED": "1"})   # a Python tool's progress
    except FileNotFoundError:
        raise FlashError("%s not found -- is it installed?" % argv[0], exit_code=1) from None
    heard, tail = False, b""
    with p:
        while chunk := p.stdout.read1(4096):
            sys.stdout.write(chunk.decode("utf-8", "replace"))
            sys.stdout.flush()
            tail = tail[-len(said):] + chunk
            heard = heard or said.encode() in tail
    if heard:
        raise FlashError(why, exit_code=1)
    if p.returncode:
        raise FlashError("flashing failed (%s): exit %d" % (argv[0], p.returncode), exit_code=1)


def run(argv: list[str], *, tolerate_fail: bool = False) -> None:
    """Run ``argv`` (streaming its output), raising ``FlashError`` on failure. With
    ``tolerate_fail`` a non-zero exit is warned about and ignored -- for the system-DFU
    bootloader write, whose ST ROM doesn't ACK the final status (so dfu-util exits non-zero
    even when the write succeeded)."""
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
