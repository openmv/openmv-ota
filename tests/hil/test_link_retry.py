"""A retry the link caused is not the retry the corrupt scenarios forbid.

`corrupt` and `corrupt_sha` forbid `install.retry`: an image that fails its integrity check must
not be written twice. But the installer also retries a download the link dropped, and one blip on
the bench's LAN failed an RT1060 leg that had refused the bad image correctly.
"""

from __future__ import annotations

import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "ci" / "hil"))

import ota_cycle  # noqa: E402


def _cap(*lines):
    return types.SimpleNamespace(raw=list(lines))


# As the RT1060 logged it.
REAL = ("[2026-12-09 07:31:49] ERROR openmv_ota: install: attempt 1/3 failed "
        "(_TransportError('download failed: OSError(113,)',)); retrying")
FALLBACK = ("[2026-12-09 07:32:22] ERROR openmv_ota: install: FAILED after 2 attempts "
            "(OSError('image sha256 does not match the manifest',)); rebooting to the other slot")


def _failed(why):
    return REAL.replace("_TransportError('download failed: OSError(113,)',)", why)


@pytest.mark.parametrize("line", [
    REAL,
    # an errno with text: MicroPython quotes the outer string the other way round
    _failed("_TransportError(\"download failed: OSError(116, 'recv timed out')\",)"),
    _failed("_TransportError('download failed: OSError(-29312,)',)"),         # an mbedtls code
])
def test_a_dropped_link_is_the_links(line):
    assert ota_cycle.link_retries_only(_cap("boot: ready", line, FALLBACK))
    assert ota_cycle.link_retries_only(_cap(line, line))


@pytest.mark.parametrize("why", [
    "OSError('image sha256 does not match the manifest',)",                   # what must not be retried
    "_FlashError('verify failed at 4096',)",
    # an integrity failure mistaken for the link's
    "_TransportError('image sha256 does not match the manifest',)",
    "_TransportError('download failed: ValueError(...)',)",
    "_Transp",                                                                # cut short by a reset
])
def test_any_other_retry_still_counts(why):
    assert not ota_cycle.link_retries_only(_cap(_failed(why)))
    assert not ota_cycle.link_retries_only(_cap(REAL, _failed(why)))


def test_one_captured_line_can_carry_two_reports():
    """A line cut by a reset runs into the next boot's, so each report on it must be the link's."""
    assert ota_cycle.link_retries_only(_cap(REAL + REAL))
    assert not ota_cycle.link_retries_only(_cap(REAL + _failed("OSError('image sha256',)")))


def test_no_retry_excuses_nothing():
    assert not ota_cycle.link_retries_only(_cap("boot: ready", FALLBACK))
    assert not ota_cycle.link_retries_only(None)
