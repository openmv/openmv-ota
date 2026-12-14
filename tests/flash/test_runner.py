"""The one side-effecting seam: turning subprocess outcomes into FlashError."""

from __future__ import annotations

import subprocess
import sys

import pytest

from openmv_ota.flash import runner
from openmv_ota.flash.errors import FlashError

_RUN_QUIET = runner.run_quiet       # the real one (conftest stubs it out for every other test)


@pytest.fixture
def _real_run_quiet(monkeypatch):
    monkeypatch.setattr(runner, "run_quiet", _RUN_QUIET)


def test_run_success(monkeypatch):
    seen = {}

    def fake(argv, check):
        seen["argv"], seen["check"] = argv, check

    monkeypatch.setattr(runner.subprocess, "run", fake)
    runner.run(["dfu-util", "-a", "2"])
    assert seen == {"argv": ["dfu-util", "-a", "2"], "check": True}


def test_missing_binary_raises(monkeypatch):
    def fake(argv, check):
        raise FileNotFoundError()

    monkeypatch.setattr(runner.subprocess, "run", fake)
    with pytest.raises(FlashError, match="not found") as e:
        runner.run(["dfu-util"])
    assert e.value.exit_code == 1


def test_nonzero_exit_raises(monkeypatch):
    def fake(argv, check):
        raise subprocess.CalledProcessError(3, argv)

    monkeypatch.setattr(runner.subprocess, "run", fake)
    with pytest.raises(FlashError, match="exit 3") as e:
        runner.run(["dfu-util"])
    assert e.value.exit_code == 1


def test_output_captures_stdout(monkeypatch):
    monkeypatch.setattr(runner.subprocess, "run",
                        lambda argv, check, capture_output, text:
                        type("R", (), {"stdout": "Found DFU: [0483:df11]"})())
    assert runner.output(["dfu-util", "-l"]) == "Found DFU: [0483:df11]"


def test_output_missing_binary_raises(monkeypatch):
    monkeypatch.setattr(runner.subprocess, "run",
                        lambda argv, **k: (_ for _ in ()).throw(FileNotFoundError()))
    with pytest.raises(FlashError, match="not found"):
        runner.output(["dfu-util", "-l"])


def test_output_nonzero_exit_raises(monkeypatch):
    monkeypatch.setattr(runner.subprocess, "run",
                        lambda argv, **k: (_ for _ in ()).throw(
                            subprocess.CalledProcessError(2, argv)))
    with pytest.raises(FlashError, match="exit 2"):
        runner.output(["dfu-util", "-l"])


def test_tolerate_fail_warns_and_continues(monkeypatch, capsys):
    def fake(argv, check):
        raise subprocess.CalledProcessError(74, argv)

    monkeypatch.setattr(runner.subprocess, "run", fake)
    runner.run(["dfu-util"], tolerate_fail=True)      # no raise -- the bootloader-write quirk
    assert "exited 74" in capsys.readouterr().err


def test_run_quiet_captures_and_returns_the_exit(monkeypatch, _real_run_quiet):
    seen = {}

    def fake(argv, **k):
        seen.update(k)
        return subprocess.CompletedProcess(argv, 1, stdout="Traceback...\nOSError: EIO\n")

    monkeypatch.setattr(runner.subprocess, "run", fake)
    assert runner.run_quiet(["mpremote"]) == (1, "Traceback...\nOSError: EIO\n")
    # stderr folded into the captured stdout, nothing reaches the terminal, no raise on exit 1
    assert seen["stdout"] is subprocess.PIPE and seen["stderr"] is subprocess.STDOUT
    assert seen["check"] is False


def test_run_quiet_none_output_is_empty(monkeypatch, _real_run_quiet):
    monkeypatch.setattr(runner.subprocess, "run",
                        lambda argv, **k: subprocess.CompletedProcess(argv, 0, stdout=None))
    assert runner.run_quiet(["mpremote"]) == (0, "")


def test_run_quiet_missing_binary_is_a_flash_error(monkeypatch, _real_run_quiet):
    monkeypatch.setattr(runner.subprocess, "run",
                        lambda argv, **k: (_ for _ in ()).throw(FileNotFoundError()))
    with pytest.raises(FlashError, match="mpremote not found"):
        runner.run_quiet(["mpremote"])


def test_run_quiet_is_bounded(monkeypatch, _real_run_quiet):
    """mpremote waiting on an app that never yields its REPL can't hang the flash."""
    seen = {}

    def hang(argv, **k):
        seen.update(k)
        raise subprocess.TimeoutExpired(argv, k["timeout"], output=b"connecting...")

    monkeypatch.setattr(runner.subprocess, "run", hang)
    rc, out = runner.run_quiet(["mpremote"])
    assert rc == 124 and out.startswith("connecting...") and "timed out" in out
    assert seen["timeout"] == runner.QUIET_TIMEOUT_S
    monkeypatch.setattr(runner.subprocess, "run", lambda argv, **k: (_ for _ in ()).throw(
        subprocess.TimeoutExpired(argv, 1, output=None)))
    assert runner.run_quiet(["mpremote"])[0] == 124


# --- run_shown: a tool whose exit code does not say how it went -------------------------------

def _tool(code: str) -> list[str]:
    return [sys.executable, "-c", code]


def test_run_shown_streams_and_returns_what_it_said(capsys):
    rc, out = runner.run_shown(_tool("print('0%\\r50%\\r100%\\nDone')"))
    assert rc == 0 and out.split() == ["0%", "50%", "100%", "Done"]
    assert capsys.readouterr().out == out
    code = ("import sys, time\nfor s in ('on std', 'err'):\n"
            "    sys.stderr.write(s); sys.stderr.flush(); time.sleep(0.3)\nraise SystemExit(3)")
    assert runner.run_shown(_tool(code)) == (3, "on stderr")
    assert capsys.readouterr().out == "on stderr"


def test_run_shown_missing_binary_is_a_flash_error():
    with pytest.raises(FlashError, match="no-such-tool not found"):
        runner.run_shown(["no-such-tool"])


# --- run(dfu=True): a write that landed, then a reset that did not answer ---------------------

_WROTE = ("print('Copying data from PC to DFU device'); print('Download done.'); "
          "print('DFU state(2) = dfuIDLE, status(0) = No error condition is present'); "
          "print('Done!'); print('Resetting USB to switch back to Run-Time mode'); ")


def test_dfu_run_passes_a_clean_write():
    runner.run(_tool(_WROTE), dfu=True)


def test_dfu_run_warns_when_only_the_reset_after_the_write_failed(capsys):
    # dfu-util 0.11's words and exit as the OPENMV2 gave them (HIL bench, 2026-12-14)
    runner.run(_tool(_WROTE + "import sys; sys.stderr.write('dfu-util: error resetting after "
                     "download: LIBUSB_ERROR_OTHER\\n'); raise SystemExit(74)"), dfu=True)
    err = capsys.readouterr().err
    assert "wrote the image, then the USB reset after it failed (exit 74)" in err
    assert "power-cycle it" in err


@pytest.mark.parametrize("said", [
    # a write that never got going
    "print('dfu-util: Cannot set alternate interface: LIBUSB_ERROR_OTHER')",
    # a reset that failed after a write whose manifest phase never finished...
    "print('Download done.'); print('error resetting after download: LIBUSB_ERROR_OTHER')",
    # ...or after something that is not dfu-util's write finishing
    "print('Done!'); print('error resetting after download: LIBUSB_ERROR_OTHER')",
    # a write that landed and a failure that is not the reset
    _WROTE + "print('dfu-util: something else')",
])
def test_dfu_run_raises_on_any_other_failure(said):
    with pytest.raises(FlashError, match=r"^flashing failed \(.*\): exit 74$") as e:
        runner.run(_tool(said + "; raise SystemExit(74)"), dfu=True)
    assert e.value.exit_code == 1


def test_dfu_run_missing_binary_is_a_flash_error():
    with pytest.raises(FlashError, match="no-such-dfu-util not found"):
        runner.run(["no-such-dfu-util"], dfu=True)
