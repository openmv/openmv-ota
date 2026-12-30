"""`boot.net_saved` witnesses a boot writing the network an armed app kept. The window's first
boot is usually that boot, but the golden verify's reset can come first (the Portenta H7's
`watchdog` leg on #253's fleet run): a write after the keep counts wherever it lands."""

from __future__ import annotations

import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "ci" / "hil"))

import ota_cycle  # noqa: E402

# As the Portenta H7 logged them.
KEPT = ("[dev] [2026-12-29 13:25:03] INFO openmv_ota: wifi: kept the network for recovery; "
        "the next boot saves it")
SAVED = "[dev] [2026-12-29 13:26:10] INFO openmv_ota: boot: saved the network for recovery"
READY = "[dev] [2026-12-29 13:26:10] INFO openmv_ota: boot: ready, running app"


def _cap(*setup):
    return types.SimpleNamespace(setup=list(setup), raw=[])


@pytest.mark.parametrize("setup, saved", [
    ((KEPT, SAVED, READY), True),             # the verify's boot wrote it
    ((KEPT, READY), False),                   # kept, and nothing before the window wrote it
    ((SAVED, KEPT, READY), False),            # a write before the keep is an earlier one's
    ((KEPT, SAVED, KEPT, READY), False),      # kept again after the write: that one is unwritten
    ((SAVED, READY), False),                  # nothing kept in setup
    ((), False),
])
def test_a_write_after_the_keep_is_the_witness(setup, saved):
    assert ota_cycle.net_saved_before_window(_cap(*setup)) is saved


def test_a_file_leg_has_no_capture():
    assert ota_cycle.net_saved_before_window(None) is False
